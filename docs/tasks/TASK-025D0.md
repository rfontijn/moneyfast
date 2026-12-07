# TASK-025D0 – Voorwaarden voor gecontroleerde Bitvavo-orderindiening

Status: afgerond; besluit vastgesteld op 2026-12-07.

Onderdeel van [TASK-025](./TASK-025.md). Dit document is het toetsbare go/no-go-besluit voor
025D. Het autoriseert de bouw van 025D1 en 025D2, maar geen live-gebruik.

## Besluit

**GO voor de bouw van 025D1 en 025D2. NO-GO voor live-gebruik totdat 025E de
[go-livevoorwaarden](#restrisicos-en-go-livevoorwaarden) afdekt.**

De Bitvavo-vragen D0-01 t/m D0-12 zijn met documentatie niet of maar gedeeltelijk bewezen. Dit
document behandelt ze daarom ook niet als bewezen. Elk punt is gesloten met een ontwerpbesluit
dat bij elk mogelijk antwoord van Bitvavo veilig blijft. Dat gebeurt op drie manieren: het
ongunstigste geval wordt aangenomen, afwijkingen worden via REST-reconciliatie gedetecteerd en
het systeem faalt gesloten. Gesloten falen betekent: een incident, blokkade, een vastgehouden
reservering en nooit een tweede order. D0-13 en D0-14 zijn als interne ontwerpbesluiten
vastgesteld. Zie [Besluiten per matrixpunt](#besluiten-per-matrixpunt).

- **025D1:** offline orkestratie, statusmachine, ledger- en contractwijzigingen en de
  C2-single-source-wijziging, uitsluitend met een fake exchange.
- **025D2:** de beperkte Bitvavo-schrijfadapter voor `POST /v2/order`, met contracttests op
  vastgelegde fixtures. De adapter staat standaard uit en wordt niet aan runtime of API
  gekoppeld.
- **Live-gebruik:** pas na 025E en de go-livevoorwaarden. Een verificatievlag vervangt geen van
  die voorwaarden.

Dit besluit is gebaseerd op officiële Bitvavo-documentatie, vastgelegd in blijvende
Internet Archive-snapshots van 7 december 2026 (zie de bronnenlijst en bijlage A), en op de huidige
lokale contracten. Dat is geen live-accounttest of schriftelijke bevestiging van Bitvavo. Mocks,
lokale tests en een geslaagde WebSocket-reconnect zijn geen exchangebewijs.

## Bewijs en bronnen

De REST-documentatie hieronder betreft Bitvavo REST API v2 (paden zonder `/v2`-prefix in de docs,
bijvoorbeeld `POST /order`); de pagina's publiceren geen contractversie naast v2.

### Reproduceerbaarheid en bewijsstatus

Direct ophalen van `docs.bitvavo.com` gaf HTTP 403. Een eerdere raadpleging via een zoekindex
legde geen query's, resultaatlinks of fragmenten vast en wordt daarom **niet** als bewijs gebruikt.
In plaats daarvan is op 2026-12-07 via de Internet Archive "Save Page Now"-functie
(`https://web.archive.org/save/<officiële URL>`) van elke bron een blijvende, getimestampte
snapshot gemaakt. De kolom "Snapshot" bevat die permalinks; de inhoud is na het archiveren gelezen
en elke claim hieronder is tegen die snapshot gecontroleerd. Bijlage A citeert per claim het
letterlijke bronfragment met de sectie of het schemaveld waar het staat.

Reproduceren: open de snapshotlink en zoek het in bijlage A geciteerde fragment. Wie een nieuwere
versie wil vergelijken, opent de officiële URL of maakt opnieuw een archiefsnapshot en legt
afwijkingen met datum vast. Een latere wijziging van de live pagina verandert de gearchiveerde
inhoud niet.

Wat deze vastlegging wél en niet bewijst: zij toont wat Bitvavo op 2026-12-07 publiceerde. Zij
bewijst geen ongedocumenteerd randgeval, geen exchangegedrag dat afwijkt van de docs en geen
toekomstige stabiliteit. Kolom "Wat zij niet bevestigt" en de blockermatrix blijven daarom
leidend. Leg bij schriftelijke Bitvavo-bevestiging de concrete vraag, het antwoord, de datum en een
blijvend controleerbare referentie vast, zonder accountgegevens of credentials op te nemen.
Waar de documentatie een punt niet bewijst, gaat het besluit uit van het ongunstigste geval.
Een antwoord van Bitvavo dat een besluit tegenspreekt, heropent dat punt vóór live-gebruik.

| Ref. | Officiële bron; endpoint | Snapshot (2026-12-07, UTC) | Wat de bron bevestigt | Wat zij niet bevestigt |
|---|---|---|---|---|
| S1 | [Create order](https://docs.bitvavo.com/docs/rest-api/create-order/), `POST /v2/order` | [20261207221326](https://web.archive.org/web/20261207221326/https://docs.bitvavo.com/docs/rest-api/create-order/) | Ordervelden, `limit`, `stopLoss`, `amount`, `price`, `triggerAmount`, `triggerType`, `triggerReference`, `timeInForce`; mogelijke TIF-waarden zijn GTC, IOC en FOK. `operatorId` is `integer<int64>` en verplicht. `clientOrderId` moet uniek zijn "across open orders". `codGroupId` is optioneel. | Geen volledige garantie over FOK-partials wanneer prijsbescherming of een andere annulering ingrijpt; geen precieze orderacceptatie bij base-fees; geen uniciteit van `clientOrderId` na terminale status. |
| S2 | [Get markets](https://docs.bitvavo.com/docs/rest-api/get-markets/), `GET /v2/markets` | [20261207221348](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-markets/) | Marktmetadata bevat onder meer `minOrderInBaseAsset`, `minOrderInQuoteAsset`, `quantityDecimals`, `notionalDecimals`, `tickSize` en `orderTypes`. | Niet hoe elk minimum wordt toegepast op een getriggerde `stopLoss`, of de actuele regels bij de latere submit nog geldig zijn. |
| S3 | [Get market fees](https://docs.bitvavo.com/docs/rest-api/get-market-fees/), `GET /v2/account/fees` | [20261207221348](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-market-fees/) | Geeft `tier`, `volume`, `taker` en `maker` voor de account-/marktfee-tier. | Niet welke feevaluta elke individuele koop, stop-fill of rebate krijgt. |
| S4 | [Order lifecycle](https://docs.bitvavo.com/docs/order-lifecycle/), REST API v2 lifecycle-beschrijving (geen afzonderlijke endpoint) | [20261207221416](https://web.archive.org/web/20261207221416/https://docs.bitvavo.com/docs/order-lifecycle/) | FOK kan `expired` worden wanneer niet aan de voorwaarde is voldaan. Execution price protection geldt ook voor FOK-limitorders. De documentatie geeft een voorbeeld van een limitorder die deels vult voordat de rest door referentieprijsbescherming wordt geannuleerd. | Geen expliciete uitspraak dat een FOK-limit nooit een partiële fill kan opleveren onder elke beschermings- of afwijzingsroute. |
| S5 | [Get order](https://docs.bitvavo.com/docs/rest-api/get-order/), `GET /v2/order` | [20261207221350](https://web.archive.org/web/20261207221350/https://docs.bitvavo.com/docs/rest-api/get-order/) | Lookup via `orderId` of `clientOrderId`; `fills` wordt beschreven als "all fills for `orderId`". Order/fillstatussen en settlementvelden zijn beschreven; `fee`/`feeCurrency` ontbreken zolang `settled` false is; fees zijn negatief bij rebates. `disableMarketProtection` moet `false` zijn. | Geen retentiegarantie, geen expliciete volledigheid bij zeer veel fills of voor elke canceled/expired-order, en geen client-ID-lookupgarantie na terminale status. De response-eigenschap bewijst niet elk create-order-randgeval. |
| S6 | [Get orders](https://docs.bitvavo.com/docs/rest-api/get-orders/), `GET /v2/orders` | [20261207222609](https://web.archive.org/web/20261207222609/https://docs.bitvavo.com/docs/rest-api/get-orders/) | Orderlijst, `limit` (1–1000), `start`/`end` en `orderIdFrom`/`orderIdTo` zijn gedocumenteerd. | Geen vastgestelde retentie, inclusiviteit van grenzen of veilige cursorsemantiek voor volle pagina's met gelijke timestamps. |
| S7 | [Get trade history](https://docs.bitvavo.com/docs/rest-api/get-trade-history/), `GET /v2/trades` | [20261207221348](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-trade-history/) | Tradehistorie is begrensd tot maximaal 24 uur en aflopend op `timestamp` gesorteerd; tijd- en trade-ID-parameters zijn beschreven. Fees staan alleen bij settlement, `feeCurrency` is de valuta van de fee en rebates zijn negatieve fees. Price Guarantee-trades worden niet teruggegeven. | Geen retentie- of grensinclusiviteitgarantie. Zowel hier (`id`: "unique identifier of the fill") als in S5 (`id`: "identifier of this fill") heet het veld fill-ID, maar nergens staat expliciet dat beide waarden gelijk zijn; die gelijkheid blijft onbewezen. |
| S8 | [Handle errors](https://docs.bitvavo.com/docs/errors/) | [20261207221348](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/errors/) | Onder meer 205 (ongeldige parameterwaarde), 216 (onvoldoende saldo), 220 (`clientOrderId` bestaat al in de markt), 240 (order bestaat niet of is niet meer actief) en 109 (time-out; "may or may not have succeeded", eerst order opvragen vóór opnieuw indienen). | Niet dat een time-out, transportfout of ontbrekend orderresultaat bewijst dat een POST geen order heeft aangemaakt; niet hoe lang code 220 na een terminale order geldt. |
| S9 | [What is the operatorId and why is it required?](https://support.bitvavo.com/hc/en-us/articles/37469511891985-What-is-the-operatorId-and-why-is-it-required) | [20261207221352](https://web.archive.org/web/20261207221352/https://support.bitvavo.com/hc/en-us/articles/37469511891985-What-is-the-operatorId-and-why-is-it-required) (artikel bijgewerkt 2026-07-08) | `operatorId` is verplicht bij trading requests, een integer/int64 in de request-body, zonder default; Bitvavo adviseert een unieke waarde per bot/systeem en noemt 1 t/m 2^63−1. | Geen bevestiging dat het huidige lokale stringveld geldig is, noch van de precieze enforcement-/retentiesemantiek bij orderherstel. |

## Contractmatrix: entry en enige protective stop

“Bevestigd” hieronder betekent uitsluitend dat de genoemde documentatie het veld of algemene
gedrag beschrijft; het is geen autorisatie om orders te sturen. Waar de huidige lokale modellen
een contract niet kunnen uitdrukken, staat dat afzonderlijk vermeld.

| Onderwerp | FOK-limit-koop | Enige `stopLoss`-verkoop zonder `codGroupId` | Status / open vraag |
|---|---|---|---|
| Request en identiteit | `market`, `side=buy`, `orderType=limit`, `amount`, `price`, `timeInForce=FOK`, unieke lokale `clientOrderId`, verplicht numeriek `operatorId`. | `market`, `side=sell`, `orderType=stopLoss`, base-hoeveelheid, triggerinstellingen en `operatorId`; geen tweede verkooporder. | De algemene velden zijn in S1 beschreven. S9 bevestigt `operatorId` als verplicht int64; lokaal is `LiveApproval.operator_id` nu `ExternalId`/string en moet dat vóór uitvoering worden rechtgezet. Vraag Bitvavo of standalone `stopLoss` zonder `codGroupId` voor alle relevante markten is toegestaan en bevestig het concrete request-schema. |
| Trigger | Niet van toepassing op de limit-entry. | `triggerType=price`; S1 noemt `lastTrade`, `bestBid`, `bestAsk` en `midPrice` als `triggerReference`-waarden. `stopLoss` wordt na trigger een marketorder. | De veldwaarden zijn gedocumenteerd; de concrete triggerreferentie en -prijs moeten vooraf expliciet in de operatorgoedkeuring staan. Geen trigger garandeert een uitvoeringsprijs of fill. |
| Prijs- en hoeveelheidprecisie | Marktmetadata levert `tickSize` en `quantityDecimals`. | Dezelfde marktmetadata; `triggerAmount` is een prijsdrempel. | S2 bevestigt metadata, niet de acceptatieregels voor iedere stopparameter. Bevestig of `triggerAmount` precisie aan `tickSize`/`pricePrecision` voldoet en hoe base-hoeveelheid en eventuele quote-notional-minima worden getoetst op het moment van plaatsing. |
| Minima | Minimum base-hoeveelheid en minimum quote-notional komen uit de actuele marktmetadata. | Een stop moet beschermen wat werkelijk netto resteert, maar kan na base-fees onder de minimum base- of quote-notionalwaarde vallen. | S2 levert de metadata, maar niet hoe een market-type stop na trigger aan beide minima voldoet. Vraag welke marktprijs/reference wordt gebruikt voor het notionalminimum en wat er gebeurt als het netto saldo eronder ligt. |
| Fees en rebates | Accountfee-tier is opvraagbaar; fill-fees kunnen pas bij settlement bekend zijn. | Een verkoopfee in base kan de netto positie verder verkleinen. | S3 beschrijft feepercentages. S7 zegt dat een rebate als negatieve fee kan verschijnen. De lokale `LiveFill` accepteert geen negatieve fee en ondersteunt voor de ledger alleen base- of EUR-fees. Vraag naar feevaluta/rebates per koop en stop-fill, en hoe de netto basehoeveelheid definitief wordt. |
| Stop voor netto hoeveelheid | Entryfills kunnen fees in base hebben; bruto `filled_amount` is dan niet de verkoopbare netto positie. | De stop moet exact de bevestigde netto hoeveelheid afdekken. | **Open:** accepteert Bitvavo de volledige netto stophoeveelheid wanneer base-fees of een nog vastgehouden fee die hoeveelheid wijzigen? Wat als de hoeveelheid door `quantityDecimals` omlaag moet worden afgerond of onder het minimum valt? Geen afronding mag een deel van de positie onbeschermd laten. |
| FOK, expiry en partiële fill | Een niet-volledig gematchte FOK kan `expired` worden (S4). | De stop is geen FOK-entry en is geen noodverkoop. | **Open:** kan een FOK-limit toch een deel vullen als execution-/reference-price protection of een andere cancellation reason ingrijpt? S4 beschrijft partiële protectie-uitkomsten voor limitorders, maar beantwoordt deze FOK-combinatie niet. De ledger behandelt terminale partiële entry als `ENTRY_TERMS`-incident. |
| Prijsbescherming | De orderlifecycle beschrijft placement-, execution-, slippage- en reference-price-protection; voor limitorders kan annulering na een gedeeltelijke match optreden. | `stopLoss` wordt een marketorder na trigger; market protection beperkt uitvoerbare prijzen/hoeveelheden. | **Open:** exacte thresholds, welk gedrag voor de FOK-entry geldt en of beschermingsregels per markt/order-type verschillen. “Protection enabled” is geen gegarandeerde prijs of volledige uitvoer. |
| Afwijzing en onbekende uitkomst | S8 documenteert o.a. 205 en 216; FOK kan `expired` zijn. | Ook stopplaatsing kan worden afgewezen of een onzekere uitkomst hebben. | Bevestig welke foutcodes een definitieve afwijzing betekenen en welke orderstatus na iedere afwijzing volgt. Time-out/verbinding weg/lege response blijft onzeker totdat REST-identiteit en totalen zijn gecontroleerd; S8 zegt bij code 109 zelf dat de operatie "may or may not have succeeded". Code 240 hoort bij “order niet gevonden/niet meer actief”; dat is geen bewijs dat een onzekere POST nooit is verwerkt. |
| Idempotentie | Een UUID `clientOrderId` is nodig voor lookup. De documentatie noemt uniqueness onder open orders, geen POST-idempotency-key. | Gebruik een nieuwe, nooit hergebruikte UUID voor de enige stop. | Er is geen basis voor blind opnieuw versturen: na terminale status is uniqueness onder open orders geen garantie tegen een tweede order. Bevestig lookup op `clientOrderId` na terminale status en eventuele deduplicatie van Create order. |
| Fills en status | Lokale C1 kent `new`, `awaitingTrigger`, `partiallyFilled`, `filled`, `canceled`, `expired`. | Dezelfde REST-orderidentiteit/settlement is nodig om bescherming te bevestigen. | Statusschema en de claim “all fills” staan in S5; complete filldekking voor terminale orders en ongeacht omvang, plus retentie, staan niet vast. `restatementReason`/statusredenen zijn niet voldoende onderbouwd voor een veilige submitbeslissing. |
| Take-profit | Alleen een doel-/meldingswaarde in de goedkeuring. | Geen take-profitorder. | Ontwerpbesluit: nooit een tweede verkooporder of automatische noodverkoop. Het enige stop-loss beschermt de volledige netto positie; elke verdere exit is handmatig geautoriseerd in een latere scope. |

## Reconciliatiebewijs en herstel

| Punt | Huidig bewijs / gedrag | Blokker of vereiste beslissing |
|---|---|---|
| Volledige Get order-fills | S5 noemt een fills-object met de fills voor een `orderId`; C1 parseert alle ontvangen fills als `REST_ORDER`. | Laat Bitvavo schriftelijk bevestigen dat de response de volledige fillset bevat, ook bij canceled/expired-orders en ongeacht het aantal fills, zonder verborgen paginering/truncatie. Tot die bevestiging kan een ordertotalenmatch geen bewezen volledige boeking betekenen. |
| Lookup na onzekere submit | C1 kan zoeken op `clientOrderId` zolang de lokale exchange-ID ontbreekt. `not_found` doet geen ledgermutatie. | Bevestig dat een closed/canceled/expired-order na onzekere POST met die client-ID terug te vinden blijft en hoe lang. Een ontbrekend resultaat is nooit bewijs van afwezigheid. |
| Retentie | Geen voldoende bewijs voor retentieduur van Get order, Get orders of trade history. | Vraag per endpoint de retentie en de vindbaarheid van terminale orders/fills. Recovery moet langer beschikbaar blijven dan de maximale runtime-/operatorhersteltijd. |
| Tijdgrenzen en paginering | S6/S7 beschrijven tijdparameters, trade-ID-cursors en een history-window van maximaal 24 uur. C2 pagineert achteruit en eindigt `incomplete` als tijd alleen niet veilig verder kan. | Bevestig inclusiviteit van `start`/`end`, sortering, cursorgrenzen en volle pagina's met gelijke milliseconden. C2 heeft geen bewezen volledige dekking en geen persistent cursor. |
| REST-fill-ID gelijkheid | Niet bevestigd dat Get order `fills[].id` gelijk is aan trade-history `id`. C2 boekt momenteel zowel `REST_ORDER` als `REST_TRADES`; ledger-idempotentie gebruikt `(market, exchange_order_id, fill_id)`. | Dit is een dubbelboekingsrisico en blokkeert 025D. Kies één gezaghebbende boekbron en wijzig C2 vóór uitvoeringswerk als ID-gelijkheid niet aantoonbaar is. |
| WebSocket-ID | C3 gebruikt account-events alleen als trigger voor een C1-REST-cycle en boekt geen WebSocket-fill. | Gelijkheid van WebSocket `fillId` en REST-ID is geen voorwaarde zolang WebSocket-data niet wordt geboekt. Een reconnect triggert C1 maar garandeert geen replay of herstel van alle tijdens disconnect gemiste fills. |

### Variant bij onbewezen REST-ID-gelijkheid

Als Bitvavo de gelijkheid van order-fill-ID en trade-history-ID niet bevestigt, is de veilige
variant:

1. Alleen Get order `fills[]` (`REST_ORDER`) is gezaghebbende boekbron voor fills van gekoppelde
   orders.
2. Get orders en trade history mogen orders/evidence ontdekken, `operatorId` controleren en C1
   opnieuw laten lezen; ze roepen voor diezelfde order geen `record_fill` aan.
3. Een afwijkend trade-history-item leidt tot een C1-read en zo nodig incident, niet tot tweede
   fillboeking. `operatorId` is bewijs voor ownership/discovery, geen vervanging van de
   gezaghebbende fillbron.

**Besloten (D0-09):** deze variant wordt in 025D1 ingevoerd. Trade history levert geen
`REST_TRADES` meer voor ledgerboeking. Volledigheid van Get order wordt niet aangenomen maar via
de ordertotalen gecontroleerd (D0-07). Vindbaarheid na een onzekere submit wordt niet aangenomen:
een `unknown`-order wordt alleen handmatig vrijgegeven (D0-08).

## Ledger-, risk- en submitflow

De onderstaande volgorde beschrijft de vereiste latere flow; zij is geen bestaande runtime-wiring
en stuurt nu geen exchangecalls.

1. **Actuele risico-inschatting.** Maak een `RiskAssessmentInput` met actuele ticker, instrument,
   marktregels, accountfee-rate, portfolio en `evaluated_at`. `RiskEngine.assess()` controleert
   onder meer stale data, marktstatus, spread, fee-origin, exposure, daglimiet, minimums en
   precisie. Het is een pure, stateless adviesfunctie: `RiskAssessment` zegt expliciet dat het
   geen orderautorisatie of uitvoerprijs is. De output bevat geen hash/verwijzing waarmee de
   ledger de oorspronkelijke input en actualiteit kan verifiëren. Dat moet vóór 025D worden
   ontworpen; nooit een boolean “risk approved” als vervanging gebruiken.
2. **Tijdgebonden expliciete goedkeuring.** De operator keurt exact voorstel, markt, hoeveelheid,
   maximumprijs/kosten, stoptrigger, triggerreferentie en take-profit-melding goed tot een
   exclusieve expiry. Stopparameters en een uiterste beschermingspoging moeten al in deze
   goedkeuring zijn opgenomen; geen extra automatische toestemming na entry.
3. **Atomair reserveren.** `reserve_entry()` lockt state, daarna policy en allocatie, controleert
   ARMED/no open incidents, ongebruikte approval, orderidentiteit, voorwaarden en resterende cap,
   en schrijft approval, `prepared`-order en reservering in één transactie. `max_entry_cost()` is
   amount × limitprijs × (1 + max taker fee), naar boven afgerond op EUR-centen. Allocatie telt
   niet-gesloten positiekost en actieve/gehouden reserveringen mee.
   **De huidige ledger heeft geen standaardcap:** state start `disabled` en policy wordt apart
   ingesteld. Voor deze scope moet vóór reserveren aantoonbaar een totale policy van exact EUR
   100 actief zijn; geen invoer of configuratie-default mag dit stilzwijgend vervangen.
4. **Persistente submit-intent.** `mark_submitting()` lockt opnieuw en controleert voor de entry
   ARMED, geen open incidents en de actuele goedkeuringsperiode. De `submitting`-status wordt
   persistent voordat een toekomstige exchangecall start. Een tweede aanroep op dezelfde
   `prepared`-order faalt; er volgt geen tweede POST.
5. **Één POST.** Alleen een afzonderlijke, expliciet geautoriseerde schrijfadapter mag precies één
   ordercall doen. Alleen een geverifieerde response-identiteit kan later met C1/C2 aan de ledger
   worden gekoppeld. De write-adapter valt buiten D0 en vereist aparte toestemming.
6. **REST-bevestiging.** Gebruik C1 Get order om identiteit, status, fees en fills te controleren;
   gebruik C2 alleen volgens de uiteindelijk gekozen gezaghebbende boekbron. C3 kan alleen een
   C1-controle triggeren.

### Crash, duplicaat en onzekere POST

- Een crash na het committen van `submitting` kan vóór of na verzending zijn gebeurd. Herstel mag
  daarom nooit aannemen dat er niets is verzonden. Een recoverystap zet achtergebleven
  `submitting`-orders via `mark_unknown()` naar `unknown`; deze mutatie opent `UNKNOWN_SUBMIT`,
  blokkeert trading en houdt de reservering vast.
- `mark_unknown()` is alleen geldig vanaf `submitting`. De huidige C1-reconciler doet bij
  `not_found` juist geen mutatie. De toekomstige orkestratie moet dus de `submitting`-recovery
  expliciet uitvoeren en mag `not_found` niet interpreteren als toestemming om vrij te geven of
  opnieuw te submitten.
- Een time-out, transportfout, procescrash na verzending of onleesbaar/ambigue antwoord is
  onzeker: geen retry, reservering behouden, incident open en uitsluitend REST-hercontrole op de
  client-ID. Een confirmed order wordt door C1 bijgewerkt, maar incidents worden niet automatisch
  gesloten; handmatige afhandeling blijft nodig.
- Alleen een ondubbelzinnige, door Bitvavo-contract bevestigde afwijzing kan als afgewezen worden
  behandeld. Foutcode, HTTP-status en mogelijk reeds geaccepteerde order moeten als één
  contract worden vastgesteld. Geen ontbrekende response is een definitieve afwijzing.
- Concurrerende reserveringen worden beschermd door de ledger-lock en capcontrole. De policy
  moet exact EUR 100 zijn en omvat bestaande posities plus actieve/gehouden reserves. Een reserve
  wordt bij onzekerheid niet vrijgegeven.

## Entry-fill naar bevestigde bescherming

### Huidige ledgergrenzen

- Zodra een positieve entry-fill een positie creëert zonder matching stop, markeert
  `_reconcile_position()` `PROTECTION` en blokkeert nieuwe entries. Dit is onmiddellijke
  blokkering; de toekomstige flow mag deze niet opheffen om een stop te kunnen indienen.
- `register_protective_stop()` accepteert nu alleen een volledig `FILLED`, niet-`totals_pending`
  entry waarvan alle fills settled zijn; de stopamount moet exact `position.net_base` zijn, de
  trigger moet met de approval overeenkomen en er mag nog geen stop bestaan.
- `mark_submitting()` toetst bij een protective stop niet opnieuw dat trading `ARMED` is en
  incidentvrij is. Het controleert wel dat de entry FILLED is, totalen bevestigd zijn en de
  stopamount gelijk is aan de positie. Dit is een smalle bestaande ledgerroute voor bescherming
  tijdens een blokkade, geen algemene toestemming voor writes; toekomstige code moet deze
  uitzondering uitsluitend voor de enige protective stop gebruiken.
- Entry-netto wordt berekend uit fills minus base-fees. Fee-settlement kan vertraagd zijn; een
  unsettled fill maakt `register_protective_stop()` onbeschikbaar. Orderdetails die vóór het
  boeken van een fill zijn gelezen, bevestigen die fill niet; C1 leest opnieuw.

### Vereiste éénmalige beschermingspoging

1. De originele operatorgoedkeuring bevat vooraf de stoptrigger, referentie, maximale
   beschermingshoeveelheid en een exclusieve deadline voor precies één poging. De huidige
   `LiveApproval` bevat geen aparte protective-attempt-deadline of expliciete maximumhoeveelheid;
   die goedkeurings- en persistentieregels moeten later worden toegevoegd.
2. Wacht tot C1 een stabiele, complete fillset en settlement heeft bevestigd. Bereken bruto
   fills minus alle settled base-fees. Deze hoeveelheid moet gelijk zijn aan de ledgerpositie.
   Rond alleen voor vergelijking naar beneden op `quantityDecimals`; de afgeronde hoeveelheid
   moet exact gelijk zijn aan de netto positie. Als precisie/minimum een deel onbeschermd laat,
   wordt er geen stop gestuurd.
3. Registreer één stoporder met een nieuwe client-ID. De bestaande regel dat er geen eerdere stop
   mag zijn, voorkomt een tweede stop. De write-call is alleen toegestaan voor deze order, deze
   entry, de bevestigde netto hoeveelheid en de vooraf goedgekeurde voorwaarden. De
   `PROTECTION`-incident en blocked state blijven actief; de stop is geen reden om entries weer
   te openen.
4. Bij vertraagde settlement blijft C1 controleren; er is geen stop op bruto of geschatte
   hoeveelheid. Na de beschermingsdeadline: alarm, incident blijft open en operatorbeoordeling.
5. Als FOK onverwacht terminaal partieel is, registreert de ledger `ENTRY_TERMS` en
   `PROTECTION`. Het huidige stop-pad weigert dit omdat de entry niet FILLED is. Een latere
   expliciete, atomaire containment-route moet kunnen besluiten tot hoogstens één vooraf
   goedgekeurde stop voor de exact bevestigde netto positie zonder `ENTRY_TERMS`/`PROTECTION` of
   blocked state te wissen. Tot zo'n ledgerinvariant en exchangeacceptatie zijn bewezen, wordt
   geen automatische stop gestuurd voor dit pad; alarm en handmatige beoordeling zijn vereist.
6. Een stop-time-out of onbekende response wordt `unknown` met een `UNKNOWN_SUBMIT`- en/of
   `PROTECTION`-incident; de stoporder en positie blijven zichtbaar, de reservering blijft
   behouden en C1 mag alleen hercontroleren. Geen automatische verkoop, herindiening, tweede
   stop of handmatige incidentresolutie door de reconciler.
7. Een gedeeltelijk gevulde/geannuleerde stop laat mogelijk netto positie zonder bescherming
   achter. Geen tweede order: open incident, blocked state, alarm en handmatige beoordeling van
   positie plus resterende orders.

Take-profit blijft alleen een melding. Er komt geen take-profitverkooporder of automatische
noodverkoop.

## Toekomstige uitvoeringsgate

- De gate staat standaard dicht; PAPER blijft de standaardmodus.
- Geen echte write-call zonder: (a) geïmplementeerde en geteste besluiten uit dit document,
  (b) expliciete live-configuratie, (c) geldige tijdgebonden operatorgoedkeuring die bij actuele
  riskinput en exacte ordertermen hoort, (d) actuele succesvolle riskvalidatie, (e) actieve
  EUR-100-policy en (f) een reconciliatie-/incidentpad dat onzekerheid fail-closed behandelt.
- Een enkele boolean, een eligible `RiskAssessment`, een herverbinding of een ontbrekende order
  vervangt geen van deze voorwaarden.
- Vastgestelde splitsing: **025D1**, offline orkestratie, statusmachine en ledgeraanvullingen
  met uitsluitend fake exchange; daarna **025D2**, de beperkte Bitvavo `POST /v2/order`-adapter
  en afzonderlijke contracttests. D0 autoriseert de bouw van beide, maar geen live-gebruik.

## Bewijs-/blockermatrix

| ID | Punt en status | Concrete vraag aan Bitvavo of benodigde beslissing |
|---|---|---|
| D0-01 | FOK onder prijsbescherming — **besloten** (B-01) | Kan een FOK-limit na één of meer fills terminaal gedeeltelijk gevuld raken door execution/reference-price protection, self-trade prevention of een andere cancellation reason? Welke status, `filledAmount` en fills worden dan teruggegeven? |
| D0-02 | Stop zonder `codGroupId` — **besloten** (B-02) | Bevestig met officieel schema/support dat een standalone sell `stopLoss` op spot is toegestaan zonder `codGroupId`, met de gekozen trigger- en hoeveelheidvelden. |
| D0-03 | Trigger/prijs-/hoeveelheidprecisie — **besloten** (B-03) | Welke `tickSize`, `pricePrecision`, `quantityDecimals` en `notionalDecimals` gelden precies voor `triggerAmount` en stopamount? Welke rounding wordt geweigerd? |
| D0-04 | Base-/quote-minima voor stop — **besloten** (B-04) | Hoe worden minimum base en minimum quote-notional gecontroleerd voor een stopLoss-marketorder, bij plaatsing en na trigger? Welke referentieprijs bepaalt het notional? |
| D0-05 | Fees, feeCurrency en rebates — **besloten** (B-05) | Voor koop- en stopfills: welke feevaluta's zijn mogelijk, wanneer wordt fee settled, zijn negatieve rebates mogelijk, en kan base-fee de verkoopbare netto hoeveelheid wijzigen? Hoe wordt elke afwijking teruggegeven? |
| D0-06 | Stop voor de volledige netto hoeveelheid — **besloten** (B-06) | Accepteert Bitvavo een stop voor precies de resterende hoeveelheid na base-fees/settlement? Wat gebeurt er als die hoeveelheid op precisie of minimum niet exact past? |
| D0-07 | Fillset van Get order — **besloten** (B-07) | Is `fills[]` altijd compleet voor elk order, inclusief canceled/expired en zeer veel fills; is er pagination/truncation of een limiet? |
| D0-08 | Uncertain-submit lookup — **besloten** (B-08) | Hoe lang kan Get order een terminale order op `clientOrderId` terugvinden na onzekere POST? Is lookup gegarandeerd voor open én gesloten orders? |
| D0-09 | ID-gelijkheid order fills/trade history — **besloten** (B-09) | Zijn Get order `fills[].id` en Get trade history `id` altijd exact hetzelfde voor dezelfde execution, inclusief Price Guarantee? Zo niet, bevestig de single-source variant: alleen Get order boeken, trade history uitsluitend discovery/trigger. |
| D0-10 | Historiedekking, retentie en cursors — **besloten** (B-10) | Wat zijn retentie, `start`/`end` inclusiviteit, sortering en cursorgrenzen voor Get orders en Get trade history? Werken `tradeIdFrom/To` verliesvrij bij volle pagina's met dezelfde milliseconde? |
| D0-11 | `clientOrderId` idempotentie — **besloten** (B-11) | Bevestig uniqueness-scope en duplicate-POST gedrag nadat een eerdere order terminal is. S1 noemt uniciteit "across open orders", S8 code 220 "already exists in the market"; die formuleringen leggen de scope na terminale status niet eenduidig vast. Een client-ID die alleen tussen open orders uniek is, biedt geen retryveiligheid. |
| D0-12 | Afwijzingen/unknown outcomes — **besloten** (B-12) | Geef per orderfout de HTTP-status, `errorCode`, definitieve status en zekerheid dat geen order is geaccepteerd. Welke failures zijn ondubbelzinnig definitieve afwijzing versus onbekend resultaat? |
| D0-13 | Risk/approval-binding en cap — **besloten** (B-13) | Wijzig later lokale contracten zodat de actuele riskinput/-uitkomst, tijdgebonden goedkeuring, markt/hoeveelheid/stopvoorwaarden en exact EUR-100-beleid controleerbaar aan elkaar zijn gekoppeld. `operator_id` moet numeriek int64 zijn. |
| D0-14 | Eén protective attempt na partiële FOK — **besloten** (B-14) | Definieer en test een persistente, enkelvoudige containmentroute voor de exact REST-bevestigde netto positie die incidents en blokkade nooit wist. Zonder representabele, settled netto hoeveelheid: geen write, alarm en handmatige beoordeling. |

Alle punten D0-01 t/m D0-14 zijn gesloten met de besluiten hieronder. "Besloten" betekent niet
dat Bitvavo het gedrag heeft bevestigd. Het betekent dat het ontwerp veilig blijft als het
ongunstigste antwoord waar blijkt. Iedere latere wijziging aan Bitvavo-contracten moet opnieuw
tegen de actuele officiële documentatie worden beoordeeld.

## Besluiten per matrixpunt

Uitgangspunt bij elk punt: het ongunstigste geval geldt, afwijkingen worden via REST
gedetecteerd en onzekerheid faalt gesloten. Er komt nooit een tweede order, nooit een
automatische verkoop en nooit een automatische incidentresolutie. Parameters met "voorstel"
worden in 025D1 als `Final`-constante vastgelegd en zijn niet via configuratie te wijzigen.

| Besluit | Punt | Vastgesteld ontwerp | Uitvoering |
|---|---|---|---|
| B-01 | FOK partieel | Neem aan dat een FOK-limit **wel** terminaal partieel kan eindigen. De ledger registreert dan `ENTRY_TERMS` en `PROTECTION` (bestaand gedrag) en blokkeert nieuwe entries. Kosten en cap worden op de werkelijke fills geboekt. Er volgt nooit een aanvullende entry. Bescherming van de partiële positie verloopt uitsluitend via B-14. | 025D1 |
| B-02 | Stop zonder `codGroupId` | Volg het gedocumenteerde schema (S1): `orderType=stopLoss`, `side=sell`, `amount`, `triggerType=price`, `triggerAmount`, `triggerReference`, `operatorId` en geen `codGroupId`. Een markt komt alleen in aanmerking als de actuele `orderTypes` uit Get markets `limit` én `stopLoss` bevat. Een afgewezen stop houdt `PROTECTION` open, blokkeert en vraagt handmatige beoordeling. | 025D1 (gate), 025D2 (schema) |
| B-03 | Precisie | Er wordt nooit afgerond bij submit. Bij goedkeuring en opnieuw vlak vóór submit, met actuele marktmetadata, gelden drie eisen. (1) `price` en `triggerAmount` zijn een veelvoud van `tickSize`. (2) `amount` heeft hoogstens `quantityDecimals` decimalen. (3) Waarden die het lokale model niet exact kan uitdrukken, worden geweigerd. Een term die niet exact past: geen order. | 025D1 |
| B-04 | Minima | Aan de entry worden drie eisen gesteld. (1) Het ongunstigst geschatte netto bedrag, `amount × (1 − max_taker_fee_rate)`, is ten minste `minOrderInBaseAsset`. (2) Het netto bedrag × `stop_trigger` is ten minste `STOP_NOTIONAL_MARGIN × minOrderInQuoteAsset` (voorstel: marge 2, voor gap-down na trigger). (3) `amount × limit` is ten minste `minOrderInQuoteAsset`. Vlak vóór de stop worden dezelfde controles uitgevoerd op het werkelijke netto bedrag. Faalt er één: geen stop, alarm en handmatige beoordeling. Wordt de stop na trigger toch geweigerd of geannuleerd: incident, geen tweede order. | 025D1 |
| B-05 | Fees | Alleen fills in de base-asset of EUR worden geaccepteerd. Een andere valuta geeft `FEE_CURRENCY` (bestaand gedrag). Een negatieve fee (rebate) wordt niet geboekt: `LiveFill` blijft niet-negatief, de payload wordt een `FILL`-defect en dat leidt tot een incident en een vastgehouden reservering. Unsettled fills worden gebufferd met `max_taker_fee_rate` (bestaand gedrag). Netto = fills − settled base-fees. Een stop pas als alle entryfills settled zijn. | 025D1 |
| B-06 | Stop = netto positie | Strikt: de stophoeveelheid is exact de REST-bevestigde netto positie. Is die niet exact uit te drukken met `quantityDecimals`, bijvoorbeeld door een base-fee met meer decimalen: geen stop, alarm en handmatige beoordeling. Er is geen stofmarge en geen afronding naar beneden. Blijken base-fees in de eerste begeleide trades dit vaak te veroorzaken, dan volgt een apart besluit over een stoftolerantie. | 025D1 |
| B-07 | Volledigheid Get order | Volledigheid wordt niet aangenomen maar gecontroleerd. Alleen als de fills, het restant en de bekende fees overeenkomen met de ordertotalen (`order_totals_match`, bestaand gedrag), geldt de order als geboekt. Anders: `ORDER_TOTALS`, vastgehouden reservering en geen stop. De ordergrootte is begrensd door de EUR-100-cap, waardoor het aantal fills klein blijft. | 025D1 |
| B-08 | Lookup na onzekere submit | De vindbaarheid op `clientOrderId` wordt niet aangenomen. Een `unknown`-order houdt een incident, de blokkade en de reservering vast. C1 controleert hem herhaald op `clientOrderId` en C2 zoekt via `operatorId`. `not_found` geeft nooit iets vrij. Vrijgave gebeurt alleen handmatig door de operator, na controle van de Bitvavo-orderhistorie en het saldo, met een vastgelegde reden. Bij het opstarten zet `recover_submitting()` elke achtergebleven `submitting`-order op `unknown`. | 025D1 |
| B-09 | Fill-ID-gelijkheid | De single-source-variant hierboven: alleen Get order `fills[]` (`REST_ORDER`) boekt. Trade history dient alleen voor discovery en het triggeren van C1. | 025D1 |
| B-10 | Retentie en cursors | C2 wordt beschouwd als best-effort discovery. C2 levert nooit bewijs van afwezigheid en is geen voorwaarde voor vrijgave. Een onvolledige scan wordt als `incomplete` gerapporteerd (bestaand gedrag). Een persistente cursor is niet nodig. | 025D1 |
| B-11 | `clientOrderId` | Elke order krijgt een nieuwe UUID v4 die lokaal nooit wordt hergebruikt (`identity_taken`, bestaand gedrag). Na `submitting` volgt nooit een tweede POST, dus het gedrag van Bitvavo bij een duplicaat is niet relevant. Foutcode 220 is géén afwijzing maar `unknown`, omdat een eerdere eigen order kan bestaan. | 025D1, 025D2 |
| B-12 | Afwijzing of onzeker | Definitief afgewezen is uitsluitend een **HTTP 400 met een leesbare body én `errorCode` in de allowlist {205, 216}**. Alle andere gevallen zijn `unknown`. Dat omvat een time-out, transportfout, 109, 220, 429, 5xx en een 2xx zonder geldige orderidentiteit. Ook een onleesbare body en elke andere code vallen eronder. Een afgewezen order krijgt de nieuwe terminale status `rejected` zonder exchange-identiteit. Meldt C1 of C2 later toch die `clientOrderId`, dan volgt `ORDER_CONFLICT`. De allowlist wordt alleen op basis van een nieuwe bron uitgebreid. | 025D1, 025D2 |
| B-13 | Risk-, approval- en capbinding | (1) Splits `LiveApproval.operator_id` in `approved_by` (de menselijke operator, string) en `operator_id` (Bitvavo-`operatorId`, int64, 1 t/m 2^63−1). De Bitvavo-waarde komt uit één vaste ScalpAI-instelling en is dezelfde als de waarde die C2 krijgt. (2) De approval bevat `risk_binding_hash`: SHA-256 van canonieke JSON van de `RiskAssessmentInput` en `RiskAssessment` die de operator zag, en `risk_evaluated_at`. (3) Vlak vóór de submit is een nieuwe beoordeling nodig. Die moet `ELIGIBLE` zijn en niet ouder dan `RISK_MAX_AGE` (voorstel 5 s). Ook moeten `amount ≤ quantity`, de entryprijs ≤ `max_limit_price` en `stop_trigger` ≥ de beoordeelde stop zijn (verfijnd in [025D1](./TASK-025D1.md)). De hash van die beoordeling wordt op de order vastgelegd. (4) De looptijd van een approval is hoogstens `APPROVAL_MAX_TTL` (voorstel 120 s). (5) `LIVE_CAP_EUR = 100` als `Final`; de execution gate eist een opgeslagen policy van exact die waarde. | 025D1 (incl. migratie) |
| B-14 | Eén protective attempt | De approval bevat `protection_deadline` (voorstel: hoogstens 30 min na `approved_at`) en `max_protect_base` (≤ `amount`). De nieuwe ledgerroute `register_protective_stop()` accepteert zowel een FILLED entry als een terminaal partiële entry (`expired`/`canceled` met 0 < gevuld < `amount`). Vereisten: alle fills settled, totalen bevestigd, netto ≤ `max_protect_base`, B-03/B-04/B-06 voldaan, vóór de deadline en nog geen stop. Een **partiële unieke index** op `live_orders(entry_id)` voor `role = protective_stop` garandeert op databaseniveau hoogstens één poging. De route wist geen incident en heft `blocked` niet op. Na de deadline zonder stop: alarm en handmatige beoordeling. | 025D1 (incl. migratie) |

### Restrisico's en go-livevoorwaarden

Geaccepteerde restrisico's: een stop garandeert geen uitvoeringsprijs of volledige fill. Een
afgewezen of geannuleerde stop kan een positie onbeschermd laten tot de operator ingrijpt. Een
onzekere submit vraagt altijd handmatige afhandeling. Het maximale verlies blijft binnen de
EUR-100-cap.

Voorwaarden vóór live inschakelen (025E), niet voor de bouw van 025D1 en 025D2:

1. De vragen in de matrix zijn schriftelijk aan Bitvavo gesteld, en antwoorden zijn vastgelegd
   zoals hierboven beschreven. Een antwoord dat een besluit tegenspreekt, heropent dat punt.
   Het ontbreken van een antwoord blokkeert niet.
2. De eerste live trades worden door de operator begeleid, met de minimale ordergrootte. Daarbij
   wordt bewijs vastgelegd van: acceptatie van de standalone stop, de feitelijke feevaluta's, de
   representeerbaarheid van de netto hoeveelheid en de gelijkheid van fill-ID's. Afwijkingen
   leiden eerst tot een herzien besluit.
3. De runbook-stappen voor `unknown`, `PROTECTION` en handmatige vrijgave zijn beschreven
   (025E/025F).

## Flow en gerichte tests voor latere codefase

De implementatie moet fake exchanges gebruiken en waar de ledger wordt betrokken het bestaande
geïsoleerde PostgreSQL-schema. Geen test gebruikt een live account of echte credentials.

1. Expiratie is exclusief: expired approval faalt zowel bij `reserve_entry()` als bij
   `mark_submitting()` na wachten op de ledgerlock; er wordt geen POST gedaan.
2. Twee concurrerende reserveringen die samen EUR 100 overschrijden: hoogstens één slaagt; de
   som van kosten en actieve/gehouden reserveringen komt nooit boven cap.
3. Twee gelijktijdige submit-verzoeken voor dezelfde prepared-entry: één statusovergang en exact
   één fake POST; de tweede faalt op de ledgerstatus.
4. Crash na persistent `submitting` vóór verzending: bij recovery `unknown`, incident, blokkade
   en behouden reserve; nooit retry. Herhaal met crash ná verzending maar vóór response en na
   response maar vóór lokale verwerking.
5. Definitieve exchange-afwijzing versus timeout/verbindingverlies: alleen een door het bewezen
   contract ondubbelzinnige afwijzing mag anders dan unknown worden behandeld; bij unknown geen
   release of tweede POST.
6. FOK normaal volledig gevuld en FOK onverwacht partieel/expired: bevestig exacte fillboeking,
   `ENTRY_TERMS`/`PROTECTION`, cap en blocked state. Test dat alleen de vooraf goedgekeurde
   enkelvoudige protective route een exact representabele, settled netto positie kan beschermen;
   zo niet: alarm/manual review, geen write.
7. Vertraagde settlement: geen stop op onbevestigde fee/netto; na deadline positie en incident
   zichtbaar, entries geblokkeerd.
8. Base-fee, quote-fee, rebate, precision- en minimumgrens: netto is exact; ontoelaatbare,
   negatieve of niet-representabele waarden falen gesloten en veroorzaken geen order.
9. Dubbelboeking: herhaalde REST-order-fill is idempotent; als REST-ID-gelijkheid niet bewezen
   is, REST_TRADES wordt niet als tweede boekbron aangeboden en leidt alleen tot C1-hercontrole.
   Conflicterende fill houdt bestaande boeking/reserve vast en opent incident.
10. Stopstatus unknown, canceled of gedeeltelijk gevuld; time-out bij de enige stop:
    C1-hercontrole en handmatige beoordeling, geen tweede stop, geen noodverkoop, geen
    incidentresolutie en geen entry-unblock.
11. Take-profit: alleen notificatie; geen sell-order.
12. Verifieer expliciet dat entrywrites gesloten blijven bij `PROTECTION`, `UNKNOWN_SUBMIT`,
    `ENTRY_TERMS`, orderconflict, feeconflict of ontbrekende reconciliatiedekking.
13. Afwijzingsclassificatie (B-12): alleen HTTP 400 met 205/216 wordt `rejected`. Code 220, 109,
    429, 5xx, een time-out en een onleesbare body worden `unknown`. Een later gevonden `rejected`
    `clientOrderId` geeft `ORDER_CONFLICT`.
14. Gate en binding (B-02/B-13): geen submit bij een ontbrekend ordertype, een policy ≠ EUR 100,
    een te oude of niet-`ELIGIBLE` beoordeling, of termen buiten de approval. `operator_id` is
    int64 en `approved_by` staat er los van.
15. Eén protective attempt (B-14): de unieke index weigert een tweede stop, ook bij gelijktijdige
    aanroepen. Een partiële entry kan alleen vóór de deadline worden beschermd. Incidenten en
    `blocked` blijven staan.
16. Recovery (B-08): `recover_submitting()` zet alle `submitting`-orders op `unknown`. Er volgt
    nooit een automatische vrijgave op `not_found`.

## Bestaande onderdelen geraakt bij latere implementatie

- `backend/app/risk/models.py` en `backend/app/risk/engine.py`: koppeling van actuele assessment,
  gebruikte input en uitvoeringstoestemming; de engine blijft advisory en doet zelf geen submit.
- `backend/app/live_trading/models.py`, `rules.py` en `service.py`: numeriek `operator_id` naast `approved_by` (B-13),
  risk-/approval-binding, protective-attempt-deadline en de begrensde éénmalige
  beschermingsroute. Behoud transactielocks, bestaande incidents, blocked state en
  geen-resubmit invarianten.
- `backend/app/infrastructure/persistence/live_records.py` en een Alembic-migratie als nieuwe
  approval-/pogingstatus persistente velden vereisen.
- `backend/app/live_trading/exchange.py`, de Bitvavo-adapter en tests: eerst een aparte, beperkte
  write-interface; geen generieke HTTP-methode en geen uitbreiding van de read-only C1-client
  naar willekeurige paden.
- `backend/app/live_trading/reconciliation.py` en `history_reconciliation.py`: onzekere submit
  afhandelen via C1; bij single-source ontwerp geen `REST_TRADES`-fills meer boeken. C2-retentie
  en paginering moeten bewezen of blijvend als onvoldoende coverage gerapporteerd worden.
- `backend/app/live_trading/bitvavo/account_stream.py` en `reconciliation_trigger.py` blijven
  alleen REST-trigger/coördinatie; WebSocket-fills blijven nooit boekbron.
- Latere API/UI- en runtimeconfiguratie vallen buiten 025D0 en vereisen afzonderlijke taken en
  expliciete autorisatie. Paper, risk, signals en C1–C3 mogen niet stilzwijgend worden omgebouwd
  tot live-uitvoering.

## Verificatie (aparte autorisatie)

TASK-025D0 is uitsluitend documentatie en voert geen commando's, tests of Git-acties uit. Voor
025D1 en 025D2: gerichte fake-exchange- en ledgerintegratietests, regressietests voor C1–C3, Ruff
format/check en mypy met Python 3.14. Geen test gebruikt een live account of echte credentials.

## Bijlage A – Letterlijke bronfragmenten

Korte, letterlijke citaten uit de snapshots in de bronnenlijst (Engels, zoals gepubliceerd). Per
fragment staat de sectie of het schemaveld waar het in de snapshot te vinden is. De citaten zijn
uitsluitend bedoeld voor controleerbaarheid; de snapshot blijft de gezaghebbende kopie.

**S1 – Create order** ([snapshot](https://web.archive.org/web/20261207221326/https://docs.bitvavo.com/docs/rest-api/create-order/))
- Request body, `orderType`: "`stopLoss`: a market order to buy or sell digital assets when the
  market price is worse or equal to your stop price."
- Request body, `operatorId`: "integer\<int64> required"; "Your identifier for the trader or the
  bot within your account that made the request."
- Request body, `clientOrderId`: "Your identifier of the order. Must be unique across open orders."
- Request body, `price`: "Must be a multiple of the `tickSize` value for the market."
- Request body, `triggerReference`: "Possible values: [`lastTrade`, `bestBid`, `bestAsk`,
  `midPrice`]"; `timeInForce`: "Possible values: [`GTC`, `IOC`, `FOK`]".
- Request body, `codGroupId`: optioneel veld, "Your identifier for a group of orders."
- Response, `restatementReason`: o.a. `cancelOnExecutionPriceProtection`,
  `cancelOnReferencePriceProtection`.

**S2 – Get markets** ([snapshot](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-markets/))
- Response, `minOrderInBaseAsset`: "The minimum amount of base currency for an order in the
  specified market."
- Response, `minOrderInQuoteAsset`: "The minimum amount of quote currency for an order in the
  specified market."
- Response, `quantityDecimals`: "The maximum number of decimals in the `amount` of an order."
- Response, `tickSize`: "The minimum price increment of the market."

**S3 – Get market fees** ([snapshot](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-market-fees/))
- Endpointbeschrijving: "Returns your current trading fees from the Category of the specified
  market based on the trading volume of your account." Response-velden: `tier`, `volume`,
  `taker`, `maker`; geen feevalutaveld.

**S4 – Order lifecycle** ([snapshot](https://web.archive.org/web/20261207221416/https://docs.bitvavo.com/docs/order-lifecycle/))
- Completed orders, `expired`: "if you set the `timeInForce` parameter to **IOC** or **FOK** for
  your order, the order can expire if those conditions are not met."
- Price protection, Execution price protection: "Good-Till-Canceled (GTC), Immediate-or-Cancel
  (IOC), and Fill-or-Kill (FOK) limit orders outside the current market range are canceled."
- Price protection, Reference price protection: "Orders outside the acceptable price range compared
  to the index price are partially or fully canceled." Het voorbeeld daaronder beschrijft een
  limitorder van 10 BTC waarvan 7 BTC wordt gevuld en "the remaining 3BTC are canceled".

**S5 – Get order** ([snapshot](https://web.archive.org/web/20261207221350/https://docs.bitvavo.com/docs/rest-api/get-order/))
- Info-blok: "You must set either `orderId` or `clientOrderId`. If you set both, we use the
  `clientOrderId` to identify the order."
- Response, `fills`: "A JSON object containing all fills for `orderId`."
- Response, `fills[].fee`: "This value is negative for rebates. If `settled` is `false`, this
  parameter is not included in the return parameters."
- Response, `disableMarketProtection`: "Must be **false** because market protection can no longer
  be disabled."

**S6 – Get orders** ([snapshot](https://web.archive.org/web/20261207222609/https://docs.bitvavo.com/docs/rest-api/get-orders/))
- Query, `limit`: "Possible values: `>= 1` and `<= 1000`"; "The maximum number of orders to
  return, from latest to earliest."
- Query, `orderIdFrom`/`orderIdTo`: "The unique identifier of the order starting from which / up
  to which to return the orders." Over inclusiviteit van grenzen of retentie zegt de pagina niets.

**S7 – Get trade history** ([snapshot](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/rest-api/get-trade-history/))
- Endpointbeschrijving: "Returns the specified number of past trades for your account and a time
  period of up to 24 hours. Does not return trades with a Price Guarantee."
- Endpointbeschrijving: "The returned trades are sorted by their `timestamp` in a descending order".
- Response, `id`: "The unique identifier of the fill."
- Response, `fee`: "Value is negative for rebates. Only available if `settled` is true."

**S8 – Handle errors** ([snapshot](https://web.archive.org/web/20261207221348/https://docs.bitvavo.com/docs/errors/))
- HTTP 400, 216: "Your balance is insufficient."; 220: "A `clientOrderId` with this value already
  exists in the market."
- HTTP 404, 240: "The order does not exist or is no longer active."
- HTTP 503, 109: "The request timed out. The operation may or may not have succeeded." Tip: "Always
  check the current state (for example, get the order) before retrying to avoid duplicates."

**S9 – operatorId** ([snapshot](https://web.archive.org/web/20261207221352/https://support.bitvavo.com/hc/en-us/articles/37469511891985-What-is-the-operatorId-and-why-is-it-required))
- "The `operatorId` is an **int64** number (a whole number, not a string)."
- "Is there a default operatorId if I don’t set one? No, you must always set an `operatorId`
  yourself. There is no fallback or default value."
