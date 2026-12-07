# TASK-025C2 – Bitvavo Get orders en trade history, paginering en fill-recovery

Status: afgerond en gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt voort op [TASK-025C1](./TASK-025C1.md) en
[TASK-025B](./TASK-025B.md).

## Doel
ScalpAI doorzoekt per markt de order- en fillgeschiedenis bij Bitvavo, read-only. Gemiste fills
van bekende lokale orders worden idempotent via de bestaande `LiveTradingLedger` geboekt.
Onbekende eigen orders blokkeren de ledger. Er wordt niets ingediend, gewijzigd of geannuleerd.
Er is geen runtime-wiring, configuratie, scheduler, API-endpoint, frontend of migratie.

## Scope
- `backend/app/live_trading/exchange.py` (additief): `ExchangeOrderPage`, `ExchangeTrade`,
  `ExchangeTradePage`, `OperatorId` (int64) en het protocol `ExchangeHistoryReader` met
  `get_orders(market, *, limit, start=None, end=None)` en
  `get_trade_history(market, *, limit, start, end)`. Het C1-contract `ExchangeOrderReader` is
  ongewijzigd.
- `backend/app/live_trading/bitvavo/client.py`: `BitvavoOrderReader` kan precies drie vaste
  GET-requests ondertekenen en versturen: `/v2/order` (C1), `/v2/orders` en `/v2/trades`. Er is
  geen generieke requestmethode; het pad is nooit door de aanroeper te bepalen. Ondertekening,
  headers, window en het loggen zonder secrets zijn gedeeld met C1.
- `backend/app/live_trading/bitvavo/mapping.py`: `map_order_page` en `map_trade_page`.
- `backend/app/live_trading/history_reconciliation.py`: `HistoryScanner`, `trade_windows` en het
  scanrapport.
- `backend/app/live_trading/service.py` (additief, geen wijziging van bestaande mutaties):
  `order_by_exchange_id`, `order_by_client_id` (alleen-lezen) en `open_incident_once`, een
  idempotente variant van `open_incident`.
- `backend/app/infrastructure/persistence/live_repository.py`: `find_order_by_client_id`.

## Queries
Queryvolgorde ligt vast, zodat de ondertekende query byte-identiek is aan de verzonden query:
`market`, `limit`, `start`, `end`. Signature = HMAC-SHA256(secret, timestamp + "GET" + pad +
"?" + query), zoals in C1.

- `limit` is een int van 1 t/m 1000 (geen bool).
- `start`/`end` zijn timezone-aware en hele milliseconden na de epoch. Ze worden exact
  omgerekend, nooit afgerond en nooit via float. `start` ligt niet na `end`.
- Get trade history vereist `start` en `end`, met een venster van hoogstens 24 uur.
- Er worden geen ID-cursors (`orderIdFrom/To`, `tradeIdFrom/To`) gebruikt en nooit de
  deprecated `tradeId`. De semantiek ervan is niet bevestigd, zie Paginering.
- Ongeldige argumenten geven een `ValueError` vóór er een request wordt verstuurd.

## Mapping
Get orders (`map_order_page`):
- De response moet een lijst zijn. Elk item moet de gevraagde `market` en een `orderId` van
  1–64 tekens hebben, anders is de hele pagina `invalid_payload` (identity).
- Een item zonder `clientOrderId` is extern: alleen het `orderId` wordt doorgegeven
  (`external_order_ids`). Bitvavo geeft `clientOrderId` alleen terug als die is gezet; ScalpAI
  zet hem altijd.
- Elk ander item wordt exact als een C1 Get order gemapt (status, ordertype, bedragen, fills met
  `source=REST_ORDER`). Eén ongeldig item maakt de hele pagina ongeldig.
- Dubbele `orderId`'s of meerdere markten in één pagina geven `invalid_payload`.
- Get orders kent geen `operatorId`; daarom wordt een onbekend order uit de orderlijst nooit aan
  ScalpAI toegeschreven.

Get trade history (`map_trade_page`):
- Velden: `id` → `fill_id`, `orderId` → `exchange_order_id`, `clientOrderId` (optioneel, UUID),
  `operatorId` (verplicht, strict int64), `timestamp` (ms → UTC), `amount`, `price`, `taker`,
  `settled`, `fee`, `feeCurrency`. Fills krijgen `source=REST_TRADES`.
- `side` wordt niet gelezen: de betekenis in trade history is niet bevestigd.
- Een settled trade zonder `fee` of `feeCurrency` wordt geweigerd. Bij een niet-settled trade
  worden fee en feeCurrency niet doorgegeven.
- Floats, NaN, Infinity, ontbrekende velden, een ongeldige `clientOrderId`, een `operatorId`
  buiten int64 of een andere markt geven `invalid_payload` voor de hele pagina.
