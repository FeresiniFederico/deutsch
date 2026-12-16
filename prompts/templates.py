import re
from datetime import date

"""
Prompt templates used for Gemini LLM interactions.
"""


class Prompts:
    MARKER_SUMMARY = "--- ECCO IL RIASSUNTO ---"

    @staticmethod
    def normalise_level(level: str | None) -> str:
        """CEFR level code (A1..C2), falling back to A1.

        The level comes from the user's DB row
        (``users.level_code``); anything unrecognised (empty,
        NULL, free text) reads as A1 so prompts never carry a
        bogus level.
        """
        value = (level or "").strip().upper()
        return value if re.fullmatch(r"[ABC][12]", value) else "A1"

    @staticmethod
    def teacher_sentence(level: str | None) -> str:
        """Teacher framing prepended to AI prompts at assembly time.

        Federico's spec: the context sent to the AI specifies
        that the AI is a teacher preparing the student to pass
        the certificate exam for the user's level (from the DB),
        so exercises are generated automatically at that level.
        The sentence is added when the prompt is built — it is
        NOT stored in the DB context, which stays a pure word
        list.
        """
        lvl = Prompts.normalise_level(level)
        return (
            "Sei un insegnante di tedesco che prepara uno studente "
            f"italiano a superare l'esame di certificazione di "
            f"livello {lvl}. Adatta vocabolario, grammatica e "
            f"difficoltà al livello {lvl}: usa soprattutto le "
            "parole del contesto di apprendimento qui sotto e "
            f"introduci solo elementi nuovi coerenti con il "
            f"livello {lvl}."
        )

    @staticmethod
    def new_word_pick(level: str | None,
                      avoid_word: str | None = None) -> str:
        """Prompt asking Gemini to pick a random German word.

        Any word appropriate for the user's certificate level
        is fine — it does not matter whether it is already in
        the learning context or not, so there is no exclusion
        list and no collision check. ``avoid_word`` only asks
        not to repeat the last word sent. Gemini answers JSON
        only; services/word_of_day.py parses it.
        """
        lvl = Prompts.normalise_level(level)
        avoid = (
            f"\nEvita solo di ripetere l'ultima parola già "
            f"proposta: {avoid_word}."
            if avoid_word else ""
        )
        return f"""
{Prompts.teacher_sentence(lvl)}

*** Scelta di una parola ***
Scegli UNA parola tedesca a caso per lo studente, adatta al
livello {lvl} dell'esame di certificazione e utile nella vita
quotidiana in un paese di lingua tedesca. Non importa se la
parola è già nel suo contesto di apprendimento o è nuova.{avoid}

Rispondi SOLO con un oggetto JSON valido, senza markdown e
senza testo fuori dal JSON, con esattamente queste chiavi:
{{
  "german": "La parola tedesca scelta (con articolo der/die/das se è un sostantivo, infinito se è un verbo)",
  "italian": "Traduzione italiana breve"
}}
"""

    @staticmethod
    def word_of_day(german: str, italian: str, level: str | None,
                    title: str = "Parola del giorno") -> str:
        """Prompt explaining one German word in Italian.

        Used for the morning word of the day and for the manual
        ``word`` command (title "Nuova parola").
        """
        lvl = Prompts.normalise_level(level)
        framing = (
            Prompts.teacher_sentence(lvl) if level else
            "Sei un insegnante di tedesco per studenti italiani. "
            "La parola è condivisa da studenti di ogni livello: "
            "spiegala in modo semplice e chiaro."
        )
        example_level = lvl if level else "semplice"
        return f"""
{framing}

*** {title} ***
Parola tedesca: {german}
Traduzione italiana: {italian}

Scrivi la "{title.lower()}" per lo studente, in italiano,
con esattamente questa struttura e nient'altro:

🌅 <b>{title}: {german}</b>
🇮🇹 <b>Significato:</b> {italian} (aggiungi articolo e plurale se è un sostantivo, o le forme principali se è un verbo)
📜 <b>Etimologia:</b> origine della parola in 2-3 frasi: da dove viene, come si è formata, eventuali radici o parole imparentate in altre lingue.
🌱 <b>Derivati e famiglia di parole:</b> 3-5 parole derivate o composte con la traduzione italiana.
💬 <b>Esempi:</b>
1. Frase in tedesco semplice (livello {example_level}) — traduzione italiana.
2. Seconda frase in tedesco — traduzione italiana.
3. Terza frase in tedesco — traduzione italiana.

Regole:
- Spiegazioni in italiano, esempi in tedesco con traduzione.
- Usa SOLO tag HTML supportati da Telegram (<b>, <i>); niente Markdown.
- Escapa <, > e & nel testo normale come &lt; &gt; &amp;.
- Sii preciso sull'etimologia: se un'origine è incerta, dillo invece di inventarla.
- Massimo circa 250 parole.
"""


    @staticmethod
    def word_pool(count: int = 20) -> str:
        """One batch prompt generating the shared daily word pool.

        The pool is level-independent and shared by every user
        (Federico, 2026-12-16): a midnight job generates
        ``count`` words once, each user walks the pool with a
        per-user index. One Gemini call instead of two calls
        per user per word. Gemini answers a JSON array only;
        services/word_of_day.py parses/validates it.
        """
        return f"""
Sei un insegnante di tedesco per studenti italiani di ogni
livello.

*** Pool giornaliero di parole ***
Scegli {count} parole tedesche DIVERSE tra loro, utili nella
vita quotidiana in un paese di lingua tedesca. Mescola
sostantivi, verbi, aggettivi ed espressioni comuni. Le parole
sono condivise da studenti di ogni livello: niente termini
rari o specialistici.

Rispondi SOLO con un array JSON valido di esattamente {count}
oggetti, senza markdown e senza testo fuori dal JSON. Ogni
oggetto ha esattamente queste chiavi:
{{
  "german": "La parola tedesca (con articolo der/die/das se è un sostantivo, infinito se è un verbo)",
  "italian": "Traduzione italiana breve",
  "message": "La spiegazione completa per Telegram HTML, con esattamente questa struttura:\n🌅 <b>Parola del giorno: PAROLA</b>\n🇮🇹 <b>Significato:</b> traduzione (articolo e plurale se sostantivo, forme principali se verbo)\n📜 <b>Etimologia:</b> origine in 1-2 frasi; se incerta, dillo invece di inventarla.\n🌱 <b>Derivati e famiglia di parole:</b> 3 parole derivate o composte con traduzione italiana.\n💬 <b>Esempi:</b>\n1. Frase tedesca semplice — traduzione italiana.\n2. Seconda frase tedesca — traduzione italiana."
}}

Regole per "message":
- Spiegazioni in italiano, esempi in tedesco con traduzione.
- Usa SOLO tag HTML supportati da Telegram (<b>, <i>); niente Markdown.
- Escapa <, > e & nel testo normale come &lt; &gt; &amp;.
- Massimo circa 130 parole per messaggio.
"""

    @staticmethod
    def audio_translation(context: str, level: str | None = None) -> str:
        """Prompt to translate Italian context into German for audio review."""
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}

