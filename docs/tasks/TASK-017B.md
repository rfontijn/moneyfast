# TASK-017B - Persistente paper-administratie

Status: afgerond en gecommit. Implementatie, review, diffakkoord, verificatie en commit zijn
afzonderlijke fasen. TASK-017 als geheel is afgerond en gecommit.

## Doel en grenzen
Een persistente paper-administratie rond de pure 017A-kern: een paper-account per
quotevaluta, opgeslagen voorstellen en open paper-posities. De database is de enige bron
van waarheid. De service laadt voorstel, account en posities zelf en accepteert nooit een
voorstel of portefeuillesnapshot van de caller. Replay van oude voorstelkopieën is daarmee
uitgesloten.

De uitvoering is altijd paper. Er is geen echte order, live modus, API, frontend, klok,
scannerkoppeling of configuratie via env. Posities sluiten en PnL vallen buiten deze taak
(TASK-017D). Er worden geen functionele dependencies toegevoegd. Bestaande signal-,
market-, risk- en 017A-contracten blijven ongewijzigd.

Uitzondering: `backend/pyproject.toml` begrenst de transitieve dependency
`opentelemetry-api` op `<1.46`. Een schone installatie kreeg 1.46.0, waarmee 86
API-tests faalden met `TypeError: get_logger() takes 1 positional argument` vanuit de
FastAPI-telemetrie. Met 1.45.3 slaagde de volledige niet-live suite. Dit is alleen een
compatibiliteitsgrens; de backend gebruikt OpenTelemetry niet zelf. Verwijder de grens
zodra FastAPI en OpenTelemetry weer compatibel zijn.

## Bestanden
- `backend/app/paper_trading/ledger.py`: pure modellen `PaperAccount` en `PaperPosition`,
  `position_from_proposal`, `day_start` en `portfolio_snapshot`.
- `backend/app/paper_trading/calculations.py`: gedeelde exacte Decimal-context en
  `stop_value`; `entry_amounts` gedraagt zich ongewijzigd.
- `backend/app/paper_trading/service.py`: `PaperTradingService` met transacties en locks.
  Deze module wordt expliciet geïmporteerd; het package exporteert alleen pure code.
- `backend/app/infrastructure/persistence/paper_records.py` en `paper_repository.py`:
  tabellen en repository. De repository flusht maar commit nooit.
- `backend/migrations/versions/0003_create_paper_trading_tables.py`: migratie.
- `backend/tests/test_paper_trading_service.py`: offline ledgertests en PostgreSQL-tests.
- `backend/pyproject.toml`: alleen de compatibiliteitsgrens `opentelemetry-api<1.46`.
- Dit taakdocument, README en ROADMAP.

## Tabellen
Alle bedragen gebruiken `NUMERIC` zonder vaste precisie of schaal in plaats van de
standaard `NUMERIC(38,18)`, zodat PostgreSQL elke exacte Decimal zonder afronding bewaart.
Tijden zijn `timestamptz` in UTC.

- `paper_accounts`: primaire sleutel `quote_asset`, `initial_cash > 0`, `cash >= 0` en
  `opened_at`. Eén account per quotevaluta.
- `paper_proposals`: primaire sleutel `proposal_id`; foreign keys naar het account en het
  instrument; `source`, `status` (pending, filled, cancelled, rejected), `created_at`,
  `updated_at >= created_at` en `snapshot` (JSONB). Het snapshot bevat de volledige
  gevalideerde `PaperProposal`; Decimals staan erin als JSON-strings, nooit als floats.
- `paper_positions`: primaire sleutel en foreign key `proposal_id`, zodat één fill
  hoogstens één positie oplevert; foreign keys naar account en instrument; fillgegevens,
  `stop_fill` en `stop_value`. CHECK-constraints dwingen exact af:
  `notional = quantity * entry_price`, `fee = notional * fee_rate`,
  `total_cost = notional + fee` en `stop_value = quantity * stop_fill * (1 - fee_rate)`.
  NUMERIC-rekenkunde in PostgreSQL is exact, dus zonder tolerantie.

Bij het laden wordt het snapshot volledig opnieuw gevalideerd, inclusief de concrete,
geregistreerde strategieconfiguratie. De kolommen moeten met het snapshot overeenkomen;
anders volgt `PaperLedgerError`.

## Service
`PaperTradingService(session_factory)`; iedere wijziging gebruikt één transactie.

- `open_account(quote_asset, initial_cash, opened_at)`: idempotent. Hetzelfde verzoek geeft
  het bestaande account in de huidige toestand terug; een afwijkend beginsaldo of
  openingstijdstip geeft `PaperConflictError`.
- `create_proposal(proposal_id, market, limits, policy) -> PaperCreationResult`:
  `market` is een `PaperMarketSnapshot` met signal, instrument, ticker, rules, fees en
  `evaluated_at`, maar zonder portefeuille. De service vergrendelt het account, bouwt de
  portefeuille uit de database en roept de 017A-kern aan. Een afgewezen aanmaak wordt
  niet opgeslagen en geeft alleen reasons terug. Een geschikt voorstel wordt pending
  opgeslagen.
- `approve_proposal(proposal_id, market) -> PaperProposal`: vergrendelt account en
  voorstel, beoordeelt opnieuw tegen de actuele database-portefeuille en slaat de terminale
  toestand op. Bij filled worden in dezelfde transactie de positie aangemaakt en
  `cash = cash - total_cost` exact afgeboekt. Een negatief resultaat is een
  `PaperLedgerError`. Een afgewezen goedkeuring wordt ook opgeslagen.
- `cancel_proposal(proposal_id, cancelled_at) -> PaperProposal`: slaat cancelled op.
- `get_account`, `get_proposal` en `list_positions`: alleen-lezen.