- Een negatieve fee (rebate) wordt geweigerd, zoals in C1: het interne model kent alleen
  niet-negatieve fees.

Uitkomsten per pagina: `found`, `rate_limited`, `unavailable` of `invalid_payload`. HTTP 429
geeft `rate_limited`. Timeout, transportfout, 5xx, 3xx, een andere 4xx of een `errorCode` geeft
`unavailable`. Errorcode 240 ("order not found") heeft geen betekenis voor een lijstread en geeft
ook `unavailable`.

## Paginering (fail-closed)
De aangeleverde documentatie zegt: Get orders sorteert van nieuw naar oud; Get trade history
heeft een venster van hoogstens 24 uur; `limit` is 1–1000. Niet bevestigd zijn de inclusiviteit
van `start`/`end`, de sorteersleutel (aanmaak- of wijzigtijd), het filterveld van `start`/`end`
bij Get orders, de retentie en de semantiek van de ID-cursors. Daarom:

- Een bereik wordt gesplitst in vensters van hoogstens 24 uur, van nieuw naar oud, die elkaar
  1 ms overlappen (`trade_windows`). Een scan omvat hoogstens 31 vensters.
- Per venster wordt achteruit in de tijd gepagineerd. De volgende `end` is de oudste timestamp
  van de pagina **plus 1 ms**. Dit wijkt bewust af van de regel "`end` = oudste timestamp,
  inclusief": bij een inclusieve `end` levert beide hetzelfde op, maar bij een exclusieve `end`
  zou "oudste timestamp" trades met precies die milliseconde missen. Met +1 ms is de stap
  verliesvrij onder beide interpretaties. De overlap wordt ontdubbeld op
  `(market, orderId, fillId)`.
- Een pagina die niet nieuw-naar-oud gesorteerd is, of een trade buiten `[start, end]` bevat,
  geeft `failed` met `invalid_payload`; er wordt niets van die pagina geboekt.
- Een pagina korter dan `limit` beëindigt het venster als `exhausted_unconfirmed`. Dat is nooit
  gegarandeerde dekking.
- `incomplete` en stoppen, zonder ID-cursor-fallback, bij: een volle pagina met één timestamp,
  een pagina zonder nieuwe fills, een `end` die niet daalt, of het bereiken van `max_pages`
  (standaard 50). Zo is een oneindige lus uitgesloten.
- Get orders wordt per markt één keer gelezen over `[start, end]`. Een volle pagina is
  `incomplete`, omdat veilig doorbladeren zonder bevestigde cursor niet kan.
- De scanuitkomst is op zijn best `completed_unconfirmed`, nooit "volledig".

## Ownership
- Een fill of orderlijst-item hoort bij ScalpAI alleen bij een exacte match op een lokale order
  met dezelfde `market` en `exchange_order_id`. Is daarbij een `clientOrderId` bekend die afwijkt
  van de lokale, dan volgt een `ORDER_CONFLICT`-incident en wordt niets geboekt.
- Matcht alleen de `clientOrderId` met een lokale order zonder `exchange_order_id` in dezelfde
  markt met status `submitting` of `unknown`, dan wordt die order als `unresolved` gerapporteerd.
  Er wordt niets geboekt: de C1 Get order-reconciler koppelt de identiteit. Zolang die koppeling
  in dezelfde scan niet door de C1-cyclus als `reconciled` is bevestigd, is de scanuitkomst
  `incomplete`.
- Bij elke andere status (zoals `prepared`, een na expiratie vrijgegeven `expired`-entry,
  `open` of `canceled` zonder exchange-identiteit) koppelt de C1-reconciler nooit. Exchange-bewijs
  voor zo'n order geeft daarom direct een `ORDER_CONFLICT`-incident en blokkade. Er wordt niets
  geboekt, gekoppeld of vrijgegeven. Hetzelfde geldt als de lokale order al een ander
  `exchange_order_id` of een andere markt heeft.
- Een trade zonder lokale match met de `operatorId` van ScalpAI is een onbekend eigen order. Dat
  geeft per order één `ORDER_CONFLICT`-incident via `open_incident_once`; de beschrijving bevat
  markt en `orderId`, zodat een herhaalde scan geen tweede open incident maakt. Er wordt niets
  geboekt en niets geïmporteerd.
- Elke andere trade of order is extern en wordt alleen geteld.
- De `operatorId` is een verplichte int64-constructorparameter van `HistoryScanner`. Er is geen
  environment setting; de aanroeper (latere runtime-wiring) levert hem aan. Hij staat niet in
  `repr`.
- Een orderlijst-item van een afgesloten lokale order (filled, canceled of expired, zonder
  `totals_pending`) met een andere exchange-status geeft `ORDER_CONFLICT`. Zo'n order wordt door
  de C1-reconciler niet opnieuw bekeken.

