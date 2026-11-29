# TASK-014 – Signalen opslaan en historie-API

Status: afgerond en gecommit.

## Doel
Signalen die de engine voor actuele scannertargets maakt, idempotent opslaan in PostgreSQL en
via een alleen-lezend historie-endpoint beschikbaar maken. Geen orders, geen risk-validatie en
geen uitvoering.

## Scope
- De scanner blijft ongewijzigd (service, runtime, models en assessment). Het gedrag van
  `/scanner/*` en `/signals/latest` blijft gelijk.
- Geen nieuwe dependencies.
- Buiten scope: bewaartermijn en opschonen, opslag van `no_signal` en `not_current`, frontend en
  risk.

## Strategieconfig-registry
- `config_type_for(strategy_id, version)` in `backend/app/strategies/registry.py` geeft het
  configuratietype; `("ema_trend_rsi", "1.0.0")` geeft `EmaTrendRsiConfig`.
- Een onbekende combinatie geeft een `ValueError`. Het gedrag van de strategie verandert niet.

## Tabel `signals` (Alembic-revisie `0002`)
- `id` (UUID, primary key, `uuid4` bij het opslaan) en `instrument_id` (foreign key naar
  `instruments.id`, `ON DELETE RESTRICT`).
- `source` (32), `timeframe` (8), `candle_open_time`, `candle_close_time` en `signal_time`
  (timezone-aware).
- `direction` (8, check `direction = 'long'`), `strategy_id` (64) en `strategy_version` (32).
- `strategy_config` en `signal_config` als JSONB, met Decimals als strings en nooit als float.
- `reference_entry_price`, `stop_loss`, `take_profit` en `risk_per_unit` als `Numeric(38,18)`,
  gecontroleerd met `exact_numeric`.
- `technical_score` (integer, check 0..100) en `score_trend`, `score_volume`, `score_rsi`
  (`Numeric(38,18)`, check 0..1).
- `supporting_indicators` als JSONB: een geordende lijst `[naam, "decimal-string"]`.
- `explanation` (text), `scan_id` (UUID) en `recorded_at` (server default `now()`).
- Checks: `stop_loss > 0` en `stop_loss < reference_entry_price < take_profit`.
- Unique constraint `uq_signals_instrument_source_timeframe_open_time_strategy` op
  (`instrument_id`, `source`, `timeframe`, `candle_open_time`, `strategy_id`,
  `strategy_version`).
- Index `ix_signals_instrument_timeframe_signal_time` op (`instrument_id`, `timeframe`,
  `signal_time`).
- De downgrade verwijdert de index en de tabel. `alembic check` toont geen verschillen.

## Repository `SignalRepository`
- Flusht, maar commit nooit; de aanroeper bezit de transactie.
- `add_signals(signals, scan_id)` geeft `SignalInsertResult(inserted, duplicates, rejected)`,
  met een insert met `on_conflict_do_nothing` op de unique constraint.
- Elke rij wordt vooraf gecontroleerd met `exact_numeric` en de check-regels van de tabel. Een
  ongeldig signaal wordt overgeslagen en gelogd met event `signals.persist_rejected`,
  `instrument_id` en de reden (bijvoorbeeld `numeric_not_exact:<veld>`,
  `score_out_of_range:<veld>` of `price_levels_invalid`), zonder payload. Geldige signalen uit
  dezelfde aanroep worden wel opgeslagen.
- `list_page(instrument_id, timeframe, start, end, limit, source=None, strategy_id=None)` geeft
  signalen met `start <= signal_time < end`, geordend op `signal_time`, `source`, `strategy_id`
  en `strategy_version`. De tijden moeten timezone-aware zijn en `limit` moet ≥ 1 zijn.
- Het terugmappen naar `Signal` is volledig gevalideerd, met `strategy_config` via
  `config_type_for`. Een round-trip is gelijk: Decimals, volgorde van de indicatoren, alle tijden
  en beide configuraties.

