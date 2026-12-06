# TASK-022A — Runtime-bediening van backendonderdelen

Status: implementatie in uitvoering. De onafhankelijke review, diffakkoord en
verificatie zijn aparte stappen.

## Doel en grenzen

Een geauthenticeerde serveroperator kan toegestane backendonderdelen runtime
aan- en uitzetten zonder herstart. Python beheert de desired- en actual-status,
afhankelijkheden en applicatielifecycle. De Blazor-bedieningspagina is TASK-022B.
Realtime-events, marktselectie, limieten, policy, tokens en credentials blijven
uitsluitend via configuratie ingesteld. Er komt geen live orderuitvoering.

## De twee lagen

- **Allowed** komt van de bestaande `*_ENABLED`-omgevingsvlaggen. Die blijven
  de harde bovengrens en hun bestaande configuratievalidatie blijft gelden.
  Een niet-toegestaan onderdeel wordt niet gestart en kan niet via de beheer-API
  worden aangezet.
- **Desired** is de gewenste runtime-stand, opgeslagen in
  `runtime_component_settings`. Zonder opgeslagen rij is desired gelijk aan
  allowed. Elke wijziging met een veranderde stand verhoogt de versie en schrijft
  in dezelfde transactie een rij naar `runtime_component_changes`.
- **Actual** is de processtatus (`disabled`, `starting`, `running`, `stopping`,
  `stopped` of `failed`). Apply-fouten zetten actual op `failed`, zonder exception-
  tekst of secrets in API-responses. Desired blijft staan; er is geen automatische
  retry. Een nieuwe PUT met dezelfde stand probeert opnieuw.

De runtimecontroller serialiseert wijzigingen met één `asyncio.Lock`. Starts
volgen de volgorde candle-aggregatie, provider, scanner, signaalpersistentie;
stoppen gebeurt in omgekeerde volgorde. Alleen één backendproces/replica wordt
ondersteund. Meerdere replicas of workers delen hun actual-status niet.

## Bedienbare onderdelen en afhankelijkheden

| Component-ID | Allowed-configuratie | Vereist |
| --- | --- | --- |
| `market_data_stream` | `BITVAVO_ENABLED` | — |
| `candle_aggregation` | `CANDLE_AGGREGATION_ENABLED` | `market_data_stream` |
| `market_scanner` | `MARKET_SCANNER_ENABLED` | `candle_aggregation` |
| `signal_persistence` | `SIGNAL_PERSISTENCE_ENABLED` | `market_scanner` |
| `paper_trading` | `PAPER_TRADING_API_ENABLED` | — |

Er is geen cascade. Aanzetten met een niet-actieve of niet-toegestane prerequisite
geeft 409 `prerequisite_disabled` met de missende IDs. Uitzetten terwijl een
dependent desired-aan staat geeft 409 `dependents_enabled`. Een onderdeel dat
door env niet is toegestaan geeft 409 `component_not_allowed`.

## Beheer-API

De router staat alleen geregistreerd als `ADMIN_API_ENABLED=true`. Alle routes
vereisen `Authorization: Bearer ...`; ontbrekende of onjuiste tokens geven 401.
Alle responses, ook fouten, hebben `Cache-Control: no-store`.

### `GET /api/v1/admin/runtime`

Geeft `desired_state_available` plus een lijst `components`. Elk component bevat:
`id`, `allowed`, `desired`, `actual`, `requires`, `required_by`, `version`,
`updated_at` (UTC of null als er nog geen opgeslagen wijziging is), `updated_by`
(null zolang er nog geen wijziging is) en `error_code`. Als de desired-state-
database niet leesbaar is, retourneert de route `desired_state_available=false`;
PUT geeft dan 503 `desired_state_unavailable`.

### `PUT /api/v1/admin/runtime/components/{component_id}`

De body is strikt en accepteert uitsluitend:

```json
{"enabled": true, "expected_version": 0, "actor": "operator@example"}
```

`expected_version` is minimaal 0; `actor` is 1-64 tekens en beperkt tot
`[A-Za-z0-9_.@-]`. De statuscodes zijn:

| Status | Foutcode / betekenis |
| --- | --- |
| 200 | Nieuwe actuele componentstatus; `actual=failed` bevat een vaste `error_code` |
| 404 | `unknown_component` |
| 409 | `version_conflict` (met huidige componentstatus), `prerequisite_disabled`, `dependents_enabled` of `component_not_allowed` |
| 503 | `desired_state_unavailable` |
| 422 | Ongeldige body, inclusief extra velden |

Een herhaalde PUT met dezelfde gewenste stand verhoogt de versie niet. Als actual
`failed` is, voert dezelfde PUT opnieuw een apply-poging uit. Updates worden
optimistic-concurrency-gecontroleerd met de verwachte versie. De audit actor is
geen geauthenticeerde eindgebruikersidentiteit; de API is server-to-server en
vereist een vertrouwde netwerkgrens en TLS buiten een geïsoleerde omgeving.

## Paper-pauze

Paper uitschakelen pauzeert `POST /api/v1/paper/proposals` en
`POST /api/v1/paper/proposals/{proposal_id}/approve` met 409
`paper_trading_paused`. GET-routes en `POST .../cancel` blijven werken, omdat
annuleren risico verlaagt. De controle gebeurt aan het begin van de request,
na bestaande operator-authenticatie. Een reeds lopende request wordt niet
afgebroken. Een pauze introduceert geen route buiten de bestaande risk engine.

## Opstarten en herstarten

Bij startup wordt desired uit PostgreSQL geladen. Ontbrekende rijen betekenen
desired=allowed, zodat bestaande installaties hun eerdere env-gedreven gedrag
behouden. Bij een onleesbare database logt de applicatie
`runtime.desired_state_unavailable`, start geen bedienbaar onderdeel en blijft
de API-proces zelf wel beschikbaar. Bij ontbrekende prerequisites blijft desired
ongewijzigd en wordt actual `failed` met `prerequisite_disabled`.

Aggregatie kan apart van provider(s) starten en runtime-pauzeren. Een runtime-pauze
verwerkt reeds waargenomen input, flushes gefinaliseerde candles en markeert een
observatiegat tot de volgende start, ook bij een korte pauze. Candles die het gat
overlappen worden incompleet; open candles worden niet als gefinaliseerd opgeslagen.
Bij normale proces-shutdown worden alleen aantoonbaar gedekte, verstreken intervallen
gefinaliseerd en daarna geflusht.
Scanner en signal recorder gebruiken hun env-vlag voor allowed; runtimecontrole
gebeurt via hun idempotente start/stop.

## Configuratie

- `ADMIN_API_ENABLED=false` standaard.
- `ADMIN_API_TOKEN` is verplicht bij inschakelen; 43-256 URL-veilige tekens.
  Het token moet verschillen van paper-operator- en realtime-tokens en de
  Bitvavo-credentials. Foutmeldingen tonen nooit tokenwaarden.
- Configureer het token uitsluitend in een secret store of serveromgeving.
  Sla geen secret op in PostgreSQL of repositorybestanden.

## Verificatievoorstel

Na onafhankelijke review en expliciet diffakkoord: Ruff format-check, Ruff lint,
`mypy app migrations tests`, gerichte controller/API/lifecycle-tests, de
PostgreSQL-integratietest met een wegwerpdatabase en `TEST_DATABASE_URL`, gevolgd
door de volledige pytest-suite. Geen test gebruikt een live exchange-account of
netwerk.
