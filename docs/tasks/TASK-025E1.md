# TASK-025E1 – Live-API: voorstel, goedkeuring per trade, inschakelen, noodstop en vrijgave

Status: geïmplementeerd; nog niet gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt op [TASK-025D1](./TASK-025D1.md) en
[TASK-025D2](./TASK-025D2.md). Deze taak levert de configuratie, de wiring en de operator-API.
De achtergrondworker volgt in 025E2: startup-recovery, C1/C3-reconciliatie en het automatisch
plaatsen van de ene stop na de fill.

De vergrendeling in de code, `LIVE_ORDER_SUBMISSION_VERIFIED`, blijft `False`. Met deze taak kan
dus nog steeds geen order worden verstuurd. Een goedkeuring geeft `409 live_submission_closed`,
nog vóór er een marktgegeven wordt gelezen of de ledger wordt gewijzigd. De gate gaat pas open
met een aparte, gereviewde go-livecommit, nadat 025E2 klaar is en aan de go-livevoorwaarden van
[TASK-025D0](./TASK-025D0.md) is voldaan.

## Configuratie (standaard uit)

| Instelling | Betekenis |
|---|---|
| `LIVE_TRADING_API_ENABLED` | Zet de routes onder `/api/v1/live` aan. Standaard `false`: dan zijn er geen routes en geen providers. |
| `LIVE_TRADING_OPERATOR_TOKEN` | Een apart gegenereerd bearertoken (43–256 tekens, `[A-Za-z0-9_-]`). |
| `LIVE_TRADING_OPERATOR_NAME` | De menselijke operator; wordt `approved_by` op elke goedkeuring. |
| `LIVE_TRADING_OPERATOR_ID` | Het vaste Bitvavo-`operatorId` (1 t/m 2^63−1), dat bij elke order wordt meegestuurd. In 025E2 krijgt C2 dezelfde waarde (B-13). |
| `LIVE_TRADING_RISK_LIMITS` | Een expliciete `RiskLimits` als JSON, zonder defaults. |
| `LIVE_TRADING_TIMEOUT_SECONDS` | De time-out van de providers (hoogstens 30 s). |
| `LIVE_BITVAVO_API_KEY` / `_SECRET` | Een key met alleen lees- en handelsrechten, **nooit** met opnamerechten. |

De validatie eist bij inschakelen alle velden. Het token en beide live-credentials moeten van
elkaar verschillen en van elk ander geheim: de paper-keys, het paper-, realtime- en admintoken en
het databasewachtwoord. Foutmeldingen bevatten geen geheimen.

## Voorstel (`live_proposals`, migratie 0010)

`POST /proposals` met `proposal_id` en `signal_key`. De server leest het opgeslagen signaal, een
actuele marktsnapshot (dezelfde gebonden waarneming als paper, via `observe_market`), de actuele
Bitvavo-marktregels en de ledgercijfers. Daarna voert de server een risicobeoordeling uit.

- **Portfolio voor de risk engine**: `equity` = `day_start_equity` = de vaste cap van EUR 100.
  `available_quote_balance` is de resterende cap. `open_positions` is het aantal niet-gesloten
  posities of reserveringen. `instrument_exposure` is de kostprijs plus de reservering in deze
  markt. Een policy die niet exact EUR 100 is, geeft `503`.
- **Dagverlies** komt uit de ledger-fills. Per positie die vandaag (UTC) is gesloten:
  kostprijs − (stopopbrengst − EUR-fees). Alleen verliezen tellen; winst verrekent niets. Base-fees
  verlagen de verkochte hoeveelheid, niet de opbrengst.
- **Termen** (`build_terms`):
  - de limit is de geschatte entryfill, naar boven afgerond op de `tickSize`;
  - de stop is de signaalstop, naar boven afgerond (dus ≥ de beoordeelde stop);
  - het bedrag is de beoordeelde hoeveelheid, naar beneden afgerond op `quantityDecimals` en op
    de resterende cap min één cent.

  De entry- en stopminima van B-03 en B-04 worden vooraf gecontroleerd. Voldoet een term niet,
  dan wordt er niets opgeslagen en volgt `422 creation_rejected` met redenen.
- **Triggerreferentie**: vast `last_trade` (`STOP_TRIGGER_REFERENCE`), en altijd expliciet in de
  goedkeuring.
