# TASK-025E2 – Live-worker: recovery, reconciliatie en de ene stop na de fill

Status: geïmplementeerd; nog niet gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt op [TASK-025E1](./TASK-025E1.md). De
vergrendeling in de code, `LIVE_ORDER_SUBMISSION_VERIFIED`, blijft `False`. Zolang die dicht is,
verstuurt de worker niets. Hij leest en reconcilieert alleen. Het openen van de gate is een
aparte go-livecommit.

## Gedrag

De worker (`live_trading/worker.py`) draait zodra `LIVE_TRADING_API_ENABLED=true` is, los van de
handelsstatus en buiten de runtime-controller. De bescherming van een open positie mag niet te
pauzeren zijn. De noodstop (`POST /disable`) stopt alleen nieuwe entries.

1. **Opstarten (B-08).** Vóór het eerste request zet `recover()` elke order die nog op
   `submitting` staat op `unknown`. Dat geeft een incident, een blokkade en een vastgehouden
   reservering. Er volgt een `LIVE ALARM` in de log. Er wordt niets opnieuw verstuurd.
2. **Eén C1-cyclus tegelijk.** De bestaande `ReconciliationTrigger` voert Get order-cycli uit en
   voegt gelijktijdige verzoeken samen. Deze bronnen vragen een cyclus aan:

   | Bron | Wanneer |
   |---|---|
   | Accountstream (C3) | Bij elke (her)abonnering en elk accountbericht |
   | Poll | Elke 10 s (`POLL_INTERVAL_SECONDS`) |
   | Submit | Na elke goedkeuring (gateway) en elke stoppoging (worker) |
   | C2 | Als de historiescan orders vindt die Get order nog moet koppelen of bevestigen |

   Valt de accountstream definitief uit, bijvoorbeeld door een geweigerde authenticatie, dan volgt
   een `LIVE ALARM` en gaat het pollen door.
3. **Bescherming na elke cyclus (B-14).** De ledger levert elke entry met een positieve, niet
   gesloten positie die nog nooit een stop had (`entries_needing_protection`). Voor elk daarvan
   roept de worker `protect_entry` aan. De execution service beslist of de stop nu mag: alles
   settled, totalen bevestigd, vóór de deadline en exact representeerbaar.

   | Uitkomst | Gevolg |
   |---|---|
   | `not_ready` | De volgende cyclus probeert het opnieuw. |
   | `submitted`, `rejected` of `unknown` | Er volgt meteen een C1-cyclus ter bevestiging. Een tweede stop is uitgesloten door de ledger en de unieke index. |
   | `not_protectable` (deadline verstreken of minima en precisie niet haalbaar) | Eén `LIVE ALARM` per proces. Daarna geen nieuwe poging: handmatige beoordeling. |
   | Weigering (`LiveExecutionError` of `LiveLedgerError`) | Gelogd. De ronde gaat door met de volgende entry. |

   Een mislukte C1-cyclus slaat de beschermingsronde niet over. Bij afsluiten (cancel) start er
   geen nieuwe ronde.
4. **C2 (B-10).** Elke 15 min worden de orderlijst en de tradehistorie van de afgelopen 24 uur
   gescand, voor de geconfigureerde markten en met hetzelfde `operatorId`. Dit is best-effort
   discovery. Onbekende eigen orders of conflicten geven een incident (bestaand gedrag) en een
   `LIVE ALARM`.

## Configuratie

- Nieuw: `LIVE_TRADING_MARKETS`, een kommagescheiden lijst van hoogstens 10 EUR-markten, verplicht
  bij inschakelen. De accountstream en C2 bewaken precies deze markten.
- Een voorstel voor een andere markt wordt geweigerd met `market_not_enabled`, nog vóór er iets
  van de exchange wordt gelezen. Een goedkeuring voor een markt die niet meer in de lijst staat,
  geeft `409 market_not_enabled`.
- Voor C1, C2 en de accountstream wordt de live-key gebruikt. Die heeft lees- en handelsrechten
  nodig, en nooit opnamerechten.

## Wijzigingen

- `live_trading/worker.py` (nieuw): `LiveWorker`.
- `live_trading/runtime.py`: `create_live_runtime` levert `LiveRuntime` (gateway en worker). De
  reader, de reconciler, de historiescanner en de accountstream worden hier aangemaakt. De
  gateway meldt elke submit aan de worker.
- `application.py`: de worker start na de runtime-controller en vóór het eerste request, en stopt
  vóór de database.
- `service.py` en `live_repository.py`: `entries_needing_protection`.
- `gateway.py`: de allowlist met markten en `on_submission`.
- `reconciliation_trigger.py`: de redenen `poll`, `submission` en `history`.
- `config.py`, `.env.example` en `docker-compose.yml`: `LIVE_TRADING_MARKETS`.

## Tests

- `tests/test_live_worker.py` (offline, alleen fakes):
  - recovery eerst, met alarm;
  - gesloten gate zonder beschermingsronde;
  - elke uitkomst van de beschermingsronde, waarbij een onbeschermbare positie niet opnieuw
    wordt geprobeerd;
  - bescherming ook na een mislukte cyclus, maar niet bij een cancel;
  - de submitmelding;
  - de accountstream en zijn uitval;
  - de C2-lookback en -fouten;
  - stoppen.
- `tests/test_live_operator.py`: de allowlist met markten zonder exchange-reads, de submitmelding
  en de configuratie.
- `tests/test_live_worker_ledger.py` (PostgreSQL, alleen met `TEST_DATABASE_URL`):
  - de beschermingsquery;
  - precies één stop voor de gevulde entry via de echte ledger en een fake writer;
  - geen stop bij een gesloten gate;
  - na de deadline één alarm en geen order.

## Verificatie

Uitgevoerd met Python 3.14 in `backend/.venv`: `ruff format --check .`, `ruff check .` en
`mypy app migrations tests` zijn geslaagd. `pytest`: 1895 geslaagd en 166 overgeslagen. De
PostgreSQL-tests worden lokaal overgeslagen zonder `TEST_DATABASE_URL` en draaien in CI.

## Nog open vóór go-live

- De go-livevoorwaarden van [TASK-025D0](./TASK-025D0.md): de schriftelijke vragen aan Bitvavo,
  begeleide eerste trades met de minimale ordergrootte, en het runbook voor `PROTECTION` en de
  deadline-alarmen (025F).
- Het alarm gaat nu alleen naar de log. Een melding aan de operator (scherm of push) hoort bij
  025F.
- Daarna een aparte, gereviewde commit die `LIVE_ORDER_SUBMISSION_VERIFIED` op `True` zet.
