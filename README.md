# ScalpAI

ScalpAI is an advisory trading intelligence platform. It includes optional public
market data and a read-only scanner, but no live execution or autonomous trading.

## Architecture

- `frontend/ScalpAI.Web`: .NET 10 Blazor Web App for presentation and user
  interaction. Interactive server rendering is available for future real-time
  UI features.
- `backend`: Python 3.14 FastAPI modular monolith. It owns market data and the
  scanner; the versioned HTTP API exposes health, market-data, scanner and signals
  endpoints.
- `docker-compose.yml`: runtime services for the frontend, backend, and
  PostgreSQL. The default development override adds source mounts and reload.
- `.github`: shared Copilot instructions and CI workflow.

The frontend uses a typed server-side client to check backend health and
renders a status dashboard. The backend uses SQLAlchemy and an async PostgreSQL
driver with request-scoped sessions. Provider-independent market domain models
live in `backend/app/domain/market`; their persistence (instruments, provider
mappings, finalized candles and signals) lives in `backend/app/infrastructure/persistence`
with Alembic revisions `0001` and `0002`. The optional Bitvavo provider consumes public data;
paper administration uses revisions `0003` and `0004`.

## Docker development

Install and start Docker Desktop or a Docker Engine with Compose. If a newly
installed Docker CLI is not found on Windows, restart the terminal or VS Code.
From the repository root, create a local environment file only if it does not
already exist:

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

On macOS or Linux, use `test -e .env || cp .env.example .env`. Edit `.env` and set
`POSTGRES_USER` and a strong, unique `POSTGRES_PASSWORD`; the blank example
values are not valid credentials. For example, generate a random password with
`python -c "import secrets; print(secrets.token_hex(32))"` if Python is
available. Use a single-quoted value in `.env` if the password contains Compose
interpolation characters such as `$`. Do not commit `.env`.

Start and stop the development environment:

```shell
docker compose up --build
docker compose down
```

On Windows, `scripts/dev.ps1` combines these steps. It creates a missing `.env`
with a generated PostgreSQL user and password, builds and starts all services,
waits until they are healthy and applies the Alembic migrations. It never reads
or changes an existing `.env`. Use `-Runtime` for the images without development
mounts:

```powershell
.\scripts\dev.ps1            # build, start, migrate
.\scripts\dev.ps1 logs       # also: status, migrate, restart, down
```

Run the shutdown command in another terminal after stopping the foreground
process, or add `-d` to the startup command to run in the background. The
database named volume survives `docker compose down`. PostgreSQL initializes
its database and user only on the first start with an empty volume: changing
`POSTGRES_DB`, `POSTGRES_USER`, or `POSTGRES_PASSWORD` in `.env` does not
update existing database contents or credentials.

The default endpoints are:

| Service | Host address | Health endpoints |
| --- | --- | --- |
| Frontend | `http://127.0.0.1:5157` | `/health/live`, `/health/ready` |
| Backend | `http://127.0.0.1:8000` | `/api/v1/health/live`, `/api/v1/health/ready` |
| PostgreSQL | `127.0.0.1:5432` | Container `pg_isready` check |

Change `FRONTEND_PORT`, `BACKEND_PORT`, or `POSTGRES_PORT` in `.env` if a port
is already in use. All published ports bind to localhost. Compose supplies the
backend's database configuration from the PostgreSQL settings and sets the
frontend's `Backend__BaseUrl`; shell environment variables can override `.env`
values during Compose interpolation.

All three services share one Docker bridge network. The frontend contacts
`http://backend:8000` from the server, and the backend contacts `db:5432`;
these names are internal to Docker, not browser URLs. The bridge permits
outbound traffic and is not an outbound firewall. PostgreSQL is not published
beyond localhost. The database health check waits for PostgreSQL to accept
connections; backend readiness also authenticates and runs `SELECT 1`, while
frontend readiness calls backend readiness. Liveness remains independent of
downstream services. Compose health dependencies order initial startup; they
do not automatically restart dependents when a dependency later becomes
unhealthy.

The backend validates required configuration before serving requests. The
Compose base file sets `APP_ENVIRONMENT=Production`; the development override
sets `Development`. `/docs`, `/redoc`, and `/openapi.json` are enabled only in
development. `LOG_LEVEL` in `.env` controls JSON application logs to stdout
(DEBUG, INFO, WARNING, ERROR, or CRITICAL). Logs include UTC timestamps, levels,
request IDs, request paths, and response status, not request query strings or
database credentials. The old `/api/v1/health` and `/api/v1/ready` URLs remain
compatibility aliases; new integrations should use the canonical health URLs.

The development override mounts backend application code and the frontend
project, enabling Uvicorn reload and `dotnet watch`. Alembic configuration and
migration scripts are mounted read-only from the host. Frontend build directories
use separate container volumes. Rebuild after changing Python dependencies or
Dockerfiles. To use the runtime images without development mounts and watchers,
explicitly select the base file (the Dockerfiles also default to their runtime
targets when built directly):

```shell
docker compose -f docker-compose.yml up --build
docker compose -f docker-compose.yml down
```

This runtime configuration is not a hardened production deployment: `.env`
and container environment variables are not a production secret manager,
the initialized PostgreSQL user is privileged, and external TLS and production
access controls are not configured.

## Development without Docker

Install the .NET 10 SDK and Python 3.14 with pip and venv.

From the repository root, start the frontend:

```shell
dotnet restore ScalpAI.slnx
dotnet run --project frontend/ScalpAI.Web --launch-profile http
```

Open `http://localhost:5157`. In another terminal, set up and start the backend.
On Windows PowerShell:

```powershell
cd backend
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
# Set DATABASE_HOST, DATABASE_NAME, DATABASE_USER, and
# DATABASE_PASSWORD in this process before starting the backend.
# Set DATABASE_PORT if PostgreSQL is not listening on port 5432.
python -m uvicorn app.main:app --reload
```

On macOS or Linux, replace the first two Python setup commands with:

```shell
python3.14 -m venv .venv
source .venv/bin/activate
```

The API is available at `http://127.0.0.1:8000`, with liveness at
`/api/v1/health/live`, readiness at `/api/v1/health/ready`, and development
OpenAPI documentation at `/docs`. Standalone backend startup requires
`DATABASE_HOST`, `DATABASE_NAME`, `DATABASE_USER`, and `DATABASE_PASSWORD`
in its process environment; `DATABASE_PORT` defaults to 5432. Compose configures
these automatically. For a host process connecting to the Compose database, use
`DATABASE_HOST=localhost`, the published PostgreSQL port, and the database,
username, and password from your local `.env`. The backend does not
automatically load the Compose `.env` file. `APP_ENVIRONMENT` defaults to
`Development` outside Compose. Missing or invalid settings stop startup with
field names only, without exposing supplied values. Once configured, liveness
does not query PostgreSQL; readiness returns 503 if PostgreSQL is unavailable.

## Frontend

`frontend/ScalpAI.Web` is presentation only; it contains no trading
calculations. Its main folders:

- `ApiClients`: `BackendApiClient`, the typed `HttpClient` for the Python
  backend. Every failure is returned as a `BackendApiResult` with an error kind
  (`ConnectionFailed`, `Timeout`, `UnexpectedStatus`, `InvalidResponse`) rather
  than an exception. Only request paths, status codes and exception types are
  logged.
- `Configuration`: validated options. Invalid values stop startup.
- `Models`: DTOs and dashboard view models.
- `Services`: `DashboardService` (health snapshot per circuit) and
  `RealtimeUpdateService` (realtime publish/subscribe).
- `Realtime`: the SignalR hub and realtime endpoints.
- `Health`: the backend readiness health check behind the `/health/ready`
  endpoint that Compose uses (mapped in `Program.cs`).
- `Components`: layout, pages and shared components.

| Setting | Default | Purpose |
| --- | --- | --- |
| `Backend__BaseUrl` | `http://localhost:8000/` (`http://backend:8000/` in Compose) | Backend base URL, used server-side only |
| `Backend__TimeoutSeconds` | `8` | Per-request backend timeout (1-60 s) |
| `Realtime__EnableTestEvents` | `false` (`true` in Development) | Maps the test-event endpoint and button |
| `BackendEvents__Enabled` | `false` | Consumes the backend invalidation stream for `/signals` |
| `BackendEvents__Token` | none | Server-to-server stream token; required when enabled, environment or user secrets only |
| `BackendEvents__ReceiveTimeoutSeconds` | `45` | Reconnect after this long without a valid message (20-45 s) |
| `BackendEvents__MaxReconnectDelaySeconds` | `30` | Upper bound of the reconnect backoff (1-60 s) |
| `PaperTrading__Enabled` | `false` | Maps authenticated server-rendered paper operator pages and the signal preparation link |
| `PaperTrading__OperatorUsername` | none | Separately configured local paper operator identity |
| `PaperTrading__OperatorPasswordHash` | none | ASP.NET Core `PasswordHasher` hash only; never configure or store a plaintext password |
| `PaperTrading__BackendOperatorToken` | none | Server-to-server TASK-017C bearer token; required when enabled, never sent to the browser |
| `ReverseProxy__TrustedProxies` | empty | Comma-separated IPs/CIDRs of TLS-terminating proxies whose `X-Forwarded-Proto` is trusted; empty ignores forwarded headers |

