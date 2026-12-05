# TASK-017A - Pure paper-voorstellen en gesimuleerde entry

Status: afgerond en gecommit. Implementatie, review, diffakkoord, verificatie en commit zijn
afzonderlijke fasen. TASK-017 als geheel is afgerond en gecommit.

## Doel en grenzen
Een pure, deterministische domeinkern voor een LONG crypto-spot paper-voorstel, annulering
en een gesimuleerde BUY-entry na expliciete goedkeuring. Alle ID's, snapshots en tijden
worden aangeleverd. Er is geen klok, I/O, API, scannerkoppeling, database, portefeuillebeheer
of echte order. De bestaande signal-, market- en risk-contracten blijven ongewijzigd.

De uitvoering is altijd paper. Er is geen optie om live uitvoering aan te zetten.
De uitkomst is een simulatie onder aangeleverde aannames, geen bewijs van liquiditeit,
een uitvoerbare marktprijs, echte uitvoering of gebruikersautorisatie.

## Fasering van TASK-017
- 017A: deze domeinkern en uitsluitend offline unit-tests.
- 017B: afzonderlijk te ontwerpen persistente paper-portefeuille en posities, met
  transacties, saldo-/risicobudgetbewaking, gelijktijdigheid en idempotentie.
- 017C: afzonderlijk te ontwerpen betrouwbare databronnen en beveiligde backend-API voor
  voorstellen en goedkeuring. De frontendgoedkeuring volgt in TASK-019.

Geen API mag deze kern als zelfstandige autorisatie- of replaybescherming gebruiken.
Een positief risk-resultaat reserveert geen saldo, exposure, positieslot of risicobudget.

## Bestanden
- `backend/app/paper_trading/models.py`: frozen, strict modellen op basis van DomainModel.
- `backend/app/paper_trading/engine.py`: pure voorstel- en toestandsovergangen.
- `backend/app/paper_trading/calculations.py`: exacte entrybedragen voor simulatie en validatie.
- `backend/app/paper_trading/__init__.py`: publieke modellen en functies.
- `backend/tests/test_paper_trading.py`: synthetische, offline unit-tests.
- Dit taakdocument, README, ROADMAP en de statuscorrectie voor TASK-016.

## Modellen
`PaperTradingPolicy` vereist twee positieve, strikte gehele aantallen seconden, zonder
defaults: `max_signal_age_seconds` en `max_proposal_age_seconds`.

`PaperProposal` bewaart de caller-ID, toestand, policy, RiskLimits, volledige oorspronkelijke
RiskAssessmentInput, eligible RiskAssessment en aanmaak-/wijzigingstijd. Een goedkeuringspoging
bewaart daarnaast de nieuwe RiskAssessmentInput. Er is uitsluitend bij filled een fill;
uitsluitend rejected heeft niet-lege reasons. Validatie dwingt deze toestandsvormen af.

`SimulatedFill` bevat paper-mode, BUY-side, voorstel-/instrumentidentiteit, source,
quotevaluta, fill-tijd, quantity, prijs, takerfee-fractie, notional, fee en totale kosten.
De bedragen zijn quotevalutabedragen en worden exact onderling gevalideerd. Decimalvelden
weigeren floats, NaN en oneindig. UTC-typen normaliseren aware tijden; naive tijden falen.

## Voorstel
`create_proposal(proposal_id, data, limits, policy) -> PaperProposalResult`:
1. Voer zelf `RiskEngine(limits).assess(data)` uit. Een caller kan geen losse assessment
   als bewijs aan de functie meegeven. Contractmismatches propageren als ValueError.
2. Bij rejected: geef geen voorstel, maar de oorspronkelijke risk-reasons terug.
3. Controleer de signaalleeftijd ten opzichte van data.evaluated_at.
4. Rond stop en target af met round_price(..., DOWN) en vereis
   `afgeronde stop < actuele bid < afgeronde target`.
5. Maak uitsluitend een pending voorstel zonder fill of reasons. created_at en updated_at
   zijn gelijk aan de aangeleverde evaluatietijd.

Leeftijden gebruiken exacte microseconden, zonder total_seconds() of floats. Een leeftijd
gelijk aan de limiet is toegestaan; groter wordt afgewezen. De risk-engine weigert
toekomstige signaal-, quote-, rules- en fee-tijden en bewaakt markt-/snapshotgeschiktheid.

## Expliciete goedkeuring
`approve_proposal(proposal, proposal_id, data) -> PaperProposal`:
1. Vereis de juiste ID, pending toestand en evaluatietijd niet voor de aanmaaktijd.
2. Vereis hetzelfde volledige signaal en instrument. Deze contractmismatches geven
   ValueError, geen fill of nieuwe toestand. De RiskLimits en policy komen uitsluitend
   uit het opgeslagen voorstel, niet uit vervangende goedkeuringsparameters.
3. Weiger een voorstel ouder dan max_proposal_age_seconds.
4. Voer opnieuw de risk-beoordeling, signaalleeftijd en bid-/niveaucontroles uit op de
   nieuw aangeleverde snapshots. Een timestamp alleen bewijst hun actualiteit niet.
