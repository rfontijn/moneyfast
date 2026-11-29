# TASK-015 – Handelsregels en fees per instrument

Status: in uitvoering. Fase 015A is in uitvoering, fase 015B is gepland. TASK-015 is pas
afgerond als beide fasen klaar zijn. TASK-016 hangt af van de volledige TASK-015.

## Doel
Handelsregels (prijsstap, hoeveelheidsstap, minima en marktstatus) en maker- en taker-fees per
instrument provideronafhankelijk vastleggen, met exacte rekenhelpers. Daarmee kunnen latere taken
(risk, paper trading en backtesting) een theoretische prijs of hoeveelheid toetsen aan de regels
van een markt. Een candle-close blijft een referentieprijs, geen uitvoerbare prijs.

## Fasering
- **015A (deze opdracht):** provideronafhankelijke modellen, vaste stapgrootten, exacte
  afrondingshelpers en een asynchroon providercontract. Geen echte providerimplementatie.
- **015B (later, buiten 015A):** echte Bitvavo-marktregels ophalen en normaliseren. Vooraf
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
- Er worden nog geen echte Bitvavo-regels of accountfees opgehaald; dat volgt in 015B.
- Alleen vaste stappen worden ondersteund; andere precisiesemantiek volgt pas als die is
  vastgesteld.
- Voor een trade blijven actuele regels, fees, spread, slippage en backend-riskvalidatie
  verplicht.