The backend URL is never sent to the browser; all backend calls run on the
Blazor server. The dashboard shows:

- backend liveness and database readiness (from `/api/v1/health/ready`);
- the frontend host environment;
- the last successful check.

It refreshes every 15 seconds and on demand. Each status is shown as Loading,
Healthy, Unavailable or Unknown. When the backend is unreachable, database
readiness shows as Unknown. Console logs are JSON in Production and single-line
text in Development, with UTC timestamps.

### Realtime updates

The SignalR hub is at `/hubs/realtime` and sends
`ReceiveUpdate(RealtimeUpdate)` to clients. Code that produces updates depends on
`IRealtimeUpdatePublisher`. Blazor components depend on
`IRealtimeUpdateSubscriber` and receive updates in-process over their circuit.
External or JavaScript clients connect to the hub. When test events are
enabled, `POST /realtime/test-events` (or the dashboard's "Send test event"
button) publishes a `system.test` update. The hub has no client-invocable
methods and no authentication yet; add authentication before publishing
sensitive data. It therefore only carries generic events: `signals.changed`
and the stream status updates below, never signal snapshots or details.

### Signals dashboard and backend events (TASK-018)

`/signals` (linked in the navigation) is a read-only view of
`GET /api/v1/signals/latest`. It places no trades and does not approve proposals;
the optional TASK-019 flow is a separate server-rendered page. Per
target it shows the instrument ID, source, timeframe and status (`signal`,
`no_signal`, `not_current`) with the backend reasons. For a signal it also shows
direction, UTC signal time, strategy and version, reference entry, stop-loss,
take-profit, technical score, supporting indicators and the explanation.

- Decimal values are the backend's strings, shown verbatim. .NET does no
  arithmetic, recalculation or tradability checks.
- The technical score is not a probability, and the reference entry is not a
  guaranteed execution price.
- Scan as-of and checked-at are shown separately.
- A response with invalid JSON or missing fields is an error, never an empty
  list. Known scanner 503 reasons (`scanner_disabled`, `no_scan_available`,
  `last_scan_failed`) get their own message.
- If a refresh fails or the live stream drops, the previous snapshot stays
  visible but is labelled "Last known", never "Current". An old LONG is never
  hidden behind "no signal".
- **Refresh** loads and verifies a new snapshot. If live updates are
  unavailable, the page says so separately.

### Explicit paper-trade approval (TASK-019)

The paper operator flow is a separate, server-rendered Razor Pages experience;
`/signals` remains an Interactive Server, read-only dashboard. With
`PaperTrading__Enabled=false` (the default), `/signals` has no paper action,
the `/paper` pages are not mapped, and no paper API client is registered or
called. When enabled, login and each paper read or mutation require the
`PaperOperator` cookie policy. Login, logout, proposal creation, approval and
cancellation use antiforgery-protected POST forms. The operator cookie is
HttpOnly, Secure, SameSite=Lax, nonpersistent, expires absolutely after 30
minutes and is not renewed by activity.

Configure the .NET identity with a distinct username and an ASP.NET Core
`PasswordHasher` password hash, never a plaintext password. The separate
`PaperTrading__BackendOperatorToken` must match the backend's
`PAPER_TRADING_OPERATOR_TOKEN`; it is attached only by the typed paper API
client to the configured backend. It is not present in the generic backend
client, browser HTML, URLs, cookies, SignalR updates or error messages.
`docker-compose.yml` maps the backend's paper settings and the UI settings from
`.env`, both disabled by default; enabling the UI alone does not enable or
provision the Python API. The Compose backend connection is internal. Browser
operator access requires HTTPS, and Python traffic requires TLS unless it stays
inside an isolated trusted network. The local Compose HTTP endpoint is not a
secure operator-login endpoint; enabled `/paper` requests are rejected if HTTPS
redirection cannot upgrade them.

When TLS terminates at a reverse proxy that forwards plain HTTP to the frontend,
set `ReverseProxy__TrustedProxies` (Compose: `FRONTEND_TRUSTED_PROXIES`) to that
proxy's IP address or CIDR network as seen by the frontend. For a host proxy
reaching the published Compose port, that is typically the Docker bridge gateway.
Only `X-Forwarded-Proto` from those peers is applied, before HSTS, HTTPS
redirection and the `/paper` HTTPS check; other peers' headers are ignored.
`X-Forwarded-For` is not used, so login rate limiting keeps using the
connection address (the proxy). Invalid entries, hostnames, unspecified
addresses and `/0` networks stop the frontend at startup. Only the last
`X-Forwarded-Proto` value (the one the trusted proxy adds) is used.

On `/signals`, only a current LONG item in a verified current snapshot has a
**Prepare paper proposal** link. The server checks its exact
`instrument_id`, `source`, `timeframe`, UTC `candle_open_time`, `strategy_id`
and `strategy_version` against a fresh `/api/v1/signals/latest` response before
creation, and repeats that check immediately before the create POST. Python
still requires the exact signal to have been persisted; a scanner signal that
has not yet been saved cannot create a proposal. No latest-signal fallback is
used. The paper account must be provisioned outside this UI.

The create request supplies only a stable proposal UUID and that six-field
signal key. Python remains authoritative for eligibility, risk, terms, status
and simulated fills. Proposal details preserve backend decimal strings and
label estimates as estimates; only a pending proposal offers a separate
confirmation step and an explicit **Approve paper trade** POST. Cancellation
is a separate explicit POST. Reads, refreshes, reconnects and browser
navigation never mutate a proposal. Uncertain mutations are reconciled by
reading the same proposal ID; only an explicit user retry can repeat the same
intent. No live order, autonomous execution, position closing, account
management or account dashboard is provided.

Realtime path (Python → .NET → browser):

1. The backend serves a read-only WebSocket at `/api/v1/events`. It is
   **opt-in** (`REALTIME_EVENTS_ENABLED=false` by default; the route is then not
   registered).
   - It requires `Authorization: Bearer <REALTIME_EVENTS_TOKEN>`, compared in
     constant time. Handshakes without a valid header are rejected before any
     scanner work.
   - The token must be 43-256 URL-safe characters, must differ from every other
     credential, and is never accepted in the URL.
   - Messages are only `{"version":1,"type":"signals.changed"}` and
     `{"version":1,"type":"heartbeat"}`. There are no payloads, client commands,
     storage or replay. A new connection gets an immediate invalidation.
   - Every 5 s per connection the backend checks the same TASK-013 snapshot the
     REST route builds. It sends an invalidation only when the presentation
     state changes:
     - scan ID, signal payload, target status or reasons;
     - availability (a 503 code, or recovery from it).

     `checked_at` and elapsed time alone do not trigger one.
   - A heartbeat follows at most every 10 s.
2. The frontend runs exactly one `BackendEventStreamService` per process,
   using `ClientWebSocket`. It is **opt-in** with `BackendEvents__Enabled` and
   `BackendEvents__Token` (the same secret; Compose forwards both from
   `REALTIME_EVENTS_ENABLED` / `REALTIME_EVENTS_TOKEN`).
   - It derives `ws://` or `wss://` from `Backend__BaseUrl`, keeping any path
     prefix, and sends the token only in the server-side handshake header.
   - Limits: frames of at most 1 KiB, a 10 s connect timeout and a 45 s
     receive timeout.
   - Each message's version, type and fields are validated. Any violation
     reconnects with exponential backoff, capped at 30 s.
   - It republishes only fixed, non-sensitive updates through
     `IRealtimeUpdatePublisher`: `signals.changed`, `signals.stream.connected`
     and `signals.stream.disconnected`.
   - It keeps the current connection state, so newly opened pages know it
     immediately. On reconnect only the backend's first message triggers an
     invalidation.
3. `/signals` subscribes through `IRealtimeUpdateSubscriber` before its first
   fetch.
   - It reloads over REST on every invalidation. Updates are coalesced: at most
     one GET runs at a time, plus one follow-up if invalidations arrived
     meanwhile.
   - Failed loads are retried a bounded number of times (2-30 s) while the
     stream is connected. There is no browser polling.
   - The browser receives updates over its existing Blazor circuit. It never
     contacts Python or opens a second hub connection.

Both opt-ins are independent of REST: with realtime off, `/signals` still works
through manual refresh. Run the stream only inside the internal network
boundary, for example the Compose network. Use `wss://` (HTTPS backend URL)
whenever traffic leaves a local or otherwise isolated network. Never expose the
token to the browser, URLs, logs or example configuration.

The scope is single-instance. Each frontend process holds its own stream, and
each backend worker evaluates its own scanner state. A multi-instance or
load-balanced deployment needs a shared event source, which is out of scope.

The project sets `RequiresAspNetWebAssets` explicitly. The SDK otherwise infers
it from `.razor` files at restore time. The Dockerfile restores with only the
project file copied, so without the property `_framework/blazor.web.js` was
missing from the runtime image and interactivity did not start.

## Database sessions and migrations

The application factory owns one pooled async engine and session factory per
process and disposes the engine on shutdown. `get_database_session` is the
FastAPI session dependency; it closes sessions and rolls back uncommitted work.
Business code must explicitly commit or use `async with session.begin()` before
returning success. No request implicitly commits. `DATABASE_POOL_SIZE` and
`DATABASE_MAX_OVERFLOW` default to 5 and 10 per process; account for all workers
when sizing PostgreSQL capacity.

