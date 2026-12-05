# TASK-017D - Paper-posities sluiten en PnL

Status: afgerond en gecommit. Implementatie, review, diffakkoord, verificatie en commit zijn
afzonderlijke fasen. TASK-017 als geheel is afgerond en gecommit.

## Doel en grenzen
Een open LONG paper-positie wordt expliciet, volledig en handmatig gesloten met één
gesimuleerde SELL-fill. De netto-opbrengst wordt atomair bijgeschreven en de
gerealiseerde PnL opgeslagen.

De database blijft de enige bron van waarheid: de service laadt account, voorstel en
positie zelf. Een caller levert nooit een positie, portefeuille, entrykosten of PnL aan.

Alles blijft paper: geen echte orders, live modus, API, frontend, authenticatie, klok,
scannerkoppeling, netwerk of background jobs. Er komen geen dependencies bij.

De bestaande signal-, market-, risk- en 017A-voorstelcontracten blijven ongewijzigd. De
017B-administratie (account, positie, waardering) wordt wel uitgebreid.

Automatisch sluiten bij stop-loss of take-profit valt buiten scope. Daarvoor zijn een
betrouwbare prijsstroom, een tijdbron en triggerbewaking nodig (017C of later). Stop en
target zijn geen gegarandeerde uitvoeringsprijzen, dus een handmatige sluitprijs mag
voorbij de stop of het target liggen.

## Sluitingscontract
`PaperTradingService.close_position(proposal_id, request) -> PaperCloseResult`

De proposal_id van de entry identificeert de positie (de bestaande primaire sleutel van
paper_positions).

PaperCloseRequest (strict, frozen, DomainModel):
- close_id: UUID van de caller, voor idempotentie;
- evaluated_at: UTC-tijd van de sluiting, door de caller aangeleverd;
- reference_price: positieve Decimal, de SELL-referentie (bid) van de caller;
- price_observed_at: UTC-tijd waarop de prijs is waargenomen;
- instrument: Instrument;
- trading_rules: TradingRules;
- fee_rates: FeeRates;
- policy: PaperClosePolicy.

PaperClosePolicy (strict, frozen, zonder defaults):
- max_price_age_seconds: positief geheel getal;
- max_rules_age_seconds: positief geheel getal;
- max_fee_age_seconds: positief geheel getal;
- slippage_fraction: Decimal in [0, 1), geen float, NaN of oneindig.

PaperCloseResult:
- position: PaperPosition | None
- reasons: tuple[str, ...]
- created: bool

Een resultaat heeft óf een gesloten positie zonder reasons, óf niet-lege reasons zonder
positie. created=True alleen bij een nieuw opgeslagen sluiting, created=False bij een
idempotente herhaling. Een afwijzing wijzigt niets en reserveert geen close_id.

Het aanroepen van close_position is de expliciete handeling. Het is geen bewijs van
gebruikersidentiteit of autorisatie; dat volgt in 017C.

## Validatie en replaybescherming
Een contractmismatch geeft ValueError en geen reason. Dat geldt als instrument.id,
trading_rules.instrument_id, trading_rules.source, fee_rates.source of de quotevaluta
niet bij de opgeslagen positie passen, of als het instrument geen CRYPTO_SPOT is.

Zakelijke afwijzingen (reasons, geen mutatie), gecontroleerd in deze volgorde:
1. instrument_inactive
2. market_not_open (trading_rules.market_status is niet OPEN)
3. rule_missing:<veld>, voor price_step, quantity_step, minimum_base_quantity en
   minimum_quote_notional
4. taker_fee_missing
5. fee_origin_not_account. Alleen een takerfee met accountherkomst telt. Er is geen
   fallback naar de entryfee, het gepubliceerde tarief, een schatting of een
   gefingeerde nulfee.
6. timestamp_future:price|rules|fees en data_stale:price|rules|fees. De leeftijd is
   evaluated_at minus de waarnemingstijd, exact in microseconden zonder float. Precies
   op de limiet is toegestaan, groter wordt afgewezen.
7. price_before_entry: price_observed_at < position.filled_at
8. price_not_newer: price_observed_at <= de laatst geaccepteerde sluitprijswaarneming,
   max(price_observed_at), van de gesloten posities met hetzelfde quote_asset,
   instrument_id en dezelfde source. Bepaald onder de account-lock.
9. quantity_not_on_step: round_quantity_down(quantity, rules) != quantity
10. minimum_base_quantity en minimum_quote_notional, gecontroleerd op
    quantity × exit_price (na slippage, vóór fee)
11. step_rounding_not_supported (InvalidTradingValueError) en arithmetic_not_supported
    (DecimalException)

