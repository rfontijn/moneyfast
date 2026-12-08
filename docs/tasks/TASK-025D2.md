# TASK-025D2 – Beperkte Bitvavo-schrijfadapter en contracttests

Status: geïmplementeerd; nog niet gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Levert de Bitvavo-implementaties van de poorten uit
[TASK-025D1](./TASK-025D1.md): `ExchangeOrderWriter` en `MarketTermsProvider`. Er is geen
runtime-wiring, configuratie of API; die horen bij 025E. De vergrendeling in de code
`LIVE_ORDER_SUBMISSION_VERIFIED` blijft `False`. Deze taak opent de gate dus niet.

## `BitvavoOrderWriter` (`live_trading/bitvavo/order_writer.py`)

- Eén vast pad, `POST /v2/order`, met twee vaste body's in vaste sleutelvolgorde:

  | Order | Body |
  |---|---|
  | Entry | `market`, `side=buy`, `orderType=limit`, `amount`, `price`, `timeInForce=FOK`, `clientOrderId`, `operatorId` (JSON-integer) |
  | Stop | `market`, `side=sell`, `orderType=stopLoss`, `amount`, `triggerType=price`, `triggerAmount`, `triggerReference` (`lastTrade`/`bestBid`/`bestAsk`/`midPrice`), `clientOrderId`, `operatorId` |

  Er is geen `codGroupId` (B-02). Getallen worden positioneel en exact verstuurd, zonder exponent
  en zonder overbodige nullen. Een waarde die niet exact kan, faalt in plaats van af te ronden.
- Ondertekening: HMAC-SHA256 over `timestamp + "POST" + "/v2/order" + body`, met dezelfde
  headers en hetzelfde window als de C1-reader. De ondertekende bytes zijn exact de verstuurde
  bytes.
- Er is geen retry en geen redirect. httpx herhaalt een request niet uit zichzelf. Elke aanroep
  stuurt hoogstens één request.
- Classificatie (B-12):

  | Uitkomst | Voorwaarde |
  |---|---|
  | `accepted` | HTTP 200 met JSON die `market`, `clientOrderId`, `side` en `orderType` bevestigt, plus een geldig `orderId`. Zijn `operatorId` en `timeInForce` aanwezig, dan moeten ze ook overeenkomen. |
  | `rejected` | Een 4xx- of 5xx-antwoord met een integer `errorCode`. Definitief is alleen HTTP 400 met 205 of 216 (`SubmitResult.definitively_rejected`). |
  | `unknown` | Al het andere: time-out, transportfout, redirect, onleesbare body of JSON-float, een 200 met `errorCode`, en een 200 die de identiteit niet bevestigt. |

- Credentials, de signature en de ondertekende headers komen niet in logs of `repr`. Gebruik
  een API-key met alleen handelsrechten, nooit met opnamerechten.

## `BitvavoMarketTermsProvider` (`live_trading/bitvavo/market_terms.py`)

- Eén publieke `GET /v2/markets?market=<markt>` (S2), zonder authenticatie.
- `status == "trading"` betekent `trading`. Verder zijn verplicht: `tickSize`,
  `quantityDecimals` (0–18), `minOrderInBaseAsset`, `minOrderInQuoteAsset` en `orderTypes`.
  Uit `orderTypes` worden alleen `limit` en `stopLoss` overgenomen.
- Een ontbrekend, ongeldig of vreemd veld, een andere markt, een niet-200-antwoord of een
  transportfout geeft `MarketTermsUnavailableError`. Er is geen default, cache of oude waarde. De
  workflow stopt dan vóór reservering of stopregistratie.

## Tests

`tests/test_bitvavo_order_writer.py` gebruikt alleen `httpx.MockTransport` en bevat 69 tests:

- de exacte body's en de ondertekening;
- één request per aanroep, ook bij een time-out;
- de classificatietabel, inclusief 220, 109, 429, 404 en een redirect;
- identiteitscontroles op het antwoord;
- geen lekken van credentials of signature in logs en `repr`;
- de mapping van de marktregels en gesloten falen daarvan;
- de D1-workflow met de Bitvavo-writer: geaccepteerd, definitief afgewezen of onbekend, steeds
  met precies één request.

De antwoorden in de tests volgen de gedocumenteerde schema's (S1 en S2). Het zijn **geen**
opnames van live antwoorden.

## Verificatie

Uitgevoerd met Python 3.14 in `backend/.venv`: `ruff format --check .`, `ruff check .` en
`mypy app migrations tests` zijn geslaagd. `pytest`: 1811 geslaagd en 146 overgeslagen. De
overgeslagen tests zijn de PostgreSQL-tests; lokaal is geen `TEST_DATABASE_URL` gezet, in CI wel.

## Nog open vóór live-gebruik (025E en de go-livevoorwaarden in D0)

- Wiring, configuratie van credentials met alleen handelsrechten en een vast `operatorId`, en
  het openen van de gate via een gereviewde codewijziging.
- Het werkelijke Bitvavo-gedrag is niet getest: de acceptatie van de standalone stop, de echte
  antwoordvelden en de foutcodes. Dat bewijs volgt uit de schriftelijke vragen en de
  begeleide eerste trades (D0, go-livevoorwaarden 1 en 2).