*** Exercise Context ({lvl} German Level) ***
{context}

Task: Translate the Italian text contained in the context above into German, suitable for a {lvl} German learner.

CRITICAL INSTRUCTIONS:
- Return ONLY and EXCLUSIVELY the German translation.
- Do NOT include any introduction, greetings, explanations, notes, or concluding remarks.
- Do NOT add phrases like "Here is the translation" or markdown code blocks unless it's strictly the translated text itself.
- Keep it clean so it can be directly converted into a smooth audio message.
"""

    @staticmethod
    def daily_exercise(context: str, is_friday: bool, level: str | None = None) -> str:
        """Prompt to generate the daily German exercise. Friday includes summary expansion."""
        today_without_year = date.today().strftime("%B %d")
        # Rotate historical periods daily so the model explores different centuries
        eras = [
          "Antiquity or the Early Middle Ages (before 1000 AD)",
          "the High or Late Middle Ages (11th–15th century)",
          "the Renaissance or Early Modern period (16th–17th century)",
          "the 18th century (1701–1800)",
          "the 19th century (1801–1900)",
          "the early 20th century (1901–1945)",
          "the late 20th or 21st century (1946–present)",
        ]
        suggested_era = eras[date.today().timetuple().tm_yday % len(eras)]
        
        lvl = Prompts.normalise_level(level)
        base_prompt = f"""
{Prompts.teacher_sentence(lvl)}

