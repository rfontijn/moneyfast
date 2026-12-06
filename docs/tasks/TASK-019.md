# TASK-019 - Authenticated paper-trade approval flow in .NET

Status: In Progress. Implementation, review, diff approval, verification and commit
are separate phases.

## Goal and boundaries

Add a local operator interface to the existing .NET frontend. An operator starts
from a current LONG signal, asks the Python paper API to create a proposal, reviews
the persisted backend-determined conditions and terms, and explicitly approves
or cancels it. Python remains the only authority for eligibility, risk, proposal
status and simulated fills.

This task adds no real/live order execution, auto-approval, position closing,
account management or account dashboard. It does not change Python contracts or
business logic, database schemas, migrations, dependencies, SignalR events or
the existing `/signals` dashboard behavior. No trading calculation is added to
.NET.

## Operator authentication and configuration

- `PaperTrading:Enabled` defaults to `false`. When disabled, `/signals` has no
  paper action, Razor Pages under `/paper` are not mapped, no paper API client is
  registered, and no paper API request is made.
- One local operator identity is configured with a separate username and an
  ASP.NET Core `PasswordHasher` password hash. Plaintext passwords are never
  configured or stored.
- Authentication uses the built-in ASP.NET Core cookie handler. The cookie is
  Secure, HttpOnly, SameSite=Lax and nonpersistent, with a 30-minute absolute
  lifetime and no sliding renewal. It is not a Blazor-circuit-only check.
- A `PaperOperator` authorization policy protects all paper reads and mutations.
  Login is the only anonymous page. Login, logout, proposal creation, approval
  and cancellation are antiforgery-protected POST operations where applicable.
  Mutations are POST-only.
- Login failures are generic and login requests are rate limited using the
  connection's remote address; proxy headers are not used as identity.
- Login and logout use fixed local destinations and do not accept a return URL.
- Every `/paper` response uses `Cache-Control: no-store`. The browser must use
  HTTPS; HTTP requests to enabled `/paper` routes are rejected if HTTPS
  redirection cannot upgrade them. Python traffic must use TLS or stay on an
  isolated trusted network.
- TLS termination at a reverse proxy is supported through the opt-in
  `ReverseProxy:TrustedProxies` setting (explicit IPs/CIDRs, empty by default,
  invalid values fail at startup). Only `X-Forwarded-Proto` from those peers is
  applied, before HSTS, HTTPS redirection and the `/paper` HTTPS check.
  `X-Forwarded-For` is not processed, so rate limiting keeps the connection
  address.
- `PaperTrading:BackendOperatorToken` is a distinct .NET server setting that
  matches the Python paper API's configured operator token. Only the dedicated
  typed paper client attaches it to the configured backend. Redirects are
  disabled. The token must not enter the generic backend client, HTML, browser
  data, cookies, URLs, SignalR events, logs or error messages.
- Fail closed at startup if the UI is enabled without an operator username,
  password hash, valid backend token or safe HTTP(S) backend URL.

## Exact signal selection and proposal creation

`/signals` remains Interactive Server and read-only. It exposes **Prepare paper
proposal** only for an item whose status is `signal`, whose direction is `long`,
and whose snapshot is still verified current. No link is rendered for
`not_current`, `no_signal`, or last-known snapshots.

The intent key is exactly the existing TASK-017C key:
`instrument_id`, `source`, `timeframe`, `candle_open_time`, `strategy_id`, and
`strategy_version`. UTC candle-open timestamp precision is preserved. The
prepare page checks that exact key against a fresh
`GET /api/v1/signals/latest`; immediately before a create POST it checks again.
If the exact current signal cannot be matched or the GET is unavailable, no
create request is sent. There is no implicit latest selection, fallback or
client-supplied signal. Python still requires the keyed signal to have been
persisted; a scanner signal not yet saved cannot create a proposal.

The server creates one UUID for the proposal intent before the first create
POST, places it in the canonical prepare URL/form and reuses it across duplicate
submits and explicit retries. The typed client sends only that UUID and the
six-field signal key to `POST /api/v1/paper/proposals`. It sends no price,
amount, fee, portfolio, clock or risk limit. It accepts both 201 (new intent)
and 200 (same stored intent), then redirects to a detail GET.

## Reads, approval, cancellation and uncertain outcomes

- Proposal details show the ID, instrument, source, quote currency, status,
  quantity, reference entry, estimated entry/stop/target fills, stop-loss,
  take-profit, relevant UTC times and backend reasons. References and estimates
  are labelled. Decimal strings are preserved and rendered without parsing,
  `double`/`float` conversion or arithmetic.
- A `filled` response displays the actual simulated fill reported by Python,
  including its mode, quantity, price, fee rate, notional, fee and total costs.
  .NET never derives or recalculates those values.
- Only a `pending` proposal has an approval route. Details link to a separate
  confirmation GET that displays the same proposal and terms; a deliberate
  **Approve paper trade** form POST then calls
  `POST /api/v1/paper/proposals/{id}/approve` with no HTTP body.
- Cancellation is a separate explicit POST to
  `POST /api/v1/paper/proposals/{id}/cancel`, also with no HTTP body.
- Viewing, refreshing, navigating back, reconnecting or revisiting a
  confirmation page never mutates a proposal. Terminal statuses have no action
  buttons. Python's stored outcome remains authoritative across tabs and
  duplicate clicks.
- Mutations have no automatic retry. A timeout, transport failure or unreadable
  successful response is uncertain; the first recovery operation is a GET of
  the same proposal ID. If that GET reports missing, a new signal check is
  required before any explicit same-ID retry. Create retries retain the same
  UUID and signal key; no new proposal is silently substituted.
- The UI distinguishes backend 401, 404, 409, 422 and 503 outcomes. Safe stable
  creation-rejection reasons and terminal `rejected` reasons may be shown.
  A 503 is temporary unavailability, not a terminal rejection. Raw backend
  bodies and exception details are never shown.

## Verification expectations

Use only existing xUnit and ASP.NET Core test-host facilities; no new
dependencies, live exchange or database. Tests should cover:

- disabled routes/UI/API behavior and unchanged home, `/signals` and realtime;
- anonymous reads and mutations blocked before backend access; antiforgery on
  login/logout/create/approve/cancel; direct URLs, login/logout and session
  expiry; fixed redirects and no token/account-data exposure through SignalR,
  browser output or the generic backend client;
- typed fake HTTP contract: exact snake_case and full six-field key, preserved
  timestamp precision and decimal strings, 201/200 create, bodyless approve and
  cancel, 401/404/409/422/503 distinctions, terminal reasons and invalid
  responses;
- a fake-host current LONG → pending → separate confirmation → explicit filled
  flow; page visits/refreshes do not approve; cancelled and rejected terminal
  states expose no actions;
- stale/unavailable signals do not create; 503 stays nonterminal; uncertain
  create is reconciled by GET of the same ID, and an explicit retry rechecks the
  signal and reuses the same intent.

After review and explicit diff approval, separately authorize the .NET 10
solution build and xUnit suite. A fake-response smoke check may be recommended
as an additional separately authorized verification. No live exchange, database,
Docker or migration verification is required by this task.

## Configuration and operational limitations

The Python paper API must be enabled and configured independently, including
reviewed risk limits/policy, trusted provider inputs, and the server-to-server
operator token. A paper account must be provisioned outside this UI. The
provided Compose network is internal, but the Compose frontend publishes plain
HTTP for development; Secure-cookie operator access requires HTTPS termination
in front of it, with that proxy listed in `ReverseProxy:TrustedProxies`. Do not enable browser operator access over plain HTTP.
