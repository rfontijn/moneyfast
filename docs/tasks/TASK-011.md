# TASK-011 – Strategie-framework en basisstrategie

Status: afgerond en gecommit.

## Doel
Een vaste interface voor deterministische strategieën en één basisstrategie. Een strategie
beoordeelt één gefinaliseerde candle met de bijbehorende indicatoren en levert een analyse op.
Een strategie voert nooit orders uit en maakt geen signalen.

## Scope
- Nieuwe module `backend/app/strategies/`, puur domein: geen I/O, geen klok, geen database, geen API.
- Richting: alleen `LONG` of `NONE` (spot, LONG-only).
- Basisstrategie `ema_trend_rsi`, versie `1.0.0`, alleen timeframe `1m`.
- Buiten scope: scores, kansen, stop-loss en take-profit, signal engine, risk, API,
  koppeling aan de scanner, persistentie, configuratie via env-variabelen, en ML.

## Contract
- `Strategy`-protocol met `strategy_id`, `version`, `supported_timeframes`,
  `required_indicators`, `config` en `evaluate(StrategyInput) -> StrategyEvaluation`.
- `StrategyInput` bevat een `OHLCVCandle` en een `IndicatorSnapshot`. De validatie weigert de input als:
  - de candle niet gefinaliseerd is (`is_final` is False);
  - `instrument_id`, `source`, `timeframe`, `open_time` of `close_time` van candle en snapshot verschillen.
- `StrategyEvaluation` is frozen en bevat:
  - `strategy_id`, `strategy_version` en de configuratie;
  - `instrument_id`, `source`, `timeframe`, `candle_open_time` en `candle_close_time`;
  - `status` (`evaluated`, `insufficient_data` of `unsupported_timeframe`);
  - `direction` (`long` of `none`);
  - de entry-condities en de exit-condities, elk met naam en uitkomst;
  - `exit_long`, dat `None` is als er geen evaluatie mogelijk is;
  - de redenen en een deterministische uitleg in tekst.

## Basisstrategie `ema_trend_rsi` 1.0.0
Configuratie (Decimal, gevalideerd):
- `rsi_min` = 50
- `rsi_max` = 70
- `exit_rsi` = 75
- `min_relative_volume` = 1.0

Validatie: `0 ≤ rsi_min < rsi_max ≤ exit_rsi ≤ 100` en `min_relative_volume > 0`.

Benodigde indicatoren: `ema_9`, `ema_20`, `ema_50`, `rsi_14`, `macd_histogram` en `volume_sma_20`.

Entry (LONG alleen als alle condities slagen):
1. `ema_trend`: `ema_9 > ema_20 > ema_50` (strikt).
2. `close_above_ema_20`: `close > ema_20` (strikt).
3. `rsi_band`: `rsi_min ≤ rsi_14 ≤ rsi_max` (grenzen inclusief).
4. `macd_positive`: `macd_histogram > 0` (strikt).
5. `volume_confirmation`: `volume_sma_20 > 0` en `volume ≥ volume_sma_20 × min_relative_volume`.

Exit (`exit_long` is True als minstens één conditie geldt):
1. `ema_9 < ema_20`
2. `rsi_14 > exit_rsi`
3. `close < ema_50`

Regels:
- Ontbreekt een benodigde indicator (`None`, bijvoorbeeld tijdens warm-up), dan wordt de status
  `insufficient_data`, met richting `none` en `exit_long = None`. Er wordt dan nooit `LONG` gegeven.
- Een timeframe die niet `1m` is geeft status `unsupported_timeframe` en richting `none`.
- Alle berekeningen gebruiken Decimal, zonder float.
- Dezelfde input geeft altijd exact dezelfde uitkomst.

## Bekende beperkingen
- Er wordt alleen per candle beoordeeld. De strategie heeft geen geheugen en kent geen posities.
- Exit-condities zijn informatief tot er paper trading is.
- Er is geen enkele claim over winstgevendheid. Backtesting volgt later.
