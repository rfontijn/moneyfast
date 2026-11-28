# TASK-010 – Backend market scanner

Status: geïmplementeerd, gereviewd en geverifieerd (Ruff, mypy en pytest geslaagd);
gecommit als `task 010` (c13285a). Vervolg in TASK-010A.

## Scope
- Alleen-lezende scanner over een expliciete watchlist van maximaal 20 unieke `instrument_id`/`source`-paren.
- De scanner ondersteunt alleen timeframe `1m`. Aggregatie en indicatoren voor `5m` blijven ongewijzigd.
- Gebruikt alleen opgeslagen, gefinaliseerde candles en de bestaande indicatorservice.
- Geen discovery, backfill, subscriptions, scores, signalen of orders.
- Standaard uitgeschakeld. Inschakelen vereist targets, candle-aggregatie en `1m` in `CANDLE_TIMEFRAMES`.
- Resultaten staan alleen in procesgeheugen. Eén scannerinstantie per deployment.

## API (`/api/v1`, alleen-lezen)
- `GET /scanner/status`: lifecycle, planning en laatste run, ook als de scanner uitgeschakeld is.
- `GET /scanner/results`: laatste run; `503` met `scanner_disabled`, `no_scan_available` of `last_scan_failed`.
- Uitkomsten: `ready`, `warming_up`, `unavailable`, `invalid`, `error`, met expliciete redenen.
- Decimals worden als strings geserialiseerd. Aanvullende statusvelden zijn gedocumenteerd.

## Planning
- Eerste scan direct; daarna op een UTC-minuutgrens plus de settlement.
- Settlement = lateness + flush + 2 s (standaard 12 s).
- Geen overlappende runs; maximaal één inhaalscan; `next_run_at` is `null` zolang de volgende starttijd onbekend is.
- Deadline van 30 s, expliciet gerapporteerd.

## Goedgekeurde grenzen
| Constante | Waarde |
| --- | --- |
| `RESULT_MAX_AGE_SECONDS` | 120 |
| `MAX_CANDLE_AGE_SECONDS` | 120 (`0 ≤ now − close_time ≤ 120 s`) |
| `MAX_TRADE_EVENT_AGE_SECONDS` | 120 |
| `MAX_TRADE_EVENT_FUTURE_SECONDS` | 10 |
| `MAX_TRADE_RECEIPT_AGE_SECONDS` | 120 (toekomstmarge 0 s) |

Configregel bij ingeschakelde scanner: `lateness + flush + 2 + 60 ≤ 120`.

## Target en candles
- De verwachte candle is het interval direct vóór de grens op of vóór `as_of − settlement`.
- Een ontbrekende candle wordt gerapporteerd; geen terugval naar een oudere candle en geen geforceerde flush.
- Per target één read-only repeatable-read transactie, met maximaal 250 warm-up-intervallen.
- De response bevat indicatormetadata, gaps, segmentstart, bar count, een SHA-256-fingerprint en het aantal inputs.

## Integriteit
- Een correctie of onverifieerbare late trade binnen het warm-up-venster blokkeert instrument/source/timeframe, ook bij ophalen.
- Onbekende tellers blokkeren; een tellerregressie blokkeert voor de levensduur van het proces.
- Pending of onverwerkte dropped input blokkeert tijdelijk alle targets.
- Deze controles zijn proces-lokaal.

## Feedcontroles (bij scan en bij ophalen, ook als de providerkwaliteit CURRENT is)
- Beurs-timestamp: aanwezig en geldig, maximaal 120 s oud en maximaal 10 s in de toekomst.
- Ontvangsttijd:
  - ontbreekt: `TRADES_UNAVAILABLE`;
  - naive, of later dan `captured_at`: `TRADES_INVALID`;
  - ouder dan 120 s: `TRADES_STALE`.
- De ontvangsttijd wordt nooit vergeleken met `last_event_at`; elke reden komt maar één keer voor.
- `market_snapshot()` zet `captured_at` pas na het lezen van de statussen.

## Bij ophalen
- Candle-leeftijd, scan-leeftijd, verwacht interval en feedstatus worden opnieuw gecontroleerd.
- Alleen targets die nog geldig `ready` zijn staan in `current_ready_targets`; redenen staan in `validity`.
- De historische run blijft ongewijzigd.

## Bekende beperkingen
- PostgreSQL-tests voor repeatable read worden overgeslagen zonder `TEST_DATABASE_URL`.
- Timing-tests (`max(delays) <= 0.5` en de deadline-test van 0,25 s) kunnen op trage CI instabiel zijn.
- Input in de wachtrij blokkeert alle targets; de beschikbaarheid in de praktijk moet nog worden gemeten.
- De integriteitscontroles zijn proces-lokaal: na een herstart kan een ongecorrigeerde candle weer `ready` zijn.
