# TASK-025D1 – Offline orderorkestratie met fake exchange

Status: geïmplementeerd; CI groen, inclusief de PostgreSQL-tests en migratieverificatie.

Onderdeel van [TASK-025](./TASK-025.md). Voert de besluiten B-01 t/m B-14 uit
[TASK-025D0](./TASK-025D0.md) uit, zonder Bitvavo-schrijfadapter, runtime-wiring of API.

## Doel en grenzen

- De workflow plaatst per goedkeuring hoogstens één FOK-limit-entry en per entry hoogstens één
  protective stop. Elke order gaat via precies één aanroep van een `ExchangeOrderWriter`; die
  wordt nooit herhaald.
- Er is geen echte writer. Tests gebruiken uitsluitend een fake writer. 025D2 levert de
  Bitvavo-implementatie.
- Niets roept `LiveExecutionService` aan buiten de tests. API, runtimeconfiguratie en UI horen
  bij 025E en 025F.
- De gate staat dicht: `LIVE_ORDER_SUBMISSION_VERIFIED = False` is een codeconstante. Ook als
  die waar is, zijn alle andere voorwaarden vereist.

## Implementatiecontract

| Onderdeel | Inhoud |
|---|---|
| `live_trading/limits.py` | `Final`-constanten: `LIVE_CAP_EUR=100`, `STOP_NOTIONAL_MARGIN=2`, `RISK_MAX_AGE=5 s`, `MARKET_TERMS_MAX_AGE=60 s`, `APPROVAL_MAX_TTL=120 s`, `PROTECTION_MAX_WINDOW=30 min`, de allowlist {205, 216} bij HTTP 400 en de verificatievlag. |
| `live_trading/models.py` | `OrderStatus.REJECTED`. `LiveApproval` krijgt `approved_by` (mens), `operator_id` (Bitvavo, int64 ≥ 1), `risk_binding_hash`, `risk_evaluated_at`, `max_protect_base` en `protection_deadline`, met validatie van looptijd, deadline en maximum. Nieuw: `LiveOrder.risk_hash` (alleen entries), `LiveMarketTerms` en `ProtectionView`. |
| `live_trading/exchange.py` | `ExchangeOrderWriter` met alleen `place_fok_entry` en `place_protective_stop`. `EntryPlacement` en `StopPlacement` hebben geen groeps-ID. `SubmitResult` heeft de uitkomsten `accepted`, `rejected` en `unknown`; `definitively_rejected` geldt alleen bij HTTP 400 met 205 of 216. |
| `live_trading/rules.py` | Pure controles zonder afronding: tick, decimalen, minima met marge, en een stop die exact gelijk is aan de netto positie (`entry_term_problems`, `stop_term_problems`). |
| `risk/binding.py` | `risk_binding_hash`: SHA-256 over canonieke JSON van de risk-input en de beoordeling. |
| `live_trading/service.py` | `reserve_entry(..., risk_hash, required_cap)` controleert de cap onder de lock. Nieuw: `mark_rejected()`, `recover_submitting()`, `allocation_policy()` en `protection_view()`. De stoproute accepteert ook een terminaal partiële entry, met deadline en maximum. Incidenten en `blocked` blijven onaangeroerd. |
| `live_trading/execution.py` | `LiveExecutionService` met `submit_entry`, `protect_entry` en `recover`, plus de protocollen `ExecutionLedger` en `MarketTermsProvider` en `LiveExecutionConfig` (standaard uit). |
| `live_trading/history_reconciliation.py` | Trade history boekt niet meer (B-09). Een trade van een niet-afgeronde bekende order komt in `unresolved_orders` en wordt door C1 opnieuw gelezen; anders is de scan onvolledig. De orderlijst blijft `REST_ORDER`-fills boeken. |
| `persistence/*` en migratie `0009` | Nieuwe kolommen en checks. `rejected` in de statuscheck. Een partiële unieke index `uq_live_orders_one_protective_stop` garandeert hoogstens één stop per entry. De upgrade stopt als `live_approvals` al rijen bevat. De downgrade stopt bij `rejected`-orders. |

## Flow