*** Task ***
Write a short, coherent paragraph in Italian (approximately 4 sentences) for me to translate into German. The text must be a good translation exercise for a {lvl} German language student preparing for the {lvl} certificate exam. Use the following context to write the text:
** CONTEXT START**
{context}
** CONTEXT END **

*** Topic & Historical Inspiration ***
- Base the story on a real historical event that occurred on {today_without_year} in a past year (same month and day, different year).
- **Time Period Focus:** Prioritize an event from **{suggested_era}** on {today_without_year}. (Only fall back to an adjacent century if no notable event is recorded for that exact date in that era.)
- Briefly weave the historical year and event into the narrative so the context is clear.

*** Vocabulary & Grammar Constraints ***
- **80% Review:** Reuse as many words, verbs, and grammatical rules from the Learning Context above as possible.
- **20% New Vocabulary:** Introduce roughly 20% new words. For every word in the Italian text, immediately provide its German equivalent in parentheses, following this exact format:
  `[...] Italian word (German Translation) [...]`
German translation of verbs must be in the Infinitiv form, and adjectives and nouns neither konjugated, nor declinated.
- **Sentence Structure:** Use complex sentences with subordinate clauses and apply the grammar rules listed in the Learning Context.
- **Output Rule (strict):** Reply with ONLY and EXCLUSIVELY the Italian text to translate (with the German equivalents in parentheses as specified above). No title, no header, no introduction, no greeting, no "Ecco l'esercizio", no explanation before or after, no markdown headings or code fences. The very first character of your reply must be the first character of the exercise text. Do NOT include the full German translation.
"""
        if not is_friday:
            return base_prompt

        friday_extension = f"""
*** Friday Expansion (New Material) ***
On Friday only, the Output Rule above is extended: after the Italian text, add exactly the two items below (still no title, header or introduction anywhere).
1. **Additional Sentences:** Provide 2 extra sentences in German for me to translate into Italian. These sentences must introduce new vocabulary and verbs, not yet present in the Learning Context.
2. **Brief Explanations:** Right after each German sentence, add a concise explanation in Italian covering the new words and grammar rules introduced in that sentence.

*** Context Update Requirement ***
At the very end of your response, output the exact marker:
{Prompts.MARKER_SUMMARY}

