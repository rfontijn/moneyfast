# TASK-024B — Historische data en backtests in het dashboard

Status: afgerond en gecommit. De review en verificatie zijn afgerond.

## Doel

Een ingelogde operator kan in de .NET-webapp historische candles laten ophalen
([TASK-023](./TASK-023.md)), backfilljobs volgen en annulering aanvragen, en
een offline backtest ([TASK-024A](./TASK-024A.md)) starten en het opgeslagen
rapport bekijken. Beide jobs worden afzonderlijk en expliciet gestart. Python
blijft eigenaar van marktvalidatie, finalisatie, datadekking, simulatie en
rapportage; de webapp berekent geen metrics en voert geen tweede set markt- of
tijdsregels in.

## Configuratie en toegang

De Razor-pagina `/admin/backtests` hoort bij de bestaande beheerpagina
([TASK-022B](./TASK-022B.md)) en gebruikt dezelfde instellingen:
`RuntimeAdmin__Enabled` en `RuntimeAdmin__BackendToken` (Compose:
`RUNTIME_ADMIN_UI_ENABLED` en `ADMIN_API_TOKEN`). Er is geen nieuwe
instelling. Staat de beheerpagina uit, dan bestaan de route, de navigatielink
**Backtests** en de getypeerde client niet.

De pagina hergebruikt de `/Admin`-autorisatie met `PaperOperator`, de login op
`/paper/login`, de HTTPS-eis, `Cache-Control: no-store`, antiforgery op elke
POST en de bestaande transportgrens naar `Backend__BaseUrl`. Het token blijft
server-side en komt niet in HTML, URL's of logs.

De backendvlaggen blijven onafhankelijk: `HISTORICAL_BACKFILL_ENABLED` en
`BACKTESTING_ENABLED` (beide naast `ADMIN_API_ENABLED`). Geeft het lijstendpoint
van een sectie 404, dan meldt die sectie dat het endpoint niet beschikbaar is en
toont ze geen startformulier. De andere sectie blijft bruikbaar. Een onbekend
job-ID (`unknown_job`), 401, 503 en een lege lijst krijgen elk een eigen
melding.

## Historische data

- Formulier: marktcode, timeframe (`1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`)
  en een halfopen UTC-periode `[start, end)`. De markt is een vrij invoerveld;
  de backend toetst allowlist, mapping, uitlijning en settlementgrens.
- Routes: `POST /api/v1/admin/candle-backfills`, `GET` op de collectie
  (`limit=20`) en op `/{job_id}`, en `POST /{job_id}/cancel` zonder body.
- Recente jobs en detail tonen status, markt, timeframe, bron, periode,
  foutcode, opgehaald, ingevoegd, dubbel, afgewezen, buiten bereik en
  verwerkte/verwachte intervallen.
- Annuleren kan alleen bij `queued` of `running`. Na de aanvraag toont de pagina
  de status uit de API-response: blijft de job `queued` of `running`, dan meldt
  ze dat het huidige venster nog kan lopen en claimt ze geen stop. Opgeslagen
  candles blijven staan en ontbrekende intervallen worden niet aangevuld.
  `succeeded` betekent niet dat de dataset gapvrij is.

## Backtests

- Formulier: markt, UTC-periode, startcash (quotevaluta), gewenste hoeveelheid
  (basevaluta) en de zeven verplichte aannames `price_step`, `quantity_step`,
  `minimum_base_quantity`, `minimum_quote_notional`, `taker_fee_rate`,
  `spread_fraction` en `slippage_fraction`. Er zijn geen financiële defaults.
  De laatste drie zijn fracties (`0.0025` = 0,25%) en statische
  simulatieaannames, geen actuele of historische Bitvavo-tarieven.
- Strategie `ema_trend_rsi` 1.0.0, timeframe `1m` en bron `bitvavo_history`
  liggen vast. De webapp stuurt `timeframe` mee; strategie, bron en `origin`
  bepaalt de backend. De periode plus de 250 direct voorafgaande 1m-candles
  moeten aanwezig zijn; de pagina start geen automatische backfill. Er is geen
  annuleeractie.
- Routes: `POST /api/v1/admin/backtests`, de lijst-`GET` (`limit=20`) en de
  detail-`GET`. Het rapport komt uitsluitend uit de detail-`GET` en wordt alleen
  bij `succeeded` getoond. Er is geen voortgangspercentage.
- Foutcodes zoals `no_candles`, `incomplete_candle_series` en `interrupted`
  krijgen een vaste uitleg.
- Jobfoutcodes (`error_code`) zijn per jobtype gewhitelist op de vaste
  backendcodes. Backfill: `rate_limited`, `timeout`, `connection_failed`,
  `interval_rejected`, `invalid_response`, `unexpected_page_size`,
  `no_progress`, `store_unavailable`, `internal_error` en `interrupted`.
  Backtest: `no_candles`, `incomplete_candle_series`, `invalid_backtest_input`,
  `simulation_failed`, `report_failed`, `store_unavailable`, `interrupted` en
  `internal_error`. Een andere waarde maakt de response ongeldig; de pagina toont
  zo'n code nooit letterlijk.
