# TASK-025C3 – Bitvavo-accountstream als trigger voor REST-hercontrole

Status: afgerond en gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt voort op [TASK-025C1](./TASK-025C1.md) en
[TASK-025C2](./TASK-025C2.md).

## Doel en grenzen
De aparte `BitvavoAccountStream` authenticeert met het Bitvavo-account en abonneert op het
accountkanaal voor expliciet opgegeven EUR-markten. Een geldige order- of fillmelding is alleen
een verzoek om de bestaande C1-`OrderReconciler`-cyclus te starten. Na de eerste geldige
subscription-ack en na iedere herverbinding wordt ook zonder account-event een C1-cyclus
aangevraagd.

De stream importeert geen ledger, REST-reader, reconciler of orderfunctie. Hij maakt geen
`LiveFill` of `OrderSnapshot`, koppelt geen identiteit, boekt niets en leidt geen ownership af
uit een WebSocket-event. De coordinator roept alleen de geïnjecteerde C1-cyclus aan.

De reconnect-hercontrole bestrijkt alleen de orders die `orders_requiring_reconciliation()` van
C1 selecteert. Dit is geen event replay en garandeert niet dat alle fills die tijdens een
disconnect zijn gemist terugkomen. Historisch herstel blijft de afzonderlijke C2-`HistoryScanner`.

## Berichten en bronnen
De taakbeschrijving bevatte geen meegeleverde schema-bestanden. De onderstaande velden zijn
gecontroleerd via de officiële Bitvavo API-documentatie en de bestaande, al gebruikte
paper-authenticatie. De documentatiepagina's gaven bij direct ophalen HTTP 403; de pagina-inhoud
was beschikbaar via de zoekindex van de officiële docs.