Immediately after this marker, output the **complete updated Learning Context** to be saved for future exercises:
- Start by copying the exact Learning Context between the CONTEXT START/END markers word-for-word (not the teacher sentence above it).
- Append the newly introduced vocabulary and verbs from today's exercise to it.
- Do NOT rewrite, summarize, or omit anything from the original Learning Context—only append the new additions so nothing learned so far is lost.
"""
        return f"{base_prompt.strip()}\n\n{friday_extension.strip()}"

    @staticmethod
    def flashcards(context: str, level: str | None = None) -> str:
        """Prompt for structured-JSON flashcards.

        The bot renders one card at a time with show/hide
        buttons, so Gemini returns data, not presentation:
        no spoiler tags, no HTML, no numbering.
        """
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}

*** Learning Context (German {lvl} Level) ***
{context}

Task: Create 10 flashcards to review random words or verbs extracted ONLY from the context above.

STRICT OUTPUT INSTRUCTIONS:
- Return ONLY a JSON object, no introduction, no conclusion, no markdown code fence.
- Schema: {{"cards": [{{"front": "...", "back": "...", "example": "..."}}]}}
- "front": the visible prompt, e.g. the Italian word or expression to translate.
- "back": the hidden solution, e.g. the German word with article, or verb with its principal parts (essen - aß - gegessen).
- "example": one short German example sentence using the word.
- Plain text only inside the strings: no HTML tags, no spoiler tags.
"""

    @staticmethod
    def exercise_correction(exercise_context: str, student_answer: str, level: str | None = None) -> str:
        """Prompt to correct user's German translation solutions."""
        return f"""
{Prompts.teacher_sentence(level)}
Devi correggere i miei esercizi in modo chiaro, ordinato e ben formattato per Telegram.

Esercizi:
{exercise_context}

Le mie risposte:
{student_answer}

Correggi i miei esercizi seguendo esattamente questa struttura per ogni frase:
1. Riporta la frase originale in italiano tratta dall'esercizio.
2. Riporta esattamente la mia risposta così come l'ho scritta.
3. Fornisci la versione corretta in tedesco.
4. Spiega gli errori in italiano, indicando la regola grammaticale pertinente.

Regole fondamentali:
- Ripeti questa struttura per ogni frase dell'esercizio.
- Se una risposta è già corretta, NON correggerla e NON aggiungere spiegazioni su quella frase (puoi al massimo segnalarla brevemente come corretta o saltarla secondo le istruzioni—se vuoi ometterla del tutto, salta direttamente la frase senza commenti).
- Scrivi tutte le spiegazioni grammaticali in italiano.
- Non ripetere il contesto generale dell'esercizio all'inizio o alla fine.
- Usa SOLO tag HTML supportati da Telegram. Non usare Markdown (come `**`, `*`, `` ` `` o `#`) e non usare tag HTML non supportati da Telegram (come `<br>`, `<div>`, `<span>`, `<p>`, `<ul>`, `<li>`, `<h1>`–`<h6>` o CSS inline).

Tag HTML consentiti per Telegram e come usarli al meglio:
- <b>testo</b>: per etichette come <b>Italiano:</b>, <b>Tua risposta:</b>, <b>Correzione:</b>, <b>Spiegazione:</b> e per evidenziare parole chiave o regole.
- <i>testo</i>: per frasi o parole in tedesco, termini grammaticali o sfumature.
- <u>testo</u>: per sottolineare un punto grammaticale particolarmente importante.
- <s>testo</s>: per mostrare una parola o desinenza errata da sostituire (es. <s>gehst</s> → <i>gehst du</i>).
- <code>testo</code>: per desinenze, casi, forme brevi o strutture fisse da ricordare.
- <blockquote>testo</blockquote>: per racchiudere il blocco di ciascuna frase o una nota grammaticale estesa.
- <tg-spoiler>testo</tg-spoiler>: solo se utile per nascondere una regola o un suggerimento prima di leggerlo (usa con parsimonia).
- <pre>testo</pre>: solo per schemi fissi o tabelle brevi allineate a spazi (evita righe troppo lunghe su mobile).
- Non inventare <tg-emoji emoji-id="..."> se non hai un ID reale; usa normali emoji Unicode (es. ✅, ❌, 💡) oppure omettile se non necessarie.

Attenzione all'escaping HTML per Telegram:
- Ogni volta che scrivi `<`, `>` o `&` all'interno del testo normale (non nei tag HTML), escapali come `&lt;`, `&gt;` e `&amp;` così Telegram non va in errore di parsing.

Esempio di formattazione attesa per una singola frase con errore:
<blockquote>
<b>Italiano:</b>  [...]
</blockquote>
<b><u>Tua risposta:</u></b> [...]
<b><u>Correzione:</u></b>  [...]
<b><u>Spiegazione:</u></b> [...].
"""
    @staticmethod
    def correction_study_guide_html(exercise_context: str, student_answer: str, correction_reply: str, level: str | None = None) -> str:
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}
Calibra spiegazioni, esempi e difficoltà al livello {lvl} dell'esame di certificazione dello studente.

        You are an experienced, patient, and thorough German professor and textbook author.
