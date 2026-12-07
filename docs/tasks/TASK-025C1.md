# TASK-025C1 – Bitvavo read-only orderreconciliatie via Get order

Status: afgerond en gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt voort op [TASK-025B](./TASK-025B.md).

## Doel
ScalpAI controleert de status van eigen live-orders read-only bij Bitvavo en verwerkt die via
de bestaande `LiveTradingLedger`. Er wordt niets ingediend, gewijzigd of geannuleerd. Er is nog
geen runtime-wiring, configuratie, achtergrondtaak, API-endpoint of frontend.

## Scope
- `backend/app/live_trading/exchange.py`: provider-neutraal contract.
  - `ExchangeOrderReader.get_order(market, *, exchange_order_id | client_order_id)`.
  - `ExchangeOrderView`: strikte, frozen DTO. Alleen Decimal en timezone-aware UTC. Fills zijn
    `LiveFill` met `source=REST_ORDER`, van dezelfde market en exchange-order, met unieke fill-ID's.
  - `ExchangeOrderRead`: gesloten uitkomst `found`, `not_found`, `unavailable`, `rate_limited` of
    `invalid_payload`. Bij `invalid_payload` geeft `defect` aan of de identiteit (`identity`),
    het orderdeel (`order`) of een fill (`fill`) ongeldig is.
- `backend/app/live_trading/bitvavo/` (`client.py`, `mapping.py`): de Bitvavo-adapter.
- `LiveTradingLedger.orders_requiring_reconciliation()`: een additieve read-methode.
- `backend/app/live_trading/reconciliation.py`: `OrderReconciler(ledger, reader, clock)`.
- `backend/pyproject.toml`: `httpx>=0.27,<1` is van dev naar runtime verplaatst. Een async
  HTTP-client is nodig voor REST. Het pakket was al aanwezig als dev-dependency (FastAPI
  TestClient), dus er komt geen nieuw pakket bij.

Buiten scope: settings, env-variabelen, runtime-wiring, scheduler, Get orders, trade history,
accountstream, orderindiening, annuleren, API, frontend, migraties en wijzigingen aan
025B-mutatiegedrag.

## Bitvavo-client
- Alleen `GET https://api.bitvavo.com/v2/order` met `market` plus `orderId` of `clientOrderId`.
  Er is geen generieke request-methode. De publieke methoden zijn alleen `get_order` en `aclose`.
  Redirects worden niet gevolgd.
- Ondertekening: headers `Bitvavo-Access-Key`, `Bitvavo-Access-Timestamp`,
  `Bitvavo-Access-Signature` en `Bitvavo-Access-Window`.
  - Signature = hex(HMAC-SHA256(secret, timestamp + "GET" + "/v2/order?" + query + "")).
  - De querystring heeft een vaste volgorde: `market`, daarna `orderId` of `clientOrderId`.
  - De toegestane tekens zijn beperkt (gevalideerd vóór het versturen). Daardoor is de
    ondertekende query byte-identiek aan de verzonden query.
  - Klok en window (1–10000 ms) zijn injecteerbaar.
- Key en secret komen als `SecretStr` binnen via de constructor. Ze verschijnen niet in logs,
  exceptions of `repr`, en de signature ook niet.

## Mapping
| Bitvavo `status` | `ExchangeStatus` |
|---|---|
| `new` | `new` |
| `awaitingTrigger` | `awaiting_trigger` |
| `partiallyFilled` | `partially_filled` |
| `filled` | `filled` |
| `canceled` | `canceled` |
| `expired` | `expired` |
| elke andere waarde | `invalid_payload` (defect `order`) |

- Ordertypes: `limit`, `market`, `stopLoss`, `stopLossLimit`, `takeProfit` en `takeProfitLimit`
  worden `limit`, `market`, `stop_loss`, `stop_loss_limit`, `take_profit` en `take_profit_limit`.
- Bedragen worden geparseerd via de bestaande `BitvavoDecimal`: alleen strings, geen floats en
  geen NaN of Infinity. JSON-floats, `NaN` en `Infinity` in de body geven `invalid_payload`.
- Timestamps in milliseconden worden UTC.
- Fills: `id`, `timestamp`, `amount`, `price`, `taker`, `settled`, `fee` en `feeCurrency`.
  - Een settled fill zonder `fee` of `feeCurrency` geeft `invalid_payload` (defect `fill`).
  - Bij een niet-settled fill worden `fee` en `feeCurrency` niet doorgegeven.
- Wijkt `market`, `orderId` of `clientOrderId` in de response af van de request, dan geeft dat
  `invalid_payload` (defect `identity`). Ook een onleesbare body geldt als niet-geverifieerde
  identiteit.
- Ontbrekende verplichte velden of een negatieve `feePaid` geven `invalid_payload` (defect
  `order`).

## Uitkomsten van de client
| Situatie | Uitkomst |
|---|---|
| HTTP 200 met geldige order | `found` |
| HTTP 429 | `rate_limited` |
| `errorCode` 240 | `not_found` |
| Andere `errorCode` | `unavailable` |
| Timeout, transportfout, 5xx, 3xx of een andere niet-200-status | `unavailable` |
| Ongeldige of afwijkende payload | `invalid_payload` |