Chronologie: evaluated_at < account.last_activity_at geeft ValueError. Dat geldt ook
voor price_observed_at > evaluated_at? Nee: dat is reden 6 (timestamp_future:price).

Het nieuwe accountveld last_activity_at loopt nooit terug. Elke opgeslagen mutatie
(aanmaak, goedkeuring, annulering en sluiting van een voorstel) vereist een
handelingstijd die >= last_activity_at is, en zet het veld op die tijd. Een te vroege
tijd geeft ValueError. Idempotente herhalingen en niet-opgeslagen afwijzingen laten het
veld ongewijzigd. Dit geldt ook voor de bestaande 017B-routes create, approve en cancel.

Beperking: dit voorkomt het opnieuw gebruiken van oude waarnemingen, dubbele boekingen en
het terugdraaien van de administratietijd. Het bewijst niet dat een prijs echt actueel
of echt is; een caller kan prijs en tijd verzinnen. Betrouwbare bronnen en een tijdbron
aan serverzijde volgen in 017C. Sluit deze service vóór 017C niet aan op een
onbetrouwbare caller.

## Gesimuleerde exit en precisie
Altijd de volledige opgeslagen quantity. Nooit stil verkleinen en geen dust afboeken.

    rounded_price  = round_price(reference_price, rules, RoundingDirection.DOWN)
    exit_price     = rounded_price × (1 − slippage_fraction)
    exit_notional  = quantity × exit_price
    exit_fee       = exit_notional × exit_fee_rate      (exit_fee_rate = account takerfee)
    net_proceeds   = exit_notional − exit_fee
    realized_pnl   = net_proceeds − total_cost           (total_cost = opgeslagen entrykosten)

De referentie is al een bid, dus er wordt geen extra spread afgetrokken. Slippage is een
expliciete simulatieaanname. exit_price hoeft na slippage geen veelvoud van de prijsstap
te zijn; dat sluit aan bij de entry in 017A.

Alle berekeningen gebruiken de bestaande exact_context() uit calculations.py: precisie
512, ROUND_HALF_EVEN, traps op Inexact, InvalidOperation, DivisionByZero, Overflow en
Underflow. Afronden gebeurt alleen via round_price(DOWN).
- Geen floats, geen afronding op centen, geen afronding naar NUMERIC(38,18).
- De globale Decimal-context blijft ongewijzigd.
- Voeg in calculations.py exit_amounts(quantity, exit_price, fee_rate, total_cost) toe;
  die geeft (exit_notional, exit_fee, net_proceeds, realized_pnl) terug of geeft een
  fout.

Een bekende accountfee van 0 is toegestaan, en ook 1 (netto-opbrengst 0), conform
FeeRate. Een gesimuleerde fill bewijst geen liquiditeit, uitvoerbaarheid of echte
uitvoering.

De RiskEngine van de entry is geen toelatingseis voor een exit. Een bereikt dagverlies,
het maximum aantal posities of een niet-positieve equity blokkeert het afbouwen van
risico niet. De sluiting roept portfolio_snapshot en RiskEngine niet aan. Wel
gecontroleerd worden de cash-invariant (zie hieronder) en de exitvalidatie.

## Gerealiseerde PnL en cash
- Per positie: realized_pnl = net_proceeds − total_cost, inclusief entry- en exitfee.
- Per account: Σ realized_pnl over de gesloten posities, alleen-lezen afgeleid via
  get_account_summary(quote_asset) -> PaperAccountSummary (account, open_positions,
  closed_positions, realized_pnl). Er wordt geen apart PnL-totaal opgeslagen.
- Bij het sluiten, in dezelfde transactie: cash = cash + net_proceeds.
- Cash-invariant, gecontroleerd vóór elke mutatie en in portfolio_snapshot; bij afwijking
  PaperLedgerError:
  cash = initial_cash − Σ total_cost (alle posities) + Σ net_proceeds (gesloten posities)
- Het entryvoorstel blijft filled. Opnieuw goedkeuren heropent niets: een voorstel dat
  niet pending is, wordt al ongewijzigd teruggegeven.

## Dagverlies en stopwaardering
De betekenis uit 017B blijft gelijk: daily_loss = max(0, B(s) − E(t)). Gerealiseerd
verlies wordt niet apart bijgeteld. Bij een sluiting vervalt de stop_value van de
positie en komt net_proceeds in cash; het verschil met de stopvoorziening telt dus
precies één keer mee.