## `SignalRecorder`
- Constructor: `(scanner, session_factory, strategy, engine, *, enabled,
  poll_interval_seconds=1.0)`. `start()` en `stop()` beheren een asyncio-task zoals
  `ScannerRuntime`; `stop()` annuleert netjes, is idempotent en werpt een opgeslagen taakfout
  nooit opnieuw op (die wordt gelogd als `signals.recorder_failed`). Uitgeschakeld start er geen
  task.
- `poll_once()` gebruikt `scanner.status().last_scan_id` alleen als goedkope voorcheck en roept
  daarna `scanner.results()` één keer aan. De dedup-sleutel en de opgeslagen `scan_id` komen
  uitsluitend uit `results.run.scan_id`.
  - Is `scanner.results()` `None`, dan is er geen scan om te verwerken of te markeren.
  - Anders worden de signalen gebouwd met `build_latest_signals` en alleen items met status
    `signal` opgeslagen, in één transactie per scan.
- Elke `scan_id` wordt precies één keer geprobeerd, ook als dat mislukt; er is geen retry.
- Een fout bij het opslaan wordt gelogd met event `signals.persist_failed`, `scan_id` en
  `error_type`. Een fout in de rest van de poll-stap, inclusief `status()` en `results()`, wordt
  gelogd met event `signals.poll_failed` en `error_type`. Beide zonder payload of credentials;
  de loop gaat door. Een succes wordt gelogd met event `signals.persisted`, `scan_id`,
  `inserted`, `duplicates` en `rejected`.

## Configuratie en applicatie
- `SIGNAL_PERSISTENCE_ENABLED` (standaard `false`). Is die `true`, dan moet
  `MARKET_SCANNER_ENABLED` ook `true` zijn; anders volgt een duidelijke foutmelding.
- De recorder wordt na de scanner aangemaakt, na `scanner.start()` gestart en vóór
  `scanner.stop()` gestopt.

## API: `GET /api/v1/signals/history` (alleen lezen)
- Parameters zoals het candle-endpoint: `instrument_id`, `timeframe`, `from` (inclusief) en `to`
  (exclusief) in ISO 8601 met offset, `limit` (1..500, standaard 500), optioneel `source` en
  `strategy_id`.
- Dezelfde validatieregels en foutcodes als het candle-endpoint, via dezelfde `CandleQuery`:
  `422` bij ongeldige parameters of een te groot bereik (maximaal 10.080 intervallen) en `404`
  bij een onbekend instrument. Databasefouten worden net als bij het candle-endpoint niet apart
  afgevangen.
- Response: `from`, `to`, `limit`, `items`, `has_more` en `next_from`, op basis van `limit + 1`
  opgehaalde rijen.
- Een pagina eindigt nooit midden in een groep signalen met dezelfde `signal_time`, omdat de
  volgende pagina bij `next_from` inclusief begint. Delen meer dan `limit` signalen één
  `signal_time`, dan volgt `422`.
- Decimals worden als strings geserialiseerd; `strategy_config` wordt volledig getoond.
- De query draait in een alleen-lezende transactie op de bestaande sessiedependency.

## Decimale precisie
- De signal engine rondt `risk_per_unit`, stop-loss, take-profit en de score-componenten met
  `ROUND_HALF_EVEN` af op 18 decimalen (`SIGNAL_DECIMAL_PLACES`, gelijk aan de kolomschaal),
  zie TASK-012. Dit dient voor exacte opslag en reproduceerbaarheid; het is geen afronding op
  tick size (TASK-015).
- Opgelost: de eerdere beperking dat signalen op echte marktdata (indicatoren met 34 cijfers)
  door `exact_numeric` werden geweigerd en zo een hele scan lieten mislukken.

## Bekende beperkingen
- Een entry met meer dan 16 cijfers vóór de komma kan niet exact met 18 decimalen in 34 cijfers;
  de engine geeft dan een `ValueError` (TASK-012).
- Gelezen Decimals hebben de kolomschaal van 18 decimalen; de waarde is gelijk, de notatie niet.
- Geen bewaartermijn of opschonen; `no_signal` en `not_current` worden niet opgeslagen.
- Gemiste scans worden niet ingehaald. De recorder is proces-lokaal: één recorder per deployment.
- Signalen zijn niet risk-gevalideerd en er wordt niets uitgevoerd.
