# TASK-025F2 – Operatorscherm voor live voorstellen, posities, incidenten en noodstop

Status: geïmplementeerd; nog niet gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt op [TASK-025F1](./TASK-025F1.md) en volgt het
patroon van de paper-UI uit [TASK-019](./TASK-019.md).

De vergrendeling in de code, `LIVE_ORDER_SUBMISSION_VERIFIED`, blijft `False`. Het scherm laat
die stand altijd zien. Goedkeuren wordt pas aangeboden als de backend meldt dat indiening open
staat.

## Grenzen

Python blijft de enige autoriteit voor:

- geschiktheid, risico, de cap en alle bedragen;
- de status van voorstellen, orders, posities en incidenten.

.NET rekent niet en parseert geen decimalen. Waarden worden getoond zoals de backend ze
teruggeeft.

Buiten deze taak vallen:

- automatisch goedkeuren;
- handmatig verkopen of sluiten;
- een orderaanpassing of een tweede stop;
- het wijzigen van de cap.

Er zijn geen Python-wijzigingen, migraties of dependencies.

## Configuratie

`LiveTrading:Enabled` staat standaard op `false`. Zolang de vlag uit staat:

- worden de pagina's onder `/live` niet gemapt en geeft `/live` een 404;
- is er geen live-client;
- staat er geen navigatielink of signaalactie;
- wordt er geen enkele request gedaan.

Ingeschakeld gelden deze eisen, anders weigert de app te starten met een vaste melding waarin
het token nooit staat:

- `PaperTrading:Enabled` staat aan. Het scherm gebruikt dezelfde operatorlogin, cookie en
  `PaperOperator`-policy.
- `LiveTrading:BackendOperatorToken` is 43–256 URL-veilige tekens. Het is gelijk aan
  `LIVE_TRADING_OPERATOR_TOKEN` van de backend en verschilt van het paper-, admin- en
  eventstoken.
- De backend-URL is HTTPS. Plain HTTP mag alleen naar loopback of naar
  `LiveTrading:TrustedHttpBackendHost`, een interne hostnaam met één label (Compose: `backend`).
  De URL bevat geen userinfo, query of fragment.

Alleen de getypte `LiveTradingApiClient` hangt het token aan requests. De client volgt geen
redirects, gebruikt geen cookies en logt niet via de HttpClient-loggers. Het token komt nooit in
HTML, de browser, URL's, SignalR of logs.

Elke `/live`-response krijgt `Cache-Control: no-store`. De browser moet HTTPS gebruiken; HTTP
geeft 400.

In Compose:

- `LIVE_TRADING_UI_ENABLED` (standaard `false`);
- `LIVE_TRADING_OPERATOR_TOKEN`, hetzelfde token als voor de backend;
- `TrustedHttpBackendHost=backend`.

## Schermen

### `/live` – overzicht

- **Stand:** de status (`disabled`, `armed` of `blocked`), de blokkaderedenen en de EUR-cap.
  Een melding laat zien of orderindiening in de code open of dicht staat.
- **Noodstop:** één POST naar `/disable`. De knop staat er altijd, ook als de stand niet te lezen
  is. De tekst zegt dat de stop geen orders annuleert, niets verkoopt en de beschermende stop
  laat staan.
- **Inschakelen:** alleen zichtbaar bij `disabled`. Werkt alleen met een aangevinkte bevestiging;
  zonder vinkje gaat er geen request uit.
- **Open posities:** de hoeveelheid, kosten, beschermde hoeveelheid, stop-trigger, take-profit
  (als doel), de stoporder met zijn status en de beschermingsdeadline. `protection_overdue`
  verschijnt als alarm boven de tabel.
- **Open incidenten:** soort, beschrijving, tijd, order en fill.
  - Oplossen vraagt een reden van 1–256 tekens.
  - Alleen bij `unknown_submit` met een order is er ook **Release unknown order**. Daarvoor zijn
    een reden én een vinkje nodig dat de Bitvavo-orderhistorie en het saldo zijn gecontroleerd
    (B-08).
- **Voorstellen:** de pending voorstellen met een link naar de details.

Elk onderdeel heeft een eigen foutmelding. Als één read faalt, blijft de rest bruikbaar.

### `/live/prepare` – voorstel maken

Dit werkt zoals bij paper:

- De Signals-pagina toont **Prepare live proposal** naast de paper-link, alleen bij een actueel
  LONG-signaal.
