# TASK-018 - Read-only signaaldashboard met realtime updates via .NET

Status: afgerond en gecommit. Implementatie, review, diffakkoord, verificatie en commit zijn
afzonderlijke fasen. TASK-013 is de inhoudelijke basis; TASK-017C is geen voorwaarde.

## Doel en grenzen
De bestaande .NET 10 Blazor Web App krijgt een `/signals`-pagina met een navigatielink,
in Interactive Server-modus. De pagina toont het actuele advies uit
`GET /api/v1/signals/latest` en vernieuwt automatisch via het .NET-realtimepad.

Buiten scope:
- handelsacties, paper-goedkeuring en accountgegevens;
- signaalhistorie en grafieken;
- nieuwe providers, databasewijzigingen en nieuwe dependencies.

De startpagina, healthchecks en de bestaande API- en hubcontracten blijven intact. De
marktdata-, scanner-, signal- en riskberekeningen blijven ongemoeid.

## REST-client en dashboard
- `BackendApiClient.GetLatestSignalsAsync` levert getypeerde DTO's voor het 013-contract.
  Dit is een fout, nooit een lege lijst:
  - ongeldige JSON;
  - ontbrekende of `null` vereiste velden;
  - een onbekende status;
  - een geschonden invariant: een signaal zonder evaluatie, een signaal voor een ander
    target, een richting anders dan `long` of een geldwaarde die geen decimale string is.

  De bekende scanner-503-codes `scanner_disabled`, `no_scan_available` en
  `last_scan_failed` blijven behouden. Elke andere 503-tekst wordt genegeerd.
- Per target toont de pagina:
  - instrument-ID, bron, timeframe en status (`signal`, `no_signal`, `not_current`);
  - de backend-redenen.

  Bij een signaal ook:
  - richting, UTC-signaaltijd, strategie en versie;
  - entryreferentie, stop-loss, take-profit en technische score;
  - indicatoren en uitleg.

  Scan-as-of en checked-at staan apart. Een technische score is geen kans; een
  referentieprijs is geen gegarandeerde uitvoerprijs.
- De Decimal-strings uit Python worden letterlijk getoond. Er is geen double of float,
  geen herberekening en geen controle op handelsgeschiktheid in .NET. Tekst gaat via
  normale Razor-escaping.
- Deze toestanden zijn herkenbaar: laden, geen targets, geen signaal, verouderde targets,
  scanner uit of nog geen run, en backendfouten.
- Na een mislukte refresh of een verloren stream blijft het vorige snapshot zichtbaar,
  maar als "laatst bekend". Een oud LONG-signaal wordt nooit verborgen achter "geen
  signaal". Een geslaagde handmatige refresh (knop **Refresh**) toont een nieuw
  geverifieerd snapshot, met een aparte melding als live updates niet beschikbaar zijn.

## Realtime: Python → .NET → browser

### Python: `/api/v1/events`
- Een read-only, versiegebonden WebSocket, opt-in via `REALTIME_EVENTS_ENABLED`
  (standaard false). Uitgeschakeld is de route niet geregistreerd.
- Authenticatie:
  - een apart server-to-server bearer secret, `REALTIME_EVENTS_TOKEN`;
  - fail closed: 43-256 URL-veilige tekens, en verschillend van het 017C-operatortoken,
    de paper-Bitvavo-credentials en het databasewachtwoord;
  - constant-time vergelijking met `secrets.compare_digest`;
  - alleen via de `Authorization`-header, nooit via de URL;
  - een ongeldige handshake wordt vóór scannerwerk geweigerd met close-code 1008.
- Berichten zijn uitsluitend `{"version":1,"type":"signals.changed"}` en
  `{"version":1,"type":"heartbeat"}`. Er gaan geen signalen, prijzen, instrumenten,
  accountdata of secrets mee, er zijn geen clientcommando's en er is geen opslag of
  replay. Een clientbericht sluit de verbinding (1008).
- Een nieuwe verbinding krijgt direct een invalidatie. Daarna controleert de server per
  verbinding om de 5 seconden de toestand via dezelfde 013-logica als REST
  (`current_latest_signals`). Er komt geen tweede scanner of providerpolling bij.
- De vingerafdruk is de JSON van het snapshot zonder `checked_at`, of de 503-code als er
  geen snapshot is. Een invalidatie volgt alleen bij een gewijzigde vingerafdruk. Dat
  dekt een nieuwe scan-ID, een gewijzigde payload, status of redenen (ook `signal` →
  `not_current` bij dezelfde scan-ID), en de overgang tussen beschikbaar en
  onbeschikbaar in beide richtingen.
