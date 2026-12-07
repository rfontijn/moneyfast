# TASK-024A - Backtest-jobs (backend)

Status: afgerond en gecommit. De review en verificatie zijn afgerond.

## Doel en grenzen

De beveiligde beheer-API start begrensde, offline backtestjobs, toont hun status en
levert het opgeslagen TASK-021-prestatierapport. Een job leest historische candles uit
PostgreSQL en voert de bestaande TASK-020-engine exact eenmaal uit. Er zijn geen
exchange-calls, orders, paper-accountmutaties of risk-engine-mutaties. De UI volgt in
TASK-024B.

## Vaste invoer

- Strategie `ema_trend_rsi` 1.0.0, timeframe `1m`, bron `bitvavo_history`.
- De markt staat op `BITVAVO_MARKETS` en heeft een opgeslagen `bitvavo`-instrumentmapping.
  Het interne instrument-ID en de quotevaluta komen uit dat instrument.
- De bestaande default strategie-, indicator- en signaalconfiguratie wordt gebruikt.
- De request bevat expliciet startcash, gewenste quantity en alle
  `ExecutionAssumptions`; de API introduceert geen financiële standaardwaarden.
- Financiële JSON-waarden zijn decimale strings (maximaal 160 tekens), met maximaal
  64 coefficientcijfers en een opgeslagen Decimal-exponent tussen -64 en 64.
  Deze conservatieve invoergrenzen houden de vaste-kommanormalisatie begrensd en
  laten ruimte binnen de 512-cijferige exacte rekencontext van de engine.
  Er wordt niet afgerond; ongeldige waarden geven 422.
- De UTC-periode is halfopen `[start, end)`. Beide grenzen zijn minuut-uitgelijnd.
  Een tijdzone-offset die een grens na omzetting buiten het ondersteunde UTC-bereik
  brengt, geeft 422 (`invalid_request`). `end` moet strikt vóór de huidige minuutgrens
  liggen.
- De job haalt exact de handelsperiode en 250 indicator-warmupcandles op. Als de
  warm-upstart (`start` min 250 minuten) buiten het ondersteunde datumbereik valt, wordt
  de aanvraag vóór opslag geweigerd met 422 (`warmup_out_of_range`); de vroegst
  toegestane `start` is `0001-01-01T04:10:00Z`. De hele reeks
  moet finalized, strikt chronologisch, aaneengesloten, van het juiste instrument,
  timeframe en de juiste bron zijn en positief volume hebben. Onvolledige data wordt
  niet gesorteerd, aangevuld of synthetisch gemaakt.
- De handelsperiode is maximaal `BACKTESTING_MAX_INTERVALS` (1–200.000); warmup komt
  daar bovenop.

## Jobstatus en persistentie

`backtest_jobs` bewaart de request, status (`queued`, `running`, `succeeded` of `failed`),
tijden, een vaste foutcode en uitsluitend het compacte `BacktestPerformanceReport`.
Decimalwaarden in JSONB zijn strings; opgeslagen rapporten worden bij detailuitlezing
opnieuw als `BacktestPerformanceReport` gevalideerd. Er wordt nooit een volledige
`BacktestResult`, candle-state-, fill- of tradehistorie opgeslagen.

Een identieke job-ID en genormaliseerde request is idempotent. Dezelfde ID met een
andere request geeft `job_id_conflict`; een andere start terwijl een job loopt geeft
`backtest_in_progress`. Elke backendprocesinstantie heeft maximaal één actieve job.
Deze exclusiviteit coördineert geen meerdere processen of replicas.

Bij startup worden achtergebleven `queued` en `running` jobs `failed` met
`interrupted`. Jobs worden niet herstart of hervat. Een lopende run kan niet worden
geannuleerd; normale shutdown wacht op de actieve taak voordat de database sluit.

## API

- `POST /api/v1/admin/backtests`: accepteert een clientgekozen UUID, markt, timeframe,
  UTC-bereik, startcash, gewenste quantity, volledige uitvoeringsaannames en actor.
  Retourneert 202 voor een nieuwe job, 200 voor een identieke bestaande job, 409 voor
  conflict/exclusiviteit, 422 voor ongeldige invoer en 503 voor store-uitval.
- `GET /api/v1/admin/backtests?limit=1..50`: nieuwste jobmetadata, standaard 20, zonder
  rapportpayload.
- `GET /api/v1/admin/backtests/{job_id}`: metadata en het volledige gevalideerde rapport
  bij succes; een onbekende ID geeft 404.

Alle routes gebruiken de bestaande administrator-bearer-auth en `Cache-Control:
no-store`. Responses bevatten alleen gewhitelistte foutcodes, nooit exceptiontekst,
SQL of requestinhoud.

## Foutcodes

De jobstatus bewaart alleen vaste codes: `interrupted`, `no_candles`,
`incomplete_candle_series`, `invalid_backtest_input`, `simulation_failed`,
`report_failed`, `store_unavailable` en `internal_error`. Mislukte jobs bevatten geen
rapport; een succesvolle job heeft altijd een volledig gevalideerd rapport.

## Configuratie

`BACKTESTING_ENABLED` staat standaard uit. Inschakelen vereist
`ADMIN_API_ENABLED=true` en een niet-lege `BITVAVO_MARKETS`. `BACKTESTING_MAX_INTERVALS`
heeft standaard 200000 en een harde bovengrens van 200000. Backtesting gebruikt geen
exchange-credentials.

## Beperkingen

Eén instrument, één strategie en één timeframe; geen queue, cancel-endpoint,
multi-process-lock, scheduler, export, optimalisatie of automatische hervatting.
Backtestresultaten beschrijven uitsluitend deze historische simulatie en voorspellen
geen toekomstige winst.