- Opgeslagen worden: de signaalsleutel, de exacte termen, de `risk_binding_hash` en het tijdstip
  van de beoordeling die de operator zag, de beoordeling (voor weergave), de status
  (`pending`/`approved`/`cancelled`) en `expires_at` = aanmaak + `PROPOSAL_MAX_AGE` (2 min, een
  codeconstante). Er is één voorstel per signaal (unieke index). Hetzelfde ID met dezelfde sleutel
  is idempotent; elk ander hergebruik geeft `409 proposal_conflict`.
- `proposal_hash` = SHA-256 over canonieke JSON van het ID, de signaalsleutel, de termen
  (genormaliseerde decimalen), de risk binding en het aanmaaktijdstip. Dit wordt de sleutel van de
  goedkeuring.

## Goedkeuring per trade

`POST /proposals/{id}/approve`, zonder body. Achtereenvolgens:

1. de gate in de code en de configuratie (`require_open`);
2. het voorstel is `pending` en nog niet verlopen;
3. een verse snapshot en ledgerportfolio, voor dezelfde markt;
4. een `LiveApproval` uit de opgeslagen termen: `approved_by`, het `operatorId` uit de
   configuratie, de risk binding van het voorstel, `max_protect_base` = bedrag,
   `protection_deadline` = nu + 30 min, en een geldigheid van 30 s (`APPROVAL_VALIDITY`). De
   goedkeuring hoeft alleen de request te overleven.
5. `LiveExecutionService.submit_entry(..., proposal_id=...)`. Die doet de D1-controles: verse
   beoordeling, marktregels, cap en één schrijfactie.

De ledger koppelt het voorstel in **dezelfde transactie** als de reservering. Het voorstel moet
`pending` en niet verlopen zijn en exact overeenkomen met de goedkeuring en de order (markt,
bedrag, limit, kosten, stop, referentie, take-profit, fee, risk binding en hash). Het voorstel
wordt dan `approved` met `entry_id`. Een gelijktijdige annulering of tweede goedkeuring kan dus
nooit een tweede order geven.

## Inschakelen en noodstop

- `POST /arm`: legt bij de eerste keer de policy EUR 100 vast. Een andere policy wordt geweigerd.
  Daarna gelden de bestaande ledgerregels: geen open incidenten, geen vastgehouden reserveringen en
  geen posities in onderzoek.
- `POST /disable` (**noodstop**): geen nieuwe entries meer. Er wordt niets geannuleerd of verkocht,
  en de stop van een open positie blijft staan. Staan er incidenten open, dan blijft de status
  `blocked`.
- `GET /state`: de status, de blokkaderedenen, de cap en `submission_open`.

## Incidenten en handmatige vrijgave (B-08)

- `GET /incidents?open_only=true|false`: opgeloste incidenten blijven bewaard.
- `POST /incidents/{id}/resolve` met een verplichte `reason`. Een oplossing zet de handel nooit
  vanzelf aan.
- `POST /orders/{id}/release-unknown` met een verplichte `reason`. Dit kan alleen voor een
  `unknown`-order zonder exchange-identiteit, exchangestatus of fills. De order wordt `released`
  (een nieuwe terminale status). De `unknown_submit`-incidenten van die order worden opgelost met
  de reden en blijven bewaard. Andere incidenten en de blokkade blijven staan.
  - Een vrijgegeven entry geeft haar reservering vrij.
  - Een vrijgegeven stop laat de positie onbeschermd. `PROTECTION` blijft dan open en er komt nooit
    een tweede stop.
  - Meldt Bitvavo later toch die order, dan volgt `ORDER_CONFLICT`.

### Runbook: `unknown`-order (go-livevoorwaarde 3, deel E1)

1. Controleer in Bitvavo de orderhistorie op `clientOrderId` en `operatorId`, én het saldo.
2. Bestaat de order wel, release dan niet. Wacht op de reconciliatie (025E2), of los het incident
   op na handmatige controle.
3. Bestaat de order aantoonbaar niet, roep dan `release-unknown` aan met een reden die de
   controle beschrijft (wat er is gecontroleerd en wanneer).
4. Los de overige incidenten op en schakel daarna pas opnieuw in met `POST /arm`.

## API-grens

