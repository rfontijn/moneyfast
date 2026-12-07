# TASK-023 – Historische candles ophalen bij Bitvavo

Status: geïmplementeerd; verificatie en onafhankelijke review zijn nog niet uitgevoerd.

## Doel en scope

Een beveiligde backendbeheer-API kan een begrensde, asynchrone backfill van
historische candles bij Bitvavo starten, volgen en annuleren. De backfill gebruikt
de bestaande instrumentmapping en candleopslag. Hij schrijft finalized candles
onder de aparte bron `bitvavo_history`; de live bron `bitvavo` en de bestaande
candle-query-allowlist blijven ongewijzigd.

Bitvavo-data is publiek en vereist geen exchange-credentials. De feature staat
standaard uit en vereist zowel `ADMIN_API_ENABLED` als
`HISTORICAL_BACKFILL_ENABLED`.

## Officiële documentatie en semantiek

De gebruiker heeft de volgende officiële documentatie geraadpleegd op
7 december 2026:

- [WebSocket API – Get candlestick data](https://docs.bitvavo.com/docs/websocket-api/get-candlestick-data/)
- [REST API-documentatie](https://docs.bitvavo.com/docs/rest-api/)

De door de gebruiker aangeleverde documentatiebevindingen:

- De WebSocket-actie is `getCandles`; de providerlimiet is 1440 candles per
  antwoord en de actie heeft gewicht 1.
- Candles worden nieuw-naar-oud gerangschikt. De timestamp is epoch-milliseconds
  op het begin van het candle-interval. OHLCV-waarden zijn strings.
- Intervallen zonder trades kunnen ontbreken.
- De REST-documentatie vermeldt de intervalcodes. Het gebruik van al die codes
  via WebSocket is niet onafhankelijk bevestigd.
- De inclusiviteit van `start` en `end`, en het al dan niet teruggeven van een
  nog open candle, zijn niet bevestigd. Rechtstreeks ophalen van de documentatie
  gaf HTTP 403.

Om niet op onbevestigde randsemantiek te vertrouwen vraagt de provider beide
grenzen één milliseconde vóór het venster aan. De backfill valideert vervolgens
zelf het halfopen bereik `[start, end)`, controleert intervaluitlijning en slaat
een candle alleen op als het interval gesloten is en de ingestelde
settlementperiode verstreken is. Deze aanpak moet tegen de echte Bitvavo-service
worden bevestigd voordat productiegebruik wordt overwogen.

## API

Alle routes vereisen de bestaande administrator-bearertoken en krijgen
`Cache-Control: no-store`.

| Methode en pad | Gedrag |
| --- | --- |
| `POST /api/v1/admin/candle-backfills` | Start een job; `202` voor nieuw, `200` voor dezelfde idempotente job-ID en identiek verzoek |
| `GET /api/v1/admin/candle-backfills?limit=20` | Geeft recente jobs terug; `limit` is 1–50 |
| `GET /api/v1/admin/candle-backfills/{job_id}` | Geeft één job terug |
| `POST /api/v1/admin/candle-backfills/{job_id}/cancel` | Vraagt annulering na het huidige venster aan |

De create-body is strict en bevat:

```json
{
  "job_id": "UUID",
  "market": "BTC-EUR",
  "timeframe": "1m",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-02T00:00:00Z",
  "actor": "operator"
}
```

`start` en `end` moeten timezone-aware en uitgelijnd zijn; het bereik is
halfopen. De markt moet in `BITVAVO_MARKETS` staan en een bestaande mapping
onder provider `bitvavo` hebben. De `end`-grens moet oud genoeg zijn om volgens
de ingestelde settlementtijd finalized te zijn.

De response bevat onder meer job-ID, markt, timeframe, bron, bereik, status,
cursor, actor, timestamps, foutcode en tellers voor opgehaalde, ingevoegde,
dubbele, afgewezen en buiten-bereik candles, plus verwachte en verwerkte
intervallen.

## Validatie, limieten en foutafhandeling

- Geldige timeframes komen uit het gedeelde `TimeFrame`-domeinmodel.
- Een job bevat maximaal `HISTORICAL_BACKFILL_MAX_INTERVALS` intervallen
  (standaard 200.000; configureerbaar tot 1.000.000).
- Elk requestvenster bevat maximaal 1000 intervallen; een groter of onverwacht
  providerantwoord faalt gesloten.
- Een candle wordt afgewezen als timestamp, Decimal-waarden, OHLC-relaties,
  intervaluitlijning, finalisatie of bereik niet geldig zijn. Missende
  handelsintervallen worden niet kunstmatig opgevuld.
- Timeout- en verbindingsfouten worden maximaal drie keer geprobeerd met
  oplopende back-off. Rate limits worden maximaal drie keer geprobeerd met de
  ingestelde cooldown. De response bevat uitsluitend vaste foutcodes.
- Candles en cursor/tellers van een venster worden in één database-transactie
  opgeslagen. Bestaande candlewaarden winnen bij een conflict (first-writer-wins).

HTTP-foutcodes:

| Status | Foutcodes |
| --- | --- |
| `401` | Ontbrekende of ongeldige admin-token |
| `404` | `unknown_job` |
| `409` | `job_id_conflict`, `backfill_in_progress` |
| `422` | `invalid_range`, `unaligned_range`, `end_not_finalizable`, `range_too_large`, `market_not_allowed`, `instrument_mapping_not_found`, of strikte body-validatiefout |
| `503` | `backfill_store_unavailable` |

Een geaccepteerde job eindigt als `succeeded`, `failed` of `cancelled`.
Backgroundfouten gebruiken vaste codes zoals `rate_limited`, `timeout`,
`connection_failed`, `interval_rejected`, `invalid_response`,
`unexpected_page_size`, `no_progress`, `store_unavailable` en
`internal_error`. Jobs die na een procesherstart nog `queued` of `running` zijn,
worden `failed` met `interrupted`.

## Persistentie en operationele beperking

Jobstatus, cursor en tellers staan in `candle_backfill_jobs`; candles gebruiken
de bestaande `ohlcv_candles`-tabel en een aparte `bitvavo_history`-bronwaarde.
Er draait maximaal één actieve job per backendproces. Jobs worden na een
herstart niet hervat. Een operator kan met een nieuw job-ID hetzelfde bereik
opnieuw aanvragen; first-writer-wins voorkomt dat bestaande candles worden
overschreven. Er is geen scheduler, automatische hervatting of multi-process
coördinatie.

## Configuratie

| Instelling | Default | Geldig bereik / voorwaarde |
| --- | --- | --- |
| `HISTORICAL_BACKFILL_ENABLED` | `false` | Vereist `ADMIN_API_ENABLED=true` en `BITVAVO_MARKETS` |
| `HISTORICAL_BACKFILL_MAX_INTERVALS` | `200000` | 1–1.000.000 |
| `HISTORICAL_BACKFILL_SETTLEMENT_SECONDS` | `60` | 0–3600 seconden |
| `HISTORICAL_BACKFILL_REQUEST_INTERVAL_SECONDS` | `0.25` | 0.05–10 seconden |

De Bitvavo live-stream hoeft niet ingeschakeld te zijn. De functie gebruikt
wel de bestaande Bitvavo-allowlist, WebSocket-URL en instrumentmapping.

## Implementatiebestanden en tests

De implementatie bestaat uit de provideronafhankelijke backfillmanager,
Bitvavo `getCandles`-provider, adminroutes, instellingen, app-lifecycle,
SQLAlchemy-jobmodel en migratie `0006`.

Offline tests dekken providerrequest/parsing en vaste foutcodes, venstergrenzen
bij alle combinaties van inclusiviteit, candlevalidatie, tellers, retries,
annulering, proceslifecycle, API-contract en configuratie. De PostgreSQL-tests
dekken migratie-upgrade/downgrade en transactionele first-writer-wins-persistentie
wanneer `TEST_DATABASE_URL` is ingesteld.

Deze implementatiefase heeft geen tests, lint, typechecks, Docker, migraties of
Git-commando's uitgevoerd. De code en tests zijn daarom nog niet geverifieerd.
