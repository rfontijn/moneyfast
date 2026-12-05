# TASK-017C - Betrouwbare marktinputs en beveiligde paper-trading-API

Status: in uitvoering. Alleen implementatie is geautoriseerd. Onafhankelijke review,
diffakkoord, verificatie en commit zijn afzonderlijke stappen. TASK-017 als geheel
blijft onafgerond. TASK-017B en TASK-017D zijn volgens gebruikersmelding gecommit.

## 1. Doel en grenzen

Een vertrouwde operator kan via FastAPI een LONG crypto-spot paper-voorstel aanmaken,
inzien, expliciet goedkeuren of annuleren. De server bepaalt alle financiele inputs.
PaperTradingService is de enige schrijfroute en beheert portefeuille, herbeoordeling,
transacties, locks en gesimuleerde fills. De API schrijft geen saldo, positie of fill.
Aanmaak, lezen en annuleren mogen nooit een fill opleveren.

Geen echte orders, live modus, frontend, SignalR, nieuwe background jobs, multi-tenancy,
accountopening via HTTP of sluitingsendpoint. De sluitingsservice uit 017D blijft intern.
Geen migratie, nieuwe dependency, wijziging aan bestaande signal-, market- of
risk-contracten, financiele formules of de accountwatermark van 017D.

## 2. Authenticatie en configuratie

- PAPER_TRADING_API_ENABLED is standaard false. De routes staan dan niet geregistreerd,
  ontbreken in OpenAPI en er wordt geen paper-gateway of paper-provider gemaakt.
- Bij inschakeling is een afzonderlijk, hoog-entropisch operator-bearertoken verplicht,
  opgeslagen als SecretStr. Genereer minstens 32 willekeurige bytes, bijvoorbeeld met
  secrets.token_urlsafe(32), en bewaar het uitsluitend in serverconfiguratie.
  De syntactische grens is 43 tot 256 URL-veilige tekens; dat bewijst geen entropie.
- FastAPI HTTPBearer beschrijft de authenticatie in OpenAPI; secrets.compare_digest
  vergelijkt de tokens constant-time. Ontbrekend, ongeldig of verkeerd token geeft
  401 met WWW-Authenticate: Bearer, voor database- of providerwerk en bodyvalidatie.
  Ook reads en ongeldige paper-paden binnen de ingeschakelde grens zijn beveiligd.
- Geen tokens in URL, body, logs of foutmeldingen. Validatiefouten bevatten geen
  invoerwaarden. Configuratiefouten verbergen de geheime invoer.
- Dit is server-to-server toegang voor een vertrouwde operator tot een gedeelde
  paper-administratie, geen eindgebruikersauthenticatie. TLS en een vertrouwde
  netwerkgrens zijn verplicht bij deployment. Stuur het token niet naar de browser.
- Configureer alle RiskLimits en PaperTradingPolicy-velden, providerkeuze en
  begrensde timeout expliciet aan serverzijde. Er zijn geen risicodefaults voor de API.
  Bij ontbrekende of ongeldige vereiste configuratie faalt de ingeschakelde feature
  veilig voor het serveren van requests.
- Operator- en exchangecredentials zijn verschillende SecretStr-instellingen en
  mogen niet gelijk zijn. De exchangecredentials zijn uitsluitend voor een
  read-only Bitvavo-accountsleutel, zonder handels- of opnamerechten.
- PAPER_TRADING_TIMEOUT_SECONDS is verplicht en ligt in (0, 30]. Deze begrenst de
  totale snapshotophaalstap; connecties en responses hebben eveneens een timeout.
  Afsluiten van een verbinding is apart begrensd. Er zijn geen automatische retries.

Serverinstellingen:

| Instelling | Betekenis |
| --- | --- |
| PAPER_TRADING_API_ENABLED | Standaard false |
| PAPER_TRADING_OPERATOR_TOKEN | Afzonderlijk willekeurig operator-bearertoken |
| PAPER_TRADING_PROVIDER | Verplicht bitvavo bij inschakelen |
| PAPER_TRADING_RISK_LIMITS | JSON met alle bestaande RiskLimits-velden; Decimal als strings |
| PAPER_TRADING_POLICY | JSON met max_signal_age_seconds en max_proposal_age_seconds |
| PAPER_TRADING_TIMEOUT_SECONDS | Expliciete bovengrens voor snapshotophalen |
| PAPER_BITVAVO_API_KEY | Afzonderlijke read-only accountsleutel |
| PAPER_BITVAVO_API_SECRET | Bijbehorend geheim; nooit het operator-token |