## Reconciliatie
`orders_requiring_reconciliation()` geeft de orders gesorteerd op (`created_at`, `id`) en bevat:
- orders met status `submitting`, `unknown`, `open` of `partially_filled`;
- orders met `totals_pending`;
- terminale orders met een geboekte, niet-settled fill;
- orders met een terminale `exchange_status` terwijl de lokale status niet terminaal is.

Prepared-orders zitten er nooit in. Een lokaal verlopen, nooit ingediende entry heeft geen
exchange-ID en is terminaal, en is dus ook geen kandidaat.

`OrderReconciler.run_cycle()` doet per order één cyclus:
1. Opzoeken op `exchange_order_id` als die bekend is, anders op `client_order_id`.
   `observed_at` is de klokwaarde direct vóór het versturen van de request.
2. Eerste read:
   - `not_found`, `unavailable`, of `invalid_payload` zonder geverifieerde identiteit: geen
     ledgermutatie. Een `not_found` is geen bewijs van niet-bestaan.
   - Geverifieerde identiteit met een ongeldige order of fill: incident `ORDER_CONFLICT` of
     `FILL_CONFLICT`, uitkomst `conflict`, geen boeking.
   - Afwijkende side, ordertype, client-ID of TIF ten opzichte van de lokale order: incident
     `ORDER_CONFLICT`, uitkomst `conflict`, geen boeking en geen snapshot. Voor een stop-loss
     zonder lokale TIF wordt de TIF niet vergeleken.
   - Order nog niet gekoppeld: eerst `apply_order_snapshot` om de identiteit te koppelen. Voor een
     terminale order zonder geboekte fills opent de ledger daarbij een `ORDER_TOTALS`-incident.
     Dat is verwacht: zonder fills kloppen de totalen nog niet.
   - Elke fill wordt geboekt met `record_fill` (bron `REST_ORDER`).
3. Daarna een nieuwe read. `apply_order_snapshot` wordt alleen toegepast als de fills-set
   (id, amount, settled, fee) identiek is aan die van de vorige read. Zo niet, dan worden de
   nieuwe of gewijzigde fills geboekt en wordt opnieuw gelezen, maximaal 3 reads in totaal.
   Blijft de set instabiel, dan is de uitkomst `unstable`, zonder snapshot en zonder incident.
   Een snapshot certificeert dus nooit totalen die vóór de boeking van de fills zijn
   waargenomen.
4. `rate_limited` stopt de hele cyclus. Resterende orders worden niet bevraagd en staan in
   `skipped`.
5. Een `LiveLedgerError` geeft `ledger_rejected` (gelogd zonder secrets); de cyclus gaat verder.

Het resultaat is een frozen `ReconciliationReport` met per order `reconciled`, `not_found`,
`unavailable`, `rate_limited`, `unstable`, `conflict` of `ledger_rejected`.

De reconciler gebruikt alleen `orders_requiring_reconciliation`, `apply_order_snapshot`,
`record_fill` en `open_incident`. Hij maakt nooit orders aan, annuleert niets, wijzigt nooit
trading-state, sluit nooit incidenten, geeft nooit zelf reserveringen vrij en vult geen
ontbrekende fills aan met schattingen. WebSocket-data wordt niet gebruikt.

## Beslissingen en beperkingen
- `reconciled` betekent alleen dat een consistente snapshot aan de ledger is aangeboden. De
  ledger bepaalt het effect: verouderde snapshots worden genegeerd, en afwijkende totalen
  geven `totals_pending` en een incident.
- Een `invalid_payload` zonder geverifieerde identiteit wordt `unavailable` (geen mutatie). Met
  geverifieerde identiteit wordt het `conflict` (incident).
- Een `ValueError` van de reader (bijvoorbeeld een ongeldige queryparameter) wordt
  `unavailable`.
- Incidenten krijgen een nieuwe UUID. Herhaalde cycli kunnen dus meerdere incidenten openen voor
  hetzelfde, nog niet opgeloste conflict.
- De client valideert marktnamen (alleen `<BASE>-EUR`) en ID's met een beperkte tekenset.
  Afwijkende markten of ID-formaten worden daardoor niet bevraagd (`unavailable`).
- De naam van het veld `restatementReason` is niet extern bevestigd.
- De signature-test berekent de verwachte waarde met `hmac` uit de standaardbibliotheek, met
  vaste klok, key en secret.

## Bronnen
- Bitvavo API-documentatie, Get order: `GET /v2/order` (docs.bitvavo.com).
- Bitvavo-foutcodes: docs.bitvavo.com/docs/errors/. `errorCode` 240 betekent dat de order niet is
  gevonden (of niet meer actief is). De bijbehorende HTTP-status is niet bevestigd; de client
  baseert zich alleen op de `errorCode`.
- Bitvavo-supportartikel 10122205636753 (ondertekening van REST-requests).

## Extern te bevestigen (blokkeert 025D, niet 025C1)
- Bevat Get order altijd de volledige fills-array, ook bij veel fills en bij
  canceled/expired-orders?
- Is `fills[].id` gelijk aan het trade-history-id en de WebSocket-`fillId`?
- Hoe lang zijn gesloten orders vindbaar, en werkt opzoeken via `clientOrderId` voor gesloten
  orders?
- De `errorCode` en HTTP-status voor "order not found" (aangenomen: `errorCode` 240).
- Het exacte ondertekeningsformaat voor de querystring (volgorde en encoding).
- Het fee-gedrag bij niet-settled fills: worden fee-velden weggelaten of als 0 gemeld?
- De exacte naam en waarden van `restatementReason`.