PostgreSQL connections use UTC. Future models should inherit
`app.infrastructure.database.Base`, use timezone-aware UTC `datetime` values,
and use `Decimal` for financial values. The base maps these to timezone-aware
timestamps and `Numeric(38, 18)`; choose explicit column precision when a
particular financial contract requires it. `Base.metadata` applies a constraint
naming convention so autogenerated migrations get deterministic constraint names.
Migrations run without the API's 3-second per-statement timeout.

From `backend`, with the same `DATABASE_*` environment configured:

```shell
python -m alembic current
python -m alembic revision --autogenerate -m "describe the schema change"
python -m alembic upgrade head
python -m alembic check
```

Import new model modules in the migration environment so `Base.metadata`
includes them, and review generated upgrade and downgrade operations before
applying them. Generate revisions on the host, not in the read-only development
container mount. Apply migrations to the running Compose database with:

```shell
docker compose exec -T backend python -m alembic upgrade head
docker compose exec -T backend python -m alembic current
```

Rebuild runtime images after adding revisions. Migrations are an explicit
operation, not performed automatically during API startup. Revision `0001`
creates `instruments`, `instrument_provider_mappings` and `ohlcv_candles`.
Revision `0002` creates `signals`. Revision `0003` creates `paper_accounts`,
`paper_proposals` and `paper_positions`; revision `0004` adds explicit paper-position
closing and activity watermarks.
Revision `0005` adds process-local runtime-component desired states and their
append-only change audit. Revision `0006` adds historical candle-backfill jobs.

## Market domain

`app.domain.market` contains immutable, strictly validated Pydantic models that
do not depend on any provider:

- `Instrument` has a stable internal UUID (`InstrumentId`), symbol, base and
  quote asset, `MarketType` (`crypto_spot`, `stock`) and active flag.
  `ProviderInstrumentMapping` links a `(source, external_id)` pair to an
  instrument, so provider identifiers never leak into the instrument identity.
- `OHLCVCandle`, `Ticker`, `OrderBook` and `MarketTrade` reference an
  instrument by `InstrumentId` and carry a `DataSourceId` such as `bitvavo`.
- `TimeFrame` is a typed enum (`1m` to `1d`) with duration and UTC interval
  helpers. Candle `close_time` is the exclusive interval end.
- `DataQuality` and `assess_freshness` classify data as current, stale,
  missing or invalid.

All prices, quantities and volumes are `Decimal`; floats, ints, NaN and
infinity are rejected. Datetimes must be timezone-aware and are normalized to
UTC. Models use strict mode, so provider adapters must convert raw payloads
(string prices, epoch-millisecond timestamps, provider interval codes) into
`Decimal`, `datetime`, `TimeFrame` and `InstrumentId` values before
constructing models. Raw payloads stay in the adapter.

Only finalized candles are persisted. Columns are `NUMERIC(38, 18)` and the
repository rejects values that would be rounded instead of storing them
silently. Duplicate candles for the same instrument, timeframe, open time and
source are ignored, so the first write wins. Tickers, order books and trades are
not stored yet.

### Trading rules and fees (TASK-015)

`TradingRules` is a snapshot of the price step, quantity step, minimum base
quantity, minimum quote notional and market status (`open`, `closed`,
`unknown`) of one instrument on one source. `FeeRates` holds maker and taker
fee rates as Decimal fractions (`0.0025` is 0.25%) with their origin
(`account`, `published_schedule`, `estimate`); an estimate does not prove an
account rate and rebates are out of scope. An unknown rule or fee is `None`,
never zero or unlimited. `observed_at` is supplied by the caller and is not
proof that rules were valid at other times.

`app.domain.market.step_rounding` snaps prices to a fixed step with an explicit
direction, rounds quantities down and checks known minimums separately. It works
for steps such as `0.05`, is independent of the global Decimal context and
raises on missing rules, invalid input or a zero result. `TradingRulesProvider`
in `app.market_data.trading_rules` is the async contract for fetching rules.

Phase A contains only these contracts and helpers, and the helpers approve no
orders. A candle close remains a reference price, not an executable price. A
trade still requires current rules, fees, spread, slippage and backend risk
validation. See [docs/tasks/TASK-015.md](docs/tasks/TASK-015.md).

#### Bitvavo trading rules (TASK-015B)