- Zolang de stream in orde is, volgt elke 10 seconden een heartbeat (maximaal 15).
  Timer en taken worden opgeruimd bij disconnect en shutdown. Een onverwachte fout sluit
  met 1011 en logt alleen het fouttype.

### .NET: één consumer per frontendproces
- `BackendEventStreamService` is een hosted service met `ClientWebSocket`, opt-in via
  `BackendEvents:Enabled`. Het token (`BackendEvents:Token`, alleen uit omgeving of user
  secrets) is fail closed gevalideerd bij startup en gaat alleen in de server-side
  `Authorization`-header mee.
- ws/wss volgt uit `Backend:BaseUrl`. Een basispadprefix blijft behouden; user info,
  query en fragment vallen weg.
- Limieten:
  - framegrootte maximaal 1 KiB (instelbaar tot 16 KiB); binaire frames, te grote frames
    en ongeldige UTF-8 worden geweigerd;
  - verbindingstime-out 10 s;
  - receive-time-out maximaal 45 s zonder geldig bericht.

  Annulering wordt ondersteund. Reconnect gebeurt met exponentiële backoff van 1, 2,
  4 … seconden, begrensd op 30 s.
- Versie, type en velden worden strikt gevalideerd vóór gebruik. Een heartbeat publiceert
  niets.
- Via `IRealtimeUpdatePublisher` gaan alleen vaste, niet-gevoelige updates:
  `signals.changed`, `signals.stream.connected` en `signals.stream.disconnected`, met
  bron `backend-events`. Het hub-envelopmodel blijft ongewijzigd.
- `BackendEventStreamStatus` bewaart de actuele verbindingsstatus voor nieuwe circuits.
  Bij reconnect volgt alleen de invalidatie van het eerste geldige streambericht.

### Browser: `/signals`
- De component abonneert zich via `IRealtimeUpdateSubscriber` vóór de eerste REST-fetch.
  De browser ontvangt wijzigingen via zijn bestaande Blazor-circuit, zonder tweede
  hubverbinding en zonder directe toegang tot Python.
- `SignalsRefreshCoordinator` coalesceert de fetches: maximaal één GET tegelijk, plus één
  vervolg-GET als er tijdens die GET een invalidatie binnenkwam.
- Na een tijdelijke REST-fout volgt een begrensde retry (2, 5, 10, 20 en 30 s), alleen
  zolang de stream verbonden is. Er is geen permanente polling.
- Een fetch die vóór een streamverlies startte, geldt niet als actueel.
- Bij disposal wordt het werk geannuleerd en het abonnement verwijderd.
- De bestaande hub is niet geauthenticeerd. Daarom gaan er alleen generieke signal-events
  en connectiviteitsstatus over, nooit snapshots of details.

## Configuratie, beveiliging en scope
- Beide kanten staan standaard uit. Compose geeft `REALTIME_EVENTS_ENABLED` en
  `REALTIME_EVENTS_TOKEN` door aan de backend en, als `BackendEvents__Enabled` en
  `BackendEvents__Token`, aan de frontend.
- REST blijft werken als realtime uitstaat.
- De stream hoort binnen een interne netwerkgrens, zoals het Compose-netwerk. Buiten een
  lokale of afgeschermde verbinding is WSS (een HTTPS-backend-URL) vereist. Het token
  komt nooit in de URL, logs, de browser, foutmeldingen of voorbeeldconfiguratie.
- Single-instance: één stream per frontendproces en per backendworker een eigen
  scannerstatus. Multi-instance vereist een gedeelde eventbron en valt buiten scope.

## Acceptatie
- Python, met een fake scanner en klok:
  - de route staat standaard uit;
  - authweigering zonder scannerwerk;
  - de eerste invalidatie en een statuswissel bij dezelfde scan-ID;
  - de scanner onbeschikbaar en weer hersteld;
  - geen duplicaat bij alleen een nieuwe `checked_at`;
  - heartbeat en teardown.

  Het REST-contract van 013 blijft ongewijzigd.
- .NET:
  - het DTO/HTTP-contract voor alle statussen, met exacte geldstrings, ongeldige responses
    en 503-codes;
  - de consumer publiceert alleen bekende, niet-gevoelige events;
  - reconnect laadt opnieuw;
  - overlappende invalidaties gaan niet verloren;
  - een fout toont geen oud snapshot als actueel;
  - disposal beëindigt het werk.

## Bekende beperkingen
- Een receive-time-out wordt niet in real time getest. Daarvoor zou een nieuwe
  testdependency (FakeTimeProvider) nodig zijn.
- Een geweigerde WebSocket-handshake geeft HTTP 403 met close-code 1008, geen 401.
- De pagina toont de instrument-ID. Het 013-contract bevat geen symbool.
