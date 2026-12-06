"""Runtime-control controller tests with an in-memory repository and fake components."""

import asyncio
from datetime import UTC, datetime
from typing import cast

import pytest

from app.infrastructure.persistence.runtime_repository import (
    PersistedRuntimeSetting,
    RuntimeRepository,
    RuntimeVersionConflict,
)
from app.runtime_control.controller import (
    RuntimeApplyError,
    RuntimeController,
    RuntimeDesiredStateUnavailable,
    RuntimeOperation,
)
from app.runtime_control.models import (
    COMPONENTS,
    RuntimeActualState,
)

pytestmark = pytest.mark.asyncio


class FakeRepository:
    def __init__(self) -> None:
        self.settings: dict[str, PersistedRuntimeSetting] = {}
        self.unavailable = False
        self.writes = 0

    async def load(self) -> dict[str, PersistedRuntimeSetting]:
        if self.unavailable:
            raise RuntimeError("private database detail")
        return dict(self.settings)

    async def set_enabled(
        self,
        component_id: str,
        enabled: bool,
        expected_version: int,
        actor: str,
        request_id: str,
        default_enabled: bool,
    ) -> tuple[PersistedRuntimeSetting, bool]:
        if self.unavailable:
            raise RuntimeError("private database detail")
        current = self.settings.get(
            component_id, PersistedRuntimeSetting(default_enabled, 0, None, None)
        )
        if expected_version != current.version:
            raise RuntimeVersionConflict(current)
        if current.enabled == enabled:
            return current, False
        updated = PersistedRuntimeSetting(
            enabled, current.version + 1, datetime.now(UTC), actor
        )
        self.settings[component_id] = updated
        self.writes += 1
        return updated, True


class FakeOperation:
    def __init__(self, component_id: str, events: list[str]) -> None:
        self.component_id = component_id
        self.events = events
        self.fail_start: Exception | None = None

    async def start(self) -> None:
        self.events.append(f"start:{self.component_id}")
        if self.fail_start is not None:
            raise self.fail_start

    async def stop(self) -> None:
        self.events.append(f"stop:{self.component_id}")


def allowed_all() -> dict[str, bool]:
    return {component_id: True for component_id in COMPONENTS}


def make_controller(
    repository: FakeRepository,
    events: list[str] | None = None,
    *,
    allowed: dict[str, bool] | None = None,
    failing_start: str | None = None,
) -> RuntimeController:
    events = [] if events is None else events
    operations: dict[str, RuntimeOperation | None] = {}
    for component_id in COMPONENTS:
        if component_id == "paper_trading":
            operations[component_id] = None
        else:
            operation = FakeOperation(component_id, events)
            if component_id == failing_start:
                operation.fail_start = RuntimeError("secret-looking exception text")
            operations[component_id] = operation
    return RuntimeController(
        cast(RuntimeRepository, repository),
        allowed_all() if allowed is None else allowed,
        operations,
    )


async def test_startup_and_shutdown_follow_dependency_order() -> None:
    repository = FakeRepository()
    events: list[str] = []
    controller = make_controller(repository, events)

    await controller.initialize()
    assert events == [
        "start:candle_aggregation",
        "start:market_data_stream",
        "start:market_scanner",
        "start:signal_persistence",
    ]

    await controller.shutdown()
    assert events[-4:] == [
        "stop:signal_persistence",
        "stop:market_scanner",
        "stop:market_data_stream",
        "stop:candle_aggregation",
    ]


async def test_default_desired_is_allowed_and_database_failure_starts_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = FakeRepository()
    repository.unavailable = True
    events: list[str] = []
    controller = make_controller(repository, events)

    await controller.initialize()

    assert events == []
    assert controller.desired_state_available is False
    assert all(item.desired == item.allowed for item in controller.components())
    assert all(
        item.actual is RuntimeActualState.STOPPED
        for item in controller.components()
        if item.allowed
    )
    assert "runtime.desired_state_unavailable" in {
        getattr(record, "event", None) for record in caplog.records
    }


async def test_startup_missing_prerequisite_retains_desired_and_marks_failed() -> None:
    repository = FakeRepository()
    repository.settings["candle_aggregation"] = PersistedRuntimeSetting(
        True, 4, datetime.now(UTC), "operator"
    )
    allowed = allowed_all()
    allowed["market_data_stream"] = False
    events: list[str] = []
    controller = make_controller(repository, events, allowed=allowed)

    await controller.initialize()

    candle = controller.component("candle_aggregation")
    assert candle.desired is True
    assert candle.actual is RuntimeActualState.FAILED
    assert candle.error_code == "prerequisite_disabled"
    assert events == []