- Er is één stabiel intent-ID per bezoek.
- Vóór het tonen en vlak vóór de POST wordt het exacte signaal opnieuw gecontroleerd.
- Er wordt alleen het ID plus de sleutel van zes velden verstuurd.
- Een onzekere create wordt eerst teruggelezen via GET op hetzelfde ID.
- Afwijzingsredenen worden alleen getoond als ze een bekende veilige code zijn.

### `/live/proposals/{id}` – details

Toont de exacte voorwaarden van het voorstel. Annuleren is een expliciete POST. Dat kan zolang het
voorstel `pending` of `expired` is, want de backend slaat een verlopen voorstel nog als pending op.

Na een goedkeuring toont de pagina de uitkomst (`?outcome=`). Alleen bekende uitkomsten worden
getoond, met uitleg, bijvoorbeeld wat `unknown` betekent.

### `/live/proposals/{id}/confirm` – goedkeuren

Bekijken verandert nooit iets. Goedkeuren is één expliciete POST zonder body. De knop verschijnt
alleen als alle vier de voorwaarden gelden:

- het voorstel is pending en niet verlopen;
- de stand is leesbaar;
- de status is `armed`;
- `submission_open` is `true`.

Bij de POST wordt dit opnieuw gecontroleerd. Als een voorwaarde niet geldt, gaat er geen request
uit.

Een onzekere uitkomst (timeout, verbinding weg of een onleesbaar antwoord):

- wordt nooit opnieuw geprobeerd;
- leidt tot een GET van het voorstel;
- toont geen goedkeurknop meer;
- verwijst de operator naar de posities en incidenten.

## Foutafhandeling

`LiveTradingApiClient` onderscheidt:

- 401, 404, 409, 422 en 503;
- een onverwachte status, een verbindingsfout, een timeout en een ongeldig antwoord.

Van een foutbody wordt alleen een bekende code gelezen. De vrije tekst van `live_refused` wordt
nooit getoond. Antwoorden worden strikt gevalideerd:

- geen onbekende velden;
- tijden expliciet in UTC;
- bekende enumwaarden;
- decimalen als tekst;
- een voorstel met hetzelfde ID.

Mutaties hebben geen automatische retry. Is de uitkomst onbekend, dan wordt de fout als
`IsUncertain` gemarkeerd.

## Tests

- `LiveTradingApiClientTests`:
  - het bearer-token en de exacte paden en query's;
  - POST's zonder body;
  - create met 201 en 200 en alleen ID plus sleutel;
  - de redenbody's en 204;
  - alleen bekende codes en veilige redenen;
  - onzekere mutaties zonder retry;
  - strikte validatie van stand en voorstel;
  - geen redirects.
- `LiveTradingWebTests`:
  - standaard uit;
  - ongeldige configuratie geeft een startfout zonder token in de melding;
  - HTTP, anoniem en een ontbrekende antiforgery worden geweigerd vóór de backend;
  - het overzicht met gesloten gate, beschermingsalarm, incidentacties en voorstellen;
  - de noodstop werkt ook bij een onleesbare stand;
  - inschakelen vraagt een bevestiging;
  - redenen en de Bitvavo-check;
  - prepare met een actueel en met een verouderd signaal;
  - geen goedkeuring zonder open gate of `armed`;
  - bekijken keurt nooit goed;
  - precies één goedkeuring en daarna de uitkomst;
  - een onzekere goedkeuring zonder tweede kans;
  - annuleren.

## Verificatie

Lokaal uitgevoerd:

- `dotnet format ScalpAI.slnx --verify-no-changes` is geslaagd;
- `dotnet build` met `--configuration Release` is geslaagd zonder waarschuwingen;
- `dotnet test`: 348 tests geslaagd.

Met de backendmodellen in Python is gecontroleerd dat decimalen als string en tijden met `Z`
worden geserialiseerd.

## Nog open vóór go-live

- De go-livevoorwaarden van [TASK-025D0](./TASK-025D0.md):
  - de schriftelijke vragen aan Bitvavo;
  - begeleide eerste trades met de minimale ordergrootte;
  - het runbook voor `PROTECTION` en de deadline-alarmen.
- Pushmeldingen bij alarmen. Het scherm toont ze nu alleen bij openen of verversen.
- Daarna een aparte, gereviewde commit die `LIVE_ORDER_SUBMISSION_VERIFIED` op `True` zet.
