# TASK-021 - Rapportage van strategieprestaties

Status: Afgerond.

## Doel en grenzen
Een pure functie `build_performance_report(result: BacktestResult) ->
BacktestPerformanceReport` in `backend/app/backtesting/report.py`. Het rapport leest
uitsluitend een bestaand TASK-020-resultaat van één run, één instrument en één
quotevaluta. Er draait geen nieuwe backtest, er ontstaan geen fills en er komen geen
nieuwe financiële uitvoeringsaannames bij. Het publieke `BacktestResult`-contract en de
berekeningen van TASK-020 blijven ongewijzigd.

Buiten scope: API, CLI, frontend, grafieken, bestandsexport, database, migratie, netwerk,
klok, nieuwe dependencies, strategieoptimalisatie of -ranking, benchmark, annualisering,
Sharpe-ratio, ML en wijzigingen aan paper, risk of live trading. Het rapport beschrijft
deze simulatie en voorspelt geen toekomstige winst.

## Contract
Alle modellen zijn strikt, immutable en getypeerd (`DomainModel`). Met de bestaande
Pydantic-JSON-serialisatie worden Decimal-waarden strings, ook in een concrete
strategieconfiguratie (`SerializeAsAny`). Er is geen aparte exporter.

`BacktestPerformanceReport`:
- herkomst: `config` (instrument, bron, timeframe, quotevaluta, UTC-venster
  `[start, end)`, startcash, gewenste quantity en de oorspronkelijke statische
  simulatieaannames: fees, spread, slippage, stappen en minima), `strategy_id`,
  `strategy_version`, `strategy_config`, `signal_config`, `indicator_settings`,
  `data_start`, `warmup_candle_count` en `trading_candle_count`;
- `financials` (`BacktestFinancialSummary`), `trades` (`BacktestTradeStatistics`) en
  `drawdown` (`BacktestDrawdown`).

De volledige fill- en candlehistorie wordt niet gekopieerd.

## Financiële uitkomsten
Bedragen zijn in de quotevaluta, zonder tussentijdse afronding.
- `starting_cash`, `final_cash`, `final_equity` (equity van de laatste candle-state).
- `realized_pnl`: van de gesloten trades.
- `unrealized_pnl`: bij een open eindpositie de laatste geschatte netto positiewaarde
  (close-bid met SELL-slippage, prijsstap en fee) min haar totale entrykosten; anders 0.
- `total_pnl = final_equity − starting_cash = realized_pnl + unrealized_pnl`.
- `total_return = total_pnl / starting_cash` als fractie (0.05 is 5%), niet
  geannualiseerd.
- `open_position_valued` geeft aan of een open eindpositie is meegewaardeerd; die telt
  niet als gesloten trade. `open_position_quantity`, `open_position_net_value` en
  `open_position_entry_cost` tonen die positie (`None` zonder positie).
- `total_fees_paid`: som van de fees van alle geboekte fills, inclusief de BUY van een
  nog open positie. De hypothetische exitfee in de slotwaardering is geen betaalde fee.
  Fees zitten al in de PnL en worden niet opnieuw afgetrokken.

## Trades
- Gesloten trades worden op netto `realized_pnl` (na fees) ingedeeld in winst (> 0),
  verlies (< 0) en break-even (= 0).
- `win_rate = winsttrades / alle gesloten trades`; break-even telt mee in de noemer.
  `None` zonder gesloten trades.
- `gross_profit`: som van de positieve netto trade-PnL; `gross_loss`: positieve grootte
  van de som van de negatieve netto trade-PnL. Dit zijn aggregaten van netto bedragen,
  geen waarden vóór fees.
- `profit_factor = gross_profit / gross_loss`; `None` als `gross_loss` nul is (nooit 0
  of oneindig); 0 bij alleen verliezen.
- `average_trade_pnl = realized_pnl / aantal gesloten trades`; `None` zonder trades.
- `fill_count`, `rejected_entry_count` en `rejected_entries_by_reason`: elke bestaande
  redencode in declaratievolgorde met haar aantal, ook nul. Afgewezen entrypogingen zijn
  geen trades en geen verliezen.