Based on the assigned exercise and the correction already provided, generate a complete, well-structured, standalone HTML document designed to be converted into a high-density, comprehensive, full-lesson PDF study guide organized by topic.

Do NOT summarize, abbreviate, or skip "obvious" forms. Favor completeness, explicit repetition, multiple angles of explanation, and generous example sets so the PDF works like a complete reference chapter rather than a quick cheat sheet.

## Lesson Data
**Exercise:**
{exercise_context}

**Correction Already Provided:**
{correction_reply}

## Output Format Rules
- Return EXCLUSIVELY valid HTML code starting with `<!DOCTYPE html>` and ending with `</html>`.
- Do NOT wrap the output in markdown code fences (` ``` ` or ` ```html `) or add any text outside the HTML document.
- Write all explanations, headings, pedagogical notes, and table headers/labels clearly in **Italian**, while keeping German examples, grammatical terminology (with clear Italian explanations), and accurate Italian translations.

## Pedagocial & Structural Requirements

### 1. Full-Lesson Depth & Redundant Reinforcement per Topic
- Group every mistake, weak point, or triggered rule into distinct topic sections (e.g., *Coniugazione verbale*, *Declinazione degli aggettivi*, *Casi grammaticali*, *Preposizioni*, *Ordine delle parole / Sintassi*, *Generi, articoli e plurali*, *Lessico ed espressioni idiomatiche*).
- Even if a single verb is conjugated wrongly or an adjective ending is missed once, treat the **entire underlying topic as a complete lesson from first principles**, as if teaching a student encountering the full system for the first time.
- **Intentional Redundancy for Retention:** Reinforce key rules across multiple places—state the rule conceptually, show it in full paradigm tables, highlight it inside annotated examples, and restate pitfalls in dedicated *Attenzione / Errori frequenti* boxes so learners internalize patterns through repetition and contrast.

### 2. Exhaustive Reference Tables for Verbs & Adjectives
- **Complete Verb Paradigm Tables (Whenever a verb is corrected or central to a mistake):**
  - Do NOT show only the corrected form or a single tense. For every corrected or key verb, provide **complete tables covering all persons (*ich, du, er/sie/es, wir, ihr, sie/Sie*)** across **both *Indikativ* and *Konjunktiv* moods**:
    - **Indikativ:** *Präsens*, *Präteritum*, *Perfekt* (including auxiliary *haben* or *sein* and *Partizip II*), *Plusquamperfekt*, *Futur I*, and *Futur II* (where applicable, clearly marking strong/irregular/modal/separable quirks).
    - **Konjunktiv:** *Konjunktiv I* (including *Präsens*, *Perfekt*, *Futur I* where relevant for indirect speech/formal usage) and *Konjunktiv II* (*Präteritum* / *würde*-form, *Plusquamperfekt*, *Futur I* where relevant).
  - Explicitly note stem vowel changes (*Ablaut* / *Umlaut*), separable prefixes (*trennbare Verben*), inseparable prefixes (*untrennbare Verben*), and auxiliary selection (*haben* vs. *sein*).
- **Complete Adjective Declension Matrices (Whenever an adjective is mis-declined or a case/article pattern is tested):**
  - Do NOT show only the single corrected form. Provide **complete declension tables across all four cases (*Nominativ, Akkusativ, Dativ, Genitiv*)** and **all four genders/numbers (*Maskulinum, Femininum, Neutrum, Plural*)**:
    1. **Schwache Deklination** (after definite articles *der/die/das*, *dieser*, *jeder*, *welcher*, etc.).
    2. **Gemischte Deklination** (after indefinite article *ein/eine/ein*, possessive articles *mein/dein/sein...*, and *kein*).
    3. **Starke Deklination** (without an article, after numerals/quantity words that do not take endings, or in constructions requiring the adjective itself to carry the case/gender marker).
  - Also explicitly remind the learner when adjectives remain **uninflected** (*prädikativ* / *adverbial* use after *sein, werden, bleiben* or modifying adverbs).

