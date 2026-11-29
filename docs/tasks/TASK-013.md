# TASK-013 – Latest signals API

Status: in uitvoering (samen met TASK-012).

## Doel
De signal engine toepassen op de laatste scannerresultaten en die via een alleen-lezen endpoint
tonen. Geen opslag, geen orders en geen risk-validatie.

## Scope
- De scanner blijft ongewijzigd (service, runtime, models en assessment). Alleen de bestaande
  `ScannerRuntime.results()` wordt gebruikt.
- Pure functie `build_latest_signals(results, strategy, engine) -> LatestSignals` in
  `backend/app/signals/latest.py`, zonder klok en zonder I/O.
- Endpoint `GET /api/v1/signals/latest` in `backend/app/api/v1/signals.py`, met
  `EmaTrendRsiStrategy` en `SignalEngine` in de standaardconfiguratie.
- Zonder scannerresultaten dezelfde `503`-codes als `GET /scanner/results`: `scanner_disabled`,
  `no_scan_available` en `last_scan_failed`. De logica staat in één gedeelde helper in
  `api/v1/scanner.py`; het gedrag en de responses van `/scanner/*` blijven gelijk.
- Decimals worden als strings geserialiseerd.

## Contract
- `LatestSignals`: `scan_id`, `as_of`, `checked_at`, `strategy_id`, `strategy_version` en `items`.
- Elk item: `target`, `status` (`signal`, `no_signal` of `not_current`), `reasons`,
  `evaluation` (`StrategyEvaluation` of `null`) en `signal` (`Signal` of `null`).

## Regels
- Alleen targets in `current_ready_targets` met een aanwezige candle en indicatoren worden
  geëvalueerd.
- Elk ander target krijgt `not_current`, zonder evaluatie, met de redenen uit `validity`.
  Ontbreken de candle of de indicatoren, dan komt daar `scan_data_missing` bij.
- Een geëvalueerd target krijgt `signal` of `no_signal` volgens `SignalOutcome`, met de redenen
  daaruit.
- De volgorde van de items volgt `run.results` en is deterministisch.
- Er worden nooit signalen gemaakt van data die niet actueel is.

## Bekende beperkingen
- Alleen in procesgeheugen: na een herstart zijn er geen signalen tot de volgende scan.
- Alleen actuele targets; geen historie en geen opslag (TASK-014).
- Geen risk-validatie, geen orders en geen uitvoering.
- De entry is een referentieprijs en de score is heuristisch, geen kans.
