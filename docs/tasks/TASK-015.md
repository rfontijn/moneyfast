# TASK-015 – Handelsregels en fees per instrument

Status: in uitvoering. Fase 015A is afgerond en gecommit, fase 015B is in uitvoering. TASK-015
is pas afgerond als beide fasen klaar zijn. TASK-016 hangt af van de volledige TASK-015.

## Doel
Handelsregels (prijsstap, hoeveelheidsstap, minima en marktstatus) en maker- en taker-fees per
instrument provideronafhankelijk vastleggen, met exacte rekenhelpers. Daarmee kunnen latere taken
(risk, paper trading en backtesting) een theoretische prijs of hoeveelheid toetsen aan de regels
van een markt. Een candle-close blijft een referentieprijs, geen uitvoerbare prijs.

## Fasering
- **015A (afgerond en gecommit):** provideronafhankelijke modellen, vaste stapgrootten, exacte
  afrondingshelpers en een asynchroon providercontract. Geen echte providerimplementatie.
- **015B (in uitvoering):** echte Bitvavo-marktregels ophalen en normaliseren. Vooraf
  worden tegen de officiële documentatie vastgesteld: de bron, de precisiesemantiek (vaste stap
  of bijvoorbeeld significante cijfers), de actualiteit en de beschikbaarheid van
  accountafhankelijke fees. Er wordt niet verondersteld dat Bitvavo een vaste stap gebruikt.

## Scope 015A
- Nieuwe modules in het marktdomein (`backend/app/domain/market/`), puur domein: geen I/O, geen
  klok, geen database en geen API.
- Een `TradingRulesProvider`-protocol in `backend/app/market_data/trading_rules.py`.
- Buiten scope: nieuwe dependencies, databasewijzigingen of migraties, API-endpoints,
  scannerkoppeling, orders, risk-engine, wijzigingen aan bestaande signalen, het bestaande
  `MarketDataProvider`-protocol en de Bitvavo-adapter, en live exchange-accounttests.

## Modellen
`TradingRules` (frozen, strict, `extra="forbid"`):
- `instrument_id` (`InstrumentId`), `source` (`DataSourceId`) en `observed_at` (`UtcDatetime`);
- `market_status`: `open`, `closed` of `unknown`;
- `price_step` en `quantity_step`;
- `minimum_base_quantity` en `minimum_quote_notional`.

Regels:
- Elk veld moet expliciet worden meegegeven. Een onbekende regel is `None`: expliciet onbekend,
  nooit nul of onbeperkt.
- Bekende stappen en minima zijn positief en eindig Decimal. Floats, ints, NaN en oneindig worden
  geweigerd.
- `observed_at` wordt door de aanroeper aangeleverd; het model leest geen klok. Het is een
  waarnemingstijd, geen bewijs dat de regels historisch geldig waren.

`FeeRates` (frozen, strict, `extra="forbid"`):
- `source`, `observed_at` en `origin` (`account`, `published_schedule` of `estimate`);
- `maker_fee_rate` en `taker_fee_rate`.

Regels:
- Een tarief is een Decimal-fractie in `[0, 1]`: `0.0025` betekent 0,25%.
- Een onbekend tarief is `None`. Nul betekent alleen nul als die waarde bekend is.
- Floats, NaN, negatieve waarden en waarden boven 1 worden geweigerd.
- Een schatting (`estimate`) bewijst geen accounttarief. Rebates (negatieve fees) vallen buiten
  deze fase.

## Rekenhelpers
In `backend/app/domain/market/step_rounding.py`:
- `round_to_step(value, step, direction)`: naar een geheel veelvoud van een vaste stap, expliciet
  `up` of `down`. Werkt ook voor stappen als `0.05` en `0.0025`.
- `round_price(price, rules, direction)`: met de bekende `price_step`; er is geen impliciete
  richting.
- `round_quantity_down(quantity, rules)`: altijd naar beneden, met de bekende `quantity_step`.
- `meets_minimum_base_quantity(quantity, rules)` en
  `meets_minimum_quote_notional(price, quantity, rules)`: controleren een bekend minimum apart van
  het afronden.

Regels:
- Een ontbrekende benodigde regel geeft een `MissingTradingRuleError`; ongeldige invoer
  (geen Decimal, niet eindig, nul of negatief, of een onbekende richting) geeft een
  `InvalidTradingValueError`. Er is nooit een succesvolle fallback.
- Een uitkomst van nul is geen geldige prijs of hoeveelheid en geeft een
  `InvalidTradingValueError`.
