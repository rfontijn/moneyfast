# TASK-016 - Pure risk engine voor LONG crypto-spot

Status: in uitvoering. Implementatie, review, diffakkoord, verificatie en commit zijn
afzonderlijke fasen. TASK-017 valt buiten deze taak.

## Doel en grenzen
Beoordeel een LONG-signaal met expliciete, door de caller aangeleverde markt-, handelsregel-,
fee- en portfolio-informatie. Lever een risk-beoordeling en hoeveelheid op. Een positieve
beoordeling betekent uitsluitend "past binnen de aangeleverde limieten en aannames": geen
orderautorisatie, uitvoerbare-prijsgarantie of garantie dat een stop gevuld wordt.

Alle financiele berekeningen gebruiken Decimal. De module is puur en deterministisch: geen
I/O, klok, API, database, scanner, env-configuratie, orders, portfolio-ophaalservice of nieuwe
dependency. Bestaande Signal-, MarketDataProvider-, scanner- en API-contracten blijven gelijk.
Alleen CRYPTO_SPOT en LONG, zonder leverage of short.

## Bestanden
- `backend/app/risk/__init__.py`: exports.
- `backend/app/risk/models.py`: frozen, strict domeinmodellen op basis van `DomainModel`.
- `backend/app/risk/engine.py`: `RiskEngine(limits).assess(input)`.
- `backend/tests/test_risk_engine.py`: uitsluitend offline unit-tests.
- Dit taakdocument, een beperkte README-sectie en de TASK-016-status in ROADMAP.md.

## Invoercontract
De bestaande `Signal`, `Instrument`, `Ticker`, `TradingRules`, `FeeRates`, `UtcDatetime` en
Decimal-waardetypen worden hergebruikt; er worden geen bestaande contracten gewijzigd.

### RiskLimits
Alle velden zijn verplicht, zonder permissieve defaults:
- `max_risk_per_trade_fraction`, `max_daily_loss_fraction` en
  `max_instrument_exposure_fraction`: Decimal in (0, 1].
- `min_reward_risk_ratio`: positieve Decimal.
- `max_spread_fraction`, `max_slippage_fraction` en `max_entry_deviation_fraction`:
  Decimal in [0, 1).
- `max_open_positions`, `max_quote_age_seconds`, `max_rules_age_seconds`,
  `max_fee_age_seconds`: positieve, strikte gehele getallen.

Fracties gebruiken 0.01 voor 1%. Floats, NaN, oneindig en ongeldige waarden worden geweigerd.
Leeftijdsgrenzen zijn gehele seconden; de vergelijking gebruikt exacte microseconden, geen
`total_seconds()` met float. Gelijkheid aan een leeftijds- of financiele limiet is toegestaan.
Het aantal bestaande posities moet strikt lager zijn dan `max_open_positions`.

### PortfolioRiskSnapshot
- `quote_asset`: expliciete quotevaluta van alle bedragen.
- `equity`, `day_start_equity`: positieve Decimal.
- `available_quote_balance`, `daily_loss`, `instrument_exposure`: niet-negatieve Decimal.
- `open_positions`: niet-negatief, strikt geheel getal.

Alle bedragen staan in de quotevaluta van het doelinstrument. De caller levert
`daily_loss` als verliesomvang aan, inclusief alle componenten uit diens portfoliodefinitie
(bijvoorbeeld gerealiseerd, ongerealiseerd en fees). De engine bepaalt geen risicodag, daggrens
of PnL. Bestaande instrument-exposure wordt als quote-exposure aangeleverd; de nieuwe exposure
wordt conservatief begrensd op geschatte entrykosten inclusief takerfee en slippage.
Iedere beoordeling vereist een vrije positieslot; de engine kent geen positie-identiteit.
Een beoordeling reserveert geen balance, exposure of risicobudget.

### RiskAssessmentInput
Bevat `signal`, `instrument`, `ticker`, `trading_rules`, `fee_rates`, `portfolio` en
`evaluated_at: UtcDatetime`. De caller levert dit tijdstip aan; de engine leest geen klok.

De engine controleert:
- signal-, ticker- en rules-instrument_id zijn gelijk aan instrument.id;
- signal-, ticker-, rules- en fee-source zijn gelijk (Instrument zelf heeft geen source);
- portfolio.quote_asset is gelijk aan instrument.quote_asset;
- instrument.market_type is CRYPTO_SPOT en signal.direction is LONG.

Deze contractmismatches geven `ValueError`, geen financieel voorstel. De bestaande Signal-
validator weigert al niet-LONG; de Ticker-validator weigert crossed quotes. Ongeldige modellen
(zoals NaN, ongeldige statuswaarden of naive tijdstempels) geven een `ValidationError`, een
subtype van `ValueError`. Er worden geen validatie-omzeilende modellen ondersteund.
Ontbrekende quotes zijn wel geldig als marktsnapshot, maar ongeschikt voor een voorstel.

## Fee- en actualiteitsbeleid
- Alle vier regels zijn vereist: price_step, quantity_step, minimum_base_quantity en
  minimum_quote_notional. Onbekend is afwijzen; er wordt niets ingevuld.
