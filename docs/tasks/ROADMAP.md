# Roadmap

| Taak | Inhoud | Afhankelijk van | Status |
| --- | --- | --- | --- |
| TASK-001 | Repository-initialisatie | – | Afgerond |
| TASK-002 | Docker Compose-basis | – | Afgerond |
| TASK-003 | Python-backendbasis | – | Afgerond |
| TASK-004 | Blazor-frontendbasis | – | Afgerond |
| TASK-005 | Marktdomeinmodellen | – | Afgerond |
| TASK-006 | Bitvavo WebSocket-adapter | – | Afgerond |
| TASK-007 | Candle-aggregatie | – | Afgerond |
| TASK-008 | API voor historische candles | – | Afgerond |
| TASK-009 | Engine voor technische indicatoren | – | Afgerond |
| TASK-010 | Backend-marktscanner | – | Afgerond |
| TASK-010A | Vervolg genoemd in TASK-010.md | 010 | Onbekend, nog te bepalen |
| TASK-011 | Strategie-framework en basisstrategie `ema_trend_rsi` | – | Afgerond |
| TASK-012 | Signal engine, puur domein | 009, 011 | In uitvoering (samen met 013) |
| TASK-013 | Latest signals API, alleen-lezen, in geheugen | 010, 012 | In uitvoering (samen met 012) |
| TASK-014 | Signalen opslaan met Alembic-migratie en een API voor de signaalhistorie | 013 | Gepland |
| TASK-015 | Handelsregels per instrument: tick size, minimale ordergrootte, fees, via de providerabstractie | 005, 006 | Gepland |
| TASK-016 | Risk engine, puur domein: positiegrootte, risico per trade, daglimiet, max posities, exposure, minimale R:R, stop-lossvalidatie, fees/spread/slippage | 012, 015 | Gepland |
| TASK-017 | Paper trading: voorstellen met expliciete goedkeuring, gesimuleerde fills | 016 | Gepland |
| TASK-018 | Frontend: signaaldashboard met realtime updates via SignalR, via .NET | 013 | Gepland |
| TASK-019 | Frontend: goedkeuringsflow voor paper trades | 017, 018 | Gepland |
| TASK-020 | Backtesting-engine: chronologisch, geen look-ahead, met fees en slippage | 012, 015 | Gepland |
| TASK-021 | Rapportage van strategieprestaties | 020 | Gepland |
| Later | ML (na 020/021), aandelen en andere providers, live uitvoering (standaard uitgeschakeld) | 020, 021 | Later |