5. Vergelijk de volledige risk-assessment, account-takerfee/-herkomst en de vier
   prijs-/hoeveelheidsstappen en minima met de oorspronkelijke voorwaarden.
   Vernieuwde waarnemingstijden zijn geen gewijzigde financiele voorwaarden; makerfees
   worden niet gebruikt. Een verandering die de risk-uitkomst afwijst bewaart die reason;
   een nog eligible maar gewijzigd voorstel krijgt financial_terms_changed.
6. Bij verlopen, afgewezen of gewijzigde voorwaarden: retourneer een terminale rejected
   toestand, met reasons en de goedkeuringsinput, zonder fill. Een nieuw voorstel is nodig.
7. Bij ongewijzigde geschikte voorwaarden: simuleer een BUY met de quantity en geschatte
   entry-fill uit de nieuwe risk-beoordeling en retourneer een filled toestand.

De kosten worden exact berekend:
- notional = quantity * estimated_entry_fill;
- fee = notional * account_taker_fee_rate;
- total_cost = notional + fee.

De entry-fill omvat de door de risk-engine gemodelleerde prijsstapafronding en slippage.
Entryfees worden eenmaal aan de notional toegevoegd; exitfees zitten alleen in de
risk-schatting en worden niet als entrykosten geboekt. Een gesimuleerde fillprijs is geen
orderlimiet en hoeft door de slippageberekening geen veelvoud van de prijsstap te zijn.

Beide rekenpaden gebruiken een eigen lokale Decimal-context met 512 significante cijfers,
ROUND_HALF_EVEN, Emax/Emin 999999/-999999 en traps voor Inexact, InvalidOperation,
DivisionByZero, Overflow en Underflow. Niet-exacte of niet-representeerbare bedragen worden
geweigerd, nooit stil afgerond. De globale context/flags worden niet veranderd.

## Annulering en terminale toestanden
`cancel_proposal(proposal, proposal_id, cancelled_at)` vereist de juiste ID, pending en een
aware tijd niet voor de aanmaaktijd, en geeft cancelled zonder fill terug. Cancelled, filled
en rejected kunnen via de geretourneerde toestand niet opnieuw worden goedgekeurd of
geannuleerd. Een annulering is geen uitvoerings- of portefeuilleactie.

De functies veranderen de aangeleverde objecten niet. Dit betekent ook dat een oude
pending kopie opnieuw kan worden aangeboden: in 017A bestaat geen globale uniciteit,
authenticatie, persistente versiecontrole of atomaire bescherming tegen dubbele uitvoering.
De caller-ID en het aanroepen van approve_proposal bewijzen geen gebruikersidentiteit.

## Fouten en reason-codes
- Risk-reasons worden ongewijzigd doorgegeven, inclusief ontbrekende accountfees,
  rules, quotes, stale/future data en overschreden limieten.
- `data_stale:signal`: signaal ouder dan de afzonderlijke paper-policy toestaat.
- `data_stale:proposal`: voorstel ouder dan de paper-policy toestaat.
- `price_levels_not_around_bid`: afgeronde stop/target omsluiten de bid niet strikt.
- `financial_terms_changed`: de opnieuw geschikte voorwaarden zijn niet identiek.
- `step_rounding_not_supported` / `arithmetic_not_supported`: ondersteunde
  helper-/Decimal-fout zonder fill.

Verkeerde ID, niet-pending, teruglopende transittijd of vervanging van signaal/instrument
geeft ValueError. Ongeldige modellen of naive tijden geven ValidationError. Onverwachte
fouten propageren; er is geen broad catch of positieve fallback.

## Acceptatie en aanbevolen verificatie
Offline tests met vaste UTC-tijden en Decimal-waarden dekken:
- Alleen expliciete goedkeuring maakt een fill; exacte quantity, notional, fee en kosten,
  ook met spread/slippage en een bekende nulfee.
- Risk wordt bij voorstel en goedkeuring uitgevoerd; afwijzingen hebben geen fill.
- Gewijzigde prijs, hoeveelheid, fees of rules vereisen een nieuw voorstel.
- Signaal-/voorstelleeftijd, exacte grenzen, future/stale snapshots en stop rond bid.
- Annulering, verkeerde ID, teruglopende tijden en hergebruik van terminale toestanden.
- Strict/frozen modellen, consistente fillbedragen, onafhankelijke Decimal-context,
  onexacte rekenfouten en onverwachte fouten.

De aanbevolen afzonderlijke verificatie is Ruff format --check, Ruff check, mypy,
gerichte pytest voor test_paper_trading.py en regressietests. Voer niets uit tijdens
implementatie; verificatie vereist afgeronde review, diffakkoord en exacte autorisatie.

## Beperkingen
De caller blijft verantwoordelijk voor betrouwbare markt-, fee- en portfoliogegevens.
Alleen bekende account-origin takerfees zijn toegestaan. De Bitvavo-regelintegratie haalt
die niet op; een gepubliceerde, geschatte of ontbrekende fee wordt niet als accountfee
gepresenteerd. Synthetische tests zijn geen bewijs van echte accountgegevens.

Geen saldo-/portefeuillewijziging, reservering, closing, automatische stop/target,
PnL, position management, database of API. Er worden geen dependencies toegevoegd.