- De berekening gebruikt Decimal zonder float en is onafhankelijk van de globale
  Decimal-context: afronden gebeurt met gehele getallen op de coëfficiënten en de notional met
  een expliciete lokale context die onexacte uitkomsten weigert.
- Het verschil tussen de exponenten van waarde en stap is begrensd op 64.
- De coëfficiënt van waarde en stap is begrensd op 1000 cijfers; langere invoer geeft een
  `InvalidTradingValueError`, ruim onder de int/str-conversiegrens van Python.
- De helpers keuren geen order goed en veranderen geen bestaande signalen.

## Providercontract
`TradingRulesProvider` (asynchroon protocol):
- `source` en `get_trading_rules(instrument_id) -> TradingRules`;
- kan de provider geen regels leveren, dan volgt een `TradingRulesUnavailableError`;
- een implementatie zet elke regel die ze niet kan vaststellen op `None` en verzint geen
  standaardwaarden;
- de aanroeper controleert dat `instrument_id` en `source` van het resultaat overeenkomen.

## Acceptatiecriteria 015A
- 1.03 met stap 0.05 geeft naar beneden 1.00 en naar boven 1.05; een kleinere
  niet-macht-van-tien-stap (0.0025) rondt exact af.
- Een hoeveelheid wordt naar beneden afgerond; gelijk aan het minimum slaagt, onder het minimum
  niet; afronden naar nul geeft een fout.
- Ontbrekende regels, ongeldige of negatieve waarden, floats, NaN en tijdstempels zonder timezone
  worden geweigerd.
- Een bekende nul-fee verschilt van een onbekende fee; tarieven zijn fracties.
- De uitkomsten zijn gelijk bij een gewijzigde globale Decimal-context.
- Unit-tests in `backend/tests/test_trading_rules.py`, zonder netwerk, database of klok.

## Bekende beperkingen
- Er worden geen accountfees opgehaald; zie 015B.
- Alleen vaste stappen worden ondersteund; andere precisiesemantiek volgt pas als die is
  vastgesteld.
- Voor een trade blijven actuele regels, fees, spread, slippage en backend-riskvalidatie
  verplicht.

## 015B – Bitvavo-marktregels

### Officiële bron (geraadpleegd op 2026-11-29)
- Get markets, WebSocket-actie `getMarkets`:
  https://docs.bitvavo.com/docs/websocket-api/get-markets/ (gelijk aan REST `GET /markets`,
  https://docs.bitvavo.com/docs/rest-api/get-markets/). Publiek, zonder authenticatie,
  1 rate-limit-weight-punt.
- Release v2.8.0 (`quantityDecimals`, `notionalDecimals`, `tickSize`, `maxOpenOrders`,
  `feeCategory` en de statussen): https://docs.bitvavo.com/releases/v2.8.0/
- Release v2.12.0 (tick-size-validatie; `pricePrecision` altijd `null`):
  https://docs.bitvavo.com/releases/v2.12.0/
- Rate limits: https://docs.bitvavo.com/docs/rate-limits/; foutcodes:
  https://docs.bitvavo.com/docs/errors/
- Fees: https://docs.bitvavo.com/docs/rest-api/get-market-fees/ en
  https://docs.bitvavo.com/docs/websocket-api/get-account-fees/

De pagina's zijn via een webzoekdienst geraadpleegd. Een directe download van docs.bitvavo.com
gaf HTTP 403. De veldbeschrijvingen hieronder komen uit de geïndexeerde inhoud van die
officiële pagina's.

### Velden en betekenis
| Veld | Officiële betekenis | Mapping |
|---|---|---|
| `status` | `trading`: open voor handel. `halted`: gesloten, orders aanmaken, wijzigen of annuleren kan niet. `auction`: overgang van gesloten naar open, zonder matching. `auctionMatching`: de openingsprijs wordt berekend. | `trading` → `open`, `halted` → `closed`; `auction`, `auctionMatching`, onbekende waarden en ontbrekend → `unknown` |
| `tickSize` (string) | Kleinste prijsstap; een prijs moet een veelvoud van de tick size zijn, anders volgt een fout. | `price_step` (vaste stap) |
| `quantityDecimals` (integer) | Maximaal aantal decimalen in de hoeveelheid (`amount`) van een order. | `quantity_step` = 10^-n: "hooguit n decimalen" is exact "een veelvoud van 10^-n" |
| `minOrderInBaseAsset` (string) | Minimale hoeveelheid basisvaluta voor een order. | `minimum_base_quantity` |
| `minOrderInQuoteAsset` (string) | Minimaal bedrag in quotevaluta voor een order. | `minimum_quote_notional` |
| `pricePrecision` | Deprecated: aantal significante cijfers; geeft nu altijd `null`. | Niet gebruikt; significante cijfers zijn geen vaste stap |
| `notionalDecimals`, `maxOrderIn*`, `maxOpenOrders`, `orderTypes`, `feeCategory` | Overige marktmetadata | Niet gemapt; buiten het 015A-model |