Bij evaluatietijd t, met s = 00:00 UTC van de dag van t:

    open(t)        = posities met status open
                     (alle opgeslagen sluitingen hebben closed_at <= t, gegarandeerd
                      door de monotone last_activity_at)
    E(t)           = cash + Σ stop_value van open(t)
    B(s)           = initial_cash                                als opened_at >= s
                   = initial_cash
                     − Σ total_cost   van posities met filled_at < s
                     + Σ net_proceeds van posities met closed_at < s
                     + Σ stop_value   van posities met filled_at < s
                                      en niet (closed_at < s)     anders
    daily_loss     = max(0, B(s) − E(t))
    exposure       = Σ total_cost van open posities in het doelinstrument
    open_positions = aantal open posities
    available_quote_balance = cash

Activiteit precies om 00:00 telt bij de nieuwe dag. portfolio_snapshot krijgt alle
posities, open én gesloten. De bestaande fouten blijven:
- cash-invariant;
- een positie met een andere quotevaluta: PaperLedgerError;
- evaluated_at vóór opened_at, vóór een filled_at of vóór een closed_at: ValueError;
- niet-positieve equity of dagstart-equity bij een entry-assessment: PaperLedgerError.

Voorbeeld (moet als test bestaan): initial_cash 1000, entry total_cost 100, stop_value
90, dus E = 990. Sluiten met net_proceeds 80 geeft cash 980, E = 980 en realized_pnl
−20.
- Entry vandaag: B = 1000, dagverlies 20 (niet 30).
- Entry gisteren: B = 990, dagverlies 10.

Gevolg: winst en vrijvallende stopvoorzieningen verlagen het netto-dagverlies. Een
sluiting onder de stop (gap of slippage) verhoogt het dagverlies boven de oorspronkelijke
voorziening. Er is geen aparte bruto-verlieslimiet.

## Domeinmodellen
PaperPosition krijgt:
- status: PaperPositionStatus (open, closed);
- close_id, closed_at, price_observed_at, exit_price, exit_fee_rate, exit_notional,
  exit_fee, net_proceeds en realized_pnl (allemaal Optional);
- close_request: PaperCloseRequest | None.

Validatie:
- open betekent alle sluitvelden None; closed betekent alle sluitvelden gevuld;
- filled_at <= price_observed_at <= closed_at;
- de bedragen kloppen exact met exit_amounts;
- de velden van close_request kloppen met de kolommen (close_id, closed_at =
  evaluated_at, price_observed_at, exit_fee_rate = takerfee).
realized_pnl mag negatief, nul of positief zijn.

position_from_proposal geeft een open positie (ongewijzigd gedrag). Een pure functie
close_position(position, request, last_observed, last_activity_at) -> PaperCloseOutcome
(positie of reasons) staat in closing.py en raakt geen database.

PaperAccount krijgt last_activity_at (UtcDatetime, >= opened_at). open_account zet dat
veld op opened_at.

## Persistentie (migratie 0004, down_revision 0003)
Er komt geen nieuwe tabel: een volledige sluiting hoort 1-op-1 bij één positierij. Alle
nieuwe bedragen zijn NUMERIC zonder precisie of schaal (exact_amount()). Tijden zijn
timestamptz. Constraint-namen volgen de bestaande naamgevingsconventie.

paper_accounts:
- last_activity_at timestamptz NOT NULL
- CHECK last_activity_at >= opened_at

paper_positions:
- status varchar(16) NOT NULL, CHECK status IN ('open', 'closed')
- close_id uuid NULL, UNIQUE
- closed_at timestamptz NULL, price_observed_at timestamptz NULL
- exit_price, exit_fee_rate, exit_notional, exit_fee, net_proceeds en realized_pnl:
  NUMERIC NULL
- close_snapshot JSONB NULL: het volledige geaccepteerde PaperCloseRequest, met Decimals
  als JSON-strings
- index op (quote_asset, instrument_id, source, price_observed_at) voor de
  watermark-query

CHECK-constraints op paper_positions:
- status_fields: (status = 'open' en alle sluitkolommen inclusief close_snapshot NULL)
  OF (status = 'closed' en alle sluitkolommen NOT NULL)
- close_chronology: filled_at <= price_observed_at AND price_observed_at <= closed_at
- exit_values: exit_price > 0 AND exit_fee_rate >= 0 AND exit_fee_rate <= 1
- exit_amounts:
  exit_notional = quantity * exit_price
  AND exit_fee = exit_notional * exit_fee_rate
  AND net_proceeds = exit_notional - exit_fee
  AND realized_pnl = net_proceeds - total_cost
De NUMERIC-rekenkunde van PostgreSQL is exact, dus er is geen tolerantie. Bij status
open zijn de CHECKs met NULL waar; status_fields dwingt de vorm af.

