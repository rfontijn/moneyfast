"""Offline operator API tests. All financial observations and clocks are synthetic."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from test_paper_trading_service import (
    PROPOSAL_ID,
    T0,
    make_limits,
    make_market,
    make_policy,
    risk_input,
)

from app.application import create_app
from app.core.config import Settings
from app.domain.market import FeeRateOrigin, Instrument, ProviderInstrumentMapping
from app.paper_trading.engine import approve_proposal, cancel_proposal, create_proposal
from app.paper_trading.gateway import PaperGateway
from app.paper_trading.inputs import AccountFeeSnapshot, PaperInputsUnavailableError, SignalKey
from app.paper_trading.ledger import PaperLedgerError
from app.paper_trading.models import PaperProposal, PaperTradingPolicy
from app.paper_trading.service import (
    PaperChronologyConflictError,
    PaperConflictError,
    PaperCreationResult,
    PaperMarketSnapshot,
    PaperTradingService,
)
from app.risk import RiskLimits

TOKEN = "synthetic-operator-token-" + "x" * 43
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ROOT = "/api/v1/paper"
MAPPING = ProviderInstrumentMapping(
    instrument_id=make_market().instrument.id, source="bitvavo", external_id="BTC-EUR"
)


def paper_settings(settings: Settings) -> Settings:
    return Settings.model_validate(
        settings.model_dump()
        | {
            "paper_trading_api_enabled": True,
            "paper_trading_operator_token": SecretStr(TOKEN),
            "paper_trading_provider": "bitvavo",
            "paper_trading_risk_limits": make_limits(),
            "paper_trading_policy": make_policy(),
            "paper_trading_timeout_seconds": 1,
            "paper_bitvavo_api_key": SecretStr("a" * 64),
            "paper_bitvavo_api_secret": SecretStr("b" * 64),
        }
    )


@dataclass
class Harness:
    gateway: PaperGateway
    service: MagicMock
    store: MagicMock
    quotes: MagicMock
    fees: MagicMock
    rules: MagicMock
    proposals: dict[UUID, PaperProposal]
    now: datetime


def harness() -> Harness:
    market = make_market()
    service = MagicMock(spec=PaperTradingService)
    store, quotes, fees, rules = (MagicMock() for _ in range(4))
    store.get_signal = AsyncMock(return_value=market.signal)
    store.get_instrument = AsyncMock(return_value=market.instrument)
    store.get_mapping = AsyncMock(return_value=MAPPING)
    quotes.get_quote = AsyncMock(return_value=market.ticker)
    fees.get_account_fees = AsyncMock(
        return_value=AccountFeeSnapshot(mapping=MAPPING, rates=market.fee_rates)
    )
    rules.source = "bitvavo"
    rules.get_trading_rules = AsyncMock(return_value=market.trading_rules)
    proposals: dict[UUID, PaperProposal] = {}

    async def get(proposal_id: UUID) -> PaperProposal | None:
        return proposals.get(proposal_id)

    async def create(
        proposal_id: UUID,
        snapshot: PaperMarketSnapshot,
        limits: RiskLimits,
        policy: PaperTradingPolicy,
    ) -> PaperCreationResult:
        result = create_proposal(proposal_id, risk_input(snapshot), limits, policy)
        if result.proposal is not None:
            proposals[proposal_id] = result.proposal
        return PaperCreationResult(
            proposal=result.proposal, reasons=result.reasons, created=result.proposal is not None
        )

    async def approve(proposal_id: UUID, snapshot: PaperMarketSnapshot) -> PaperProposal:
        result = approve_proposal(proposals[proposal_id], proposal_id, risk_input(snapshot))
        proposals[proposal_id] = result
        return result

    async def cancel(proposal_id: UUID, cancelled_at: datetime) -> PaperProposal:
        result = cancel_proposal(proposals[proposal_id], proposal_id, cancelled_at)
        proposals[proposal_id] = result
        return result

    service.get_proposal.side_effect = get
    service.create_proposal.side_effect = create
    service.approve_proposal.side_effect = approve
    service.cancel_proposal.side_effect = cancel
    gateway = PaperGateway(
        service=service,
        store=store,
        quotes=quotes,
        fees=fees,
        rules=rules,
        source="bitvavo",
        limits=make_limits(),
        policy=make_policy(),
        timeout_seconds=0.1,
        clock=lambda: state.now,
    )
    state = Harness(
        gateway=gateway,
        service=service,
        store=store,
        quotes=quotes,
        fees=fees,
        rules=rules,
        proposals=proposals,
        now=T0,
    )
    return state


@pytest.fixture
def paper_harness() -> Harness:
    return harness()


class RunningPaperGate:
    def is_running(self, component_id: str) -> bool:
        return component_id == "paper_trading"


@pytest.fixture
def paper_app(settings: Settings, paper_harness: Harness) -> FastAPI:
    app = create_app(paper_settings(settings))
    app.state.paper_gateway = paper_harness.gateway
    app.state.runtime_controller = RunningPaperGate()
    return app


@pytest_asyncio.fixture
async def paper_client(paper_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=paper_app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        yield client


def create_body() -> dict[str, object]:
    return {
        "proposal_id": str(PROPOSAL_ID),
        "signal_key": SignalKey.of(make_market().signal).model_dump(mode="json"),
    }


@pytest.mark.asyncio
async def test_default_off_has_no_routes_or_providers(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = MagicMock()
    database = MagicMock()
    database.dispose = AsyncMock()
    monkeypatch.setattr("app.application.Database", MagicMock(return_value=database))
    monkeypatch.setattr("app.application.configure_logging", MagicMock())
    monkeypatch.setattr("app.paper_trading.runtime.create_paper_gateway", factory)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert not hasattr(app.state, "paper_gateway")
        factory.assert_not_called()
    assert not any(path.startswith(ROOT) for path in app.openapi()["paths"])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.post(f"{ROOT}/proposals", json=create_body())).status_code == 404
        assert (await client.get("/api/v1/health/live")).status_code == 200


@pytest.mark.parametrize(
    "field",
    [
        "paper_trading_operator_token",
        "paper_trading_provider",
        "paper_trading_risk_limits",
        "paper_trading_policy",
        "paper_trading_timeout_seconds",
        "paper_bitvavo_api_key",
        "paper_bitvavo_api_secret",
    ],
)
def test_enabled_requires_complete_config(settings: Settings, field: str) -> None:
    values = paper_settings(settings).model_dump() | {field: None}
    with pytest.raises(ValidationError):
        Settings.model_validate(values)


def test_invalid_config_does_not_disclose_secret(settings: Settings) -> None:
    secret = "sensitive-invalid-input"
    values = paper_settings(settings).model_dump() | {
        "paper_trading_operator_token": SecretStr(secret)
    }
    with pytest.raises(ValidationError) as error:
        Settings.model_validate(values)
    assert secret not in str(error.value)
    values = paper_settings(settings).model_dump() | {
        "paper_trading_risk_limits": make_limits().model_dump_json(),
        "paper_trading_policy": make_policy().model_dump_json(),
    }
    assert Settings.model_validate(values).paper_trading_risk_limits == make_limits()


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["", "Basic wrong", "Bearer wrong"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/proposals"),
        ("GET", f"/proposals/{PROPOSAL_ID}"),
        ("POST", f"/proposals/{PROPOSAL_ID}/approve"),
        ("POST", f"/proposals/{PROPOSAL_ID}/cancel"),
        ("GET", "/accounts/EUR"),
    ],
)
async def test_auth_precedes_every_dependency(
    settings: Settings, authorization: str, method: str, path: str
) -> None:
    app = create_app(paper_settings(settings))
    # There is deliberately no database or gateway state, and even the JSON is invalid.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.request(
            method,
            ROOT + path,
            headers={"Authorization": authorization},
            content=b"{invalid",
        )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"
    assert TOKEN not in response.text


def test_openapi_uses_bearer_for_all_paper_routes(paper_app: FastAPI) -> None:
    schema = paper_app.openapi()
    assert schema["components"]["securitySchemes"]["PaperOperator"]["scheme"] == "bearer"
    for path, operations in schema["paths"].items():
        if path.startswith(ROOT):
            for operation in operations.values():
                assert {"PaperOperator": []} in operation["security"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["ticker", "fee_rates", "portfolio", "evaluated_at", "risk_limits", "policy", "quantity"],
)
async def test_client_cannot_supply_financial_inputs(
    paper_client: AsyncClient, paper_harness: Harness, field: str
) -> None:
    response = await paper_client.post(
        f"{ROOT}/proposals", json=create_body() | {field: "not-accepted"}
    )
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    paper_harness.store.get_signal.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_read_retry_cancel_and_terminal_retry(
    paper_client: AsyncClient, paper_harness: Harness
) -> None:
    response = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pending"
    assert body["reference_entry_price"] == "99"
    assert isinstance(body["quantity"], str)
    assert "fill" not in body
    assert not {"initial_input", "strategy_config", "risk_limits", "policy"} & body.keys()
    assert response.headers["cache-control"] == "no-store"
    paper_harness.store.get_signal.assert_awaited_once_with(SignalKey.of(make_market().signal))
    assert (await paper_client.get(f"{ROOT}/proposals/{PROPOSAL_ID}")).json() == body
    retry = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert retry.status_code == 200
    assert retry.json() == body
    paper_harness.quotes.get_quote.assert_awaited_once()
    paper_harness.now += timedelta(seconds=1)
    cancelled = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    assert "fill" not in cancelled.json()
    paper_harness.service.cancel_proposal.assert_awaited_once_with(PROPOSAL_ID, paper_harness.now)
    paper_harness.quotes.get_quote.side_effect = PaperInputsUnavailableError("offline")
    approved_retry = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert approved_retry.json() == cancelled.json()
    retry_cancel = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/cancel")
    assert retry_cancel.json() == cancelled.json()
    paper_harness.service.approve_proposal.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_pause_blocks_create_and_approve_but_allows_reads_and_cancel(
    paper_client: AsyncClient, paper_app: FastAPI
) -> None:
    class Gate:
        running = True

        def is_running(self, component_id: str) -> bool:
            assert component_id == "paper_trading"
            return self.running

    gate = Gate()
    paper_app.state.runtime_controller = gate
    created = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert created.status_code == 201

    gate.running = False
    paused_create = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    paused_approve = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert paused_create.status_code == paused_approve.status_code == 409
    assert paused_create.json()["detail"]["code"] == "paper_trading_paused"
    assert paused_approve.json()["detail"]["code"] == "paper_trading_paused"
    assert paused_create.headers["cache-control"] == "no-store"
    assert (await paper_client.get(f"{ROOT}/proposals/{PROPOSAL_ID}")).status_code == 200
    cancelled = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    gate.running = True
    resumed_id = uuid4()
    resumed_body = create_body()
    resumed_body["proposal_id"] = str(resumed_id)
    resumed_create = await paper_client.post(f"{ROOT}/proposals", json=resumed_body)
    resumed_approve = await paper_client.post(f"{ROOT}/proposals/{resumed_id}/approve")
    assert resumed_create.status_code == 201
    assert resumed_approve.status_code == 200
    assert resumed_approve.json()["status"] == "filled"


@pytest.mark.asyncio
async def test_runtime_pause_gate_works_with_asgi_root_path(
    paper_app: FastAPI,
) -> None:
    class Gate:
        def is_running(self, component_id: str) -> bool:
            assert component_id == "paper_trading"
            return False

    paper_app.state.runtime_controller = Gate()
    async with AsyncClient(
        transport=ASGITransport(app=paper_app, root_path="/edge"),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        response = await client.post(
            f"/edge{ROOT}/proposals",
            json=create_body(),
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "paper_trading_paused"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_missing_runtime_controller_fails_closed(
    paper_client: AsyncClient, paper_app: FastAPI, paper_harness: Harness
) -> None:
    del paper_app.state.runtime_controller
    created = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    approved = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")

    assert created.status_code == approved.status_code == 409
    assert created.json()["detail"]["code"] == "paper_trading_paused"
    paper_harness.service.approve_proposal.assert_not_awaited()


@pytest.mark.asyncio
async def test_id_conflict_and_race_recovery(
    paper_client: AsyncClient, paper_harness: Harness
) -> None:
    await paper_client.post(f"{ROOT}/proposals", json=create_body())
    saved = paper_harness.proposals[PROPOSAL_ID]
    body = create_body()
    signal = make_market().signal
    other_signal = signal.model_copy(
        update={
            "candle_open_time": signal.candle_open_time - timedelta(minutes=1),
            "candle_close_time": signal.candle_close_time - timedelta(minutes=1),
            "signal_time": signal.signal_time - timedelta(minutes=1),
        }
    )
    key = SignalKey.of(other_signal)
    body["signal_key"] = key.model_dump(mode="json")
    assert (await paper_client.post(f"{ROOT}/proposals", json=body)).status_code == 409
    paper_harness.quotes.get_quote.assert_awaited_once()
    # Another session inserts between the preflight read and the service call.
    paper_harness.service.get_proposal.side_effect = [None, saved]
    paper_harness.service.create_proposal.side_effect = PaperConflictError
    response = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert response.status_code == 200
    paper_harness.service.get_proposal.side_effect = [None, saved]
    paper_harness.store.get_signal.return_value = other_signal
    response = await paper_client.post(f"{ROOT}/proposals", json=body)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_approval_uses_original_signal_and_server_time(
    paper_client: AsyncClient, paper_harness: Harness
) -> None:
    await paper_client.post(f"{ROOT}/proposals", json=create_body())
    paper_harness.store.get_signal.side_effect = AssertionError("approval must use stored signal")
    paper_harness.now = T0 + timedelta(seconds=1)
    response = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "filled"
    assert body["fill"]["mode"] == "paper"
    assert isinstance(body["fill"]["fee"], str)
    assert isinstance(body["fill"]["total_cost"], str)
    snapshot = paper_harness.service.approve_proposal.call_args.args[1]
    assert snapshot.evaluated_at == paper_harness.now
    assert snapshot.ticker.timestamp == T0
    assert snapshot.fee_rates.observed_at == T0
    assert snapshot.signal == make_market().signal
    paper_harness.quotes.get_quote.side_effect = PaperInputsUnavailableError
    assert (await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")).json() == body


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "timeout"])
async def test_provider_failure_leaves_pending_untouched(
    paper_client: AsyncClient, paper_harness: Harness, failure: str
) -> None:
    await paper_client.post(f"{ROOT}/proposals", json=create_body())
    before = paper_harness.proposals[PROPOSAL_ID]

    async def unavailable(instrument: Instrument, mapping: ProviderInstrumentMapping) -> None:
        await asyncio.Event().wait()

    paper_harness.quotes.get_quote.side_effect = (
        PaperInputsUnavailableError("private-provider-details")
        if failure == "missing"
        else unavailable
    )
    response = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "private-provider-details" not in response.text
    assert paper_harness.proposals[PROPOSAL_ID] == before
    paper_harness.service.approve_proposal.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [-1, 61])
@pytest.mark.parametrize("snapshot", ["quote", "rules", "fees"])
async def test_received_future_or_stale_snapshot_is_a_domain_rejection(
    paper_client: AsyncClient, paper_harness: Harness, age: int, snapshot: str
) -> None:
    at = T0 - timedelta(seconds=age)
    if snapshot == "quote":
        paper_harness.quotes.get_quote.return_value = make_market().ticker.model_copy(
            update={"timestamp": at}
        )
    elif snapshot == "rules":
        paper_harness.rules.get_trading_rules.return_value = make_market().trading_rules.model_copy(
            update={"observed_at": at}
        )
    else:
        paper_harness.fees.get_account_fees.return_value = AccountFeeSnapshot(
            mapping=MAPPING,
            rates=make_market().fee_rates.model_copy(update={"observed_at": at}),
        )
    response = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "creation_rejected"
    assert response.json()["detail"]["reasons"]
    assert not paper_harness.proposals


@pytest.mark.asyncio
async def test_changed_terms_terminally_reject_without_fill(
    paper_client: AsyncClient, paper_harness: Harness
) -> None:
    await paper_client.post(f"{ROOT}/proposals", json=create_body())
    rates = make_market().fee_rates.model_copy(update={"taker_fee_rate": Decimal("0.005")})
    paper_harness.fees.get_account_fees.return_value = AccountFeeSnapshot(
        mapping=MAPPING, rates=rates
    )
    response = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["reasons"] == ["financial_terms_changed"]
    assert "fill" not in response.json()
    calls = paper_harness.quotes.get_quote.await_count
    paper_harness.quotes.get_quote.side_effect = PaperInputsUnavailableError
    retry = await paper_client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert retry.json() == response.json()
    assert paper_harness.quotes.get_quote.await_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        "source",
        "mapping",
        "mapping_changed",
        "fees",
        "fee_market",
        "quote_source",
        "rules_source",
        "missing_quote",
    ],
)
async def test_input_bindings_are_fail_closed(
    paper_client: AsyncClient, paper_harness: Harness, invalid: str
) -> None:
    if invalid == "source":
        paper_harness.rules.source = "other"
    elif invalid == "mapping":
        paper_harness.store.get_mapping.return_value = MAPPING.model_copy(
            update={"instrument_id": uuid4()}
        )
    elif invalid == "mapping_changed":
        paper_harness.store.get_mapping.side_effect = [
            MAPPING,
            MAPPING.model_copy(update={"external_id": "ETH-EUR"}),
        ]
    elif invalid == "fees":
        rates = make_market().fee_rates.model_copy(update={"origin": FeeRateOrigin.ESTIMATE})
        paper_harness.fees.get_account_fees.return_value = AccountFeeSnapshot(
            mapping=MAPPING, rates=rates
        )
    elif invalid == "fee_market":
        paper_harness.fees.get_account_fees.return_value = AccountFeeSnapshot(
            mapping=MAPPING.model_copy(update={"external_id": "ETH-EUR"}),
            rates=make_market().fee_rates,
        )
    elif invalid == "quote_source":
        paper_harness.quotes.get_quote.return_value = make_market().ticker.model_copy(
            update={"source": "other"}
        )
    elif invalid == "rules_source":
        paper_harness.rules.get_trading_rules.return_value = make_market().trading_rules.model_copy(
            update={"source": "other"}
        )
    else:
        paper_harness.quotes.get_quote.return_value = make_market().ticker.model_copy(
            update={"best_ask": None}
        )
    response = await paper_client.post(f"{ROOT}/proposals", json=create_body())
    assert response.status_code == 503
    paper_harness.service.create_proposal.assert_not_awaited()


@pytest.mark.asyncio
async def test_not_found_conflict_and_internal_errors(
    paper_client: AsyncClient, paper_harness: Harness
) -> None:
    paper_harness.store.get_signal.return_value = None
    assert (await paper_client.post(f"{ROOT}/proposals", json=create_body())).status_code == 404
    assert (await paper_client.get(f"{ROOT}/proposals/{PROPOSAL_ID}")).status_code == 404
    paper_harness.service.get_account_summary.return_value = None
    assert (await paper_client.get(f"{ROOT}/accounts/EUR")).status_code == 404
    paper_harness.store.get_signal.return_value = make_market().signal
    paper_harness.service.create_proposal.side_effect = PaperChronologyConflictError
    assert (await paper_client.post(f"{ROOT}/proposals", json=create_body())).status_code == 409
    for error in (ValueError("not a client error"), PaperLedgerError("not a client error")):
        paper_harness.service.create_proposal.side_effect = error
        response = await paper_client.post(f"{ROOT}/proposals", json=create_body())
        assert response.status_code == 500
        assert "not a client error" not in response.text
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "cancel"])
async def test_commands_refuse_bodies(
    paper_client: AsyncClient, paper_harness: Harness, action: str
) -> None:
    response = await paper_client.post(
        f"{ROOT}/proposals/{PROPOSAL_ID}/{action}", json={"evaluated_at": "not-allowed"}
    )
    assert response.status_code == 422
    paper_harness.service.get_proposal.assert_not_awaited()