Een onbekend account of voorstel geeft `PaperAccountNotFoundError` of
`PaperProposalNotFoundError`.

## Vergrendeling en gelijktijdigheid
Locks worden altijd in vaste volgorde genomen: eerst de account-rij, dan de voorstel-rij
(`SELECT ... FOR UPDATE`). De quotevaluta van een voorstel verandert nooit en wordt
daarom vóór de locks zonder lock gelezen. Daarna volgen herbeoordeling, fill, positie en
cash-afboeking. Omdat alle mutaties van één account via de account-lock lopen, is een
saldoreservering voor pending voorstellen niet nodig. Een tweede goedkeuring ziet de
eerdere fill in de portefeuille.

Omdat de 017A-kern bij goedkeuring identieke financiële voorwaarden eist, krijgt een
pending voorstel `financial_terms_changed` als de portefeuille sinds de aanmaak is
veranderd (bijvoorbeeld door een andere fill). Dat is bewust conservatief; een nieuw
voorstel is dan nodig.

## Idempotentie
- Een bestaand `proposal_id` met hetzelfde verzoek (marktsnapshot, limits en policy) geeft
  het opgeslagen voorstel in zijn huidige toestand terug met `created = False`. Een
  afwijkend verzoek geeft `PaperConflictError`.
- De insert behandelt een gelijktijdige botsing op `proposal_id` als idempotentieconflict,
  ook als de verzoeken verschillende quotevaluta en dus verschillende account-locks hebben:
  hetzelfde verzoek geeft het opgeslagen voorstel terug; een afwijkend verzoek geeft
  `PaperConflictError`, nooit een ruwe unieke-sleutel-fout.
- Een tweede goedkeuring of annulering van een afgehandeld voorstel geeft de opgeslagen
  toestand terug, zonder nieuwe fill, positie of afboeking.
- De repository finaliseert alleen een opgeslagen pending voorstel
  (`UPDATE ... WHERE status = 'pending'`); anders volgt `PaperLedgerError`.

## Conservatieve waardering
`portfolio_snapshot(account, positions, instrument_id, evaluated_at)` leidt de
`PortfolioRiskSnapshot` af uit opgeslagen gegevens:

- `stop_value` per positie = quantity × geschatte stop-fill × (1 − takerfee). De stop-fill
  komt uit de risk-assessment van het voorstel en bevat de gemodelleerde spread en slippage.
- equity = cash + Σ stop_value van alle open posities.
- dagstart = 00:00 UTC van de dag van `evaluated_at`. Een fill op precies 00:00 telt als
  vandaag.
- dagstart-equity = beginsaldo als het account op of na de dagstart is geopend; anders
  beginsaldo − Σ total_cost + Σ stop_value over fills vóór de dagstart.
- dagelijks verlies = max(0, dagstart-equity − equity).
- exposure = Σ total_cost van de posities in het doelinstrument.
- open posities = aantal posities; beschikbare quote-balance = cash.

Een nieuwe fill verlaagt equity direct met het volledige geschatte verlies tot de stop,
inclusief fee, en telt dus meteen mee tegen de daglimiet, ook al is dat verlies niet
gerealiseerd. Bij een limiet van 1% risico per trade en 5% maximaal dagverlies passen
daardoor ruwweg vijf fills per dag; het precieze aantal hangt ook af van actuele equity,
fees en eerder verlies.

Alle bedragen worden exact berekend in een lokale Decimal-context die afronding als fout
behandelt. `PaperLedgerError` volgt als cash niet gelijk is aan beginsaldo − Σ total_cost,
als een positie bij een andere quotevaluta hoort of als (dagstart-)equity niet positief is.
`ValueError` volgt als `evaluated_at` vóór de accountopening of vóór een opgeslagen fill ligt.

Er is geen marktwaardering. Koersgaten voorbij de stop worden niet gemodelleerd; het
werkelijke verlies kan groter zijn.

## Acceptatie en aanbevolen verificatie
Offline tests dekken exacte stopwaardering, positievalidatie, `position_from_proposal`,
equity, dagelijks verlies rond 00:00 UTC, exposure per instrument, ledgerinconsistentie,
chronologie en niet-positieve equity.

PostgreSQL-tests (alleen met `TEST_DATABASE_URL`, anders overgeslagen) dekken exacte
NUMERIC-opslag, idempotente accountopening en aanmaak met conflicten, niet-opgeslagen
afwijzingen, atomaire fill met positie en afboeking, terminale toestanden zonder dubbele
fill, opgeslagen afwijzing en annulering, onbekende ID's, portefeuille uit de database,
gelijktijdige goedkeuringen en de CHECK-constraints.

De aanbevolen afzonderlijke verificatie is Ruff format --check, Ruff check, mypy, gerichte
pytest voor `test_paper_trading_service.py` met een door de gebruiker ingerichte
PostgreSQL-testdatabase, de volledige suite en een migratiecontrole
(`alembic upgrade head` en `alembic check`) op een testdatabase. Voer niets uit tijdens
implementatie; verificatie vereist afgeronde review, diffakkoord en exacte autorisatie.

## Beperkingen
- Geen posities sluiten, geen PnL, geen automatische stop of target (TASK-017D). Tot
  dan lopen het aantal open posities en de exposure alleen op.
- Geen marktwaardering en geen modellering van koersgaten.
- Eén account per quotevaluta; geen stortingen, opnames of correcties.
- Geen API, authenticatie of gebruikersidentiteit (TASK-017C). De service is geen
  autorisatiegrens.
- De caller blijft verantwoordelijk voor betrouwbare markt-, regel- en accountfeegegevens.
  De Bitvavo-regelintegratie levert geen accountfees; zonder accountfee wordt afgewezen.