Upgrade:
- voeg de kolommen nullable toe; zet status = 'open' voor alle bestaande posities; maak
  status NOT NULL;
- vul last_activity_at met het maximum van opened_at, max(paper_proposals.updated_at) en
  max(paper_positions.filled_at) per quote_asset; maak het daarna NOT NULL;
- voeg de constraints en de index toe. Bestaande financiële data blijven ongewijzigd.

Downgrade: bestaat er een paper_positions-rij met status 'closed', dan stopt de
migratie met een duidelijke fout vóórdat er iets wordt verwijderd. Anders blijven
cash-bijschrijvingen zonder historie achter. Zonder sluitingen is een volledige
roundtrip mogelijk.

Repository:
- _to_position valideert kolommen en close_snapshot via het domeinmodel; een
  PaperCloseRequest wordt geladen via JSON-validatie (Decimals als strings); bij
  mismatch volgt PaperLedgerError;
- get_position(proposal_id, lock=False);
- list_positions(quote_asset): alleen open posities (ongewijzigd gedrag);
- list_position_history(quote_asset): alle posities, op filled_at en proposal_id;
- last_close_observation(quote_asset, instrument_id, source) -> datetime | None;
- position_for_close_id(close_id) -> UUID | None;
- close_position(position): conditionele UPDATE ... WHERE proposal_id = :id AND
  status = 'open' RETURNING. Geen rij geeft PaperLedgerError;
- set_cash en een update van last_activity_at (of één gecombineerde accountupdate);
- de repository flusht en commit nooit.

## Transacties, locks en idempotentie
Eén transactie per sluiting, met de vaste lockvolgorde: account → voorstel → positie
(SELECT ... FOR UPDATE). De quotevaluta van het voorstel wordt zoals in 017B vooraf
zonder lock gelezen. Alle mutaties van een account lopen via de account-lock.

Volgorde in close_position:
1. Locks; onbekend voorstel of positie: PaperPositionNotFoundError; onbekend account:
   PaperAccountNotFoundError.
2. Idempotentie:
   - positie closed met dezelfde close_id en close_request == request: geef
     PaperCloseResult(position, (), created=False) terug, zonder boeking;
   - positie closed met een andere close_id, of dezelfde close_id met een afwijkend
     verzoek: PaperConflictError;
   - close_id hoort al bij een andere positie (position_for_close_id):
     PaperConflictError.
3. Contractcontrole (ValueError), chronologie (ValueError) en cash-invariant
   (PaperLedgerError).
4. De pure validatie en berekening; bij reasons: geef ze terug, zonder mutatie.
5. Een conditionele update van de positie binnen een savepoint
   (session.begin_nested()). Alleen een unique-violation op de close_id-constraint
   wordt vertaald naar PaperConflictError (gelijktijdige botsing tussen verschillende
   accounts). Geen brede IntegrityError-catch; andere fouten propageren.
6. cash += net_proceeds en last_activity_at = evaluated_at.
Elke fout rolt de hele transactie terug.

Gelijktijdigheid:
- twee gelijktijdige sluitingen van dezelfde positie: de tweede wacht op de account-lock
  en ziet daarna closed. Dat geeft idempotent resultaat of PaperConflictError, nooit
  een tweede boeking;
- sluiten en goedkeuren worden door de account-lock geserialiseerd. Een goedkeuring na
  de sluiting ziet de nieuwe portefeuille; zijn de voorwaarden gewijzigd, dan volgt de
  bestaande afwijzing financial_terms_changed.

## Service
- close_position(proposal_id, request) -> PaperCloseResult
- get_position(proposal_id) -> PaperPosition | None
- list_positions(quote_asset): open posities (ongewijzigd)
- list_position_history(quote_asset): alle posities
- get_account_summary(quote_asset) -> PaperAccountSummary | None; leest account en
  posities in één transactie onder het accountslot, dus consistent met mutaties
- _input gebruikt list_position_history voor portfolio_snapshot
- create_proposal, approve_proposal en cancel_proposal controleren en zetten
  last_activity_at, alleen bij een opgeslagen mutatie
- nieuwe fout: PaperPositionNotFoundError(PaperServiceError)

## Bestanden
Nieuw:
- backend/app/paper_trading/closing.py: PaperClosePolicy, PaperCloseRequest,
  PaperCloseOutcome, PaperPositionStatus (of in ledger.py) en de pure validatie en
  berekening;
- backend/migrations/versions/0004_close_paper_positions.py;
- backend/tests/test_paper_closing.py: offline tests;
- docs/tasks/TASK-017D.md: dit ontwerp.

