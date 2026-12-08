# TASK-025 - Live uitvoering met expliciete goedkeuring

Status: ontwerp vastgesteld; uitvoering via 025B–025F2, D0 afgerond: GO voor de bouw van 025D1/025D2, live pas na 025E.

## Besluiten

- Paper blijft standaard; live is standaard uit. Elke live entry vereist expliciete,
  tijdgebonden goedkeuring van de operator. Een RiskAssessment is advies, geen
  orderautorisatie. Het LLM stuurt geen orders aan.
- ScalpAI gebruikt het Bitvavo-hoofdaccount, maar rekent uitsluitend met eigen
  orders waarvan de clientorderidentiteit en operator bekend zijn. Bestaande
  externe orders, posities en saldi worden niet aan ScalpAI toegewezen.
- Risk Management bewaakt een vaste totale EUR-cap, bijvoorbeeld EUR 100. De
  boekwaarde van open posities en niet-omgezette reserveringen tellen mee,
  inclusief kostenbuffer. Posities in onderzoek tellen ook mee. Winst en
  koersstijging vergroten de cap niet.
- **Optie A:** koop uitsluitend met een limit-order met `FOK`. Na volledige fill
  komt er precies één stop-lossverkooporder voor de volledige netto positie,
  zonder `codGroupId`. Take-profit is alleen een doel en melding. Een stop
  garandeert geen uitvoeringsprijs.
- Onzekere submit, ontbrekende of afwijkende bescherming of inconsistente
  administratie geeft een incident en blokkeert nieuwe entries. Niet automatisch
  opnieuw indienen, verkopen of een tweede stop plaatsen. De administratie blijft
  beschikbaar voor handmatige beoordeling.

## Reconciliatie

Een exchangeorder is uniek per `(market, order_id)`. Clientorder-ID's zijn
vooraf gemaakte UUID's en worden lokaal nooit hergebruikt, ook al garandeert
Bitvavo de uniciteit alleen onder open orders. `canceled` en `expired` kunnen
fills hebben. Boek REST-fills op `(market, order_id, fill_id)`. Zolang een fill
niet settled is, wordt de hoeveelheid wel geboekt en blijft de fee gebufferd.
Settlement vult alleen de fee aan. Vergelijk fills, restant en bekende fees
met de ordertotalen. Een afwijking wordt nooit met een geschatte fill gedicht.

Voor 025C: gebruik alleen-lezen orderdetail, orderlijsten en trade history.
Knip historische aanvragen op in vensters van maximaal 24 uur en loop per
venster alle pagina's af; dedupliceer grenzen met de REST-fillidentiteit. Leg
voor ingebruikname de cursor-, sorteer- en grenssemantiek van het werkelijke
contract vast. Een accountstream triggert alleen een REST-hercontrole. Gelijkheid
van WebSocket-fill-ID en REST-fill-ID is niet bevestigd. Verifieer ook de
stop-triggerreferentie, de feitelijke feevaluta's, FOK-randgevallen en terugzoek-
gedrag na een onzekere submit vóórdat er een exchangeadapter orders mag sturen.

## Subtaken

| Taak | Scope | Afhankelijk van |
|---|---|---|
| [025B](./TASK-025B.md) | Puur domein, live-ledger, cap en incidenten; geen exchange | 016, 017 |
| [025C1](./TASK-025C1.md) | Alleen-lezen reconciliatie van eigen orders via Bitvavo Get order | 025B |
| [025C2](./TASK-025C2.md) | Get orders en trade history: 24-uursvensters, paginering, controle en opsporing van onbekende eigen orders | 025C1 |
| [025C3](./TASK-025C3.md) | Accountstream als trigger voor REST-hercontrole | 025C1 |
| [025D0](./TASK-025D0.md) | Go/no-go-besluit, bewijs-/blockermatrix en besluiten B-01–B-14; geen orderuitvoering | 025B, 025C1, 025C2, 025C3 |
| [025D1](./TASK-025D1.md) | Offline orkestratie, statusmachine en ledgeraanvullingen met fake exchange | 025D0 |
| [025D2](./TASK-025D2.md) | Beperkte Bitvavo-schrijfadapter en contracttests; standaard uit | 025D1 |
| [025E1](./TASK-025E1.md) | Live-API, voorstel en expliciete goedkeuring, inschakelen, noodstop en handmatige vrijgave | 025D2 |
| [025E2](./TASK-025E2.md) | Live-worker: startup-recovery, reconciliatie en de ene stop na de fill | 025E1 |
| [025F1](./TASK-025F1.md) | Alleen-lezen operatoroverzichten: voorstellen en posities met stop en deadline | 025E2 |
| [025F2](./TASK-025F2.md) | Operatorscherm voor voorstellen, posities, incidenten en noodstop | 025F1, 019 |
