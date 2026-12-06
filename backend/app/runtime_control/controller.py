"""Serializes runtime component changes and applies persisted desired state."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from app.infrastructure.persistence.runtime_repository import (
    PersistedRuntimeSetting,
    RuntimeRepository,
    RuntimeVersionConflict,
)
from app.runtime_control.models import (
    COMPONENTS,
    REQUIRES,
    START_ORDER,
    STOP_ORDER,
    RuntimeActualState,
    RuntimeComponentState,
    RuntimeComponentView,
)

logger = logging.getLogger(__name__)


class RuntimeOperation(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RuntimeChangeResult:
    component: RuntimeComponentView
    changed: bool


class RuntimeApplyError(Exception):
    def __init__(self, code: str, components: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.components = components


class RuntimeDesiredStateUnavailable(Exception):
    """The desired-state table could not be read or changed."""


@dataclass(frozen=True, slots=True)
class RuntimeAction:
    start_action: Callable[[], Awaitable[None]]
    stop_action: Callable[[], Awaitable[None]]

    async def start(self) -> None:
        await self.start_action()

    async def stop(self) -> None:
        await self.stop_action()


class RuntimeController:
    def __init__(
        self,
        repository: RuntimeRepository,
        allowed: Mapping[str, bool],
        operations: Mapping[str, RuntimeOperation | None],
    ) -> None:
        self._repository = repository
        self._allowed = {component_id: allowed[component_id] for component_id in COMPONENTS}
        self._operations = {component_id: operations.get(component_id) for component_id in COMPONENTS}
        self._states = {
            component_id: RuntimeComponentState(
                component_id=component_id,
                allowed=self._allowed[component_id],
                desired=self._allowed[component_id],
                actual=(
                    RuntimeActualState.STOPPED
                    if self._allowed[component_id]
                    else RuntimeActualState.DISABLED
                ),
            )
            for component_id in COMPONENTS
        }
        self._lock = asyncio.Lock()
        self.desired_state_available = True

    async def initialize(self) -> None:
        async with self._lock:
            await self._reload_and_reconcile()

    async def _reload_and_reconcile(self) -> bool:
        try:
            persisted = await self._repository.load()
        except Exception:
            self.desired_state_available = False
            logger.error(
                "Runtime desired state is unavailable",
                extra={"event": "runtime.desired_state_unavailable"},
            )
            return False

        for component_id, state in self._states.items():
            setting = persisted.get(component_id)
            if setting is None:
                state.desired = state.allowed
                state.version = 0
                state.updated_at = None
                state.updated_by = None
            else:
                self._copy_persisted(state, setting)

        for component_id in STOP_ORDER:
            state = self._states[component_id]
            if not state.allowed or state.desired:
                continue
            if state.actual is RuntimeActualState.RUNNING:
                await self._apply(component_id, False)
            elif state.actual is not RuntimeActualState.FAILED:
                state.actual = RuntimeActualState.STOPPED
                state.error_code = None

        order_index = {component_id: index for index, component_id in enumerate(START_ORDER)}
        for component_id in START_ORDER:
            state = self._states[component_id]
            if not state.allowed:
                state.actual = RuntimeActualState.DISABLED
                continue
            if not state.desired:
                continue
            missing = tuple(
                required
                for required in REQUIRES[component_id]
                if (
                    not self._states[required].allowed
                    or not self._states[required].desired
                    or (
                        order_index[required] < order_index[component_id]
                        and self._states[required].actual is not RuntimeActualState.RUNNING
                    )
                )
            )
            if missing:
                if state.actual is RuntimeActualState.RUNNING:
                    await self._apply(component_id, False)
                state.actual = RuntimeActualState.FAILED
                state.error_code = "prerequisite_disabled"
                continue
            if state.actual is not RuntimeActualState.RUNNING and (
                state.actual is not RuntimeActualState.FAILED
            ):
                await self._apply(component_id, True)

        self.desired_state_available = True
        return True

    async def shutdown(self) -> None:
        async with self._lock:
            for component_id in STOP_ORDER:
                state = self._states[component_id]
                if state.actual is RuntimeActualState.RUNNING:
                    await self._apply(component_id, False)

    def components(self) -> tuple[RuntimeComponentView, ...]:
        return tuple(self._view(component_id) for component_id in COMPONENTS)

    def component(self, component_id: str) -> RuntimeComponentView:
        return self._view(component_id)

    def is_running(self, component_id: str) -> bool:
        return self._states[component_id].actual is RuntimeActualState.RUNNING

    async def set_enabled(
        self,
        component_id: str,
        enabled: bool,
        expected_version: int,
        actor: str,
        request_id: str,
    ) -> RuntimeChangeResult:
        if component_id not in self._states:
            raise KeyError(component_id)
        async with self._lock:
            if not self.desired_state_available and not await self._reload_and_reconcile():
                raise RuntimeDesiredStateUnavailable
            state = self._states[component_id]
            if enabled and not state.allowed:
                raise RuntimeApplyError("component_not_allowed")
            if enabled:
                missing = tuple(
                    required
                    for required in REQUIRES[component_id]
                    if (
                        not self._states[required].allowed
                        or not self._states[required].desired
                        or self._states[required].actual is not RuntimeActualState.RUNNING
                    )
                )
                if missing:
                    raise RuntimeApplyError("prerequisite_disabled", missing)
            else:
                dependents = tuple(
                    candidate
                    for candidate in COMPONENTS
                    if component_id in REQUIRES[candidate]
                    and self._states[candidate].desired
                )
                if dependents:
                    raise RuntimeApplyError("dependents_enabled", dependents)

            try:
                persisted, changed = await self._repository.set_enabled(
                    component_id,
                    enabled,
                    expected_version,
                    actor,
                    request_id,
                    self._allowed[component_id],
                )
            except RuntimeVersionConflict as exc:
                self._copy_persisted(state, exc.current)
                raise
            except Exception:
                logger.error(
                    "Runtime desired state is unavailable",
                    extra={"event": "runtime.desired_state_unavailable"},
                )
                self.desired_state_available = False
                raise RuntimeDesiredStateUnavailable from None

            self.desired_state_available = True
            self._copy_persisted(state, persisted)
            if state.actual is RuntimeActualState.FAILED or state.actual is not (
                RuntimeActualState.RUNNING if enabled else RuntimeActualState.STOPPED
            ):
                await self._apply(component_id, enabled)
            return RuntimeChangeResult(self._view(component_id), changed)

    async def _apply(self, component_id: str, enabled: bool) -> None:
        state = self._states[component_id]
        if not state.allowed:
            state.actual = RuntimeActualState.DISABLED
            return
        operation = self._operations[component_id]
        if component_id == "paper_trading":
            state.actual = RuntimeActualState.RUNNING if enabled else RuntimeActualState.STOPPED
            state.error_code = None
            return
        if operation is None:
            state.actual = RuntimeActualState.FAILED
            state.error_code = "apply_failed"
            return

        state.actual = RuntimeActualState.STARTING if enabled else RuntimeActualState.STOPPING
        try:
            await (operation.start() if enabled else operation.stop())
        except Exception as exc:
            state.actual = RuntimeActualState.FAILED
            state.error_code = "apply_failed"
            logger.error(
                "Runtime component change failed",
                extra={
                    "event": "runtime.component_apply_failed",
                    "component_id": component_id,
                    "error_type": type(exc).__name__,
                },
            )
        else:
            state.actual = RuntimeActualState.RUNNING if enabled else RuntimeActualState.STOPPED
            state.error_code = None

    def _view(self, component_id: str) -> RuntimeComponentView:
        state = self._states[component_id]
        required_by = tuple(
            candidate for candidate in COMPONENTS if component_id in REQUIRES[candidate]
        )
        return RuntimeComponentView(
            component_id=component_id,
            allowed=state.allowed,
            desired=state.desired,
            actual=state.actual,
            requires=REQUIRES[component_id],
            required_by=required_by,
            version=state.version,
            updated_at=state.updated_at,
            updated_by=state.updated_by,
            error_code=state.error_code,
        )

    @staticmethod
    def _copy_persisted(
        state: RuntimeComponentState, persisted: PersistedRuntimeSetting
    ) -> None:
        state.desired = persisted.enabled
        state.version = persisted.version
        state.updated_at = persisted.updated_at
        state.updated_by = persisted.updated_by