De voorbeelden in de documentatie tonen `quantityDecimals` als integer (WebSocket) en als
string (REST-voorbeeld). Beide vormen worden exact geaccepteerd, maar alleen als het een geheel
getal van 0 tot en met 40 is.

### Implementatie
- `BitvavoTradingRulesProvider` in `app/market_data/providers/bitvavo/trading_rules.py`
  implementeert `TradingRulesProvider`. `create_bitvavo_trading_rules_provider` bouwt hem met
  de bestaande `WebsocketsTransport`, `bitvavo_ws_url` en `bitvavo_connect_timeout_seconds`.
  Er is geen nieuwe dependency; httpx blijft een dev-dependency.
- Het instrument wordt vertaald via `ProviderMappingLookup`
  (`RepositoryProviderMappingLookup` op `InstrumentRepository.get_provider_mapping`). Er is
  geen fallback op symbolen. De bron en het instrument van de mapping worden gecontroleerd.
- Per aanroep wordt één verbinding geopend. Daarover gaat één
  `{"action": "getMarkets", "requestId": n, "market": ...}`. De verbinding wordt altijd
  gesloten, ook bij fouten en annulering; annulering wordt doorgegeven. Connect en respons
  hebben elk een eigen begrensde timeout. De connect draait als eigen taak: komt een verbinding
  net na een connect-timeout of annulering alsnog tot stand, dan wordt die alsnog gesloten. De
  provider wacht daar hooguit de connect-timeout op. Komt de verbinding pas later, of komt er
  tijdens het opruimen een tweede annulering, dan sluit een done-callback op de connect-taak
  de verbinding zodra die ontstaat. Er is geen cache, achtergrondtaak of verouderde fallback.
- Getallen worden exact als Decimal gelezen (string, `parse_float=Decimal`), zonder float en
  onafhankelijk van de globale context. JSON-getallen in plaats van strings worden geweigerd.
- `observed_at` is de UTC-tijd direct na ontvangst. Het bewijst niet dat de regels eerder
  geldig waren of nog steeds gelden.
- Een ontbrekend of `null` veld blijft `None`. Een aanwezig maar ongeldig veld (geen exacte
  decimale string, nul of negatief) maakt de hele respons ongeldig. Hetzelfde geldt voor een
  ontbrekende mapping, een andere markt, tegenstrijdige duplicaten, een foutrespons,
  rate limiting (`errorCode` 105 of HTTP 429 bij de handshake), een timeout of een
  netwerkfout. In al die gevallen volgt een `TradingRulesUnavailableError`.
- Logregels bevatten alleen reden, provider en markt, nooit ruwe payloads of credentials.

### Fees
- Bitvavo-fees zijn accountafhankelijk: ze hangen af van de feecategorie van de markt en het
  handelsvolume van het account. Ze zijn alleen via geauthenticeerde endpoints beschikbaar
  (Get market fees en Get account fees).
- Het publieke feeschema (https://bitvavo.com/en/fees) en `feeCategory` bewijzen geen
  accounttarief.
- In 015B worden geen fees opgehaald en geen standaardtarieven toegevoegd. Een onbekende fee
  blijft onbekend, nooit 0%.

### Acceptatiecriteria 015B
- Tests in `backend/tests/test_bitvavo_trading_rules.py` met synthetische responses volgens de
  documentatie, een fake transport en een fake mapping, zonder netwerk of exchange-account.
- Gedekt: geslaagde mapping, exacte Decimal-minima, onbekende status, niet-representeerbare
  precisie als `None`, ontbrekende mapping, verkeerde markt, ongeldige payload, timeout,
  rate limiting en het sluiten van de verbinding.

### Beperkingen 015B
- De semantiek is ontleend aan de documentatie en niet live tegen Bitvavo geverifieerd.
- `auction` en `auctionMatching` worden `unknown`, omdat het model geen tussentoestand kent.
- `notionalDecimals` en de maximums vallen buiten het 015A-model en worden niet gebruikt.
- Een minimum van `0` wordt als ongeldig behandeld. De documentatie zegt niet of `0`
  "geen minimum" betekent.
- `RepositoryProviderMappingLookup` heeft geen eigen test; hij delegeert alleen aan de
  bestaande `InstrumentRepository.get_provider_mapping`.
- Actuele regels zijn geen uitvoerbare prijs en geen risk-goedkeuring.
