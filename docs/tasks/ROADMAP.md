# Roadmap

| Taak | Inhoud | Afhankelijk van | Status |
| --- | --- | --- | --- |
| TASK-001 | Repository-initialisatie | – | Afgerond en gecommit |
| TASK-002 | Docker Compose-basis | – | Afgerond en gecommit |
| TASK-003 | Python-backendbasis | – | Afgerond en gecommit |
| TASK-004 | Blazor-frontendbasis | – | Afgerond en gecommit |
| TASK-005 | Marktdomeinmodellen | – | Afgerond en gecommit |
| TASK-006 | Bitvavo WebSocket-adapter | – | Afgerond en gecommit |
| TASK-007 | Candle-aggregatie | – | Afgerond en gecommit |
| TASK-008 | API voor historische candles | – | Afgerond en gecommit |
| TASK-009 | Engine voor technische indicatoren | – | Afgerond en gecommit |
| TASK-010 | Backend-marktscanner | – | Afgerond en gecommit |
| TASK-010A | Vervolg genoemd in TASK-010.md | 010 | Volgens opgave afgerond en gecommit; de taakinhoud en status zijn niet afzonderlijk vastgesteld |
| TASK-011 | Strategie-framework en basisstrategie `ema_trend_rsi` | – | Afgerond en gecommit |
| TASK-012 | Signal engine, puur domein | 009, 011 | Afgerond en gecommit |
| TASK-013 | Latest signals API, alleen-lezen, in geheugen | 010, 012 | Afgerond en gecommit |
| TASK-014 | Signalen opslaan met Alembic-migratie en een API voor de signaalhistorie | 013 | Afgerond en gecommit |
| TASK-015 | Handelsregels per instrument: tick size, minimale ordergrootte, fees, via de providerabstractie; afgerond pas als 015A en 015B beide klaar zijn | 005, 006 | Afgerond en gecommit |
| TASK-015A | Provideronafhankelijke modellen voor handelsregels en fees, vaste stapgrootten, exacte afrondingshelpers en een asynchroon providercontract | 005 | Afgerond en gecommit |
| TASK-015B | Echte Bitvavo-marktregels ophalen en normaliseren, na vaststelling van bron, precisiesemantiek, actualiteit en beschikbaarheid van accountfees in de officiële documentatie | 006, 015A | Afgerond en gecommit |
| TASK-016 | Risk engine, puur domein: positiegrootte, risico per trade, daglimiet, max posities, exposure, minimale R:R, stop-lossvalidatie, fees/spread/slippage | 012, 015 (015A en 015B) | Afgerond en gecommit volgens gebruikersmelding |
| TASK-017 | Paper trading: voorstellen met expliciete goedkeuring, gesimuleerde fills; afgerond pas als 017A, 017B, 017C en 017D klaar zijn | 016 | Afgerond en gecommit |
| TASK-017A | Pure paper-domeinkern: voorstellen, annulering, herbeoordeling en gesimuleerde entry na expliciete goedkeuring | 016 | Afgerond en gecommit |
| TASK-017B | Persistente paper-administratie: account per quotevaluta, voorstellen en open posities, met atomaire goedkeuring, vaste lockvolgorde, idempotentie en conservatieve waardering bij de stop | 017A | Afgerond en gecommit |
| TASK-017C | Betrouwbare marktinputs en beveiligde paper-trading-API voor voorstellen en expliciete goedkeuring | 017B, 017D | Afgerond en gecommit |
| TASK-017D | Paper-posities sluiten en PnL | 017B | Afgerond en gecommit |
| TASK-018 | Frontend: signaaldashboard met realtime updates via SignalR, via .NET | 013 | Afgerond en gecommit |
| TASK-019 | Frontend: goedkeuringsflow voor paper trades | 017, 018 | Afgerond en gecommit |
| TASK-020 | Backtesting-engine: chronologisch, geen look-ahead, met fees en slippage | 012, 015 | Afgerond en gecommit |
| TASK-021 | Rapportage van strategieprestaties | 020 | Afgerond |
| TASK-022A | Backend: runtime-bediening van toegestane backendonderdelen | – | Afgerond en gecommit |
| TASK-022B | Blazor-pagina voor runtime-bediening | 022A | Afgerond en gecommit |
| TASK-023 | Historische candles ophalen bij Bitvavo | – | Afgerond en gecommit |
| TASK-024A | Backend: backtest-jobs | 020, 021, 023 | Afgerond en gecommit |
| TASK-024B | Blazor-pagina voor historische data en backtests | 022B, 023, 024A | Afgerond en gecommit |
| TASK-025 | Live uitvoering met expliciete goedkeuring per trade, standaard uitgeschakeld | 016, 017, 022 | Ontwerp vastgesteld; uitvoering via 025B–025F2 |
| TASK-025B | Live-domein en aparte live-administratie: allocatiebewaking (harde EUR-cap), fill-ledger, incidenten en blokkade; geen exchange | 016, 017 | Afgerond en gecommit |
| TASK-025C1 | Bitvavo read-only orderreconciliatie via Get order; geen orderplaatsing | 025B | Afgerond en gecommit |
| TASK-025C2 | Get orders en trade history: 24-uursvensters, paginering, controle en opsporing van onbekende eigen orders | 025C1 | Afgerond en gecommit |
| TASK-025C3 | Accountstream als trigger voor REST-hercontrole | 025C1 | Afgerond en gecommit |
| [TASK-025D0](./TASK-025D0.md) | Documentair go/no-go-besluit en bewijs-/blockermatrix voor gecontroleerde orderindiening | 025B, 025C1, 025C2, 025C3 | Afgerond: GO voor de bouw van 025D1/025D2, NO-GO voor live tot 025E |
| [TASK-025D1](./TASK-025D1.md) | Offline orderorkestratie met fake exchange: statusmachine, risk-/approvalbinding, numeriek operatorId, EUR-100-gate, één protective attempt, C2-single-source | 025D0 | Geïmplementeerd; CI groen |
| [TASK-025D2](./TASK-025D2.md) | Beperkte Bitvavo-schrijfadapter `POST /v2/order` (FOK-limit-entry en één stopLoss zonder codGroupId), contracttests, standaard uit | 025D1 | Geïmplementeerd; CI groen |
| [TASK-025E1](./TASK-025E1.md) | Live-API: configuratie, operatortoken, voorstellen (`live_proposals`), goedkeuring per trade, inschakelen, noodstop, incidenten en handmatige vrijgave; LIVE standaard uit | 025D2 | Geïmplementeerd; CI groen |
| [TASK-025E2](./TASK-025E2.md) | Live-worker: startup-recovery, C1/C3-reconciliatie, periodieke C2 en automatisch plaatsen van de ene stop na de fill; `LIVE_TRADING_MARKETS` | 025E1 | Geïmplementeerd; CI groen |
| [TASK-025F1](./TASK-025F1.md) | Backend: alleen-lezen operatoroverzichten voor live voorstellen en posities met de ene stop en de beschermingsdeadline | 025E2 | Geïmplementeerd; CI groen |
| [TASK-025F2](./TASK-025F2.md) | .NET-operatorscherm voor live voorstellen, posities, incidenten, noodstop en handmatige vrijgave; standaard uit | 025F1, 019 | Geïmplementeerd; nog niet gecommit |
| Later | ML (na 020/021), aandelen en andere providers, live uitvoering (standaard uitgeschakeld) | 020, 021 | Later |