Het configuratievoorbeeld bevat geen echte secrets. De basis-Compose-configuratie
stuurt de nieuwe instellingen niet automatisch door; configureer deze expliciet
in de backendomgeving van de deployment. Alleen .env aanpassen is daarvoor niet genoeg.

## 3. Serverbeheerde databronnen

### Signaal en instrument

Aanmaak haalt een opgeslagen Signal op via precies deze bestaande unieke sleutel:
instrument_id, source, timeframe, candle_open_time, strategy_id en strategy_version.
De bestaande decoder herstelt ook de concrete geregistreerde strategieconfiguratie.
Er is geen impliciete laatste selectie, client-signaal of scannerfallback.
Signalen moeten dus eerst via de bestaande signaalpersistentie zijn opgeslagen.

Bij goedkeuring komt het onveranderde signaal uit het voorstel; ook limits en policy
komen uit dat voorstel via PaperTradingService. De API haalt het signaal niet opnieuw op.
Het actuele instrument en de expliciete providermapping worden uit de database geladen.
Instrument, mapping, quote, regels en fees moeten bij dezelfde markt en bron horen.
Een gewijzigde mapping tijdens ophalen geeft onbeschikbare inputs, nooit een stille wissel.

### Officiele Bitvavo-bronnen (geraadpleegd 2026-12-05)

De directe documentatiefetch gaf HTTP 403. Onderstaande veld- en protocolbeschrijvingen
zijn geraadpleegd via de geindexeerde inhoud van de officiele documentatie:

- [Get order book](https://docs.bitvavo.com/docs/websocket-api/get-order-book/):
  publieke actie getBook, expliciete market, depth=1; response bevat market, nonce,
  bids, asks en timestamp. Bitvavo beschrijft timestamp als de Unix-tijd in nanoseconden
  van het laatste "transaction event". Die providertijd wordt conservatief gebruikt,
  zonder te veronderstellen dat ophalen een nieuw event betekent. Nanoseconden worden
  met gehele rekenkunde naar microseconden afgekapt.
- [Get ticker data 24h](https://docs.bitvavo.com/docs/websocket-api/get-ticker-data-24-h/):
  publieke actie getTicker24h; uitsluitend last en volume leveren de verplichte
  beschrijvende Ticker-velden. Last, candle-close en mid zijn nooit de uitvoeringsquote.
- [Get market fees](https://docs.bitvavo.com/docs/websocket-api/get-market-fees/):
  privateGetFees met expliciet market en quote retourneert de huidige accounttarieven
  voor de fee-categorie van die markt. Zonder market zou Category A worden gekozen;
  die impliciete default wordt nooit gebruikt.
- [WebSocket introduction](https://docs.bitvavo.com/docs/websocket-api/introduction/):
  authenticate met key, timestamp in milliseconden, window en een hex HMAC-SHA256 van
  timestamp + GET + /v2/websocket, met het API-secret als HMAC-sleutel.
  Eerst moet de verbinding succesvol geauthenticeerd zijn. Read-only is de minimale
  accountpermissie; Trade digital assets en opnamerechten zijn niet nodig of toegestaan.
- De [officiele Python-wrapper](https://github.com/bitvavo/python-bitvavo-api)
  behandelt het event authenticate als authenticatiebevestiging. Deze implementatie
  vereist bovendien authenticated=true en accepteert geen error-event als bevestiging.
- [Get markets](https://docs.bitvavo.com/docs/websocket-api/get-markets/):
  de bestaande 015B BitvavoTradingRulesProvider en TradingRulesProvider blijven in gebruik.

### Quotes

Een kleine read-only adapter doet per aanvraag getBook en getTicker24h zonder
abonnement, pollingjob of cache. De quote bestaat uit genormaliseerde best bid en ask,
met exact de oorspronkelijke orderboektimestamp. Opnieuw ophalen of uitlezen ververst
die timestamp niet. Ontbrekende zijden, niet-positieve topprijzen of -volumes, een
gekruiste quote, een ontbrekende tijd of een andere markt betekenen onbeschikbare inputs.

De Bitvavo-adapter controleert de opgeslagen mapping tegen de base- en quotevaluta van
het actuele instrument. Hij gebruikt uitsluitend de opgeslagen external_id in requests;
de controle is geen fallback op het instrumentsymbool.

### Accountfees

AccountFeesProvider is een afzonderlijk read-only contract. AccountFeeSnapshot bindt
de bestaande FeeRates aan de exacte aangevraagde providermapping. ACCOUNT wordt alleen
gebruikt na succesvolle authenticatie en een gecorreleerd antwoord op privateGetFees
voor die expliciete markt en quotevaluta.

Maker en taker zijn Decimal-fracties: 0.0025 is 0,25%, niet 0,0025%.
De respons bevat geen exchange-timestamp of gegarandeerde geldigheidsduur.
observed_at is daarom de serverontvangsttijd van deze nieuwe, ongecachete opvraging.
Dit bewijst geen historische geldigheid. Er is geen publieke fee, env-percentage,
entryfee of verzonnen nulfee als fallback. Een expliciet gerapporteerde nul is wel geldig.
Ongeldige of ontbrekende fees leveren geen tradingbeslissing op.

De bestaande asynchrone WebSocket-infrastructuur wordt hergebruikt; httpx blijft een
dev-dependency. De private verbinding gebruikt uitsluitend het vaste officiele
wss://ws.bitvavo.com/v2/-adres, niet een configureerbaar credential-lekkend adres.
Frame-logging is voor deze verbindingen uitgeschakeld, ook bij LOG_LEVEL=DEBUG.
Providerfouten tonen geen ruwe payloads of exceptiondetails.

### Tijd en transacties

Snapshots worden voor de database-schrijftransactie opgehaald. Daarna bepaalt een
injecteerbare UTC-serverklok evaluated_at. Annulering gebruikt dezelfde klok.
De oorspronkelijke observatietijden blijven intact. Stale/future maar ontvangen,
correct gebonden snapshots gaan naar de bestaande domeincontroles, niet naar een 503.
Een ophaalstoring geeft daarentegen geen beslissing of mutatie.

Er worden geen timestamps verschoven om chronologieconflicten te omzeilen.
PaperChronologyConflictError is een specifiek ValueError-subtype bij de drie bestaande
servicecontroles voor create/approve/cancel. De accountwatermark en controles veranderen niet.
Onverwachte ValueError- of ledgerfouten worden niet als clientfout gemaskeerd.

De bestaande paper-kern vereist bij goedkeuring hetzelfde Instrument als bij aanmaak.
Kan de actuele database-instrumentmetadata daar niet meer aan voldoen, dan is er geen
bruikbaar snapshot voor dit voorstel: 503 zonder mutatie. Oude metadata worden niet
teruggezet en de paper-domeininvariant wordt niet versoepeld.

## 4. HTTP-contract onder /api/v1/paper

| Methode en pad | Contract |
| --- | --- |
| POST /proposals | Alleen proposal_id (UUID) en signal_key met de zes sleutelvelden; extras verboden. Nieuw: 201, bestaande ID met dezelfde sleutel: 200 |
| GET /proposals/{proposal_id} | 200 met opgeslagen status en voorwaarden |
| POST /proposals/{proposal_id}/approve | Zonder body; expliciete goedkeuring; 200 met opgeslagen uitkomst |
| POST /proposals/{proposal_id}/cancel | Zonder body; 200 met opgeslagen status, ook bij terminale retry |
| GET /accounts/{quote_asset} | Alleen-lezen 017D-samenvatting: cash, open/gesloten aantallen, cumulatieve gerealiseerde PnL |

Aanmaakretry met dezelfde ID en signaalsleutel heeft geen provider-I/O of herbeoordeling.
Een andere sleutel bij dezelfde ID geeft 409. Bij een serviceconflict door een race wordt
het opgeslagen voorstel herlezen; alleen dezelfde sleutel levert 200 op.
De interne service-idempotentie verandert niet.

Pending goedkeuring gebruikt verse snapshots. Alleen de service beslist atomair over
de overgang en eventuele fill. Een terminale riskafwijzing heeft reasons en geen fill.
Een terminale retry gebruikt geen providers. Bij een tijdelijke providerstoring volgt
503 zonder mutatie door dat request; een pending voorstel wordt niet afgewezen.

Alle routes gebruiken expliciete Pydantic request- en responsemodellen.
OpenAPI documenteert authenticatie en:

- 404: onbekend opgeslagen signaal, voorstel of account;
- 409: ID-conflict of aantoonbaar chronologieconflict;
- 422: ongeldige invoer, body op een bodyloze opdracht, of geweigerde aanmaak met
  stabiele domein-reason-codes;
- 503: geen betrouwbare providerdata beschikbaar; geen beslissing;
- onverwachte fouten: 500 zonder ruwe exceptiondetails, met serverlogging van het fouttype.

De voorstelresponse bevat ID/status, instrument/source/quotevaluta, entryreferentie,
geschatte entry/stop/target-fills en quantity, stop en target, created_at/updated_at,
de oorspronkelijke quote-observatietijd en reasons. Alleen filled bevat een expliciete
mode=paper-fill met fee en totale kosten. Decimal wordt als JSON-string geserialiseerd.
Interne snapshots, strategieconfiguratie, credentials en risicoconfiguratie worden niet gedumpt.
Cache-Control: no-store geldt op alle ingeschakelde paper-responses, inclusief 401 en 500.

## 5. Acceptatie en geschreven tests

Offline tests met fake service, transport en klok dekken:

- standaard uit, onvolledige configuratie, auth op iedere route en authenticatie voor
  enig database/providerwerk; bestaande health-route blijft beschikbaar;
- verboden invoervelden, exacte signaalsleutel, bron- en marktbinding, serverklok,
  behoud van observatietijden, ontbrekende inputs en timeouts;
- ongeldige accountfees, stale/future snapshots en gewijzigde financiele voorwaarden;
  geen fill bij afwijzing en geen pendingmutatie door een 503;
- aanmaakretries en ID-conflicten, raceherlezing, terminale retries zonder provider-I/O,
  foutstatussen, Decimal-strings, no-store en authenticatie in OpenAPI;
- gesigneerde read-only feeaanvragen, marktscope, fractionele eenheden en foutafhandeling.

PostgreSQL-tests volgen het bestaande TEST_DATABASE_URL-patroon met tijdelijke schema's:

- exacte signaalselectie op alle zes velden en bestaande concrete decoder;
- aanmaak, expliciete goedkeuring, een gesimuleerde fill, een positie en een cashafboeking;
- twee goedkeuringen met een barrier voor de providerfase, waarbij de echte service
  voor iedere handeling een afzonderlijke databasesessie en de bestaande locks gebruikt;
- ongewijzigd cash en geen positie voor expliciete goedkeuring, daarna de accountsamenvatting.

Geen test gebruikt een echt exchange-account. Zonder TEST_DATABASE_URL worden de
PostgreSQL-tests overgeslagen; de latere verificatie moet een lege wegwerpdatabase
gebruiken en expliciet aantonen dat deze tests niet zijn overgeslagen.

## 6. Uitvoering, bestanden en oplevering

Implementatie volgt de fasering uit scalpai-implement-task.prompt.md.
Tijdens deze fase worden geen terminalcommando's, tests, lint, typing, Docker,
migraties of Git uitgevoerd. Er worden geen geheime bestanden gelezen.

Nieuwe code: paper_trading/inputs.py, gateway.py en runtime.py, api/v1/paper.py en
market_data/providers/bitvavo/paper_inputs.py. Bestaande codewijzigingen blijven beperkt
tot configuratie, applicatiewiring, exacte signaalselectie, het specifieke
chronologie-exceptietype en een optionele transportlogger.
Tests: test_paper_api.py, test_paper_inputs.py en test_paper_api_postgres.py.
README, het configuratievoorbeeld, ROADMAP en de statusregel van TASK-017D worden bijgewerkt.

Aanbevolen afzonderlijke verificatie met Python 3.14: Ruff format --check, Ruff check,
mypy app migrations tests, gerichte pytest voor de drie nieuwe testbestanden met
TEST_DATABASE_URL, de 017B/017D-regressietests en de volledige niet-live suite.
Er is geen nieuwe migratie; een Alembic-schema-check kan in de apart geautoriseerde
wegwerpdatabaseverificatie worden meegenomen.

Stop na de volledige diff en het implementatierapport voor onafhankelijke review.
Verificatie, diffakkoord en commit blijven afzonderlijke stappen.