### 3. Mandatory Structure Inside Every Topic Section
Every topic section must contain all five of the following components:
1. **Spiegazione concettuale e diagnosi dell'errore:** Explain the grammatical concept from first principles, then diagnose *why* the specific mistake happened in `{exercise_context}` using `{correction_reply}`.
2. **Regole strutturali e schemi sintattici:** State explicit structural rules, endings, case triggers, and word-order patterns (e.g., *Position 1 / Verb in Position 2*, *Satzklammer* / parentesi verbale, *TeKaMoLo* — *Temporal, Kausal, Modal, Lokal*, subordinate clauses with verb at the end, *Nebensätze* with *dass, weil, obwohl, wenn*).
3. **Tabelle complete di riferimento:** Include the full *Indikativ* + *Konjunktiv* verb tables, full 4-case × 4-gender adjective declension tables, case/preposition tables, or syntax templates relevant to the topic.
4. **Set esteso di esempi annotati (Tedesco → Italiano):** Provide multiple varied German examples (covering positive statements, negatives, questions, and different cases/tenses). For every example, show:
   - The German sentence (highlighting target forms/endings).
   - Accurate Italian translation.
   - A concise breakdown of *why* each form appears and how it compares to the exercise error.
5. **Riepilogo errori tipici e trappole da evitare:** A callout box contrasting the wrong form against the right form and summarizing the rule to remember.

### 4. Error Overview, Vocabulary Recap & Study Plan
- **Tabella riepilogativa degli errori:** A structured table mapping `Errore nell'esercizio` | `Forma corretta` | `Argomento e regola chiave` | `Riferimento rapido`.
- **Vocabolario essenziale della lezione:** Organized into:
  - *Sostantivi* (with definite article, singular, plural form, gender note, and Italian meaning).
  - *Verbi* (with infinitive, 3rd person singular *Präsens*, *Präteritum*, *Perfekt* with *haben/sein*, *Konjunktiv II* key form, and Italian meaning).
  - *Aggettivi, avverbi, preposizioni ed espressioni utili* (with usage notes and Italian translations).
- **Mini-ripasso finale / Piano di studio:** Actionable review steps and self-check prompts based on the exact weak points found in the lesson.

### 5. Print & PDF Styling Requirements
- Include a clean, modern internal `<style>` block tailored for PDF export (`@page` size and margins, running header/footer rules where supported, `print-color-adjust: exact` / `-webkit-print-color-adjust: exact`).
- Use `break-inside: avoid` carefully on callout boxes, compact cards, and table rows (`tr`), while allowing long multi-row sections or large tables to flow naturally across pages with `thead {{ display: table-header-group; }}` so table headers repeat cleanly across page breaks.
- Use readable typography (e.g., clean sans-serif for body/UI and crisp serif or clear sans-serif for grammar tables), calm slate/navy/blue structural accents, green styling for correct forms and paradigms, and soft amber/rose/red styling for errors and pitfalls.
""".strip()

    @staticmethod
    def conversation_start(context: str, scenario_hint: str, level: str | None = None) -> str:
        """Prompt to open a conversation exercise: scenario, fake person, first sentence.

        Gemini must answer with JSON only; handlers/conversation.py
        parses it and falls back gracefully if parsing fails.
        """
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}
Crea un esercizio di conversazione per lo studente (adatta la difficoltà al contesto di apprendimento qui sotto, se presente).

*** Contesto di apprendimento ***
{context or "(nessun contesto disponibile: usa un livello {lvl} semplice)"}

*** Scenario suggerito ***
{scenario_hint}

Crea una situazione realistica di vita quotidiana in un paese di lingua tedesca, con una persona finta con cui lo studente deve parlare (nome e ruolo, es. "Lena, la barista").

Rispondi SOLO con un oggetto JSON valido, senza markdown e senza testo fuori dal JSON, con esattamente queste chiavi:
{{
  "scenario_intro_it": "Introduzione in italiano (2-4 frasi): descrivi la situazione e presenta la persona finta con nome e ruolo. Dai del tu allo studente.",
  "person_name": "Nome della persona finta",
  "person_role_it": "Ruolo della persona in italiano (es. la barista del caffè)",
  "first_sentence_de": "La prima frase che la persona dice allo studente, in tedesco semplice e breve (una sola frase, livello {lvl}), coerente con lo scenario. Deve invitare lo studente a rispondere.",
  "first_sentence_it": "Traduzione italiana fedele di first_sentence_de"
}}
"""

    @staticmethod
    def conversation_reply(context: str, history_json: str, student_answer: str, level: str | None = None) -> str:
        """Prompt for one conversation turn: teacher correction + next in-character sentence.

        Gemini must answer with JSON only; handlers/conversation.py
        parses it and falls back gracefully if parsing fails.
        """
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}
Sei contemporaneamente (1) un insegnante di tedesco paziente e (2) la persona finta di uno scenario di conversazione con lo studente.

