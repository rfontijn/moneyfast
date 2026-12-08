# TASK-025F1 – Alleen-lezen operatoroverzichten voor live voorstellen en posities

Status: geïmplementeerd; nog niet gecommit.

Onderdeel van [TASK-025](./TASK-025.md). Bouwt op [TASK-025E2](./TASK-025E2.md).

025F is opgesplitst. De live-API van [TASK-025E1](./TASK-025E1.md) kon een voorstel alleen per ID
lezen en had geen positieoverzicht. Het operatorscherm (025F2) heeft beide nodig. Daarom komen
eerst twee leesroutes in de backend (F1). Daarna volgt het .NET-scherm (F2).

De vergrendeling in de code, `LIVE_ORDER_SUBMISSION_VERIFIED`, blijft `False`.

## Gedrag

Beide routes vallen onder `/api/v1/live`. Ze gebruiken het aparte live-operatortoken, geven
`Cache-Control: no-store` mee en zijn alleen-lezen:

- geen exchangeaanroep;
- geen ledgerwijziging;
- geen orderindiening.

### `GET /api/v1/live/proposals?pending_only=true|false`

Geeft de nieuwste voorstellen eerst, in dezelfde `ProposalView` als `GET /proposals/{id}`.

- Met `pending_only=true` (standaard) komen alleen voorstellen met de status `pending` terug.
  Een pending voorstel dat over de vervaltijd is, krijgt de afgeleide status `expired`.
- Met `false` komen ook goedgekeurde en geannuleerde voorstellen terug.
- Er komen hoogstens 100 voorstellen terug (`OVERVIEW_LIMIT`).

### `GET /api/v1/live/positions?open_only=true|false`

Geeft de nieuwste posities eerst, per entry:

- `entry_id`, `market` en de positiestatus (`open`, `needs_review` of `closed`);
- `net_base`, `cost_quote` en `protected_base`;
- de entrystatus en de exchangestatus van de entry;
- `opened_at` en `approved_at`;
- `stop_trigger` en `take_profit` uit de goedkeuring. Take-profit is alleen een doel; er staat
  geen order voor;
- `protection_deadline`;
- `stop`: de ene protective stop met order-ID, status, exchangestatus, hoeveelheid en
  triggerprijs, of `null`;
- `protection_overdue`.

`protection_overdue` is `true` als aan alle drie de voorwaarden is voldaan:

- de positie is niet gesloten en `net_base > 0`;
- er is nooit een stop geweest;
- de server-tijd heeft de deadline bereikt, of de deadline ontbreekt.

Een ontbrekende deadline telt fail-closed als te laat. Dit is dezelfde situatie waarin de worker
van 025E2 zijn alarm logt. Het scherm kan de vlag nu tonen.

Met `open_only=true` (standaard) komen gesloten posities niet mee. Er komen hoogstens 100
posities terug.

## Implementatie

- `models.PositionOverview` bevat de entry, de positie, de goedkeuring en de stop. De unieke
  index op de stop per entry (B-14) garandeert dat er hoogstens één stop is.
- `LiveRepository.position_rows` maakt één query met outer joins naar de goedkeuring en de stop.
  `LiveRepository.proposals` levert de voorstellen.
- Nieuwe leesmethoden in de ledger:
  - `LiveTradingLedger.proposals(pending_only, limit)`;
  - `LiveTradingLedger.positions(open_only, limit)`.
- Nieuwe gatewaymethoden met een vaste limiet van 100:
  - `LiveGateway.proposals(pending_only)`;
  - `LiveGateway.positions(open_only)`.
- De `OperatorLedger`-protocol is uitgebreid met beide leesmethoden.
- In `api/v1/live.py`: `PositionView` en `StopView`. `protection_overdue` wordt afgeleid met
  `gateway.now()`.

Er zijn geen migratie, nieuwe instellingen of nieuwe dependencies nodig.

## Tests

- `tests/test_live_operator.py`:
  - beide routes vereisen het live-token;
  - het voorstellenoverzicht: nieuwste eerst, het `pending_only`-filter, de afgeleide `expired` en
    de limiet;
  - het positieoverzicht: de stopgegevens, `protection_overdue` net vóór en op de deadline, een
    ontbrekende goedkeuring telt fail-closed als te laat, en het `open_only`-filter wordt
    doorgegeven;
  - er wordt nooit een order ingediend.
- `tests/test_live_operator_ledger.py` (PostgreSQL, alleen met `TEST_DATABASE_URL`):
  - voorstellen: nieuwste eerst, het filter en de limiet;
  - een positie zonder stop, daarna met de ene stop, en na het sluiten alleen nog bij
    `open_only=false`.

## Verificatie

Uitgevoerd met Python 3.14 in `backend/.venv`:

- `ruff format --check .`, `ruff check .` en `mypy app migrations tests` zijn geslaagd;
- `pytest`: 1903 geslaagd en 168 overgeslagen.

De PostgreSQL-tests worden lokaal overgeslagen zonder `TEST_DATABASE_URL` en draaien in CI.

## Volgende stap

025F2: het .NET-operatorscherm, naar het patroon van [TASK-019](./TASK-019.md):

- standaard uit;
- een apart servertoken dat nooit naar de browser gaat;
- `submission_open` en de blokkaderedenen altijd zichtbaar;
- expliciete POST's met antiforgery voor goedkeuren, annuleren, inschakelen, noodstop,
  incidentoplossing en handmatige vrijgave.