`BitvavoTradingRulesProvider` (build it with
`create_bitvavo_trading_rules_provider`) fetches current public market rules on
request with the WebSocket action
[`getMarkets`](https://docs.bitvavo.com/docs/websocket-api/get-markets/). It uses
no API key, account data or orders, starts no background task, keeps no cache and
closes its connection after every request. The instrument is translated only
through its stored provider mapping, never by symbol.

| Bitvavo field | `TradingRules` | Meaning |
|---|---|---|
| `tickSize` | `price_step` | A price must be a multiple of the tick size ([v2.12.0](https://docs.bitvavo.com/releases/v2.12.0/)) |
| `quantityDecimals` (n) | `quantity_step` = 10^-n | An amount has at most n decimals |
| `minOrderInBaseAsset` | `minimum_base_quantity` | Minimum base amount of an order |
| `minOrderInQuoteAsset` | `minimum_quote_notional` | Minimum quote amount of an order |
| `status` | `market_status` | `trading` is open, `halted` is closed, anything else (`auction`, `auctionMatching`, new values) is unknown |

The deprecated `pricePrecision` (significant digits, now always `null`) is
never used as a step. Maximums, `notionalDecimals`, `orderTypes` and
`feeCategory` are not mapped. A missing or `null` rule stays `None`; a malformed,
zero or negative value, a missing mapping, a different or conflicting market, an
error response, rate limiting (`errorCode` 105 or HTTP 429), a timeout or a
network error raises `TradingRulesUnavailableError`. Raw payloads are never
logged. `observed_at` is the UTC time after the response arrived; it does not
prove that the rules were valid earlier or are still valid.

No fees are fetched. Bitvavo's maker and taker rates depend on the account's fee
category and trading volume and are only available through authenticated
endpoints ([Get market fees](https://docs.bitvavo.com/docs/rest-api/get-market-fees/));
the public schedule on [bitvavo.com/en/fees](https://bitvavo.com/en/fees) does
not prove an account rate. An unknown fee stays unknown, never 0%. Current rules
are still not an executable price and not a risk approval.

### Advisory risk engine (TASK-016)

`RiskEngine(limits).assess(input)` in `app.risk` is pure, stateless and
deterministic. It assesses LONG crypto-spot signals using explicitly supplied
instrument, ticker, trading-rule, fee and portfolio snapshots and an evaluation
time. It reads no clock, performs no I/O and changes no signals or portfolios.
Every limit is required; percentages are Decimal fractions (`0.01` means 1%).

Only a known account-origin taker fee is accepted, for both entry and exit.
The current Bitvavo trading-rules integration does **not** supply account fees:
without an explicitly supplied account fee, the assessment is rejected. Maker
fees and published or estimated rates are not substituted.

The engine checks freshness, market status, spread, reference-entry deviation,
daily/trade risk, position count, instrument exposure, quote balance and order
minimums. It rounds entry prices up, stop/target levels down and quantity down.
Spread is measured from the supplied quotes; its limit and the slippage
allowance are explicit assumptions, not guarantees. A candle-close reference
entry is not an executable quote, and even a stop may fill worse than estimated.

An `eligible` result means only "within the supplied limits and assumptions".
It includes quantity, estimated fills, net risk/reward (including taker fees)
and a conservatively rounded reward/risk ratio. A `rejected` result has stable
reason codes and no proposal values. Identity/source/currency/market-type
contract mismatches raise `ValueError`. This engine cannot authorize, create
or execute an order. Paper trading remains TASK-017.
See [docs/tasks/TASK-016.md](docs/tasks/TASK-016.md) for formulas, rounding,
reason codes and snapshot limitations.

### Paper proposal domain (TASK-017A)

`app.paper_trading` provides pure, immutable LONG crypto-spot proposal states.
`create_proposal` runs the existing risk engine and produces only a pending
proposal, never a fill. Explicit signal/proposal age limits are required, and
rounded stop and target levels must strictly surround the current bid.

Only a separate `approve_proposal` call can simulate a BUY entry. It requires
the exact proposal ID and pending state, repeats risk and freshness checks
using newly supplied snapshots, and refuses changed financial terms. An
expired, unsuitable or changed proposal becomes terminally rejected without
a fill; a new proposal is required. `cancel_proposal` cancels a pending state.
All times and IDs are caller-supplied; the module reads no clock and does no I/O.

The simulated fill uses the risk engine's estimated entry and quantity.
Quote-denominated entry cost is quantity times price plus one account-taker
fee. Amounts use exact local Decimal arithmetic; unsupported precision is
rejected instead of silently rounded. These are synthetic fills under the
supplied assumptions, not guaranteed market executions.

There is no API, persistence, portfolio mutation, reservation or live mode.
Old pending copies can be replayed: terminal-state checks alone do not provide
idempotency, concurrency protection or user authentication. Do not expose this
core through an API until those protections exist. Account fees are still
required and are not supplied by the existing Bitvavo rules integration.
TASK-017 remains incomplete; persistent administration and the secured
application/API flow are later phases. See
[docs/tasks/TASK-017A.md](docs/tasks/TASK-017A.md).

### Persistent paper administration (TASK-017B)

`app.paper_trading.service.PaperTradingService` persists one paper account per
quote currency, paper proposals and open paper positions. The database is the
only source of truth: the service loads proposals, the account and positions
itself and never accepts a proposal or portfolio snapshot from the caller, so
old proposal copies cannot be replayed. Callers supply only market observations
(signal, instrument, ticker, rules, fees and `evaluated_at`); the service reads
no clock.

Every change runs in one transaction that locks the account row before the
proposal row. Approval reassesses against the stored portfolio and, when
filled, stores the fill, opens the position and debits cash atomically, so no
balance reservation for pending proposals is needed. A proposal created before
another fill is rejected with `financial_terms_changed`. Repeating a creation
with the same request returns the stored proposal; a different request with the
same id is a conflict. Approving or cancelling a settled proposal returns its
stored state without another fill. Rejected creations are not stored.

Paper amounts use `NUMERIC` without fixed precision, so nothing is rounded.
Open positions are valued conservatively at their estimated stop fill net of
the taker fee; daily loss is measured from 00:00 UTC. This means a new fill
immediately counts its full estimated loss to the stop against the daily loss
limit. For example, a 1% per-trade risk limit and 5% daily loss limit allow
roughly five such fills in a day, before accounting for other losses or changes
in equity. There is no market valuation and gaps beyond the stop are not modelled.
The optional operator API is described below; live execution does not exist. Database tests need
`TEST_DATABASE_URL`. See
[docs/tasks/TASK-017B.md](docs/tasks/TASK-017B.md).

### Closing paper positions (TASK-017D)

`PaperTradingService.close_position` closes one stored open position in full using an
explicit caller-supplied bid observation and account taker fee. It applies the configured
slippage after rounding the reference price down to the market price step, stores one
synthetic SELL fill, and atomically credits net proceeds. Realized PnL includes both
entry and exit fees. A fresh, account-origin fee and newer price observation are required;
repeated closes are idempotent by `close_id`, while conflicting repeats are rejected.

Closed positions no longer count as open exposure. Their net proceeds replace the
conservative stop value in equity, so realized losses are not double-counted. The service
does not automatically execute stops or targets, read a clock, or verify caller-supplied
price data. These are paper calculations, not proof of liquidity or an actual execution.
See [docs/tasks/TASK-017D.md](docs/tasks/TASK-017D.md).

### Runtime-bediening (TASK-022A en TASK-022B)

De backendbeheer-API is standaard uitgeschakeld. Zet `ADMIN_API_ENABLED=true`
en configureer een afzonderlijk `ADMIN_API_TOKEN` (43-256 URL-veilige tekens).
Het token wordt constant-time vergeleken, hoort alleen op vertrouwde servers en
wordt niet naar de browser gestuurd. Compose geeft beide instellingen door aan
de backend.

`GET /api/v1/admin/runtime` geeft per onderdeel de env-grens (`allowed`), de
opgeslagen runtimewens (`desired`) en de werkelijke processtatus (`actual`).
`PUT /api/v1/admin/runtime/components/{component_id}` vereist `enabled`,
`expected_version` en een audit-actor. Wijzigingen worden versiegecontroleerd en
met een auditregel opgeslagen voordat de backend ze toepast. Een databasefout
geeft 503; een apply-fout laat de gewenste stand staan en rapporteert `failed`
met een vaste foutcode. Alle admin-responses zijn `Cache-Control: no-store`.

Runtime-bediening kan alleen onderdelen inschakelen die door de bestaande
`*_ENABLED`-omgevingsvlag zijn toegestaan. Afhankelijkheden cascaderen niet;
een draaiende afhankelijkheid moet eerst handmatig worden uitgezet. Paper
uitschakelen pauzeert alleen het aanmaken en goedkeuren van voorstellen; lezen
en annuleren blijven beschikbaar. Lopende requests worden niet afgebroken.
Gewenste standen worden in PostgreSQL bewaard; zonder database wordt geen
bedienbaar onderdeel gestart en rapporteert de API dat de stand onbeschikbaar
is. Deze runtime-status is proceslokaal: precies één backendproces/replica wordt
ondersteund, niet meerdere replicas of workers.

Nieuwe backendinstellingen:

| Instelling | Default | Doel |
| --- | --- | --- |
| `ADMIN_API_ENABLED` | `false` | Registreert de beheer-API alleen bij expliciete opt-in |
| `ADMIN_API_TOKEN` | leeg | Afzonderlijk geheim server-to-server bearer-token; vereist als de API aan staat |

Zie [docs/tasks/TASK-022A.md](docs/tasks/TASK-022A.md) voor de component-ID's,
afhankelijkheden, foutcodes en precieze API-contracten.

De beheerpagina staat standaard uit. Zet voor Compose ook
`PAPER_TRADING_UI_ENABLED=true` en `RUNTIME_ADMIN_UI_ENABLED=true`. Compose zet
de laatste vlag om in `RuntimeAdmin__Enabled` en geeft `ADMIN_API_TOKEN` aan de
frontendserver door als `RuntimeAdmin__BackendToken`. Gebruik een afzonderlijk
token, verschillend van de paper-operator- en realtime-tokens.

Omdat het beheertoken naar `Backend__BaseUrl` gaat, start de frontend met
ingeschakelde beheerpagina alleen met een HTTPS-backend-URL. Plain HTTP mag
alleen naar loopback of naar exact `RuntimeAdmin__TrustedHttpBackendHost`, een
hostnaam van één label zonder punten. Compose zet die op de interne service
`backend`.

### Historische candles (TASK-023)

De historische candle-backfill is standaard uitgeschakeld. De routes bestaan
alleen wanneer zowel `ADMIN_API_ENABLED=true` als
`HISTORICAL_BACKFILL_ENABLED=true` is ingesteld. De admin-bearertoken blijft
server-side; Bitvavo-historische candles zijn publieke data en vereisen geen
exchange-credentials. `BITVAVO_ENABLED` (de live stream) hoeft niet aan te staan.
`BITVAVO_MARKETS` is wel de allowlist en er moet voor elke markt een bestaande
instrumentmapping met bron `bitvavo` zijn.
Pas vóór het inschakelen database-migratie `0006` toe; migraties worden niet
automatisch bij backendstart uitgevoerd.

| Instelling | Default | Doel |
| --- | --- | --- |
| `HISTORICAL_BACKFILL_ENABLED` | `false` | Schakelt de backfillroutes in (naast de admin-API) |
| `HISTORICAL_BACKFILL_MAX_INTERVALS` | `200000` | Maximum aantal timeframe-intervallen per job (1–1.000.000) |
| `HISTORICAL_BACKFILL_SETTLEMENT_SECONDS` | `60` | Minimale candle-settlement (0–3600 seconden) |
| `HISTORICAL_BACKFILL_REQUEST_INTERVAL_SECONDS` | `0.25` | Minimumtijd tussen WebSocket-requests (0.05–10 seconden) |

Een job vraagt uitsluitend het uitgelijnde halfopen bereik `[start, end)` aan.
De service haalt maximaal 1000 intervallen per venster op, bewaart uitsluitend
afgesloten candles onder bron `bitvavo_history` en laat intervallen zonder
trades ontbreken. Elke admin-response heeft `Cache-Control: no-store`.

Voorbeeld (vul een bestaand marktvenster in; `ADMIN_API_TOKEN` komt uit een
vertrouwde serveromgeving, niet uit de request-body):

```shell
curl -X POST http://127.0.0.1:8000/api/v1/admin/candle-backfills \
  -H "Authorization: Bearer $ADMIN_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"job_id":"00000000-0000-4000-8000-000000000023","market":"BTC-EUR","timeframe":"1m","start":"2026-01-01T00:00:00Z","end":"2026-01-02T00:00:00Z","actor":"operator"}'
```

Jobs zijn proceslokaal: er kan één actieve job per backendproces lopen. Bij een
herstart worden queued/running jobs `interrupted` en niet hervat. Een nieuwe job
met een nieuw ID kan hetzelfde bereik veilig opnieuw ophalen; first-writer-wins
behoudt eerder opgeslagen candles. Zie
[docs/tasks/TASK-023.md](docs/tasks/TASK-023.md) voor de bronvaststelling,
API-contracten en foutcodes.

Log via HTTPS in op `/paper/login` en open **Admin** op `/admin/runtime`. De
pagina toont per onderdeel de gewenste en actuele stand; de backend beslist
of een wijziging mag. **Refresh** leest de standen opnieuw. Herhaal een actie
bij een onzekere uitkomst niet voordat je de stand hebt ververst. Zie
[docs/tasks/TASK-022B.md](docs/tasks/TASK-022B.md) voor configuratie en gedrag.

### Historische data en backtests in het dashboard (TASK-024B)

Als de beheerpagina aan staat (`RUNTIME_ADMIN_UI_ENABLED=true`, zie hierboven),
verschijnt onder **Admin** ook **Backtests** op `/admin/backtests`. De pagina
gebruikt dezelfde login (`/paper/login`), HTTPS-eis, `no-store`, antiforgery en
hetzelfde server-side `RuntimeAdmin__BackendToken`; er is geen nieuwe
frontendinstelling. Staat de beheerpagina uit, dan bestaan route en link niet.

De backendvlaggen blijven afzonderlijk: **Historical data** werkt alleen met
`HISTORICAL_BACKFILL_ENABLED=true`, **Backtests** alleen met
`BACKTESTING_ENABLED=true` (beide naast `ADMIN_API_ENABLED=true`). Geeft een
lijstendpoint 404, dan meldt die sectie dat het endpoint niet beschikbaar is en
biedt ze geen startactie; de andere sectie blijft werken.

- **Historical data**: markt (bijv. `BTC-EUR`), timeframe en een halfopen
  UTC-periode `[start, end)`. De backend controleert markt, uitlijning en
  settlementgrens. Annuleren kan alleen bij `queued` of `running`; de pagina toont
  daarna de status die de API teruggeeft. Opgeslagen candles blijven staan en
  ontbrekende intervallen worden niet aangevuld; `succeeded` betekent niet
  gapvrij.
- **Backtests**: markt, UTC-periode, startcash (quotevaluta), gewenste hoeveelheid
  (basevaluta) en de zeven verplichte aannames, zonder defaults. Voer getallen in
  met een punt als decimaalteken; `taker_fee_rate`, `spread_fraction` en
  `slippage_fraction` zijn fracties (`0.0025` = 0,25%) en statische
  simulatieaannames, geen Bitvavo-tarieven. Strategie `ema_trend_rsi` 1.0.0,
  timeframe `1m` en bron `bitvavo_history` liggen vast. De periode plus de 250
  voorafgaande 1m-candles moeten al opgeslagen zijn; de pagina start geen
  automatische backfill. Een backtest kan niet worden geannuleerd. Het rapport
  verschijnt alleen bij `succeeded` en is een historische simulatie, geen
  voorspelling van toekomstige winst.

Elk startformulier heeft een eigen job-ID. Een POST doet hoogstens één
backendmutatie zonder automatische retry en leidt daarna door naar de jobstatus,
zodat verversen niets opnieuw start. Bij een onzekere uitkomst van een start toont de pagina het
job-ID met een statuslink die in een nieuw tabblad opent; laat het formulier open,
want opnieuw verzenden gebruikt hetzelfde ID en dezelfde invoer. Ontbreekt het
endpoint daarna (404), dan blijft starten geblokkeerd. Het ID en de invoer blijven
dan alleen-lezen zichtbaar met **Check availability again**, dat alleen leest. Het
formulier komt pas terug als de lijst-GET weer slaagt. Bij een onzekere
annulering verwijst de pagina naar de statuspagina; annuleer daar alleen opnieuw als
de job nog actief is. **Refresh** leest alleen. Zie
[docs/tasks/TASK-024B.md](docs/tasks/TASK-024B.md).

### Operator paper API (TASK-017C)

Disabled by default (`PAPER_TRADING_API_ENABLED=false`). When disabled, paper routes
are not registered, do not appear in OpenAPI, and no paper providers are constructed.
When enabled, every route under `/api/v1/paper` requires an independent operator
bearer token, including reads. This is server-to-server access for one trusted operator
to a shared paper ledger, not end-user authentication. Deploy behind TLS and a trusted
network boundary. Never send this token to a browser, URL, request body or logs.

Configure these explicitly in the backend process environment:

- `PAPER_TRADING_OPERATOR_TOKEN`: generate at least 32 cryptographically random bytes
  encoded with `secrets.token_urlsafe(32)`; 43-256 URL-safe characters are accepted.
  Format validation cannot establish entropy. Use a secret store.
- `PAPER_TRADING_PROVIDER=bitvavo`.
- `PAPER_TRADING_RISK_LIMITS`: JSON containing **every** existing `RiskLimits` field,
  with Decimal fractions encoded as strings, not percentages.
- `PAPER_TRADING_POLICY`: JSON containing `max_signal_age_seconds` and
  `max_proposal_age_seconds`. Neither policy nor risk limits has API defaults.
- `PAPER_TRADING_TIMEOUT_SECONDS`: required, greater than zero and at most 30 seconds.
- `PAPER_BITVAVO_API_KEY` / `PAPER_BITVAVO_API_SECRET`: a separate Bitvavo account key
  with **read-only** permission only, without trading or withdrawal permissions.
  Never reuse the operator token as an exchange credential.

See [.env.example](.env.example) for non-secret examples. Compose forwards the
backend paper settings and the separate .NET UI configuration, but both the
Python API and browser UI remain disabled by default. When either is enabled,
all required values must be supplied; missing settings fail startup safely.

First provision an account through the internal administration service and persist
signals through the existing signal recorder. There is no HTTP account-opening route.
No scanner-memory fallback or implicit "latest" signal is used.

| Route | Behavior |
| --- | --- |
| `POST /api/v1/paper/proposals` | Only `proposal_id` and `signal_key`; creates pending, never fills |
| `GET /api/v1/paper/proposals/{proposal_id}` | Stored status and terms |
| `POST /api/v1/paper/proposals/{proposal_id}/approve` | No body; explicit fresh re-evaluation and at most one simulated fill |
| `POST /api/v1/paper/proposals/{proposal_id}/cancel` | No body; cancellation, never a fill |
| `GET /api/v1/paper/accounts/{quote_asset}` | Cash, open/closed position counts and cumulative realized PnL |

`signal_key` contains exactly `instrument_id`, `source`, `timeframe`,
`candle_open_time`, `strategy_id`, and `strategy_version`. Unknown fields are refused.
Clients cannot supply quotes, fees, balances, quantities, clocks, risk limits or policy.
The response exposes Decimal strings and estimated terms, not internal snapshots,
strategy configuration or credentials. Only a filled proposal contains a `mode=paper`
fill, including fee and total cost. All paper responses use `Cache-Control: no-store`.

Creation returns 201; a retry of the same ID and signal key returns 200 with stored
state and no provider I/O. A different key gives 409. Approval/cancellation of a
terminal proposal returns the stored result without another decision or fill.
404 means unknown stored signal, proposal or account; 409 includes a proven chronology
conflict; 422 includes invalid input or creation rejection with stable reason codes.
Provider unavailability returns 503 without a decision or mutation by that request.
Received stale/future snapshots instead go through existing domain rejection rules;
approval rejection is terminal, returns 200 with reasons, and contains no fill.

Fresh bid/ask comes from an on-demand public Bitvavo order book with the original
exchange event timestamp; repeated reads never refresh that timestamp.
`last` and volume from public ticker data only populate descriptive model fields;
neither last trade, candle-close nor mid is an executable quote. Rules reuse the
015B adapter. Account fees come from authenticated, explicitly market-scoped
`privateGetFees` calls; `0.0025` is a fractional 0.25% fee. There is no public-rate,
configured-rate or invented-zero fallback. Fees have a server receipt observation
time, not an exchange-guaranteed validity period.

All observations are obtained before the write transaction, then the injected server
clock determines evaluation time. PaperTradingService remains the only write path.
Existing financial formulas, re-evaluation, account locks and the 017D watermark remain
unchanged. If current instrument metadata no longer matches an existing proposal,
approval fails closed with 503 rather than using old metadata or relaxing its invariant.
There is no new background job, closing endpoint, live mode or real order.

Tests use fake providers/transport, never a real exchange account. PostgreSQL API
tests follow `TEST_DATABASE_URL` and use isolated temporary schemas. Verification is
a separate authorized phase. See [TASK-017C](docs/tasks/TASK-017C.md) for official
provider documentation, the full design, security assumptions and recommended checks.

## Bitvavo market data

`app.market_data` streams public Bitvavo market data over the standard
WebSocket API (`wss://ws.bitvavo.com/v2/`). This streaming adapter needs no API key
and never uses authenticated channels; the separate paper account-fee reader above
uses read-only authentication. The streaming adapter normalizes messages into the generic domain
models and publishes `TickerReceived`, `TradeReceived` and `OrderBookUpdated`
events on an in-process event bus. It does not persist data, calculate
indicators or make trading decisions.

The adapter is disabled by default, and the backend starts normally without it.
To enable it, set these in `.env` and restart the backend:

```dotenv
BITVAVO_ENABLED=true
BITVAVO_MARKETS=BTC-EUR,ETH-EUR
BITVAVO_CHANNELS=ticker,trades,order_book
```

Every market must have an instrument and a `bitvavo` provider mapping. Markets
without a mapping are reported as `unknown_market` and are not subscribed;
there is no symbol-based fallback. For example, after `alembic upgrade head`:

```shell
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
INSERT INTO instruments (id, symbol, base_asset, quote_asset, market_type, is_active)
VALUES ('6f1c1d1e-0000-4000-8000-000000000001', 'BTC-EUR', 'BTC', 'EUR', 'crypto_spot', true);
INSERT INTO instrument_provider_mappings (source, external_id, instrument_id)
VALUES ('bitvavo', 'BTC-EUR', '6f1c1d1e-0000-4000-8000-000000000001');
SQL
```

`GET /api/v1/market-data/status` reports the connection state, reconnect count,
last message and subscription times, per-market subscription and order-book
state, diagnostic counters and per-channel data quality (`current`, `stale`,
`missing` or `invalid`). Data is `stale` while disconnected, even if it was
received recently.

Behaviour:

- **Subscriptions** are sent one market at a time. A market counts as
  subscribed only when Bitvavo confirms every requested channel. A rejected
  market does not block the others.
- **Reconnects** use exponential backoff with equal jitter (half to all of
  `min(max_delay, initial * multiplier^attempt)`), so there is always a pause.
  The backoff resets after a connection stays up for
  `BITVAVO_RECONNECT_STABLE_AFTER_SECONDS`. Rate-limit errors (105, 112, or
  HTTP 429) wait `BITVAVO_RATE_LIMIT_COOLDOWN_SECONDS`, 15 minutes by default,
  because Bitvavo bans the IP for that long. Subscription, idle and connect
  timeouts also trigger a reconnect.
- **Order book:** the `book` channel sends only deltas, and each delta's nonce
  increments by one. The adapter buffers deltas, requests a `getBook` snapshot
  and drops buffered deltas already contained in it (`nonce <= snapshot
  nonce`). From then on it requires contiguous nonces. A nonce gap or
  decrease, a crossed or locked book, an invalid level or a failed snapshot
  discards the local book and requests a new snapshot, rate-limited by
  `BITVAVO_ORDER_BOOK_RESYNC_MIN_INTERVAL_SECONDS`. A book is published only
  while synchronized and complete, with the top `BITVAVO_ORDER_BOOK_DEPTH`
  levels and the nonce as its sequence.
- **Invalid messages:** malformed JSON, invalid numbers (prices must be
  strings), unknown events, duplicates and out-of-order events are logged and
  counted, and the connection stays open.

Limitations:

- The ticker is taken from `ticker24h`, because the `ticker` channel sends only
  changed fields. Its `price_change_24h` is `last - open`.
- Timestamps are truncated from nanoseconds to microseconds.
- With a truncated snapshot, levels beyond the snapshot boundary are unknown.
  If removals leave fewer known levels than the publish depth, the book is
  treated as invalid and rebuilt.
- There is no REST backfill and no persistence of streamed ticker, trade or
  order-book data. Trades can be aggregated into candles (see below).

Run the opt-in test against the public API manually, outside CI:

```shell
BITVAVO_LIVE_TEST=1 python -m pytest tests/manual -m live -s
```

## Candle aggregation

`app.market_data.candles` builds OHLCV candles from the generic `TradeReceived`
events. It has no provider-specific logic. It is disabled by default; to enable
it, set the following (with the Bitvavo `trades` channel enabled):

```dotenv
CANDLE_AGGREGATION_ENABLED=true
CANDLE_TIMEFRAMES=1m,5m              # only 1m and 5m are supported
CANDLE_ALLOWED_LATENESS_SECONDS=5    # grace period after each interval
CANDLE_PERSISTENCE_BATCH_SIZE=100
CANDLE_FLUSH_INTERVAL_SECONDS=5
```

Intervals are aligned to UTC (`[12:30, 12:35)` for 5m, open time inclusive,
close time exclusive). Open is the first and close the last trade ordered by
`(exchange timestamp, trade id)`, never by arrival order. Volume is the exact
`Decimal` sum of quantities. Trades are deduplicated by `(source, trade id)`;
trades without an id are rejected.

**Finalization.** An interval is finalized only when all of these hold:

1. `close_time + allowed lateness` has passed on the backend clock,
2. the trade stream was continuously live from before `open_time` until that
   moment. Providers report this with `TradeStreamStatusChanged` (LIVE on
   subscription; INTERRUPTED on disconnect, stop or a lost/unreadable trade
   message). A dropped input event or an invalid trade also breaks coverage,
   and
3. the backend itself was running throughout. While started, the service records a
   heartbeat every 0.5 s; if more than 3 s pass between observations (a
   suspended host, paused container or blocked event loop), coverage of every
   series restarts after the stall. Events received before the stall are still
   applied first, but no interval overlapping it is finalized or reported as
   `no_trades`, because a wall-clock jump is not evidence of observation.

Silence alone never finalizes or discards anything. Finalized candles are
published as `CandleFinalized` and persisted in batches (size or flush
interval) with first-write-wins (`ON CONFLICT DO NOTHING`). Open candles are
never persisted; `CandleUpdated` reports them on the in-process candle bus.

**Gaps.** No synthetic candles are created. `CandleGapDetected` is published,
and consecutive intervals are reported as one gap:

- `no_trades`: covered, but no trades arrived. No row is written.
- `incomplete`: coverage was missing for part of the interval. Any partial
  candle is discarded. The detail is the reason, for example
  `connection_lost`, `stream_not_live`, `coverage_started_after_open`,
  `input_events_dropped` or `observation_stalled`.

**Late trades** (arriving after an interval was decided) never change a
candle. For a finalized or `no_trades` interval they publish
`CandleCorrectionRequired`; for an `incomplete` interval they are only
counted; beyond the retained history (1 hour) they are counted as
unverifiable.

**Persistence errors.** A row the database rejects (for example a missing
instrument) is isolated and counted without losing the rest of the batch.
Connection errors keep the candles and retry with backoff (1 to 60 seconds).
Shutdown processes queued trades, decides due intervals and flushes; anything
left unwritten is logged as `candles.unflushed_on_shutdown`.

**Restart.** Open candles live only in memory. After a restart, the interval in
progress is reported as `incomplete`, and intervals during downtime have no
rows. Historical continuity is not claimed; a future REST backfill can feed
the same aggregator.

`GET /api/v1/market-data/status` includes a `candles` section (or `null` when
disabled) with per-series stream state, coverage, data quality (`current`,
`stale` when the stream is not live, `missing` after an incomplete interval),
open candles, recent gaps and counters, observation stalls, plus writer
statistics.

Limitations:

- A connected but silent feed cannot be distinguished from a quiet market, so
  `no_trades` gaps may be false empties.
- Coverage uses the backend clock while intervals use exchange timestamps;
  clock skew beyond the grace period can misclassify trades as late.
- Bitvavo trade ids are not chronological, so ordering trades with identical
  timestamps is deterministic but arbitrary.
- `trade_count` is in events and status only; the `ohlcv_candles` schema is
  unchanged.

## Historical candles API

`GET /api/v1/market-data/candles` returns persisted OHLCV candles. It is
read-only and provider-independent, and it does no backfilling.

```powershell
curl.exe "http://localhost:8000/api/v1/market-data/candles?instrument_id=<uuid>&timeframe=1m&from=2026-01-05T10:00:00Z&to=2026-01-05T11:00:00Z&limit=100"
```

| Parameter | Rules |
| --- | --- |
| `instrument_id` | Required UUID; unknown instruments return `404`. |
| `timeframe` | Required: `1m` or `5m`. |
| `from` | Required ISO 8601 timestamp with offset; inclusive. |
| `to` | Required ISO 8601 timestamp with offset; exclusive; later than `from`. |
| `limit` | Optional, `1`–`1000`, default `500`. |
| `source` | Optional data source, for example `bitvavo`. |

- A candle matches when `from <= open_time < to`.
- Timestamps are normalized to UTC.
- A range may span at most 10,080 intervals: 7 days of `1m` or 35 days of `5m`.
- Results are ordered by ascending `open_time`.
- Only finalized candles are stored, so open intervals are never returned.
  Gaps stay gaps: no synthetic or zero-volume candles are added.
- Prices and volumes are exact decimals serialized as JSON strings.
- If `source` is omitted and the range holds candles from more than one
  source, the API returns `409` with the sources found.
- Naive timestamps, unsupported timeframes and out-of-bounds values return
  `422`.
- An empty range returns `200` with `count: 0` and an empty `candles` list.

The response contains `instrument_id`, `timeframe`, `from`, `to`, `source`,
`count`, `has_more`, `next_from` and `candles`. Each candle has `open_time`,
`close_time`, `open`, `high`, `low`, `close`, `volume` and `source`. When
`has_more` is true, pass `next_from` as the next `from` to get the next page.
`trade_count` is not returned because it is not persisted. The query uses the
existing unique index on `(instrument_id, timeframe, open_time, source)`.

## Technical indicators

`app/indicators` calculates indicators from finalized candles. The indicator
service remains a read-only library and produces no signals. The market
scanner can expose its latest indicator snapshots in memory.

| Indicator | Settings | Convention |
| --- | --- | --- |
| EMA | 9, 20, 50 | Seeded with the SMA of the first `n` closes, then `alpha = 2 / (n + 1)`. |
| RSI | 14 | Wilder smoothing of gains and losses; `50` when both averages are zero. |
| MACD | 12, 26, 9 | Independently seeded EMAs; the signal is an EMA of the MACD line. |
| ATR | 14 | Wilder smoothing of the true range. |
| Bollinger Bands | 20, 2 | SMA middle band ± 2 population standard deviations. |
| Volume SMA | 20 | Arithmetic mean of the volume. |

- The pure library (`settings`, `models`, `calculators`, `engine`) has no
  FastAPI, database or provider dependencies. `compute_snapshots()` returns one
  `IndicatorSnapshot` per candle.
- All arithmetic uses `Decimal` with a local context: 34 significant digits,
  `ROUND_HALF_EVEN`. Inputs are not rounded and results are not rounded further.
- Candles are sorted by `open_time`. Open (non-finalized) candles, duplicates,
  mixed series and misaligned candles raise `IndicatorInputError`; nothing is
  skipped silently.
- An indicator without enough history is `None`, never zero. With the defaults,
  every value is available from the 50th contiguous candle.
- Missing intervals are not filled. Each gap is reported as a `CandleGap`, and
  every indicator restarts its warm-up from the first candle after the gap,
  which has `gap_before = true`.
- A snapshot uses only its own candle and earlier candles, so there is no
  look-ahead.

`compute_indicators()` in `app.indicators.service` is the read-only service. It
reads candles only through `query_candles()`, with the same parameter rules as
the candles API. Before the requested range it also loads up to 250 intervals of
warm-up history. Snapshots are returned for the requested candles only, and
`metadata` records the effective calculation start and warm-up candle count.

The bounded warm-up has a consequence. EMA, MACD, RSI and ATR are recursive, so
the same candle can get slightly different values when it is calculated from a
different start position. This includes different `from` values, successive
`next_from` pages, and backtesting versus live calculation whose histories
differ. Bollinger Bands and the Volume SMA only depend on their window and are
identical.

Two start positions are recorded:

- `metadata.calculation_start` is the first candle fed to the engine for the
  whole request (the start of the warm-up history).
- `segment_start` in each snapshot is the first candle of the contiguous run
  that the snapshot's values were calculated from. It equals
  `calculation_start` unless a gap occurred in between.

A gap resets every indicator, so values only depend on the candles since
`segment_start`. Two calculations with the same `segment_start` for a candle
give identical values for it, even when their `calculation_start` differs: for
example, two requests whose warm-up windows both contain the same gap become
identical from the first candle after that gap. Without a shared gap, different
`calculation_start` values lead to different `segment_start` values, and
recursive indicators can differ.

The tests accept these differences up to fixed thresholds, where `R` is the
price range `max(high) − min(low)` over the full calculation history of both
compared runs:

| Indicators | Threshold |
| --- | --- |
| EMA, MACD, ATR | `max(1e-4 × R, 1e-24 × max close)` |
| RSI | 0.001 points |
| Bollinger Bands, Volume SMA | Exact |

These are empirical MVP acceptance thresholds for the default settings, not
mathematically guaranteed maximum deviations. The EMA 50 difference decays by
`49/51` per candle from its seed, which still leaves roughly `3e-4` of the
seed difference after the 250-interval warm-up. Adversarial tests show that a
price regime change just before the shorter warm-up window uses a large part
of the limit, exceeds it when `R` is measured on the compared candles only, and
exceeds it with a slower EMA setting.

## Market scanner

The backend scanner periodically observes an explicit watchlist using persisted,
finalized candles and the existing default indicator service. It does not discover
markets, request data or subscriptions from Bitvavo, backfill history, produce
trading scores or signals, or execute orders. The existing market-data connection
continues independently; its total Bitvavo usage and current exchange limits have
not been verified by the scanner.

The scanner is disabled by default. Configure these environment variables for
the backend (Docker Compose forwards them):

| Variable | Default | Description |
| --- | --- | --- |
| `MARKET_SCANNER_ENABLED` | `false` | Enable the scanner. |
| `MARKET_SCANNER_TARGETS` | `[]` | JSON array of unique `instrument_id`/`source` pairs, maximum 20 results. |
| `MARKET_SCANNER_TIMEFRAMES` | `1m` | The scanner accepts only `1m`, which must be enabled for candle aggregation. |

For the intended BTC-EUR and ETH-EUR Bitvavo watchlist, supply the existing,
verified internal UUIDs in this shape, replacing both placeholders:

```text
[{"instrument_id":"<BTC-INSTRUMENT-UUID>","source":"bitvavo"},{"instrument_id":"<ETH-INSTRUMENT-UUID>","source":"bitvavo"}]
```

The instrument records and their Bitvavo provider mappings must already exist
and be verified; the scanner neither creates nor infers mappings from symbols.
Configure the existing market-data provider and trades channel for those markets,
and enable candle aggregation. Enabling the scanner without targets, aggregation,
or the required aggregation timeframes is a configuration error. Missing,
inactive, unsupported or mismatched runtime data is reported per target.

One scanner instance per deployment is an operational requirement: the
process-local lock does not coordinate multiple workers or replicas. The first
scan starts immediately in the background. Subsequent scans are scheduled on UTC
minute boundaries plus the settlement delay: with a 12-second delay, a start at
`:11` is followed by a scan at `:12`. Runs do not overlap. If a run crosses a
scheduled boundary, at most one current catch-up scan runs; further missed ticks
are skipped. While an overdue run makes the next start time unknown,
`next_run_at` is null until the schedule is resolved. A 30-second deadline is
reported explicitly. Results are held only in the backend process and are lost
on restart.

For each timeframe the expected close is the interval boundary at or before
`as_of - settlement_delay`; the target is exactly the preceding interval.
Settlement delay is candle allowed lateness plus writer flush interval plus two
seconds (12 seconds with the existing defaults). This is only a margin: an
in-memory finalized candle is not proof of a database commit. If the expected
candle is missing, the scanner reports it rather than falling back to an older
candle or forcing a flush. Exact known no-trade/incomplete gaps and a finalized
but not yet observed persisted candle are diagnostic reasons, not synthetic data.
The expected candle can lag wall time by the settlement delay plus one timeframe;
the scanner accepts it only while its close time is between zero and 120 seconds
old, both during the scan and when results are read. When the scanner is enabled,
`allowed lateness + flush interval + 2 seconds + 60 seconds` must not exceed
120 seconds. These scanner restrictions do not change `5m` aggregation or
indicator calculations, or the allowed aggregation settings when the scanner is off.

Each target uses one read-only, repeatable-read transaction for its instrument,
mapping, target candle and up to 250 warm-up intervals. The response preserves
the indicator calculation metadata, gaps, segment start and bar count, plus a
SHA-256 fingerprint and count of the actual candle inputs. Gaps reset the
indicator warm-up; with default settings, 50 contiguous candles are required
for a complete snapshot. Without backfill, collecting that history takes at
least 50 minutes for `1m`, plus startup and persistence delays. A correction or
unverifiable late trade at or after the start of the full requested warm-up
window blocks the affected instrument, source and timeframe. It can remain
blocked for approximately 251 minutes as the window advances; scanning again
does not repair the candle. Unknown integrity counters block the target, and a
counter regression remains blocked for the process lifetime. Pending aggregation
input or unhandled dropped input temporarily blocks all targets. The candle
`dropped_input_events` counter advances only after a drop has been handled, so
a failed handling attempt is retried and remains visible as
`unhandled_dropped_input_events`; scanner results stay blocked (fail-closed)
until it succeeds.

Correction history and these counter checks are process-local. After a restart,
an uncorrected historical candle can be reported as ready again; durable integrity
tracking and repair are not implemented. Scanner and candle status responses
include additional integrity, input-backlog and timestamp fields and reasons;
strict API clients must account for these additions.

`GET /api/v1/scanner/status` reports lifecycle, scheduling and last-run state
even when disabled. `GET /api/v1/scanner/results` returns the latest completed,
partial, failed or cancelled run; it returns `503` with `scanner_disabled`,
`no_scan_available`, or `last_scan_failed` when no run can be returned.
Outcomes include `ready`, `warming_up`, `unavailable`, `invalid`, and `error`,
with explicit reasons. `ready` describes the scan time, not trading approval.
At scan and read time, the exchange trade timestamp must be present and valid,
at most 120 seconds old and at most 10 seconds in the future relative to the
feed snapshot. The receipt timestamp is checked independently: it must be
present, timezone-aware, no later than the snapshot, and at most 120 seconds
old. Missing receipt times report `trades_unavailable`; invalid or future
receipt times report `trades_invalid`; stale receipt times report `trades_stale`.
An out-of-order trade can make the exchange and receipt timestamps refer to
different messages, so they are never compared directly. Repeated reasons are
reported once.
At read time, candle age, scan age, expected interval and current feed health
are checked again; only still-valid ready targets appear in
`current_ready_targets`. Reasons appear in `validity` without rewriting the
historical run. Decimal prices, indicators and metrics serialize as strings.
Instrument and mapping changes are read on the next scan, not re-queried by GET.

The optional candle return, ATR percentage and relative volume are descriptive,
not recommendations. Relative volume divides the target candle's volume by
the existing 20-candle volume SMA, which includes that target candle; an
unavailable indicator or zero denominator has an explicit null reason. Candle
volume alone does not establish liquidity or an executable price.

## Strategies

`backend/app/strategies/` holds deterministic, stateless strategies. A strategy
evaluates one finalized candle together with its indicator snapshot and returns
an analysis (`StrategyEvaluation`). Strategies only analyze: they never create
signals or execute orders. The module is pure domain code without I/O, clock,
database or API, and is not yet connected to the scanner. Directions are
`long` or `none` (spot, LONG-only); there are no scores or probabilities.

Baseline strategy `ema_trend_rsi` 1.0.0 supports only `1m` and uses the defaults
`rsi_min = 50`, `rsi_max = 70`, `exit_rsi = 75` and `min_relative_volume = 1.0`.
It returns `long` only when every entry condition passes:

1. `ema_trend`: `ema_9 > ema_20 > ema_50`.
2. `close_above_ema_20`: `close > ema_20`.
3. `rsi_band`: `rsi_min <= rsi_14 <= rsi_max`.
4. `macd_positive`: `macd_histogram > 0`.
5. `volume_confirmation`: `volume_sma_20 > 0` and
   `volume >= volume_sma_20 * min_relative_volume`.

`exit_long` is true when at least one exit condition holds: `ema_9 < ema_20`,
`rsi_14 > exit_rsi` or `close < ema_50`. Exit conditions are informational
until paper trading exists. A missing required indicator gives
`insufficient_data`, and another timeframe gives `unsupported_timeframe`. In
both cases the direction is `none` and `exit_long` is null. No profitability
is claimed. See [docs/tasks/TASK-011.md](docs/tasks/TASK-011.md).

## Signals

`backend/app/signals/` turns a `long` strategy evaluation into a traceable
signal. It is pure domain code without I/O, clock, database or configuration,
and supports LONG only. All arithmetic uses Decimal in its own context
(34 digits, `ROUND_HALF_EVEN`), independent of the caller's context:

- reference entry = candle close;
- `risk_per_unit = round18(atr_stop_multiplier * atr_14)` (default multiplier
  1.5); a risk that rounds to zero gives `no_signal` with `risk_not_positive`;
- `stop_loss = entry - risk_per_unit`, which must stay positive;
- `take_profit = entry + round18(reward_risk_ratio * risk_per_unit)` (default
  ratio 2.0);
- score components, each clamped to `[0, 1]` and then rounded with `round18`:
  `trend = (ema_9 - ema_50) / (2 * atr_14)`,
  `volume = (volume / volume_sma_20) / 2` and
  `rsi = 1 - |rsi_14 - 60| / 10`;
- `technical_score` = mean of the unrounded components times 100, rounded
  half-even to a whole number.

`round18` rounds half-even to 18 decimals (`SIGNAL_DECIMAL_PLACES`, equal to
the `NUMERIC(38, 18)` column scale) for exact storage and reproducibility;
values with fewer decimals keep their exact form. It is not tick-size rounding,
which follows in TASK-015. Supporting indicators and configurations are not
rounded. The levels are then exact: an entry with more than 16 integer digits
cannot be represented that way and raises a `ValueError`.

The entry is a reference price, not an executable price. The technical score is
a heuristic, not a probability. A missing indicator, a non-positive `atr_14` or
stop-loss, or a `none` or unevaluated result gives `no_signal` with explicit
reasons. Two defensive reasons also exist: `volume_average_not_positive` when
`volume_sma_20` is not positive, and `price_levels_not_distinct` when the
rounded reward is zero, so the take-profit equals the entry.

`GET /api/v1/signals/latest` evaluates the latest scanner run with
`ema_trend_rsi` 1.0.0 and the default signal settings. Only targets in
`current_ready_targets` with a candle and indicators are evaluated; other
targets are `not_current` with their validity reasons, plus `scan_data_missing`
when scan data is absent. A current target whose candle and indicators fail
`StrategyInput` validation is `not_current` with `strategy_input_invalid`; a
target without validity reasons that is missing from `current_ready_targets`
gets `not_in_current_ready_targets`. Items follow the scan order. It returns the
same `503` codes as `GET /api/v1/scanner/results`, and Decimals serialize as
strings. The latest signals are computed on request and are not stored by this
endpoint; there is no risk validation or execution.

### Signal storage and history

With `SIGNAL_PERSISTENCE_ENABLED=true` (default `false`; Docker Compose forwards
it; requires `MARKET_SCANNER_ENABLED=true` and Alembic revision `0002`), a background
recorder polls the scanner once per second. The scan identity comes only from
the scanner results; the status is a cheap pre-check. For every new `scan_id`
it builds the latest signals and stores the items with status `signal` in the
`signals` table, in one transaction per scan. Storage is idempotent: a signal is
unique per instrument, source, timeframe, candle open time, strategy and
strategy version, and duplicates are counted, not stored again. Each scan is
attempted exactly once and is not retried. A storage failure is logged as
`signals.persist_failed`, and any other poll failure (including reading the
scanner) as `signals.poll_failed`, both with only the error type; the recorder
keeps polling. Success is logged as `signals.persisted` with the inserted,
duplicate and rejected counts.

Prices, risk per unit and score components use `NUMERIC(38, 18)`. Every row is
checked before insert: a signal that would be rounded or violate a table check
is skipped and logged as `signals.persist_rejected` with its instrument and
reason, while the other signals of the scan are stored. Configurations and
supporting indicators are stored as JSON with Decimals as strings.

`GET /api/v1/signals/history` returns stored signals with
`from <= signal_time < to`, ordered by signal time, source, strategy and
version. `instrument_id`, `timeframe`, `from`, `to` and the optional `source`
follow the candle endpoint's rules and error codes, including the 404 for an
unknown instrument and the maximum range of 10,080 intervals. `limit` is 1 to
500 (default 500); `strategy_id` is optional. The response contains `from`,
`to`, `limit`, `items`, `has_more` and `next_from`; pass `next_from` as `from`
to fetch the next page. A page never splits signals with the same signal time;
if more than `limit` signals share one signal time, the request returns `422`.
Decimals serialize as strings; read values carry the column scale of 18
decimals.

Limitations: no retention or cleanup, `no_signal` and `not_current` results are
not stored, missed scans are not backfilled, and the recorder is process-local:
run one recorder per deployment. Signals are not risk-validated and nothing is
executed. See [docs/tasks/TASK-012.md](docs/tasks/TASK-012.md),
[docs/tasks/TASK-013.md](docs/tasks/TASK-013.md) and
[docs/tasks/TASK-014.md](docs/tasks/TASK-014.md).

## Backtesting

`backend/app/backtesting/` provides `run_backtest`, a pure, deterministic offline
backtest for one instrument, source and timeframe with at most one LONG spot position.
It recomputes signals from supplied historical candles with the existing indicator
engine, strategy (default `ema_trend_rsi`) and signal engine, and simulates entries at
the next open, stop/target and strategy exits with explicit static assumptions for
fees, spread, slippage, price and quantity steps and minimums. There is no API,
database, clock or network; fills are simulations, never orders or paper-account
mutations. `BacktestResult` itself carries no performance figures and no claim of future
profitability. See [docs/tasks/TASK-020.md](docs/tasks/TASK-020.md).

### Performance report

`build_performance_report(result)` turns one completed `BacktestResult` into a strict,
immutable `BacktestPerformanceReport` without re-running the simulation or creating
fills. It carries the run provenance (configuration, assumptions, strategy id, version
and configuration, signal and indicator settings, candle counts) and:

- money in the quote asset: starting and final cash, final equity, realized, unrealized
  and total PnL (`total_pnl = final_equity - starting_cash = realized + unrealized`),
  fees paid on booked fills and whether an open end position is valued in;
- `total_return` as a fraction (`0.05` is 5%), not annualised;
- closed-trade counts (win > 0, loss < 0, break-even = 0 on net PnL), win rate, gross
  profit and loss of net trade amounts, profit factor and average trade PnL, plus
  rejected entry attempts per reason; undefined ratios are `None`, never zero or infinity;
- maximum drawdown on candle closes from `starting_cash` at the window start: fraction,
  its amount, and the peak and trough times. Intrabar drawdown is not measured.

Ratios use a local 34-digit `ROUND_HALF_EVEN` context; amounts are exact. Decimal values
serialize as JSON strings. An inconsistent result raises `BacktestReportError`. The report
describes this simulation only; it is no evidence of future profit. See
[docs/tasks/TASK-021.md](docs/tasks/TASK-021.md).

### Backtest jobs (TASK-024A)

The authenticated admin API can start and inspect persisted offline backtest jobs.
Jobs use only finalized `bitvavo_history` candles for the stored Bitvavo instrument
mapping, `1m`, `ema_trend_rsi` 1.0.0, the existing indicator and signal defaults, and
explicit caller-supplied execution assumptions. The requested range must be complete
and contiguous, with the full 250-candle indicator warmup; gaps, duplicates, zero-volume
candles and missing data fail the job rather than being repaired. A job stores only its
request and compact TASK-021 report, not candle states, fills or trades.

Backtesting is disabled by default. Enabling `BACKTESTING_ENABLED` requires
`ADMIN_API_ENABLED` and a non-empty `BITVAVO_MARKETS` allowlist. Each process runs at
most one job; this lock does not coordinate replicas. Jobs cannot be cancelled or
automatically resumed; after abrupt process loss, queued/running jobs are marked
`interrupted` on startup. Operators can start jobs and read reports on the
`/admin/backtests` page (TASK-024B). Results describe a historical
simulation and do not predict or establish profitability. See
[docs/tasks/TASK-024A.md](docs/tasks/TASK-024A.md).

## Checks

From the repository root:

```shell
dotnet restore ScalpAI.slnx
dotnet format ScalpAI.slnx --verify-no-changes --no-restore
dotnet build ScalpAI.slnx --configuration Release --no-restore
```

From `frontend/ScalpAI.Web.Tests`, run `dotnet test --configuration Release
--no-build` after the solution build.

With the backend virtual environment activated, from `backend`:

```shell
python -m ruff format --check .
python -m ruff check .
python -m mypy app migrations tests
python -m pytest
```

Database persistence tests are skipped unless `TEST_DATABASE_URL` points at a
disposable PostgreSQL database, for example
`postgresql+asyncpg://user:password@127.0.0.1:5432/scalpai_test`. Each test
uses its own temporary schema and drops it afterwards. The live Bitvavo test in
`tests/manual` is skipped unless `BITVAVO_LIVE_TEST=1` is set, so CI never
contacts Bitvavo.

GitHub Actions runs the same checks on pushes and pull requests. The backend job
starts a throwaway PostgreSQL service, runs the database tests and verifies
that migrations upgrade, downgrade and match the models.
