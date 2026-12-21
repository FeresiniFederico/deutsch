-- Migration 0023_b2_context
-- B2 common word list: context_levels B2 still held the
-- 'TBD: word list to be authored.' placeholder (30 chars,
-- version 1), so /context for a B2 user showed no words and
-- get_context silently fell back to the built-in list.
-- Seed the authored B2 list (240 entries, German = Italian,
-- disjoint from the A1/A2/B1 keys: levels are increments).
-- Only a missing/empty/placeholder B2 row is written, so
-- re-applying never overwrites a list edited in the DB
-- (the live row was already sanitized to this same list on
-- 2026-12-21, version 2). C1/C2 placeholders are untouched.
-- Idempotent; apply as ADMIN. Deploying ahead is safe: the
-- placeholder keeps reading as the built-in fallback until
-- this migration is applied.
DECLARE
  v_list CLOB := 'B2
die Herausforderung, -en = la sfida
die Auswirkung, -en = l''effetto, la conseguenza
die Entscheidung treffen = prendere una decisione
die Verantwortung übernehmen = assumersi la responsabilità
die Kenntnis, -se = la conoscenza
die Leistung, -en = la prestazione, il rendimento
die Anforderung, -en = il requisito, l''esigenza
der Arbeitgeber, - = il datore di lavoro
die Zuständigkeit, -en = la competenza, la responsabilità
die Zusammenarbeit = la collaborazione
die Überstunden (Plural) = gli straordinari
die Ausbildung, -en = la formazione professionale
das Studium = gli studi universitari
die Prüfung bestehen = superare l''esame
durchfallen (separabile, ist durchgefallen) = essere bocciato
sich bewerben um (+ Akkusativ) = candidarsi per
die Vereinbarung, -en = l''accordo
die Versicherung, -en = l''assicurazione
der Beitrag, Beiträge = il contributo, la quota
das Einkommen = il reddito
die Ausgabe, -n = la spesa
die Einnahme, -n = l''entrata, il ricavo
die Gebühr, -en = la tassa, il diritto
die Ermässigung, -en = lo sconto, la riduzione
der Mieter, - = l''inquilino
der Vermieter, - = il locatore, il proprietario
die Nebenkosten (Plural) = le spese accessorie
die Behörde, -n = l''autorità, l''ente pubblico
der Antrag, Anträge = la domanda, la richiesta ufficiale
die Genehmigung, -en = l''autorizzazione, il permesso
die Staatsangehörigkeit, -en = la cittadinanza
die Wahl, -en = l''elezione
die Partei, -en = il partito
das Gesetz, -e = la legge
der Vorschlag, Vorschläge = la proposta
die Massnahme, -n = la misura, il provvedimento
die Verschmutzung = l''inquinamento
der Anschluss, Anschlüsse = la coincidenza (treno)
die Baustelle, -n = il cantiere
die Umleitung, -en = la deviazione
die Geschwindigkeit, -en = la velocità
die Gesundheit = la salute
die Beschwerde, -en = il disturbo, il reclamo
der Schmerz, -en = il dolore
die Operation, -en = l''operazione
die Erholung = il riposo, la ripresa
die Ernährung = l''alimentazione
der Streit, -e = la lite, la discussione
sich streiten = litigare
die Meinung äussern = esprimere l''opinione
die Begründung, -en = la motivazione, la giustificazione
begründen = motivare, giustificare
der Beweis, -e = la prova
die Behauptung, -en = l''affermazione
die Vermutung, -en = la supposizione
die Sicherheit = la sicurezza
die Gefahr, -en = il pericolo
das Risiko, Risiken = il rischio
der Vorteil überwiegt = il vantaggio prevale
hingegen = invece, al contrario
dennoch = tuttavia, nonostante ciò
folglich = di conseguenza
infolgedessen = di conseguenza
aus diesem Grund = per questo motivo
anschliessend = successivamente, in seguito
inzwischen = nel frattempo
mittlerweile = nel frattempo, ormai
sowohl ... als auch = sia ... sia
weder ... noch = né ... né
je ... desto = quanto più ... tanto più
umso besser = tanto meglio
sobald = non appena
falls = nel caso in cui, se
sofern = purché, a condizione che
sodass = cosicché, in modo tale che
anstatt ... zu = invece di (fare qualcosa)
das hängt davon ab = dipende da questo
sich handeln um (+ Akkusativ) = trattarsi di
sich entscheiden für (+ Akkusativ) = decidere per, scegliere
sich entscheiden gegen (+ Akkusativ) = decidere contro
abhängen von (+ Dativ) = dipendere da
teilnehmen an (+ Dativ) = partecipare a
leiden unter (+ Dativ) = soffrire di, per
sich vorbereiten auf (+ Akkusativ) = prepararsi a
sich konzentrieren auf (+ Akkusativ) = concentrarsi su
die Aufmerksamkeit, -en = l''attenzione
die Zuverlässigkeit = l''affidabilità
die Selbstständigkeit = l''autonomia, il lavoro indipendente
die Bereitschaft = la disponibilità, la prontezza
die Fähigkeit besitzen = possedere la capacità
die Kenntnisse vertiefen = approfondire le conoscenze
einen Eindruck machen = fare un''impressione
in Frage kommen = essere preso in considerazione
in der Lage sein = essere in grado di
im Stande sein = essere in grado di
es gelingt mir = ci riesco
es misslingt mir = non ci riesco
gelingen (ist gelungen) = riuscire
bewältigen = superare, gestire
überwinden (hat überwunden) = superare, vincere
ermöglichen = rendere possibile
erleichtern = facilitare, alleggerire
erschweren = rendere più difficile
verschlechtern = peggiorare
erhöhen = aumentare, alzare
senken = abbassare, ridurre
sinken (ist gesunken) = scendere, diminuire
zunehmen (separabile, hat zugenommen) = aumentare
abnehmen (separabile, hat abgenommen) = diminuire; dimagrire
die Abnahme, -n = la diminuzione
der Durchschnitt, -e = la media
durchschnittlich = in media, medio
die Minderheit, -en = la minoranza
die Anzahl, -en = il numero, la quantità
der Anteil, -e = la quota, la parte
der Prozentsatz, Prozentsätze = la percentuale
die Umfrage, -n = il sondaggio
das Ergebnis, -se = il risultato
die Auswertung, -en = l''analisi, la valutazione dei dati
die Darstellung, -en = la rappresentazione, l''esposizione
zusammenfassen (separabile) = riassumere
die Schlagzeile, -n = il titolo di giornale
die Quelle, -n = la fonte
die Anzeige, -n = l''annuncio, l''inserzione
der Kunde, -n = il cliente
das Angebot, -e = l''offerta
der Wettbewerb, -e = la concorrenza, la competizione
die Wirtschaft = l''economia
die Gründung, -en = la fondazione
gründen = fondare
die Übernahme, -n = l''acquisizione, la rilevazione
der Verlust, -e = la perdita
die Insolvenz, -en = l''insolvenza, il fallimento
die Schulden (Plural) = i debiti
die Anlage, -n = l''investimento; l''impianto
investieren in (+ Akkusativ) = investire in
die Ersparnisse (Plural) = i risparmi
der Verbrauch = il consumo
verbrauchen = consumare
die Versorgung = l''approvvigionamento, l''assistenza
der Abfall trennen = separare i rifiuti
das Recycling = il riciclaggio
die erneuerbare Energie = l''energia rinnovabile
der Stromverbrauch = il consumo di elettricità
die Isolierung, -en = l''isolamento
die Einrichtung, -en = l''arredamento; l''istituzione
die Ausstattung, -en = l''attrezzatura, la dotazione
die Umgebung, -en = l''ambiente circostante, i dintorni
der Stadtteil, -e = il quartiere
die Vorstadt, Vorstädte = la periferia
die Innenstadt, Innenstädte = il centro città
die Kreuzung, -en = l''incrocio
die Ampel, -n = il semaforo
der Zebrastreifen, - = le strisce pedonali
das Abonnement, -s = l''abbonamento
die Ermässigungskarte, -n = la carta sconto
sich anmelden bei (+ Dativ) = registrarsi presso
die Frist einhalten = rispettare la scadenza
die Frist verlängern = prorogare la scadenza
der Termin vereinbaren = fissare un appuntamento
den Termin verschieben = spostare l''appuntamento
den Termin absagen = annullare l''appuntamento
die Absage, -n = la disdetta, il rifiuto
die Zusage, -n = l''accettazione, la promessa
zusagen (separabile) = promettere, accettare
die Einladung ablehnen = rifiutare l''invito
ablehnen (separabile) = rifiutare
annehmen (separabile, hat angenommen) = accettare; supporre
die Ablehnung, -en = il rifiuto
der Einwand, Einwände = l''obiezione
einwenden (separabile, hat eingewendet) = obiettare
zustimmen (+ Dativ, separabile) = essere d''accordo con
widersprechen (+ Dativ, hat widersprochen) = contraddire
die Übereinstimmung, -en = l''accordo, la concordanza
übereinstimmen mit (+ Dativ, separabile) = coincidere con
die Abweichung, -en = la deviazione, la differenza
die Ähnlichkeit, -en = la somiglianza
ähnlich = simile
der Unterschied, -e = la differenza
die Eigenschaft, -en = la caratteristica, la proprietà
das Merkmal, -e = la caratteristica, il tratto
der Bestandteil, -e = la componente
die Struktur, -en = la struttura
der Aufbau = la costruzione, la struttura
der Ablauf, Abläufe = lo svolgimento, il processo
das Verfahren, - = il procedimento, il metodo
die Vorgehensweise, -n = il modo di procedere
schrittweise = passo dopo passo, gradualmente
allmählich = gradualmente, a poco a poco
überraschend = sorprendente
bemerkenswert = notevole, degno di nota
ausführlich = dettagliato, esauriente
gründlich = accurato, approfondito
genau genommen = a dire il vero, precisamente
im Grunde = in fondo, sostanzialmente
eigentlich = in realtà, a dire il vero
jedenfalls = in ogni caso
auf jeden Fall = in ogni caso, assolutamente
keinesfalls = in nessun caso
vermutlich = presumibilmente
anscheinend = apparentemente
zweifellos = senza dubbio
tatsächlich = effettivamente, davvero
wirklich = davvero, veramente
beinahe = quasi
völlig = completamente
ganz und gar = del tutto, completamente
besonders = particolarmente, soprattutto
vor allem = soprattutto, prima di tutto
hauptsächlich = principalmente
teilweise = in parte, parzialmente
vollständig = completo, interamente
unvollständig = incompleto
ungenügend = insufficiente
notwendig = necessario
überflüssig = superfluo
angemessen = adeguato, appropriato
geeignet für (+ Akkusativ) = adatto a
fähig zu (+ Dativ) = capace di
unfähig = incapace
bereitwillig = volenteroso, disponibile
freiwillig = volontario, spontaneo
unfreiwillig = involontario
absichtlich = intenzionalmente, di proposito
zufällig = casuale, per caso
der Zufall, Zufälle = il caso, la coincidenza
die Absicht, -en = l''intenzione
vorhaben (separabile) = avere in programma
sich vornehmen (separabile, hat sich vorgenommen) = proporsi di
der Plan, Pläne = il piano, il progetto
die Planung, -en = la pianificazione
die Vorbereitung, -en = la preparazione
durchführen (separabile) = svolgere, realizzare
die Umsetzung, -en = l''attuazione, la realizzazione
umsetzen (separabile) = attuare, realizzare
das Ziel erreichen = raggiungere l''obiettivo
das Scheitern = il fallimento
die Niederlage, -n = la sconfitta
siegen = vincere
besiegen = sconfiggere';
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM context_levels
   WHERE level_code = 'B2';
  IF n = 0 THEN
    INSERT INTO context_levels (level_code, context_text, version)
    VALUES ('B2', v_list, 2);
  ELSE
    UPDATE context_levels
       SET context_text = v_list,
           version = version + 1,
           updated_at = SYSTIMESTAMP
     WHERE level_code = 'B2'
       AND (context_text IS NULL
            OR TRIM(context_text) IS NULL
            OR context_text LIKE 'TBD:%');
  END IF;
END;
/

MERGE INTO schema_migrations m
  USING (SELECT '0023_b2_context' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0023_b2_context',
      'B2 common word list seeded over the TBD placeholder (240 entries); edited lists are never overwritten.');
COMMIT;