- Alle routes vallen onder `/api/v1/live` en vereisen het live-token. De middleware authenticeert
  vóór de routing, ook bij onbekende paden (`401`, `WWW-Authenticate: Bearer`). Het paper-token
  geeft geen toegang.
- Elk antwoord heeft `Cache-Control: no-store`. Een onverwachte fout geeft een kale `500` zonder
  details.
- Stabiele codes:

  | Status | Codes |
  |---|---|
  | `404` | `not_found` |
  | `409` | `proposal_conflict`, `proposal_not_pending`, `proposal_expired`, `live_submission_closed`, `live_refused` |
  | `422` | `creation_rejected`, validatiefouten |
  | `503` | `market_inputs_unavailable` |

## Wijzigingen

- `live_trading/proposals.py` (nieuw): `LiveProposal`, `ProposalTerms`, `build_terms` en
  `proposal_hash`.
- `live_trading/gateway.py` (nieuw): `LiveGateway`, met het `OperatorLedger`-protocol.
- `live_trading/runtime.py` (nieuw): wiring van de ledger, de Bitvavo-writer, de marktregels, de
  inputs en de risk engine.
- `api/v1/live.py` (nieuw), en wiring en middleware in `application.py`.
- `service.py`:
  - nieuw: `state`, `incidents`, `create_proposal`, `proposal`, `cancel_proposal`, `portfolio`,
    `daily_loss` en `release_unknown`;
  - `reserve_entry(proposal_id=...)`.
- `execution.py`: `LiveSubmissionClosedError`, de publieke `require_open()` en `proposal_id`.
- `rules.py`: `entry_problems` (termen zonder goedkeuring); `entry_term_problems` delegeert
  daarnaartoe.
- `paper_trading/gateway.py`: `observe_market` is ongewijzigd in gedrag en uit de paper-gateway
  gehaald, zodat live hem kan hergebruiken.
- `models.py`: `OrderStatus.RELEASED` en `LivePortfolio`. `limits.py`: `PROPOSAL_MAX_AGE`.
- Migratie `0010_live_operator.py`: de tabel `live_proposals` en de status `released`. De
  downgrade weigert als er vrijgegeven orders bestaan.
- `.env.example`: de live-instellingen, standaard uit. `docker-compose.yml` is bewust niet
  aangepast. Een lege waarde zoals `${X:-}` is ongeldig voor numerieke en JSON-velden. Dat geldt
  nu al voor de paper-velden en is een apart punt.

## Tests

- `tests/test_live_operator.py` (offline, 66 tests):
  - termberekening en afronding;
  - gesloten falen;
  - de proposal-hash;
  - de gateway met een in-memory ledger: binding van de goedkeuring, gesloten gate zonder reads,
    verlopen en geannuleerde voorstellen, inschakelen en noodstop;
  - de HTTP-grens: token op elk pad, `no-store`, foutcodes en geen lekken;
  - de configuratie.
- `tests/test_live_operator_ledger.py` (PostgreSQL, alleen met `TEST_DATABASE_URL`):
  - één voorstel per ID en signaal;
  - atomaire koppeling bij reservering, en weigering bij elke afwijking, verloop of annulering;
  - end-to-end goedkeuring via de gateway met de echte ledger en een fake writer: precies één
    POST;
  - portfolio en dagverlies, waarbij winst nooit verrekent;
  - handmatige vrijgave van een entry en van een stop;
  - de downgrade-weigering.

## Verificatie

Uitgevoerd met Python 3.14 in `backend/.venv`: `ruff format --check .`, `ruff check .` en
`mypy app migrations tests` zijn geslaagd. `pytest`: 1877 geslaagd en 162 overgeslagen. De PostgreSQL-tests
worden lokaal overgeslagen zonder `TEST_DATABASE_URL` en draaien in CI. De DDL van migratie 0010
is offline vergeleken met het model en is identiek.

## Nog open

- **025E2**:
  - startup-recovery (`recover()`) en een periodieke C1/C3-reconciliatie;
  - het automatisch plaatsen van de ene stop (`protect_entry`) zodra de entry bevestigd en settled
    is;
  - een alarm bij het verstrijken van de deadline;
  - C2 met hetzelfde `operatorId`.
- **Go-live** (aparte commit): de gate openen nadat de go-livevoorwaarden van D0 zijn vervuld.
  Tot dan heeft een goedkeuring geen effect op de exchange.