async def test_prerequisite_dependents_and_env_constraints() -> None:
    repository = FakeRepository()
    allowed = allowed_all()
    allowed["market_data_stream"] = False
    controller = make_controller(repository, allowed=allowed)
    await controller.initialize()

    with pytest.raises(RuntimeApplyError) as prerequisite:
        await controller.set_enabled("candle_aggregation", True, 0, "operator", "request")
    assert prerequisite.value.code == "prerequisite_disabled"
    assert prerequisite.value.components == ("market_data_stream",)
    with pytest.raises(RuntimeApplyError) as forbidden:
        await controller.set_enabled("market_data_stream", True, 0, "operator", "request")
    assert forbidden.value.code == "component_not_allowed"

    all_enabled = make_controller(FakeRepository())
    await all_enabled.initialize()
    with pytest.raises(RuntimeApplyError) as dependent:
        await all_enabled.set_enabled("market_data_stream", False, 0, "operator", "request")
    assert dependent.value.code == "dependents_enabled"
    assert dependent.value.components == ("candle_aggregation",)


async def test_idempotence_version_conflict_and_retry_after_failed_apply() -> None:
    repository = FakeRepository()
    repository.settings["market_data_stream"] = PersistedRuntimeSetting(
        True, 0, None, None
    )
    events: list[str] = []
    controller = make_controller(
        repository, events, failing_start="market_data_stream"
    )
    await controller.initialize()
    failed = controller.component("market_data_stream")
    assert failed.actual is RuntimeActualState.FAILED
    assert failed.desired is True
    assert failed.error_code == "apply_failed"
    assert "secret-looking" not in repr(failed)

    # Idempotent desired state retries the failed apply without changing the version.
    operation = controller._operations["market_data_stream"]
    assert isinstance(operation, FakeOperation)
    operation.fail_start = None
    result = await controller.set_enabled(
        "market_data_stream", True, 0, "operator", "request"
    )
    assert result.component.actual is RuntimeActualState.RUNNING
    assert result.changed is False
    assert repository.writes == 0

    with pytest.raises(RuntimeVersionConflict):
        await controller.set_enabled(
            "market_data_stream", True, 1, "operator", "request"
        )


async def test_concurrent_puts_are_serialized() -> None:
    repository = FakeRepository()
    repository.settings["paper_trading"] = PersistedRuntimeSetting(
        False, 0, None, None
    )
    controller = make_controller(repository)
    await controller.initialize()

    outcomes = await asyncio.gather(
        controller.set_enabled("paper_trading", True, 0, "one", "1"),
        controller.set_enabled("paper_trading", True, 0, "two", "2"),
        return_exceptions=True,
    )

    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, RuntimeVersionConflict) for outcome in outcomes) == 1
    assert controller.component("paper_trading").version == 1


async def test_database_write_failure_is_reported_without_exception_details() -> None:
    repository = FakeRepository()
    controller = make_controller(repository)
    await controller.initialize()
    repository.unavailable = True

    with pytest.raises(RuntimeDesiredStateUnavailable):
        await controller.set_enabled("paper_trading", False, 0, "operator", "request")


async def test_put_after_startup_read_failure_reloads_and_reconciles_every_component() -> None:
    repository = FakeRepository()
    repository.unavailable = True
    events: list[str] = []
    controller = make_controller(repository, events)

    await controller.initialize()
    assert events == []

    repository.unavailable = False
    repository.settings = {
        "market_data_stream": PersistedRuntimeSetting(
            True, 4, datetime.now(UTC), "operator"
        ),
        "candle_aggregation": PersistedRuntimeSetting(
            False, 5, datetime.now(UTC), "operator"
        ),
        "market_scanner": PersistedRuntimeSetting(
            False, 6, datetime.now(UTC), "operator"
        ),
        "signal_persistence": PersistedRuntimeSetting(
            False, 7, datetime.now(UTC), "operator"
        ),
        "paper_trading": PersistedRuntimeSetting(
            False, 8, datetime.now(UTC), "operator"
        ),
    }

    result = await controller.set_enabled(
        "market_data_stream", True, 4, "operator", "recovery"
    )

    assert result.changed is False
    assert result.component.version == 4
    assert controller.desired_state_available is True
    assert {
        component.component_id: component.desired for component in controller.components()
    } == {
        "market_data_stream": True,
        "candle_aggregation": False,
        "market_scanner": False,
        "signal_persistence": False,
        "paper_trading": False,
    }
    assert events == ["start:market_data_stream"]
