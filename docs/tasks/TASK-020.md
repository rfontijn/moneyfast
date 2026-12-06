# TASK-020 - Deterministische offline backtesting-engine

Status: Afgerond en gecommit.

## Doel en grenzen
Een pure, getypeerde backtestfunctie `run_backtest(config, candles, *, strategy,
indicator_settings, signal_engine) -> BacktestResult` in `backend/app/backtesting/` voor
één instrument, één bron, één timeframe en maximaal één LONG crypto-spotpositie tegelijk.
De bestaande `compute_snapshots`, `Strategy`, `StrategyInput` en `SignalEngine` worden
hergebruikt; de referentiestrategie is `ema_trend_rsi` 1.0.0 (1m). Signalen worden
opnieuw berekend uit de aangeleverde historische candles. Opgeslagen of actuele
scannersignalen worden niet gebruikt.

Buiten scope: API, CLI, frontend, database, migratie, netwerk, klok, nieuwe dependencies,
portfolio met meerdere instrumenten, leverage, short, ML, optimalisatie en
prestatierapportage (rendement, drawdown: TASK-021). Er ontstaan geen echte orders en geen
paper-accountmutaties. Bestaande handels-, indicator-, signal-, risk- en paper-contracten
blijven ongewijzigd.

## Invoer
`BacktestConfig` (strict, frozen): `instrument_id`, `source`, `timeframe`, `quote_asset`,
UTC-handelsvenster `[start, end)` met `start < end` en beide op de timeframegrens,
positieve `starting_cash` (quotevaluta), positieve vaste `desired_quantity` (base) en
`assumptions`.

`ExecutionAssumptions` (strict, frozen, zonder defaults voor regels en kosten):
`price_step`, `quantity_step`, `minimum_base_quantity`, `minimum_quote_notional` (positief,
eindig), `taker_fee_rate`, `spread_fraction` (volledige spread) en `slippage_fraction`
(eindig, in `[0, 1)`). `origin` is altijd `static_simulation`: de waarden zijn statische
simulatieaannames en geen bewijs van historische marktregels of account-fees. Floats,
NaN, oneindig en naïeve tijden worden geweigerd.

## Datakwaliteit
De candles moeten finalized zijn, dezelfde instrument-/bron-/timeframereeks volgen, op de
exacte timeframegrenzen liggen, een positief volume hebben en strikt aaneengesloten en
oplopend zijn. Ze dekken het handelsvenster volledig; geen candle opent op of na `end`.
Een eventuele aaneengesloten warm-up sluit direct aan op `start`. Gaten, duplicaten,
ongeordende of niet-passende candles, lege reeksen en een timeframe die de strategie niet
ondersteunt geven `BacktestInputError`. Er wordt niet stil gesorteerd en er worden geen
gaten gevuld.

`compute_snapshots` draait één keer over de gevalideerde reeks; elke snapshot hoort bij
haar eigen candle en gebruikt alleen die candle en haar verleden. De strategie draait
alleen op handelscandles; warm-upcandles leveren geen signaal en geen transactie.
Onvoldoende warm-up geeft `insufficient_data` en dus geen entry.

## Chronologie per handelscandle
1. Openacties: een open positie kan op deze open sluiten (gap of geplande exit), anders
   wordt een geplande entry geprobeerd.
2. Intrabar stop/target, ook op de entrycandle.
3. Strategie en signal engine op de close.

Een close-signaal plant alleen een entrypoging op de onmiddellijk volgende open binnen
het venster. Is er geen volgende candle, dan vervalt het signaal met
`no_next_open_in_window`. Een mislukte entry vervalt met een redencode en wordt niet
opnieuw geprobeerd. Een LONG-signaal terwijl een positie open is, wordt genegeerd: geen
pyramiding en geen herintrede op de exit-open. Na een exit is een nieuw close-signaal
nodig; dat mag op de close van de exitcandle.

## Entry
Bij de entrypoging wordt alleen de open van de uitvoeringscandle gebruikt, nooit high,
low, close of volume. Volgorde van controles en redencodes:

1. `stop_below_price_step`: de stop-loss van het signaal is kleiner dan één prijsstap.
2. Stop en target worden uit het signaal vastgezet en beide DOWN naar de prijsstap
   afgerond. `levels_not_around_open_bid`: niet `stop < open-bid < target`.
3. BUY-fill = open-ask × (1 + slippage), UP naar de prijsstap.
   `buy_fill_not_below_target`: de fill is niet kleiner dan het target.
4. `quantity_below_step`: de gewenste quantity is kleiner dan één stap; anders DOWN
   naar de quantity-stap. Gewenste en gevulde quantity worden beide bewaard.
5. `minimum_base_quantity` en `minimum_quote_notional` op gevulde quantity en bruto
   notional tegen de fillprijs (grens inclusief).
6. `insufficient_cash`: notional + fee is groter dan de cash. De quantity wordt niet
   automatisch verkleind.

## Exits
- Gap op de open van een gehouden positie: open-bid ≤ stop geeft `stop_gap` met de
  open-bid als referentie; open-bid ≥ target geeft `target_gap` met het target als
  referentie (geen gunstigere gapfill). Een gap gaat voor een geplande strategie-exit.
- `exit_long=True` op de close bij een open positie plant een volledige SELL op de
  volgende open met de open-bid als referentie (`strategy_exit`).
