# TASK-012 – Signal engine

Status: afgerond en gecommit.

## Doel
Een `StrategyEvaluation` met richting `LONG` omzetten naar een traceerbaar signaal met een
referentie-entry, stop-loss, take-profit, technische score en uitleg. De engine voert nooit
orders uit en doet geen risk-validatie.

## Scope
- Nieuwe module `backend/app/signals/` (`models.py`, `engine.py`, `__init__.py`), puur domein:
  geen I/O, geen klok, geen database, geen API, geen env-configuratie en geen opslag.
- Alleen `LONG` (spot).
- Hergebruikt `DomainModel`, `FiniteDecimal`, `PositiveDecimal`, `UtcDatetime`, `StrategyInput`
  en `StrategyEvaluation`. Geen nieuwe dependencies.
- Buiten scope: afronden op tick size, fees, spread, slippage, positiegrootte, risk, opslag,
  frontend en ML.

## Contract
- `SignalConfig` (frozen, strict, Decimal): `atr_stop_multiplier` = 1.5 en
  `reward_risk_ratio` = 2.0. Beide moeten > 0 zijn; floats en NaN worden geweigerd.
- `SignalEngine(config: SignalConfig | None = None).generate(strategy_input, evaluation)`
  geeft een `SignalOutcome`.
- Vooraf: `instrument_id`, `source`, `timeframe`, `candle_open_time` en `candle_close_time` van
  evaluatie en input moeten gelijk zijn; anders een `ValueError`.
- `SignalOutcome` (frozen): `status` (`signal` of `no_signal`), `signal` (aanwezig als en alleen
  als de status `signal` is) en `reasons`.
- `Signal` (frozen) bevat:
  - `instrument_id`, `source`, `timeframe`, `candle_open_time` en `candle_close_time`;
  - `signal_time` = `candle_close_time` (geen klok) en `direction` = `long`;
  - `strategy_id`, `strategy_version` en `strategy_config` (kopie van de evaluatieconfiguratie);
  - `reference_entry_price`, `stop_loss`, `take_profit` en `risk_per_unit` (alle positief);
  - `technical_score` (geheel getal 0 t/m 100) en `score_components` (`trend`, `volume`, `rsi`,
    elk in [0,1]);
  - `supporting_indicators` in vaste volgorde: `ema_9`, `ema_20`, `ema_50`, `rsi_14`,
    `macd_histogram`, `volume_sma_20` en `atr_14`;
  - `signal_config` en een deterministische `explanation`.
- De validator dwingt `stop_loss < reference_entry_price < take_profit` af.

## Regels
- Status van de evaluatie niet `evaluated`: `no_signal` met `evaluation_not_evaluated:<status>`.
- Richting `none`: `no_signal` met `direction_none`.
- Ontbrekende indicator: `no_signal` met `indicator_missing:<naam>`, bijvoorbeeld voor `atr_14`.
- `atr_14 ≤ 0`: `no_signal` met `atr_not_positive`.
- `volume_sma_20 ≤ 0`: `no_signal` met `volume_average_not_positive` (defensief; `ema_trend_rsi`
  geeft dan geen `LONG`).
- Entry = `candle.close`.
- Afronding op 18 decimalen (`SIGNAL_DECIMAL_PLACES`, gelijk aan de kolomschaal van de tabel
  `signals`) met `ROUND_HALF_EVEN` in de eigen context, voor exacte opslag en
  reproduceerbaarheid. Alleen waarden met meer dan 18 decimalen worden afgerond; kortere waarden
  behouden hun exacte notatie. Dit is geen afronding op tick size; die volgt in TASK-015.
- `risk_per_unit` = afgerond(`atr_stop_multiplier × atr_14`); bij `risk_per_unit ≤ 0` (bijvoorbeeld
  een ATR die naar 0 afrondt) volgt `no_signal` met `risk_not_positive`.
- `stop_loss` = entry − `risk_per_unit`. Dat is exact, omdat beide hoogstens 18 decimalen hebben.
  Past het resultaat niet exact in 34 cijfers (een entry met meer dan 16 cijfers vóór de komma),
  dan volgt een `ValueError`. Bij `stop_loss ≤ 0` volgt `no_signal` met `stop_loss_not_positive`.
- `take_profit` = entry + afgerond(`reward_risk_ratio × risk_per_unit`), met dezelfde
  exactheidscontrole.
- Rondt de opbrengst naar 0 af, zodat de take-profit samenvalt met de entry, dan volgt
  `no_signal` met `price_levels_not_distinct`.
- Score-componenten, elk begrensd op [0,1] en daarna afgerond op 18 decimalen:
  - trend = (`ema_9` − `ema_50`) / (2 × `atr_14`);
  - volume = (`volume` / `volume_sma_20`) / 2;
  - rsi = 1 − |`rsi_14` − 60| / 10.
- `technical_score` = gemiddelde van de onafgeronde componenten × 100, afgerond op een geheel getal
  met `ROUND_HALF_EVEN`.
- `supporting_indicators` en de configuraties worden niet afgerond.
- Alle berekeningen in Decimal binnen een eigen context (34 cijfers, `ROUND_HALF_EVEN`),
  onafhankelijk van de globale context. Geen float.
- Dezelfde input geeft altijd exact dezelfde uitkomst.

## Bekende beperkingen
- De entry is een referentieprijs (de slotkoers van de candle), geen uitvoerbare prijs.
- De score is heuristisch en geen kans. Er is geen statistische validatie.
- Geen afronding op tick size, geen fees, spread of slippage, en geen risk-validatie.
- Er is geen enkele claim over winstgevendheid. Backtesting volgt later.