**Entry.** De stappen zijn:

1. Gate: verificatievlag, configuratie en `operator_id`.
2. Approval geldig op dit moment, en de opgeslagen policy is exact EUR 100.
3. Actuele marktgegevens (hoogstens 60 s oud) en `entry_term_problems`.
4. Nieuwe risicobeoordeling (hoogstens 5 s oud), die `ELIGIBLE` moet zijn.
5. `reserve_entry` met `risk_hash` en `required_cap`.
6. `mark_submitting`.
7. Eén writer-aanroep.

Een `accepted`-uitkomst start een C1-cyclus. Een definitieve afwijzing leidt tot
`mark_rejected`. Al het andere, inclusief exceptions en annulering, leidt tot `mark_unknown`.

**Stop.** `protection_view` levert de stand. Een stop wordt alleen geplaatst als de positie
bevestigd en settled is, de entry FILLED of terminaal partieel is, de deadline nog niet verstreken
is en `stop_term_problems` leeg is. Daarna volgen `register_protective_stop`, `mark_submitting` en
één writer-aanroep. Een stop die niet exact kan, levert `not_protectable` op met een
`LIVE ALARM`-log en zonder write. Een positie die nog niet klaar is, levert `not_ready` op.

**Recovery.** `recover()` zet bij het opstarten elke `submitting`-order op `unknown`.

## Verfijningen ten opzichte van D0 (B-13)

- De nieuwe beoordeling vereist `amount ≤ assessment.quantity` in plaats van gelijkheid. Een
  kleinere hoeveelheid dan beoordeeld verhoogt het risico niet, en gelijkheid zou bij elke
  tickerbeweging falen.
- De goedgekeurde stop moet ≥ de beoordeelde stop (`signal.stop_loss`) zijn in plaats van eraan
  gelijk. Een hogere stop riskeert nooit meer dan beoordeeld, en de stop kan zo naar boven op
  `tickSize` worden gezet.
- De take-profit wordt niet aan de beoordeling gebonden. Het blijft alleen een melding; er is
  geen take-profitorder.

## Tests

`tests/test_live_execution.py` bevat de pure contracten, de workflow met een fake ledger en fake
writer, en PostgreSQL-tests voor de ledger, de unieke index en de migratie. Daarnaast zijn
`test_live_ledger.py` (beide migraties, nieuwe approvalvelden) en
`test_live_trade_history_reconciliation.py` (B-09) bijgewerkt.

D0-testcases:

| Testcase | Onderwerp | Test |
|---|---|---|
| 1 | Expiry | Preconditiestest |
| 2 | Cap | Bestaande ledgertest plus `required_cap` |
| 3 | Gelijktijdige submits | `test_concurrent_submissions_...` |
| 4 | Crash | `recover_submitting`, en annulering tijdens de send |
| 5 | Afwijzing en unknown | Classificatie en ledgertests |
| 6 | FOK vol en partieel | Stoptests |
| 7 | Settlement | `test_unsettled_fill_...` |
| 8 | Fees en precisie | `test_base_fee_...` en de regeltests |
| 9 | Geen dubbelboeking | C2-tests |
| 10 | Stop onbekend of afgewezen | Stoptests |
| 11 | Take-profit | Writer-protocoltest |
| 12 | Blokkade | Ledgertests |
| 13–16 | Nieuwe besluiten | Allowlist, gate en binding, unieke index, recovery |

## Verificatie

Uitgevoerd met Python 3.14 in `backend/.venv`:

- `ruff format --check .`: geslaagd.
- `ruff check .`: geslaagd.
- `mypy app migrations tests`: geslaagd.
- `pytest`: 1742 geslaagd en 146 overgeslagen. Overgeslagen zijn alle PostgreSQL-tests, omdat
  `TEST_DATABASE_URL` niet is gezet.

De PostgreSQL-tests en de migratieverificatie (`upgrade`, `check`, `downgrade` en opnieuw
`upgrade`) draaien in CI met een wegwerpdatabase en zijn groen. De eerste CI-run faalde op een
dubbel toegepaste naming convention bij `drop_constraint`; dat is hersteld met `op.f()`.
