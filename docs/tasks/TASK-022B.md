# TASK-022B — Beheerpagina voor runtime-bediening

Status: afgerond.

## Configuratie en toegang

De Razor-pagina op `/admin/runtime` is standaard uitgeschakeld. Zet
`RuntimeAdmin__Enabled=true` en configureer `RuntimeAdmin__BackendToken`
uitsluitend op de frontendserver. Met Compose zijn dit respectievelijk
`RUNTIME_ADMIN_UI_ENABLED` en `ADMIN_API_TOKEN`. Zet ook `ADMIN_API_ENABLED=true`
op de backend en activeer de bestaande paper-UI (`PAPER_TRADING_UI_ENABLED=true`
in Compose).

Het beheertoken bestaat uit 43–256 URL-veilige tekens en moet verschillen van
de paper-operator- en realtime-tokens. Het token wordt niet naar de browser
gestuurd. De pagina hergebruikt het enige operatoraccount en de cookie-login
op `/paper/login`. `/admin` vereist HTTPS, stuurt `Cache-Control: no-store`
en valideert antiforgery op POST. Zonder ingeschakelde UI geeft `/admin` 404.

## Transport naar de backend

Het beheertoken gaat naar `Backend__BaseUrl`. Met ingeschakelde beheerpagina
moet die URL HTTPS gebruiken; anders weigert de frontend te starten, met een
vaste melding zonder token. Plain HTTP is alleen toegestaan naar:

- een loopbackhost (`localhost`, `127.0.0.1`, `::1`), voor lokale ontwikkeling;
- exact de host in `RuntimeAdmin__TrustedHttpBackendHost`. Dat moet één
  hostnaamlabel zonder punten zijn, met minimaal één letter, zoals een
  Compose-servicenaam. Publieke DNS-namen en IP-adressen worden zo uitgesloten.

Compose zet `RuntimeAdmin__TrustedHttpBackendHost=backend` vast, passend bij
`http://backend:8000/` op het interne Compose-netwerk. Gebruik deze uitzondering
alleen als dat netwerk geïsoleerd en vertrouwd is; gebruik in alle andere
gevallen HTTPS, zoals [TASK-022A](./TASK-022A.md) vereist.

## Bediening en foutmeldingen

De pagina toont toegestane, gewenste en actuele standen, afhankelijkheden en
de laatste wijziging in UTC. Niet-toegestane onderdelen en een onbeschikbare
gewenste stand hebben geen actieknoppen. Paper-pauze blokkeert creëren en
goedkeuren, niet bekijken of annuleren.

Een formulierwijziging stuurt één PUT met de getoonde versie en de Name-claim
van de operator als auditactor. Een ongeldige claim wordt lokaal geweigerd.
De pagina leest de standen opnieuw na de PUT. Bij een versieconflict toont ze
de actuele stand; bij een afhankelijkheidsconflict noemt ze de betrokken
onderdelen. Toegangs-, service- en validatiefouten krijgen vaste meldingen.
Een mislukte apply toont de foutcode. Bij een timeout of verbindingsfout is de
uitkomst onzeker; ververs voordat je opnieuw probeert. Er zijn geen
automatische retries.

**Refresh** doet alleen een GET. Er is geen polling of realtime-push. De pagina
is uitsluitend presentatie: [TASK-022A](./TASK-022A.md) blijft eigenaar van
validatie, afhankelijkheden, runtime-toestand en audit.