- Het rapport toont markt/bron/periode, strategie en versie, warm-up en aantal
  handelscandles, de gebruikte aannames, start-/eindcash en eindequity,
  gerealiseerde, ongerealiseerde en totale PnL, rendement, fees, gesloten trades,
  win rate, profit factor, maximale candle-close-drawdown en een eventuele open
  eindpositie. Bedragen staan in de quotevaluta; ratio's zijn gelabelde
  fracties. Ontbrekende ratio's verschijnen als "Not available", nooit als nul.
  Een open positie is gewaardeerd, niet gesloten. De pagina vermeldt dat dit een
  simulatie is en geen voorspelling van toekomstige winst.

## Wire-contract

- `BacktestAdminApiClient` (server-side, getypeerd) gebruikt uitsluitend deze
  zeven routes en volgt `RuntimeAdminApiClient`: bearer-token, gevalideerde
  base-URL, geen redirects of cookies, timeout, begrensd lezen, alleen
  gewhiteliste foutcodes en logging met vaste metadata (operatie, HTTP-status,
  duur, foutsoort) zonder bodies, ID's of tokens.
- JSON is snake_case met UUID's, UTC-tijden met `Z` en financiële waarden als
  decimale strings. Financiële invoer blijft een string met invariant-notatie
  (punt) en wordt alleen op vorm gecontroleerd met de backendgrammatica; er is
  geen conversie via float, double of .NET `decimal` en geen afronding. Ook
  rapportwaarden blijven strings met volledige precisie.
- Formuliertijden (`yyyy-MM-ddTHH:mm`) worden als UTC geïnterpreteerd,
  onafhankelijk van browser- of servertijdzone.
- `actor` komt uitsluitend uit de geauthenticeerde Name-claim met de bestaande
  actorvalidatie; een `actor`-formulierveld wordt genegeerd.

## Interactie en idempotentie

- Elk startformulier krijgt vóór verzending een eigen UUID. Een browser-POST doet
  hoogstens één backendmutatie, zonder automatische retry.
- 202 (nieuw) en 200 (bestaande identieke job) zijn beide succes; daarna volgt
  een redirect naar de jobstatus (GET), zodat verversen niets opnieuw start.
- Bij een onzekere uitkomst van een **start** toont de pagina het job-ID met een statuslink en
  behoudt het formulier hetzelfde ID en dezelfde invoer. De statuslink opent in
  een nieuw tabblad (gelabeld), zodat het oorspronkelijke formulier open blijft;
  bestaat de job niet, dan verstuurt de operator datzelfde formulier opnieuw.
  Handmatig opnieuw verzenden maakt dus geen nieuwe job.
- Geeft de lijst-GET van die sectie na een onzekere start een 404 (endpoint
  ontbreekt), dan blijft starten geblokkeerd en toont de pagina geen
  herhaalinstructie. Het oorspronkelijke job-ID en de invoer blijven alleen-lezen
  zichtbaar, met de knop **Check availability again**. Die knop leest alleen
  opnieuw (geen backendmutatie) en houdt het ID en de invoer vast. Pas als de
  lijst-GET weer slaagt, verschijnt het formulier met hetzelfde ID en dezelfde
  invoer, plus de herhaalinstructie. Een timeout, 502 of andere fout bij de
  hercontrole houdt de aanvraag alleen-lezen en de hercontroleknop zichtbaar.
- De melding bij een onzekere start of annulering noemt de oorzaak afzonderlijk:
  ongeldige response, timeout, verbindingsfout of onverwachte response. De
  uitkomst blijft daarbij uitdrukkelijk onbekend.
- Bij een onzekere uitkomst van een **annulering** is er geen formulier om opnieuw
  te versturen. De pagina toont dan geen herhaaltekst, maar verwijst naar de
  statuspagina van de job. Alleen daar, en alleen als de job nog `queued` of
  `running` is, kan opnieuw annulering worden aangevraagd. Het startformulier
  wordt hiervoor uitdrukkelijk niet gebruikt. Een mutatie is onzeker bij een timeout,
  verbindingsfout of ongeldige response, en bij elke HTTP-status die geen
  expliciete backendweigering is (bijvoorbeeld 500, 502, 504, een redirect of
  een 503 zonder bekende backendcode). Alleen 401, 404, 409, 422 en een 503 met
  een bekende backendcode gelden als zekere weigering.
- `job_id_conflict`, `backfill_in_progress`/`backtest_in_progress`, ongeldige
  invoer, onbeschikbaarheid en ongeldige responses krijgen afzonderlijke vaste
  meldingen; ruwe backendtekst wordt nooit getoond.
- **Refresh** doet alleen GET-verzoeken en neemt de geselecteerde job-ID's
  (`backfill`, `backtest`) mee, maar niet de eenmalige actiemelding (`outcome`).
  Er is geen polling, SignalR of JavaScript.

## Bekende beperkingen

- De lijsten tonen de 20 meest recente jobs.
- De markt wordt lokaal alleen op aanwezigheid en lengte gecontroleerd; de
  backend beslist.
- Een rapportresponse met onverwachte velden in de getoonde secties wordt als
  ongeldige response behandeld. Strategie-, signaal- en indicatorinstellingen
  uit het rapport worden niet getoond.
- Geen grafieken, export, optimalisatie of automatische backfill.