## Drawdown
De equityreeks begint met `starting_cash` op `config.start`, gevolgd door de equity van
elke handelscandle op haar `close_time` (de laatste is `config.end`). Per punt geldt de
hoogste equity tot en met dat punt als piek; drawdownfractie = (piek − equity) / piek.
- `max_drawdown_fraction` is de grootste fractie; `max_drawdown_amount` is het bijbehorende
  geldbedrag, geen onafhankelijk maximum van absolute verliezen. `peak_time`,
  `trough_time`, `peak_equity` en `trough_equity` horen erbij.
- Fracties worden vóór afronding vergeleken via exacte kruisproducten.
- Bij een gelijke piek blijft de eerste piektijd behouden; bij een gelijke maximale
  drawdown het eerste dal.
- Zonder drawdown zijn fractie en bedrag 0 en de tijden en equities `None`.
- Dit is drawdown op candle-close, niet de mogelijke maximale intrabardrawdown.

## Rekenprecisie
Alles draait in lokale Decimal-contexten, onafhankelijk van de globale context; floats
worden niet gebruikt. Bedragen, sommen, verschillen, vergelijkingen en kruisproducten
gebruiken de exacte context van paper trading (`exact_context`), die Inexact en andere
condities als fout behandelt. Delingen (`total_return`, `win_rate`, `profit_factor`,
`average_trade_pnl`, drawdownfractie) gebruiken een aparte lokale context met 34
significante cijfers en `ROUND_HALF_EVEN`. Er is geen formattering naar centen.

## Validatie
`BacktestReportError` (subklasse van `BacktestError` en `ValueError`), zonder gedeeltelijk
rapport, als:
- er geen candle-states zijn of hun aantal niet gelijk is aan `trading_candle_count`;
- de states het venster niet chronologisch en zonder gaten dekken (eerste open =
  `config.start`, elke open = vorige close, één timeframe per state, laatste close =
  `config.end`);
- de equity van een state niet gelijk is aan cash plus positiewaarde, of quantity en
  positiewaarde niet bij elkaar passen;
- eindcash of gerealiseerde PnL niet aansluit op de laatste state, of de som van de
  gesloten trade-PnL niet gelijk is aan de gerealiseerde PnL;
- de open positie niet aansluit op de gehouden quantity van de laatste state;
- `final_equity − starting_cash ≠ realized_pnl + unrealized_pnl`;
- een bedrag niet exact representeerbaar is.

De volledige simulatie wordt niet herbouwd.

## Beperkingen
- Het rapport erft alle aannames van TASK-020: geen historisch orderboek of
  liquiditeitsmodel, onbekende intrabarvolgorde (stop gaat voor target) en statische
  kosten, stappen en minima.
- Drawdown wordt alleen op candle-closes gemeten.
- Eén run en één instrument; geen benchmark, annualisering of risicogecorrigeerde maat.
- Een rapport is geen bewijs van toekomstige winst en geen kans.

## Tests
`backend/tests/test_backtesting_report.py`, offline met vaste UTC-tijden en Decimal:
geen transacties; winst, verlies en break-even samen; alleen winst (profit factor `None`)
en alleen verlies (profit factor 0); echte `run_backtest`-resultaten met exacte bedragen,
waaronder de echte keten met `ema_trend_rsi`; een open eindpositie zonder fictieve SELL
met slotwaardering, PnL-splitsing en alleen geboekte fees; drawdown vanaf startcash, een
nieuwe piek, gelijke maxima, geen drawdown en de reeks 100 → 120 → 90 → 110 (rendement
0.10, maximum drawdown 0.25, bedrag 30); afwijzingen per reden; inconsistente invoer;
ratio's onafhankelijk van de globale context; Decimal-strings in JSON.

## Verificatie
Na review en expliciet diffakkoord, afzonderlijk te autoriseren, vanuit `backend` met
Python 3.14: gerichte pytest van `tests/test_backtesting_report.py` en
`tests/test_backtesting_engine.py`, `ruff format --check`, `ruff check` en `mypy`. Geen
Docker, database of migratie nodig.