## Boeking en bevestiging
- Fills worden uitsluitend via `record_fill` geboekt: `REST_ORDER` uit Get orders en
  `REST_TRADES` uit trade history. Idempotentie, settlement, `FILL_CONFLICT` en
  `totals_pending` zijn het bestaande 025B-gedrag.
- Een `LiveLedgerError` wordt als ledger-conflict gerapporteerd en gelogd (alleen de vaste
  ledgertekst); de scan gaat door.
- Na een scan zonder rate limit draait optioneel één cyclus van de C1 `OrderReconciler`
  (`confirmer`). Alleen die bevestigt ordertotalen via snapshots die ná de boeking zijn
  waargenomen. De scanner schat geen totalen en simuleert geen snapshot.
- De scanner gebruikt alleen `order_by_exchange_id`, `order_by_client_id`, `record_fill` en
  `open_incident_once`. Hij maakt geen orders aan, annuleert niets, wijzigt geen trading-state,
  geeft geen reserveringen vrij en sluit geen incidenten.

## Scanrapport
`HistoryScanReport` bevat per markt en venster (`WindowScan`): bron (`orders` of `trades`),
grenzen, pagina's, `fetched`, `processed`, `deduplicated`, `rejected`, `external`, `coverage`
(`exhausted_unconfirmed`, `incomplete`, `failed`, `skipped`) en de eventuele read-uitkomst. Verder
de onbekende eigen orders, de unresolved en conflicterende lokale orders en het C1-rapport.

Uitkomst (in volgorde van prioriteit): `rate_limited`, `ledger_conflict`, `unknown_own_order`,
`invalid_payload`, `unavailable`, `incomplete`, `completed_unconfirmed`. Een 429 stopt alle
verdere requests van de scan; resterende vensters zijn `skipped` en er volgt geen C1-cyclus.
Er zijn geen automatische retries.

## Bekende beperkingen
- Trades met Price Guarantee worden volgens de documentatie niet door Get trade history
  teruggegeven. Fills daarvan worden alleen via Get order (C1) gezien.
- Een `FILL_CONFLICT` die `record_fill` zelf opent, gooit geen fout en is dus niet in het
  scanrapport zichtbaar. Hij blokkeert wel de ledger.
- Gelijkheid van trade-history `id` en Get order `fills[].id` is niet bevestigd. Zijn ze
  verschillend, dan kan een fill dubbel geboekt worden; de bestaande ordertotaal- en
  positiecontroles blokkeren dan, er wordt niets vrijgegeven. Dit blokkeert 025D.
- Rebates (negatieve fee) worden geweigerd als `invalid_payload`.
- Er is geen persistent cursorcheckpoint en geen migratie; een scan begint altijd opnieuw op de
  opgegeven grenzen.
- Eén niet-mapbaar item maakt de hele pagina `invalid_payload`, ook als het een extern item is.
  Fill-recovery voor die markt faalt dan bij elke scan zolang het item in het bereik valt. Dit
  is bewust fail-closed. Volgens de bevestigde documentatie (zie "Bevestigd in de documentatie")
  kan dit alleen gebeuren als Bitvavo afwijkt van zijn eigen schema: er bestaan geen andere
  statussen dan de zes gemapte, en `clientOrderId` is altijd een UUID. Een waarde buiten het
  schema is een contractbreuk en geen extern item, dus versoepeling (het item als extern
  overslaan) is niet doorgevoerd. Get orders kent bovendien geen `operatorId`, zodat herkomst
  daar niet bewijsbaar is.

