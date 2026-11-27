# ScalpAI

ScalpAI is an advisory trading intelligence platform. This initial repository
contains the application foundations only: no trading logic, live execution, or
exchange connection is implemented.

## Architecture

- `frontend/ScalpAI.Web`: .NET 10 Blazor Web App for presentation and user
  interaction. Interactive server rendering is available for future real-time
  UI features.
- `backend`: Python 3.13 FastAPI modular monolith. It will own domain and
  trading logic; the versioned HTTP API currently exposes health checks.
- `docker-compose.yml`: runtime services for the frontend, backend, and
  PostgreSQL. The default development override adds source mounts and reload.
- `.github`: shared Copilot instructions and CI workflow.

The frontend uses a typed server-side client to check backend health and
renders a status dashboard. The backend uses SQLAlchemy and an async PostgreSQL
driver with request-scoped sessions. Provider-independent market domain models
live in `backend/app/domain/market`; their persistence (instruments, provider
mappings and finalized candles) lives in `backend/app/infrastructure/persistence`
with Alembic revision `0001`. Market-data providers and trading persistence will
be added when needed.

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

Install the .NET 10 SDK and Python 3.13 with pip and venv.

From the repository root, start the frontend:

```shell
dotnet restore ScalpAI.slnx
dotnet run --project frontend/ScalpAI.Web --launch-profile http
```

Open `http://localhost:5157`. In another terminal, set up and start the backend.
On Windows PowerShell:

```powershell
cd backend
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
# Set DATABASE_HOST, DATABASE_NAME, DATABASE_USER, and
# DATABASE_PASSWORD in this process before starting the backend.
# Set DATABASE_PORT if PostgreSQL is not listening on port 5432.
python -m uvicorn app.main:app --reload
```

On macOS or Linux, replace the first two Python setup commands with:

```shell
python3.13 -m venv .venv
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
sensitive data.

Python-to-.NET events are not implemented yet. The planned mechanism keeps the
backend unaware of the frontend:

1. The backend exposes a versioned event stream, for example a WebSocket at
   `/api/v1/events`.
2. A .NET hosted service in the frontend consumes the stream and reconnects
   with backoff.
3. That service validates each event and republishes it through
   `IRealtimeUpdatePublisher`.

The alternative is an authenticated internal ingestion endpoint on the frontend.
It is not preferred because it requires inbound authentication between services.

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
uses its own temporary schema and drops it afterwards.

GitHub Actions runs the same checks on pushes and pull requests. The backend job
starts a throwaway PostgreSQL service, runs the database tests and verifies
that migrations upgrade, downgrade and match the models.