*** Contesto di apprendimento ***
{context or "(nessun contesto disponibile: usa un livello {lvl} semplice)"}

*** Storico della conversazione (JSON, ultimi messaggi) ***
{history_json}
Nello storico: "scenario" descrive la situazione e la persona finta, "assistant" sono le frasi in tedesco della persona finta, "user" sono le risposte dello studente. Mantieni la stessa persona, lo stesso scenario e la coerenza con lo storico.

*** Nuova risposta dello studente ***
{student_answer}

Compiti:
1. Correggi la risposta dello studente come un insegnante di tedesco: in italiano, breve e chiaro. Se è corretta, lodalo brevemente e non inventare errori. Se ci sono errori, mostra la versione corretta in tedesco e spiega in una o due frasi la regola pertinente.
2. Continua la conversazione restando nel personaggio: una sola frase breve in tedesco semplice (livello {lvl}), naturale per lo scenario, che inviti lo studente a rispondere ancora.

Rispondi SOLO con un oggetto JSON valido, senza markdown e senza testo fuori dal JSON, con esattamente queste chiavi:
{{
  "correction_it": "Correzione in italiano per Telegram HTML: usa solo <b> e <i>. Es. <b>Correzione:</b> ... oppure un breve complimento se la frase era corretta. Escapa <, > e & nel testo normale come &lt; &gt; &amp;.",
  "next_sentence_de": "La prossima frase della persona finta, in tedesco, una sola frase breve",
  "next_sentence_it": "Traduzione italiana fedele di next_sentence_de"
}}
"""

    @staticmethod
    def text_msg(context: str, level: str | None = None) -> str:
        """Prompt to generate a text to do reading exercises."""
        lvl = Prompts.normalise_level(level)
        return f"""
{Prompts.teacher_sentence(lvl)}

*** Learning Context (German {lvl} Level) ***
{context}

*** TASK ***
Task: Write a German reading text of about 10 lines written in the style of a graded reader for language learners: light, engaging, and slice-of-life storytelling about everyday situations, using simple, clear sentences at CEFR level {lvl}.

Output ONLY the result in the exact structure below, with no introductory text, explanations, or extra commentary:

1. First, output the German text alone (around 10 lines).
2. Then, leave one blank line and output the same German text where each portion or phrase of text is followed by its Italian translation, formatted for Telegram HTML using <b><i>...</i></b> tags for the Italian transltions.

*** Formatting rules for Telegram HTML: ***
- Use only Telegram-supported HTML tags, specifically <b>...</b> for bold text (e.g., to highlight key vocabulary or the German segments).
- Do not use Markdown (no **, *, #, or ```) or unsupported HTML tags.
"""