- Alleen actieve instrumenten en marktstatus OPEN zijn geschikt.
- Beide tickerquotes zijn vereist en mogen niet crossed zijn.
- Een bekende taker_fee_rate met FeeRateOrigin.ACCOUNT is verplicht. PUBLISHED_SCHEDULE,
  ESTIMATE en onbekende fees worden afgewezen. Bekende nul-fee is wel geldig.
- Makerfee wordt niet gebruikt: entry en stop/target worden als taker gemodelleerd.
- De huidige Bitvavo-regelintegratie levert geen accountfees. Zonder expliciet aangeleverde
  accountfee is er dus geen eligible-uitkomst. De engine bewijst niet zelf welk account bij
  de fee hoort; dat blijft verantwoordelijkheid van de caller.
- Signal.signal_time, Ticker.timestamp, rules.observed_at en fees.observed_at mogen niet na
  evaluated_at liggen. Het signaal heeft geen eigen leeftijdslimiet in RiskLimits.
  Future timestamps worden, conform dit actualiteitsbeleid, met een reason-code afgewezen.
  Ouderdom groter dan de bijbehorende limiet wordt afgewezen; de exacte grens is toegestaan.
- observed_at bewijst geen historische of blijvende geldigheid. De caller is verantwoordelijk
  voor consistente, actuele snapshots; deze module haalt niets op.

## Formules en vaste volgorde
Vooraf: contractcontrole, dan beschikbaarheid/marktstatus, regels, quotes, fees, actualiteit en
maximaal aantal posities. De eerste ongeschiktheid geeft precies een stabiele reason-code.

In de berekening:
- mid = (best_ask + best_bid) / 2.
- spreadfractie = (best_ask - best_bid) / mid.
- Weiger spread boven max_spread_fraction. De grenscontrole gebruikt exacte
  kruislingsvermenigvuldiging om een exacte grens niet optimistisch af te ronden.
- Entry-afwijking = abs(best_ask - reference_entry_price) / reference_entry_price.
  Weiger boven max_entry_deviation_fraction, eveneens exact kruislings vergeleken.

Daarna exact deze volgorde:
1. entry_price = round_price(best_ask, rules, UP).
2. entry_fill = entry_price * (1 + max_slippage_fraction).
3. stop_price = round_price(signal.stop_loss, rules, DOWN);
   target_price = round_price(signal.take_profit, rules, DOWN).
4. sell_factor = (1 - spreadfractie / 2) * (1 - max_slippage_fraction).
   stop_fill = stop_price * sell_factor; target_fill = target_price * sell_factor.
   Beide fills moeten positief zijn; stop_price < entry_price < target_price blijft vereist
   na de stapafronding. Geschatte fills zijn geen orderprijzen of gegarandeerde fills.
5. Gebruik alleen de accountgebonden takerfee f:
   - entry_cost = entry_fill * (1 + f).
   - net_stop = stop_fill * (1 - f).
   - net_target = target_fill * (1 - f).
   - risk = entry_cost - net_stop; reward = net_target - entry_cost.
   - Weiger risk <= 0 of reward <= 0.
   - ratio = reward / risk, conservatief naar beneden op 64 significante cijfers.
     Vereis ratio >= min_reward_risk_ratio, zonder optimistisch afronden.
6. daily_limit = day_start_equity * max_daily_loss_fraction.
   remaining_daily = daily_limit - daily_loss. Weiger remaining_daily <= 0.
7. trade_budget = equity * max_risk_per_trade_fraction.
   budget = min(trade_budget, remaining_daily).
8. remaining_exposure = equity * max_instrument_exposure_fraction - instrument_exposure.
   Weiger remaining_exposure <= 0 en available_quote_balance <= 0.
   maximum_quantity = min(budget / risk, remaining_exposure / entry_cost,
   available_quote_balance / entry_cost), met elk quotient naar beneden op 64 cijfers.
   Als maximum_quantity kleiner is dan quantity_step, afwijzen (afronding naar nul).
   quantity = round_quantity_down(maximum_quantity, rules).
9. Controleer het base-quantityminimum met meets_minimum_base_quantity.
   Controleer het notionalminimum met meets_minimum_quote_notional(entry_price, quantity).
   Hiervoor gebruiken we de naar boven afgeronde ask, zonder slippage of fees: een
   slippage-opslag mag een te kleine order niet boven het notionalminimum tillen.
   estimated_risk = quantity * risk; estimated_reward = quantity * reward.
   estimated_cost = quantity * entry_cost.
   Controleer opnieuw estimated_risk <= budget, estimated_cost <= remaining_exposure en
   estimated_cost <= available_quote_balance.

### Decimal- en foutbeleid
- Alle tussenproducten, sommen en verschillen in een expliciete lokale Context met 512
  significante cijfers en traps voor Inexact, InvalidOperation, DivisionByZero, Overflow
  en Underflow. Een niet-exacte eindige berekening wordt nooit stilletjes geaccepteerd.