## Bevestigd in de documentatie
Gecontroleerd op 7 december 2026 tegen de officiële Bitvavo API-documentatie. De pagina's gaven
bij direct ophalen HTTP 403. De inhoud is daarom gelezen via de zoekindex van de officiële pagina's
(gecrawld tussen oktober en november 2026), niet via een live account.
- Orderstatus, [Get order](https://docs.bitvavo.com/docs/rest-api/get-order/) en
  [Get orders](https://docs.bitvavo.com/docs/rest-api/get-orders/): "Possible values: [new,
  awaitingTrigger, canceled, expired, filled, partiallyFilled]". Dit zijn precies de zes
  statussen die de C1-mapping (`STATUSES` in `bitvavo/mapping.py`) kent. `rejected` bestaat
  niet als orderstatus. De [order lifecycle](https://docs.bitvavo.com/docs/order-lifecycle/)
  noemt dezelfde zes. Daar staan ook redenen bij annulering
  (`decrementOnSelfTradePrevention`, `cancelOnSelfTradePrevention`); dat zijn geen statussen.
- `clientOrderId`, [Create order](https://docs.bitvavo.com/docs/rest-api/create-order/): type
  `string<UUID>`. Voor de FIX API (`ClOrdID`) geldt "Must be a valid UUID". Een order van een
  andere tool op hetzelfde account heeft dus ofwel geen `clientOrderId` en is dan extern, ofwel
  een UUID. Een `clientOrderId` die geen UUID is, valt buiten het schema.

Wordt het schema later uitgebreid, dan faalt de scan zichtbaar als `invalid_payload` en wordt er
niets geboekt of vrijgegeven. De statuslijst moet bij 025D opnieuw tegen de dan actuele
documentatie worden gecontroleerd.

## Extern te bevestigen (blokkeert live-gebruik en 025D, niet 025C2)
- Inclusiviteit van `start` en `end` bij Get orders en Get trade history. Eenmalig te testen met
  `start` = `end` = timestamp van een bekende trade.
- Gedrag en inclusiviteit van `orderIdFrom/To` en `tradeIdFrom/To`, en of die een veilige
  cursor bij een volle pagina met één timestamp vormen.
- Sorteersleutel en filterveld (`created` of `updated`) van Get orders.
- Retentie: hoe ver terug zijn orders en trades opvraagbaar.
- Is trade-history `id` gelijk aan Get order `fills[].id` (en aan WebSocket `fillId`)?
- Betekenis van `side` in trade history.
- Of `operatorId` altijd aanwezig is voor orders die via de API zijn geplaatst.
- Of het live gedrag overeenkomt met de gedocumenteerde statuslijst en het UUID-formaat van
  `clientOrderId` (zie "Bevestigd in de documentatie"). Hercontrole bij 025D.

## Acceptatiecriteria
1. Alleen vaste `GET /v2/orders` en `GET /v2/trades` zijn toegevoegd; C1 Get order werkt
   ongewijzigd. Er is geen generieke requestmethode.
2. Signatures zijn getest met deterministische fixtures. Key, secret en signature staan niet in
   logs, fouten of `repr`.
3. `limit` is begrensd op 1–1000, trade-history-vensters zijn hoogstens 24 uur, tijdgrenzen zijn
   exacte hele milliseconden in UTC.
4. Boundary-overlap wordt gededupliceerd. Een herhaalde of ongeordende pagina, een pagina buiten
   het venster, of uitputting van het paginabudget eindigt veilig als `incomplete` of `failed`,
   nooit als stil succes en nooit als oneindige lus. Afwijking: er is geen bevestigde ID-cursor,
   dus een volle pagina met één timestamp eindigt als `incomplete` in plaats van door te
   bladeren.
5. Een herhaalde scan verandert geen totalen; een gewijzigde herhaling geeft `FILL_CONFLICT` en
   blokkade.
6. Alleen fills van exact gekoppelde lokale orders worden geboekt. Externe orders worden niet
   geïmporteerd. Een onbekend eigen order geeft één herhaalveilige `ORDER_CONFLICT`-blokkade.
   Een onduidelijke match (`submitting` of `unknown` zonder exchange-identiteit) wordt als
   unresolved gerapporteerd en houdt de scan `incomplete` tot Get order hem koppelt.
   Exchange-bewijs voor een niet-koppelbare lokale order (bijvoorbeeld `prepared` of vrijgegeven
   `expired`) geeft `ORDER_CONFLICT`.
7. Niet-settled fills hebben geen fee; settled fills zonder fee of feeCurrency worden geweigerd.
8. Ordertotalen worden alleen via de C1-reconciler bevestigd.
9. 429 stopt de scan. Timeout, transportfout, 5xx en ongeldige payload geven een expliciet
   niet-succesresultaat zonder mutatie.
10. Tests gebruiken `httpx.MockTransport` of een fake reader, nooit netwerk of een live account.
    Ledgerintegratietests gebruiken het geïsoleerde PostgreSQL-schema.
11. Geen wijziging aan orderuitvoering, paper, risk, signals, API, schema, migraties of
    025B-mutatiegedrag.
12. Deze documentatie noemt de open paginerings-, grens-, retentie- en Price Guarantee-punten.

## Tests
- `backend/tests/test_bitvavo_order_history.py`: queryopbouw en signatures, argumentvalidatie,
  mapping van orders en trades, ongeldige payloads, foutuitkomsten en het niet lekken van secrets.
- `backend/tests/test_live_trade_history_reconciliation.py`: vensters, paginering en dedupe,
  fail-closed stops, rate limit, ownership, conflicten, de toegestane ledgeroperaties, de
  C1-bevestiging en ledgerintegratie (herhaalde en gewijzigde scans, idempotent incident).
- `backend/tests/test_bitvavo_order_reader.py`: de C1-test op het publieke oppervlak van de
  reader verwacht nu ook `get_orders` en `get_trade_history`.