- Intrabar: low-bid ≤ stop geeft `stop` vanaf de stop; high-bid ≥ target geeft `target`
  vanaf het target. Worden beide in één candle geraakt, dan wint de stop: OHLCV kent geen
  intrabarvolgorde. Intrabarfills leggen candle en fase vast, geen fictieve ticktijd.
- Alleen de volledige gehouden quantity wordt gesloten. Voldoet een vereiste exit niet
  aan minimum base quantity of minimum quote notional, dan volgt `BacktestRunError` met
  candle en fase; er komt geen ongeldige fill en geen stil overgeslagen exit.
- Er is geen geforceerde eindsluiting; een open eindpositie wordt apart gerapporteerd.

## Prijzen en accounting
Elke OHLC-prijs p is een midpoint-proxy: ask = p × (1 + spread / 2),
bid = p × (1 − spread / 2). BUY = ask × (1 + slippage), UP naar de prijsstap.
SELL = bid- of triggerreferentie × (1 − slippage), DOWN naar de prijsstap; op een
referentie die al aan de bidzijde ligt (stop, target, open-bid) wordt geen spread
opnieuw gerekend.

Notional = quantity × fillprijs; fee = notional × takerfee op beide legs. Een BUY
debiteert notional + fee, een SELL crediteert notional − fee. Gerealiseerde PnL =
netto-exitopbrengst − totale entrykosten. De bestaande exacte helpers
`entry_amounts`/`exit_amounts`/`exact_context` (paper-trading) en `round_to_step`
(marktdomein) worden hergebruikt. Alle rekenkunde draait in een expliciete lokale
Decimal-context die Inexact en andere condities als fout behandelt; de globale context
heeft geen invloed. Alleen de beschreven stapafrondingen zijn toegestaan; een onexact of
niet-representeerbaar bedrag (bijvoorbeeld een prijsstap die te veel in schaal afwijkt)
geeft `BacktestRunError`.

Dit is een vast-quantity-simulatie met cash- en marktregelcontroles, geen
productie-riskbeoordeling. Er gaat geen verzonnen account, quote of portefeuille naar de
`RiskEngine`; risk- en goedkeuringsgrenzen van paper trading blijven ongewijzigd.

## Uitkomst
`BacktestResult` bevat: de configuratie (periode, instrument, bron, timeframe,
aannames), strategie-id, -versie en -configuratie, signaalconfiguratie,
indicatorinstellingen, start van de data en aantallen warm-up- en handelscandles;
chronologische fills (`sequence`, zijde, fase, reden, candle, signaalcandle, referentie,
fillprijs, quantity, notional, fee, cashmutatie en cash erna) gekoppeld aan het
entrysignaal; gesloten trades met PnL; afgewezen entries met redenen; een eventuele open
eindpositie; eindcash en totale gerealiseerde PnL.

Per handelscandle na de close: cash, cumulatieve gerealiseerde PnL, gehouden quantity,
geschatte netto verkoopwaarde en equity. Equity = cash + netto verkoopwaarde van de open
positie op de close-bid met SELL-slippage, prijsstap (DOWN) en fee. Die waardering is geen
fill, boekt geen cash en toetst geen minima; een waarderingsprijs onder één prijsstap is
een `BacktestRunError`.

## Aannames en beperkingen
- Geen historisch orderboek of liquiditeitsmodel: elke fill wordt volledig gevuld tegen
  een synthetische bid/ask rond een OHLC-proxy.
- Onbekende intrabarvolgorde: bij stop en target in één candle wordt conservatief de stop
  gekozen; gapfills zijn nooit gunstiger dan het target.
- Kosten, stappen en minima zijn statische aannames voor de hele run en geen bewijs van
  historische marktregels of account-fees.
- Een backtestresultaat is geen bewijs van toekomstige winst; er wordt niets over
  winstgevendheid of waarschijnlijkheid beweerd.
- De technische score van een signaal blijft een heuristiek, geen kans.

## Tests
`backend/tests/test_backtesting_engine.py`, offline met vaste UTC-tijden en
Decimal-fixtures, zonder exchange of database:
- een echte keten candles → indicatoren → `ema_trend_rsi` → `SignalEngine`;
- een gescripte strategie via het bestaande `Strategy`-contract met de echte signal engine
  voor voorspelbare uitvoeringsgrenzen;
- warm-up zonder transacties, close-signaal pas op de volgende open, laatste signaal zonder
  fill, ongeldige reeksen en gaten;
- gewijzigde toekomstige candles laten eerdere beslissingen en fills gelijk; een gewijzigde
  high/low/close van de entrycandle laat de openfill gelijk, ook als de intrabaruitkomst
  verandert;
- exacte bedragen voor fees aan beide kanten, spread, slippage, prijs- en quantity-stappen,
  minimumgrenzen, cash inclusief fee, exitfout en Decimal-context;
- stopgap, targetgap, beide triggers in één candle, `exit_long` op de volgende open en een
  open eindpositie zonder fictieve SELL, met cash-, equity- en PnL-invarianten.

## Verificatie
Na review en expliciet diffakkoord, afzonderlijk te autoriseren, vanuit `backend`:
gerichte pytest van `tests/test_backtesting_engine.py`, regressie van de indicator-,
strategie- en signaaltests, `ruff format --check`, `ruff check` en `mypy`. Geen Docker,
database of migratie nodig.