- Delingen die niet hoeven te termineren hebben een eigen context van 64 significante
  cijfers. Spread wordt naar boven afgerond (conservatief lagere sell-fills); ratio en
  maximale hoeveelheden naar beneden. Emax/Emin zijn expliciet 999999/-999999.
- De exacte financiele grenscontroles en de nacontroles draaien in de 512-cijfercontext.
  Een zeer precies minimum-R:R kan conservatief worden afgewezen als het verschil voorbij
  de 64-cijferweergave ligt. Er is geen optimistische R:R-afronding.
- De globale Decimal-context en flags worden niet gebruikt of gewijzigd.
- De grenzen van de bestaande step-helpers blijven gelden. Een helperfout levert
  step_rounding_not_supported; een DecimalException levert arithmetic_not_supported.
  Beide zijn afwijzingen zonder handelsvoorstel. Andere onverwachte fouten propageren;
  zij worden nooit als een positieve beoordeling teruggegeven.

## Uitvoercontract
RiskAssessment is frozen, strict en bevat:
- status: eligible of rejected.
- reasons: tuple van stabiele reason-codes, leeg bij eligible.
- quantity, estimated_entry_fill, estimated_stop_fill, estimated_target_fill,
  estimated_risk, estimated_reward, reward_risk_ratio: positieve Decimal alleen bij eligible.
  Bij rejected zijn al deze velden None.
- explanation: deterministische uitleg dat het om een schatting op basis van aangeleverde
  momentopnamen gaat, niet om orderautorisatie, uitvoerbare prijs of gegarandeerde stop-fill.

Een validator dwingt de aanwezigheid/afwezigheid van alle voorstelvelden en reasons af.
RiskEngine is stateless en retourneert alleen advies; hij maakt of uitvoert geen order.

### Stabiele reason-codes
In controlevolgorde (de eerste toepasselijke code wordt teruggegeven):
- instrument_inactive, market_not_open.
- rule_missing:price_step, rule_missing:quantity_step,
  rule_missing:minimum_base_quantity, rule_missing:minimum_quote_notional.
- quotes_missing, quotes_crossed (ook defensief gecontroleerd).
- taker_fee_missing, fee_origin_not_account.
- timestamp_future:signal.
- timestamp_future:ticker / rules / fees; data_stale:ticker / rules / fees.
- max_open_positions.
- spread_limit, entry_deviation_limit.
- sell_fill_not_positive, price_levels_invalid, risk_not_positive, reward_not_positive,
  reward_risk_limit.
- daily_loss_limit, instrument_exposure_limit, quote_balance_unavailable.
- quantity_rounds_to_zero, minimum_base_quantity, minimum_quote_notional.
- risk_budget_exceeded, instrument_exposure_limit, quote_balance_exceeded (nacontroles).
- arithmetic_not_supported, step_rounding_not_supported (berekeningsfouten).

## Acceptatiecriteria en offline tests
Tests met handmatig opgebouwde snapshots, vaste Decimal-waarden en vaste UTC-tijden:
- Deterministische eligible-case met exacte fills, fees, quantity, totaal risico, beloning en
  R:R; afzonderlijk de volgorde met niet-nul spread, slippage en takerfees.
- Alle identiteits-, bron-, quotevaluta- en markttypemismatches.
- Ontbrekende regels, ongeldige/gesloten markt, ontbrekende/crossed quotes.
- Stale en future ticker-, rules- en fee-tijden, een future signaaltijd en exacte
  leeftijdsgrenzen.
- Ontbrekende takerfee, niet-ACCOUNT-herkomst, bekende nul-fee, makerfee niet gebruikt.
- Spread- en entry-afwijkingslimieten met exacte grenswaarden.
- Daglimiet bereikt/overschreden, dagstartequity versus actuele equity, risicobudget per trade,
  max posities, exposure en balance inclusief entryfees/slippage.
- Base- en notionalminimum, hoeveelheidsafronding en afronding naar nul.
- Stop/target na prijsstapafronding, negatieve netto beloning en de minimale R:R-grens.
- Ongeldige RiskLimits en portfolio, floats/NaN, naive evaluatietijd, frozen modellen en
  onafhankelijkheid van globale Decimal-precisie, rounding en traps.
- Afwijzingen bevatten geen quantity of geschatte uitvoerwaarden. Iedere eligible-uitkomst
  blijft advies, geen order; onverwachte fouten leiden nooit tot een positieve uitkomst.

## Beperkingen
Geen rekeningtoegang of controle op volledigheid van de aangeleverde portfolio, fee-account,
verliezen of exposure. Geen budgetreservering tussen beoordelingen. Geen garantie op
beschikbare liquiditeit, fill, stopuitvoering of geldigheid buiten de aangeleverde snapshots.
De spread is gemeten; spreadlimiet en slippagefractie zijn aannames, geen garanties. Alleen
vaste stappen uit TASK-015 worden ondersteund. Paper trading volgt pas in TASK-017.
Tijdens implementatie worden geen tests, builds, linters, mypy of andere verificaties gedraaid.