| Bericht | Gebruikte velden | Bron |
|---|---|---|
| Auth request | `action=authenticate`, `key`, `signature`, `timestamp` in milliseconden, `window` | Bestaand HMAC-patroon in `backend/app/market_data/providers/bitvavo/paper_inputs.py`; [WebSocket introduction](https://docs.bitvavo.com/docs/websocket-api/introduction/) |
| Auth acknowledgement | `event=authenticate`, `authenticated=true` | Bestaande validatie in `paper_inputs.py`; auth-voorbeeld in de officiële WebSocket-documentatie |
| Subscribe request | `action=subscribe`, `channels=[{"name":"account","markets":[...]}]` | [Track your orders](https://docs.bitvavo.com/docs/websocket-api/track-your-orders/) |
| Subscribe acknowledgement | `event=subscribed`, `subscriptions.account` bevat de gevraagde markten | [Track your orders](https://docs.bitvavo.com/docs/websocket-api/track-your-orders/) |
| Account order/fill event | `event` is `order` of `fill`; `market` en `orderId` zijn aanwezig | [Track your orders](https://docs.bitvavo.com/docs/websocket-api/track-your-orders/) |
| Foutcodes | 105 rate-limitblokkade; 302 ongeldige timestamp; 304 buiten het ingestelde window | [Bitvavo API error messages](https://support.bitvavo.com/hc/en-us/articles/10122205636753-API-error-messages) |
| Handshake HTTP 429 | `TransportRateLimitedError` | Bestaande `backend/app/market_data/transport.py` |

Auth-handtekening: hex(HMAC-SHA256(secret, `timestamp + "GET/v2/websocket"`)). Het venster is
10.000 ms. De adapter valideert authenticatie en subscription-ack afzonderlijk. De subscription
is pas actief als de ack exact alle gevraagde markten voor `account` bevestigt.

Na de handshake inspecteert de adapter alleen `event`, `market` en `orderId`. Een order- of
fill-event voor een geabonneerde markt vraagt C1 aan. De andere velden, waaronder `fillId`,
hoeveelheid, prijs, fees, status, `clientOrderId` en `operatorId`, worden niet gelezen of
vergeleken met REST-data. Een event bewijst geen ownership.

## Implementatiecontract
- `backend/app/live_trading/bitvavo/account_stream.py` bevat de read-only adapter.
  - De vaste host is `wss://ws.bitvavo.com/v2/`.
  - Alleen expliciete, unieke markten met patroon `<BASE>-EUR` zijn toegestaan; er is geen
    wildcard of generieke private actie.
  - Credentials zijn `SecretStr`. De injecteerbare klok moet UTC-aware zijn. Handshake-timeout
    is begrensd op 30 seconden.
  - Alleen twee vaste frames kunnen worden verzonden: authenticatie en account-subscription.
  - Auth-weigering (auth-ack `authenticated` niet `true`, of een errorframe tijdens auth) is een
    expliciete `auth_rejected`-fout en stopt de run zonder reconnectlus. Code 302/304 zijn de
    gedocumenteerde voorbeelden; onbekende auth-errorcodes falen ook gesloten.
  - Een ongeldige ack, onbekend event, verkeerde markt, ongeldig event of errorframe triggert
    geen REST. Protocolfouten worden alleen met vaste categorieën geteld en gelogd.
  - Auth- en subscription-ack-wachttijd is begrensd. Een stil accountkanaal geldt niet als
    disconnect: het bestaande WebSocket-transport houdt de verbinding met ping/pong in leven.
  - Disconnects gebruiken exponentiële reconnect-backoff van 1 tot 30 seconden. HTTP 429 bij
    de handshake en WebSocket-errorcode 105 sluiten de verbinding en gebruiken een aparte
    cooldown van 60 seconden.
  - `stop()` sluit de socket en beëindigt ontvangst of backoff. Er blijft geen streamtaak of
    pending accounttrigger achter.
- `backend/app/live_trading/reconciliation_trigger.py` voegt een in-memory C1-triggercoordinator
  toe.
  - Er is maximaal één lopende cyclus en maximaal één gebundelde vervolgcyclus.
  - De minimuminterval tussen starts is standaard 0,5 seconde. Een REST-rate-limit in een
    `ReconciliationReport` start een cooldown van standaard 60 seconden, ook als `skipped`
    leeg is.
  - Het originele, frozen C1-rapport wordt beschikbaar via `last_report` en optioneel
    ongewijzigd aan `on_report` doorgegeven. Een trigger of succesvolle reconnect is zelf geen
    reconciliatieresultaat.
  - Stop annuleert de eigen worker, lopende C1-cyclus en wachttijd en wist pending werk.
  - De lifecycle owner stopt zowel de accountstream als de coordinator; `stream.stop()` voorkomt
    nieuwe verzoeken en `trigger.stop()` cancelt reeds pending of lopende C1-werk.
- Er is geen runtime-wiring, scheduler, settings/env, API, UI, migratie of nieuwe dependency.
  LIVE blijft standaard uit.

## Logging en secrets
De adapter bouwt standaard zelf een bestaande `WebsocketsTransport` met een geïsoleerde
`logging.Logger` die uitgeschakeld is en niet propageert. De constructie gebruikt `logging.Logger`
in plaats van `logging.getLogger`, zodat application logging configuration hem niet kan
reactiveren. Een concrete `WebsocketsTransport` kan niet als injected transport worden
meegegeven; tests mogen een fake `WebSocketTransport` gebruiken. Daarmee kan het echte
websocket-wire-logger geen auth-frame of accountframe loggen.

De adapter neemt geen ruwe frames of exceptieteksten op in logs of eigen foutmeldingen.
`repr` bevat alleen de opgegeven markten. Een localhost-test gebruikt een fake credential en
controleert dat DEBUG-logging van het echte WebSocket-transport geen secret of signature bevat.
Het testendpoint bindt alleen aan `127.0.0.1`; tests verbinden nooit met Bitvavo.

## Fout- en herstelgedrag
| Situatie | Gedrag |
|---|---|
| Geldige auth- en subscribe-ack | Stream actief; meteen C1 aanvragen |
| Geldig order- of fill-event voor een aangevraagde markt | Alleen C1 aanvragen |
| Onbekend event, foutieve payload of niet-geabonneerde markt | Vaste categorie loggen; geen C1 |
| Auth-ack weigert of errorframe tijdens auth (o.a. code 302/304) | Expliciete `auth_rejected`; stoppen |
| Code 105 of handshake HTTP 429 | Socket sluiten; aparte WebSocket-rate-limitcooldown |
| Disconnect, timeout of andere protocolfout | Socket sluiten; begrensde reconnect-backoff; opnieuw auth en subscribe |
| Geldige ack na reconnect | Meteen C1 aanvragen, ook zonder volgend event |
| Stil kanaal | Geen reconnect op basis van stilte; transport keepalive bepaalt disconnect |
| Stop tijdens ontvangst of backoff | Socket sluiten, taak en wachttijd beëindigen, pending trigger wissen |

## Testbestanden
- `backend/tests/test_bitvavo_account_stream.py`: deterministische HMAC, auth-/subscribe-volgorde,
  ack-validatie, eventfilter, reconnect, code 105 en HTTP 429, auth-weigering, handshake-timeout,
  stop, repr/logging en localhost-logging met het echte transport.
- `backend/tests/test_reconciliation_trigger.py`: burstcoalescing, geen parallelle cycli,
  minimuminterval, rate-limitcooldown zonder skipped-orders, exact rapportdoorgeven en stop
  tijdens een cyclus.

Alle account- en coordinator-tests gebruiken fake C1-cycli, fake credentials en fake transports,
behalve de expliciete loopback-logger-test. Ze gebruiken nooit een live account.

## Extern te bevestigen
- Het volledige en actuele schema voor account-auth errorframes, inclusief of alle auth-weigeringen
  uitsluitend via `authenticated=false` of codes 302/304 worden gemeld.
- Het volledige errorframe voor een geweigerde account-subscription en de precieze ack-vorm bij
  meerdere markten. Tot bevestiging wordt alleen de gedocumenteerde `subscribed`-vorm met exact
  de gevraagde markten aanvaard; iedere afwijking faalt gesloten.
- Dat order- en fill-eventframes steeds zowel `market` als `orderId` bevatten. Zonder beide
  velden wordt geen C1-trigger verstuurd.
- WebSocket `fillId` is niet bewezen gelijk aan een REST fill-id en wordt in deze implementatie
  niet gebruikt. De open C2-punten over historische dekking, retentie, cursorgrenzen en
  REST-fill-ID-gelijkheid blijven blockers voor 025D.
- Hercontrole na reconnect is geen volledige gap recovery; er is geen claim over complete dekking.

## Verificatie (aparte fase)
Na review en afzonderlijke autorisatie: gerichte `test_bitvavo_account_stream.py` en
`test_reconciliation_trigger.py`; bestaande C1/C2-reconciliatietests
(`test_order_reconciliation.py`, `test_live_trade_history_reconciliation.py`,
`test_bitvavo_order_reader.py`, `test_bitvavo_order_history.py`); Ruff format/check; mypy met
Python 3.14. Implementatiefase voert geen commands, tests of Git-acties uit.
