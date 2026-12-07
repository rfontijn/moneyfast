# TASK-025B - Live-handelsadministratie, allocatiebewaking en fill-ledger

Status: afgerond en gecommit.

## Scope

De offline administratie voor [TASK-025](./TASK-025.md) bestaat uit strikte,
onveranderlijke domeinmodellen, pure regels en een transactionele ledger boven
acht aparte `live_`-tabellen. Revisie `0008` volgt `0007` en maakt precies één
state-rij met status `disabled`; er is geen standaardcap. Geen bestaand endpoint
verandert. Er is geen exchange, orderuitvoering, achtergrondtaak, configuratieflag
of frontend toegevoegd.

## Contract en acceptatie

- Alleen een EUR-cap met positieve waarde en alleen vooraf geïdentificeerde
  limit/FOK-entries binnen de ongebruikte, geldige goedkeuring van de operator.
  Expiratie is exclusief. Maximale kosten zijn `amount × limit_price ×
  (1 + max_taker_fee_rate)`, naar boven afgerond op EUR-centen met lokale
  Decimal-precisie. Persistente invoer past exact in `NUMERIC(38,18)`; afgeleide
  bedragen hebben onbegrensde NUMERIC-schaal, zodat producten niet worden afgerond.
- Elke mutatie lockt eerst state, daarna policy en waar nodig entry en stoporders
  en vervolgens positie/reservering. Bij concurrerende aanvragen die samen de cap
  overschrijden, mag hoogstens één reservering slagen. Vóór een terminale
  reconciliatie blijft het oorspronkelijke budget vast, minus al geboekte
  kostbasis. Een pending fee-buffer telt eenmaal. Ongeldige of onzekere totalen
  houden de reservering vast. Sluit een positie pas na afstemming en settlement;
  verkoopopbrengsten worden nooit aan de cap toegevoegd.
- Boeking vereist een bekend eigen order-ID binnen de markt en een REST-bron.
  WebSocket-fills worden niet geboekt. Identieke herhaling is een no-op,
  settlement vult alleen feegegevens aan, en afwijkende herhaling blokkeert.
  Een EUR-fee verhoogt entrykostbasis, een base-fee verlaagt netto hoeveelheid
  en een andere feevaluta opent een incident. Een snapshot met afwijkende
  hoeveelheid, restant of bekende feegegevens opent een incident.
- Een geannuleerde of verlopen FOK zonder fills geeft geen positie en geeft de
  volledige reservering vrij. Bij een terminale partiële fill blijft de
  kostbasis toegewezen; het ongebruikte deel komt vrij voor zover geen onzekerheid
  overblijft. Een partiële FOK-fill is zelf ook een incident.
- Per netto open positie is precies één open stop van gelijke resterende
  hoeveelheid vereist. Ontbrekende, dubbele of afwijkende bescherming geeft
  `needs_review` en blokkeert. De ledger kan één lokale stop registreren na
  volledige entry en settlement, maar doet geen ordercall. Onzekere indiening
  houdt de reservering vast en gaat nooit terug naar `prepared`.
- Blokkade gaat voor arming; een operator moet incidenten met een niet-lege
  reden afsluiten. Afsluiten zet de administratie nooit automatisch aan.
  Herinschakeling vereist ook geen `needs_review`-posities of held-reserveringen.
- Een nieuwere tegenstrijdige status voor dezelfde bevestigde exchangeorder zet
  `totals_pending` en houdt het budget opnieuw vast, ook na een eerder vrijgegeven
  reservering. Alleen incidenten afsluiten heft deze administratieve onzekerheid
  niet op; een consistente REST-snapshot moet de order opnieuw bevestigen.
- Ook als niet alle fills settled zijn, zijn de bekende fees een ondergrens voor
  de gerapporteerde orderfees en moet de valuta overeenkomen. Pas bij volledige
  settlement is exacte gelijkheid vereist. Elke settled fill legt de feevaluta
  vast, ook bij een fee van nul.
- Een REST-fill die afwijkt van een eerder geboekte fill (hoeveelheid, prijs,
  taker, tijd of settled fee) wijzigt de originele boeking niet. De order krijgt
  `totals_pending`, de positie wordt `needs_review` en de reservering `held`,
  ook als de positie al gesloten was. Een consistente REST-ordersnapshot moet de
  geboekte totalen opnieuw bevestigen voordat het budget vrijkomt.
- Een conflicterende fill, een nieuwe fill of een fee-settlement op een order
  waarvan de lokale status of de laatst gemelde beursstatus terminaal is, zet de
  verwerkingstijd als ondergrens voor de volgende snapshot. Een snapshot die
  eerder is waargenomen, wordt genegeerd en kan `totals_pending` dus niet
  opheffen. De tijdsgrens wordt pas na het schrijven van de fill bepaald, nog
  onder de ledgerlock, via de injecteerbare klok van `LiveTradingLedger`
  (standaard UTC-systeemtijd). Hij is nooit eerder dan de door de aanroeper
  meegegeven tijd. Een snapshot die tijdens het wachten op de lock of vóór het
  schrijven van de fill is waargenomen, bevestigt de boeking dus niet.
- `reserve_entry` en `mark_submitting` toetsen de exclusieve vervaltijd van de
  goedkeuring onder de ledgerlock met de actuele klok. Een aanroep die vóór de
  expiratie begint maar pas daarna de lock krijgt, wordt geweigerd.
- Een gemelde EUR-fee moet passen binnen de geboekte EUR-fees plus de feebuffer
  (`max_taker_fee_rate`) van nog niet settled fills. Een hogere gemelde fee geldt
  als afwijkend ordertotaal: de status wordt niet overgenomen, er komt een
  `order_totals`-incident en de reservering blijft `held`. Hetzelfde geldt voor
  een positieve gemelde fee zonder valuta of met een andere valuta dan EUR of de
  base-asset van de markt.
- `release_expired_entry(order_id, now)` geeft atomair alleen een verlopen,
  nooit ingediende `prepared`-entry vrij. De exclusieve expiratiegrens telt mee.
  Een submitting/unknown-order of een order met exchangegegevens komt nooit in
  aanmerking. Dit voert geen exchangeannulering uit.
- Een order krijgt alleen een eerste exchange-ID vanuit `submitting` of `unknown`.
  Een snapshot voor een nooit ingediende order, ook een lokaal vrijgegeven entry,
  opent een `order_conflict` en koppelt geen exchangeorder, zodat er ook geen
  fills op geboekt kunnen worden.
- Downgrade verwijdert alleen de `live_`-tabellen. Tests gebruiken synthetische
  orders en een geïsoleerd PostgreSQL-schema, nooit exchange of live account.

## Verificatie na review

Ruff format/check, mypy voor app/migrations/tests, gerichte pytest inclusief
echte gelijktijdige PostgreSQL-transacties, Alembic upgrade/downgrade op een
wegwerpdatabase en volledige pytest-suite (inclusief paper, risk, signals,
backtesting en runtime). Geen uitvoering vóór expliciete verificatieautorisatie.