Gewijzigd:
- backend/app/paper_trading/calculations.py: exit_amounts;
- backend/app/paper_trading/ledger.py: positie- en accountvelden, de waardering, de
  samenvatting;
- backend/app/paper_trading/service.py en backend/app/paper_trading/__init__.py
  (alleen pure exports);
- backend/app/infrastructure/persistence/paper_records.py en paper_repository.py;
- backend/tests/test_paper_trading_service.py: PostgreSQL-tests, plus de bestaande
  tests aangepast voor last_activity_at;
- README.md, docs/tasks/ROADMAP.md en docs/tasks/TASK-017B.md (status).

## ROADMAP
- TASK-017B: "Afgerond en gecommit"; dezelfde status in de statusregel van TASK-017B.md
- TASK-017D: "In uitvoering"
- TASK-017C: "Gepland" (ongewijzigd)
- TASK-017: "In uitvoering; nog niet afgerond"

## Acceptatie en tests
Offline (test_paper_closing.py, vaste UTC-tijden en Decimal-waarden):
- winst, verlies en break-even met exacte bedragen, inclusief beide fees, slippage en
  prijsstap DOWN;
- exitfee 0 en exitfee 1;
- quantity niet op de stap; minimum-base en minimum-notional precies op de grens en net
  eronder;
- ontbrekende fee; fee met herkomst published_schedule of estimate; gesloten markt;
  ontbrekende regels; inactief instrument;
- contractmismatch (instrument, source, quotevaluta) geeft ValueError;
- future of stale prijs, regels en fee: precies op de limiet toegestaan, één
  microseconde erover afgewezen;
- price_before_entry en price_not_newer (gelijk en ouder);
- de globale Decimal-context zonder invloed; een onexacte of overflow-uitkomst geeft
  arithmetic_not_supported;
- strict en frozen modellen; de policy zonder defaults; float, NaN en negatieve slippage
  geweigerd;
- de waardering:
  - cash-invariant met open en gesloten posities, en een ledgerfout bij een afwijking;
  - het voorbeeld uit het ontwerp (dagverlies 20 bij een entry vandaag, 10 bij een
    entry gisteren);
  - entry of exit vóór, precies op en na 00:00 UTC;
  - een positie over meerdere dagen;
  - gesloten posities tellen niet mee voor exposure en het aantal open posities;
  - geen dubbele verliestelling;
- bij elke afwijzing: geen gesloten positie en geen bedragen.

PostgreSQL (met TEST_DATABASE_URL, anders overgeslagen):
- atomaire sluiting met cash-bijschrijving en last_activity_at; exacte NUMERIC- en
  JSON-roundtrip; consistentie tussen kolommen en snapshot;
- een afwijzing wijzigt niets; een fout midden in de transactie rolt positie en cash
  terug;
- idempotente herhaling (created=False), een afwijkend verzoek, een tweede close_id, en
  een close_id die al bij een andere positie hoort;
- twee gelijktijdige sluitingen (aparte sessies, gesynchroniseerd) geven precies één
  boeking; gelijktijdig sluiten en goedkeuren;
- price_not_newer over twee posities; een teruglopende evaluated_at op close, create,
  approve en cancel;
- goedkeuren na een sluiting heropent niets; de entry blijft filled;
- een bereikte daglimiet of het maximum aantal open posities: de sluiting werkt wel;
- CHECK-constraints weigeren onvolledige of inconsistente sluitvelden en een te vroege
  last_activity_at;
- de echte Alembic-migratie van 0003 naar 0004 met bestaande data, inclusief de backfill
  van last_activity_at; de downgrade zonder sluitingen lukt; met sluitingen wordt hij
  geweigerd zonder dataverlies.

Aanbevolen afzonderlijke verificatie (niet nu uitvoeren): ruff format --check, ruff
check, mypy app migrations tests, gerichte pytest voor test_paper_closing.py en
test_paper_trading_service.py op een wegwerp-PostgreSQL-testdatabase, de volledige
suite, en alembic upgrade head, downgrade naar 0003 en alembic check op die
testdatabase.

## Beperkingen
- Geen gedeeltelijke sluitingen, geen automatische stop- of target-uitvoering, geen
  orderboek of liquiditeitsmodel, geen marktwaardering van open posities.
- Geen stortingen, opnames, valutaconversie, fiscale PnL of rendementspercentages.
- Dust door gewijzigde regels blokkeert de sluiting; er is geen workaround.
- De stopvoorziening blijft gebaseerd op de entryaannames. Het werkelijke gesimuleerde
  verlies kan groter zijn.
- Prijs, tijd en fees komen van de caller en worden niet onafhankelijk geverifieerd. De
  service is geen autorisatiegrens (017C).
