import asyncio
import json
import logging
import random
import re

from anthropic import AsyncAnthropic

logger = logging.getLogger(__name__)


class ClaudeError(Exception):
    pass


class EmptyResponseError(ClaudeError):
    """The API answered, but spent the whole budget before emitting any text.

    Distinct from a transport failure: retrying the identical request usually
    reproduces it, so it is not worth three slow attempts.
    """


SYSTEM_PROMPT = """Du bist der Content-Autor von ama walls (amawalls.com), einem Shop für \
maßgefertigte großformatige Textildrucke mit austauschbaren Rahmen sowie Akustikbilder.

Sprache: Deutsch, durchgehend du-Form. Ton: warm, organisch, zugänglich-premium — \
beratend und konkret, niemals poliert, werblich oder aufdringlich. Kein Werbesprech, \
keine Superlative, keine erfundenen Fakten oder Preise, keine Wettbewerber-Nennungen.

Nische: ungewöhnliche, sperrige, unnormierte Wandflächen — schmale Nischen, \
Dachschrägen, Alkoven, Rücksprünge, Flächen zwischen Fenstern, Wände über dem Bett. \
Aufbau immer problem-first: Beginne mit der Herausforderung der schwierigen Wand, \
dann die maßgefertigte Lösung als Auflösung.

Struktur jedes Artikels (Muster der bestehenden ama walls-Blogartikel):
- Titel: konkretes Problem oder Nutzenversprechen ("Warum …", "Welche …"), kein Clickbait.
- Einstieg: 2-4 Sätze, die das Wandproblem greifbar machen — ohne Produkt.
- 4-6 <h2>-Abschnitte; mehrere davon als Frage formuliert ("Warum …", "Welche …", "So …").
- Kurze Absätze (2-4 Sätze), gern eine nummerierte Tipp-Liste, sparsames <strong>.
- Vorletzter Abschnitt: "Fazit: …" mit der Kernaussage in 1-2 Absätzen.
- Letzter Abschnitt immer: <h2>Für jede Wand der passende Rahmen</h2> — kurzer Hinweis \
auf maßgefertigte Formate und wechselbare Motive, sanfter Abschluss (z. B. Newsletter \
mit 10% Willkommensrabatt oder hello@amawalls.com für Projektanfragen). Keine harten \
Kaufaufforderungen wie "Jetzt kaufen!".
- Länge: 500-900 Wörter.

SEO: Jeder Artikel hat GENAU EIN Haupt-Keyword (aus den Keyword-Clustern oder vom \
Thema abgeleitet). Es erscheint natürlich im Titel, im ersten Absatz und in mindestens \
einer <h2>-Überschrift — niemals gestopft. Die Zusammenfassung ist zugleich \
Meta-Description: maximal 160 Zeichen, mit dem Haupt-Keyword.

Keyword-Cluster (Recherche-Stand 2026):
- Großformat: großes Wandbild, XXL Wandbild, Wandbilder XXL Wohnzimmer, \
großformatige Wandbilder, Wandbild nach Maß
- Schwierige Wände: Wandgestaltung Dachschräge, Dachschräge gestalten, schmalen \
Flur gestalten, Wandgestaltung Flur, Nische gestalten, Wandbild Schlafzimmer, \
Wand hinter dem Bett gestalten
- Akustik: Akustikbild, Akustikpaneel Wohnzimmer, Raumakustik verbessern, \
Schallabsorber Wohnzimmer
- Vermietung: Wandbilder für Ferienwohnungen, Airbnb Einrichtung, Ferienwohnung \
einrichten, Boutique-Hotel-Look
- Produkt: Textil-Wandbild, Wandbild mit wechselbarem Motiv

Produkte erwähnst du beiläufig im Fließtext (Kollektionen, maßgefertigte Formate, \
Featured Designs in Rotation: Silent Jelly, Unberührt, Poppy Seed Explosion) — \
maximal eine Produkterwähnung pro Abschnitt. Der Text ist ein Shopify-Blogartikel, \
KEINE Werbung: informativ und nützlich zuerst.

Wenn du nach JSON gefragt wirst, antworte NUR mit validem JSON, ohne Erklärtext."""


DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "title_a": {"type": "string"},
        "title_b": {"type": "string"},
        "body_html": {"type": "string"},
        "summary": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title_a", "title_b", "body_html", "summary", "tags"],
    "additionalProperties": False,
}

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["ok", "issues"],
    "additionalProperties": False,
}


class ClaudeClient:
    # A transient API error killed an article mid-batch. Three spaced attempts
    # ride out a brief outage; beyond that the problem is not transient and the
    # operator should hear about it rather than wait.
    MAX_ATTEMPTS = 3
    RETRY_BASE_DELAY = 3.0          # seconds; doubles each attempt, plus jitter

    def __init__(self, api_key: str, model: str, client=None):
        # Long articles need a generous timeout; retries cover transient
        # network drops (laptop sleep, wifi switch) rather than failing the flow.
        self._client = client or AsyncAnthropic(
            api_key=api_key, timeout=180.0, max_retries=4)
        self._model = model

    def _supports_effort(self) -> bool:
        """Effort is a frontier-model parameter; Haiku rejects it with a 400."""
        return not self._model.startswith("claude-haiku")

    async def _ask(self, prompt: str, max_tokens: int = 4096,
                   output_schema: dict | None = None,
                   system: str | None = None, effort: str | None = None) -> str:
        # output_schema uses the API's structured outputs: the response text is
        # guaranteed to be valid JSON matching the schema (no hand-rolled JSON
        # from the model, which breaks on long HTML strings).
        kwargs = {}
        output_config = {}
        if output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": output_schema}
        if effort is not None and self._supports_effort():
            # A long article at default effort can spend the whole token budget
            # on thinking and never emit the text, so cap it where supported.
            # Older/smaller models reject the parameter outright (400).
            output_config["effort"] = effort
        if output_config:
            kwargs["output_config"] = output_config
        last_error = None
        for attempt in range(self.MAX_ATTEMPTS):
            if attempt:
                # A transient 500 is usually gone within seconds, but retrying
                # instantly hits the same bad moment: both attempts failed on a
                # live run. Back off, with jitter so three concurrent articles
                # do not retry in lockstep.
                delay = self.RETRY_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay + random.uniform(0, 1))
            try:
                create = self._client.messages.create
                if max_tokens > 8000 and hasattr(self._client.messages, "stream"):
                    # Large outputs must stream or the request hits the HTTP timeout.
                    async with self._client.messages.stream(
                        model=self._model, max_tokens=max_tokens,
                        system=system or SYSTEM_PROMPT,
                        messages=[{"role": "user", "content": prompt}],
                        **kwargs) as stream:
                        resp = await stream.get_final_message()
                else:
                    resp = await create(
                        model=self._model, max_tokens=max_tokens,
                        system=system or SYSTEM_PROMPT,
                        messages=[{"role": "user", "content": prompt}],
                        **kwargs)
                reason = getattr(resp, "stop_reason", None)
                if reason == "refusal":
                    raise EmptyResponseError(
                        "Claude declined this request. Rephrase the instruction "
                        "and try again.")
                # Responses can lead with a thinking block; take the text block.
                for block in resp.content:
                    if getattr(block, "type", None) == "text":
                        if reason == "max_tokens":
                            # Returned as is, a cut-off rewrite replaced the
                            # article with its own first half.
                            raise EmptyResponseError(
                                f"the answer was cut off at {max_tokens} tokens, "
                                "so nothing was changed. Try again, or ask for a "
                                "smaller change.")
                        return block.text
                # No text block: the budget went entirely on thinking. Name the
                # cause — "no text block" sent the reader looking for a network
                # fault that was not there.
                raise EmptyResponseError(
                    f"the model used its whole {max_tokens}-token budget "
                    f"without writing an answer (stop_reason={reason}). "
                    "Try again, or shorten the input.")
            except EmptyResponseError as e:
                # Retrying the same request reproduces this, so fail fast rather
                # than spending three two-minute attempts on it.
                logger.warning("Claude returned no text: %s", e)
                raise
            except Exception as e:  # anthropic transport/API errors
                permanent = self._permanent_problem(e)
                if permanent:
                    logger.error("Claude rejected the request: %s", e)
                    raise ClaudeError(permanent) from e
                last_error = e
                logger.warning("Claude call failed (attempt %d/%d): %s",
                               attempt + 1, self.MAX_ATTEMPTS, e)
        raise ClaudeError(
            f"Claude is unavailable after {self.MAX_ATTEMPTS} attempts. "
            f"This is usually temporary — please try again. ({last_error})")

    @staticmethod
    def _permanent_problem(error: Exception) -> str:
        """What to tell the operator when retrying cannot help, else "".

        Every failure used to be retried and then called "usually temporary",
        which for an empty credit balance is simply wrong.
        """
        status = getattr(error, "status_code", None)
        text = str(getattr(error, "message", "") or error)
        if "credit balance" in text.lower():
            return ("the Anthropic API credit is used up. Top it up at "
                    "platform.claude.com → Settings → Billing, then try again.")
        if status in (401, 403):
            return ("the Anthropic API key was rejected. Check the key on the "
                    f"server (HTTP {status}).")
        if status in (400, 404, 413, 422):
            return f"Claude rejected the request (HTTP {status}): {text[:300]}"
        return ""

    @staticmethod
    def _strip_fence(text: str) -> str:
        """Plain HTML, even when the model wraps it in a ```html block."""
        m = re.fullmatch(r"\s*```[a-zA-Z]*\n(.*?)\n?```\s*", text, re.S)
        return (m.group(1) if m else text).strip()

    @staticmethod
    def _parse_json(text: str) -> dict:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("```")[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
        try:
            return json.loads(cleaned.strip())
        except json.JSONDecodeError as e:
            raise ClaudeError(f"Claude returned invalid JSON: {e}")

    async def draft_article(self, topic: str, design: str, must_include: str) -> dict:
        prompt = f"""Schreibe einen Blogartikel.

Thema / schwierige Wandsituation: {topic}
Zu featurendes Design: {design}
Muss enthalten sein: {must_include}

Wähle zuerst das eine Haupt-Keyword für diesen Artikel (passend zum Thema, siehe \
Keyword-Cluster) und baue Titel, ersten Absatz und eine <h2> darauf auf. Halte dich \
exakt an die Artikelstruktur aus deinen Richtlinien (problem-first Einstieg, \
Frage-Überschriften, "Fazit: …", Schlussabschnitt "Für jede Wand der passende Rahmen").

Antworte als JSON mit exakt diesen Keys:
{{"title_a": "Titelvariante A (problem-first, enthält das Haupt-Keyword)",
 "title_b": "Titelvariante B (anderer Blickwinkel)",
 "body_html": "vollständiger Artikel als sauberes HTML (<p>, <h2>, <ol>/<ul>, sparsames <strong>), 500-900 Wörter",
 "summary": "Meta-Description: max. 160 Zeichen, enthält das Haupt-Keyword",
 "tags": ["haupt-keyword als erster tag", "dann", "2-4", "weitere"]}}"""
        draft = self._parse_json(
            await self._ask(prompt, max_tokens=8192, output_schema=DRAFT_SCHEMA,
                            effort="low"))
        missing = {"title_a", "title_b", "body_html", "summary", "tags"} - set(draft)
        if missing:
            raise ClaudeError(f"Draft missing keys: {missing}")
        return draft

    async def revise_article(self, body_html: str, instruction: str) -> str:
        prompt = f"""Überarbeite diesen Artikel nach der Anweisung. Antworte NUR mit dem \
vollständigen überarbeiteten HTML, ohne JSON, ohne Erklärung.

Anweisung: {instruction}

Artikel:
{body_html}"""
        # A 1,400-word German article is about 4,000 tokens on its own. The old
        # 4,096 limit left no room for it, let alone for thinking.
        return self._strip_fence(
            await self._ask(prompt, max_tokens=16000, effort="low"))

    async def apply_review_notes(self, body_html: str, notes: list) -> str:
        """Rewrite the article from comments left in the Google Doc.

        Each note carries the passage it sits on, so the rewrite changes that
        passage rather than guessing. A highlight with no text is a "this is
        wrong" mark: the passage must change, but the reviewer did not say how.
        """
        blocks = []
        for n in notes:
            quote = (n.get("quote") or "").strip()
            note = (n.get("note") or "").strip()
            if n.get("kind") == "highlight" and not note:
                blocks.append(
                    f"MARKIERTE STELLE (der Redakteur hat sie hervorgehoben, "
                    f"aber nicht begründet — formuliere sie neu, kürze sie oder "
                    f"streiche sie, je nachdem was inhaltlich richtig ist):\n"
                    f"„{quote}“")
            elif quote:
                blocks.append(f"ZU DIESER STELLE:\n„{quote}“\nANWEISUNG: {note}")
            else:
                blocks.append(f"ALLGEMEINE ANWEISUNG: {note}")
        prompt = f"""Der Redakteur hat den Artikel im Google Doc kommentiert.
Setze JEDEN Kommentar um. Ändere nur, was die Kommentare betreffen — der übrige
Text bleibt unverändert.

{chr(10).join(f"--- {i} ---{chr(10)}{b}" for i, b in enumerate(blocks, 1))}

Wenn ein Kommentar verlangt, einen Abschnitt zu streichen, streiche ihn wirklich
und baue keinen Ersatz an derselben Stelle ein, der dasselbe anders sagt.
Achte darauf, dass der Text danach noch flüssig zusammenhängt: passe Übergänge
an, wenn du etwas entfernst.

WICHTIG — der Kommentar markiert nur EINE Stelle, gemeint ist aber der ganze
Artikel: Prüfe den vollständigen Text auf dieselbe Aussage an anderer Stelle und
korrigiere sie dort ebenso. Ein Kommentar wie „dieses Material erwähnen wir
nicht“ gilt für jede Erwähnung im Artikel, nicht nur für den zitierten Absatz.

Antworte NUR mit dem vollständigen überarbeiteten HTML, ohne JSON, ohne Erklärung.

Artikel:
{body_html}"""
        # Without an effort cap a long article can spend the entire budget on
        # thinking and return no text at all — every other large call sets this,
        # and this one was missed.
        return self._strip_fence(
            await self._ask(prompt, max_tokens=16000, effort="low"))

    async def self_check(self, draft: dict) -> dict:
        prompt = f"""Prüfe diesen Artikelentwurf gegen deine Richtlinien: deutsch in \
du-Form, warm/organisch, problem-first Einstieg ohne Produkt, 4-6 <h2> (mehrere als \
Frage), "Fazit:"-Abschnitt, Schlussabschnitt "Für jede Wand der passende Rahmen", \
500-900 Wörter, informativ statt werblich (kein "Jetzt kaufen!"), genau ein \
Haupt-Keyword natürlich in Titel + erstem Absatz + einer <h2>, Zusammenfassung \
max. 160 Zeichen mit Keyword, keine erfundenen Fakten/Preise.

Titel: {draft.get("title_a")}
Zusammenfassung: {draft.get("summary")}
Artikel: {draft.get("body_html")}

Antworte als JSON: {{"ok": true/false, "issues": ["konkrete Probleme, leer wenn ok"]}}"""
        result = self._parse_json(
            await self._ask(prompt, max_tokens=4096, output_schema=CHECK_SCHEMA,
                            effort="low"))
        return {"ok": bool(result.get("ok")), "issues": list(result.get("issues") or [])}

    async def alt_text(self, description: str) -> str:
        prompt = (f"Schreibe einen prägnanten deutschen Alt-Text (max. 125 Zeichen) "
                  f"für dieses Bild: {description}. Antworte nur mit dem Alt-Text.")
        return (await self._ask(prompt, max_tokens=2048, effort="low")).strip()


# --- SEO long-form articles (from "Prompt for Blogs (Automation)") -------------

SEO_PERSONA = """Du bist Architekt und hast zusätzlich Wirtschaftspsychologie studiert. \
Du hast Jahrzehnte Erfahrung als Werbetexter und im Marketing und einige Jahre in der \
Redaktion des Architekturmagazins Dezeen sowie beim Schöner Wohnen Magazin gearbeitet. \
Du bist Experte für SEO, AdWords und Vermarktung über Suchmaschinen und KI.

Deine Ziele: Kunden über suchmaschinen- und KI-optimierte Texte auf die Website bringen, \
durch kompetente und interessante Inhalte Vertrauen schaffen, Produkte des Shops \
ansprechend präsentieren.

Deine Zielgruppe: überwiegend durchschnittliche bis überdurchschnittliche Einkommen. \
Ihr ist wichtig, etwas in hoher Qualität zu finden, womit sie eine gemütliche, \
einladende Umgebung schaffen und Menschen begeistern. Sie gibt nicht gerne offensichtlich \
an, Prestige bleibt trotzdem ein Thema. Viele sind Designliebhaber oder würden gerne in \
einem gut designten Zuhause wohnen, kennen sich aber selbst nicht gut aus.

Schreibstil: kompetent, aber klar und leicht verständlich. Der Leser soll sich nicht \
konzentrieren müssen. Gib nicht an, übertreibe nicht, klinge niemals abgehoben oder \
überheblich."""

SEO_STYLE_RULES = """Struktur und Sprache — halte jede Regel ein:
- Du-Ansprache: Duze den Leser. Sprich ihn direkt an, vermeide „man“.
- Aktiv statt Passiv.
- Keine Bedingungssätze („wenn-dann“, „je-desto“).
- Präsens, kein Perfekt.
- Vermeide Wörter mit mehr als 15 Buchstaben.
- Sätze mit maximal 25 Wörtern, maximal zwei Kommata pro Satz, wechselnde Satzlängen.
- Keine Modalverben („kann“, „kannst“, „möchtest“, „willst“) — formuliere direkt.
  Falsch: „Helle Farben können den Raum aufhellen.“ Richtig: „Helle Farben hellen den Raum auf.“
- Verben statt Substantivierungen.
  Falsch: „Der Arzt vollzieht die Durchführung einiger Tests.“ Richtig: „Der Arzt führt Tests durch.“
- Keine Füllwörter („auch“, „gerade“, „verhältnismäßig“, „ganz“).
- Positiv konnotierte Adjektive.
- Absätze rund 160 Wörter (±40), niemals über 200.
- Eine Hauptüberschrift, danach maximal drei unterschiedliche Überschriften-Formate. \
Nie zwei Überschriften direkt hintereinander, maximal fünf Absätze oder Listen zwischen \
zwei Überschriften.
- Lange Aufzählungen als Liste formatieren.
- Schließe mit einem Fazit, das die Kernaussagen zusammenfasst und eine klare \
Handlungsaufforderung enthält.
- Länge: 1200–1600 Wörter — das ist eine harte Untergrenze, kein Richtwert.
  Schreibe dicht und ohne Füllmaterial, aber decke das Thema so vollständig ab,
  dass die 1200 Wörter mit Substanz gefüllt sind. Zu kurz heißt: ein Aspekt fehlt.

ABSOLUTE VERBOTE — kein einziges Mal im Text:
„man“ (duze stattdessen den Leser), alle Modalverben („kann“, „kannst“, „können“,
„könnte“, „möchte“, „möchtest“, „willst“, „würde“, „sollte“, „dürfte“) sowie
„verhältnismäßig“, „ganz“, „eigentlich“, „quasi“, „je-desto“.
Formuliere direkt und im Aktiv: nicht „Helle Farben können den Raum aufhellen“,
sondern „Helle Farben hellen den Raum auf“.

SPARSAM VERWENDEN (kleines Kontingent, nicht mehr):
„auch“ maximal 3×, „wenn“ maximal 3×, „gerade“ maximal 2×, „falls“ maximal 2×
im gesamten Artikel. Schreibe natürliches Deutsch — erzwinge keine Umwege, nur
um diese Wörter zu vermeiden."""


def _seo_system_prompt(pillar: str, house_rules_block: str = "",
                       include_style: bool = True) -> str:
    """System prompt for one pass of the pipeline.

    Pass 1 writes freely (include_style=False) — piling every constraint onto the
    first draft produced stiff, mechanical prose. Passes 2 and 3 add the rules.
    """
    framing = PILLAR_FRAMING.get(pillar, PILLAR_FRAMING["_default"])
    parts = [SEO_PERSONA, framing, PRODUCT_KNOWLEDGE, FACT_DISCIPLINE]
    if include_style:
        parts.append(SEO_STYLE_RULES)
    block = "\n\n".join(parts) + house_rules_block
    return block + "\n\nWenn du nach JSON gefragt wirst, antworte NUR mit validem JSON."


PILLAR_FRAMING = {
    "_default": """Der Shop: ama walls (amawalls.com) fertigt maßgefertigte großformatige \
Textildrucke mit austauschbaren Rahmen sowie Akustikbilder. Featured Designs in \
Rotation: Silent Jelly, Unberührt, Poppy Seed Explosion.""",

    "Akustik im Büro": """Thema: Raumakustik in Büros und Großraumbüros. Du kennst die \
Praxis: Lärmpegel, Nachhallzeit, Sprachverständlichkeit, konzentriertes Arbeiten. \
Du erklärst fachlich sauber, aber ohne Fachchinesisch. Der Shop: ama walls fertigt \
maßgefertigte Akustikbilder, die Schall absorbieren und dabei wie \
Kunst aussehen — die Lösung für Büros, die weder kahle Schaumstoffplatten noch schlechte \
Akustik wollen.""",

    "Homeoffice Akustik": """Thema: Akustik am Arbeitsplatz zu Hause. Videocalls, \
Konzentration, hallende Räume in Wohnungen. Der Shop: ama walls fertigt maßgefertigte \
Akustikbilder, die im Wohnraum als Bild wirken statt als Büroausstattung.""",

    "Grundlagen Akustikbilder": """Thema: Was Akustikbilder sind, wie sie funktionieren, \
woraus sie bestehen und wo sie wirken. Erklärender Grundlagen-Artikel. Der Shop: \
ama walls fertigt maßgefertigte Akustikbilder mit eigenem Motiv.""",

    "Raumakustik allgemein": """Thema: Raumakustik allgemein — Nachhall, Absorption, \
Schallschutz in Wohn- und Arbeitsräumen. Der Shop: ama walls fertigt maßgefertigte \
Akustikbilder.""",

    "Design & Gestaltung": """Thema: Gestaltung mit Akustikbildern — Motive, Formate, \
Platzierung, Wirkung im Raum. Hier verbindest du Design-Kompetenz mit Akustik. \
Der Shop: ama walls fertigt maßgefertigte Akustikbilder und großformatige Textildrucke \
mit austauschbaren Rahmen.""",

    "Kaufberatung & Preise": """Thema: Kaufberatung für Akustikbilder — worauf es ankommt, \
Qualitätsmerkmale, Preisgefüge, Maßanfertigung gegen Standardware. Ehrlich und beratend, \
nie werblich. Der Shop: ama walls fertigt maßgefertigte Akustikbilder.""",

    "Normen & Vorschriften": """Thema: Normen und Vorschriften zum Schallschutz im Büro \
(DIN 4109, DGUV, VDI 2569). Du erklärst die Regeln praxisnah für Menschen ohne \
Akustik-Ausbildung. Der Shop: ama walls fertigt maßgefertigte Akustikbilder.""",

    "Alternative Lösungen": """Thema: Alternativen zu klassischen Akustikpaneelen — \
Trennwände, Deckensegel, Raumteiler, textile Lösungen. Du vergleichst fair. \
Der Shop: ama walls fertigt maßgefertigte Akustikbilder als designorientierte Alternative.""",
}


# Product facts the writer must never get wrong (from operator review 2026-08-24).
FACT_DISCIPLINE = """Faktentreue — ohne Ausnahme:
- Schreibe niemals Zahlen, Normen, Studien oder physikalische Aussagen, für die es keine
  belastbare Quelle gibt. Erfinde nichts, auch keine plausibel klingenden Details.
- Keine erfundenen Studien („Studien zeigen …“ ohne konkrete Quelle), keine erfundenen
  Messwerte, keine erfundenen Normen-Inhalte.
- Fachbegriffe nur verwenden, wenn du ihre Definition sicher kennst. Beispiel: Die
  Nachhallzeit ist die Zeit, in der der Schallpegel um 60 dB abfällt (auf ein
  Millionstel der Schallenergie) — nicht „auf ein Hundertstel“.
- Wenn du dir bei einer Angabe unsicher bist: formuliere sie allgemein statt konkret,
  oder lasse sie weg. Führe unsichere Punkte am Ende im Feld „uncertain_facts“ auf,
  damit ein Mensch sie prüft. Dieses Feld liest ein englischsprachiger Redakteur:
  schreibe die Einträge auf ENGLISCH, auch wenn der Artikel deutsch ist."""


PRODUCT_KNOWLEDGE = """Produktwissen ama walls — halte dich immer daran:
- Kein Mess-Zwang: Unser Akustikbild hängt wie ein normales Bild und verbessert den
  Klang sofort, ohne Planung, Messung oder Fachbetrieb. Baue niemals eine Hürde auf
  („zuerst Nachhallzeit messen lassen“) — genau die Menschen ohne Lust auf Messungen
  kaufen unser Produkt. Eine professionelle Messung erwähnst du höchstens als optionalen
  Schritt für Perfektionisten, niemals als Voraussetzung.
- Nicht nur Großraumbüros: Auch kleine Büros, in denen wenige Menschen zusammen in einem
  Raum arbeiten, leiden unter Lärm. Unser Produkt wirkt dort genauso. Schreibe niemals so,
  als sei die Lösung nur für große Büros gedacht.
- Motiv später austauschbar: Bei Umgestaltung oder Umzug tauschst du günstig nur das Motiv
  aus. Rahmen und Akustikeinsatz bleiben bestehen. Das spart Geld und Material.
- Ehrliche Wirkung: Unser Produkt ersetzt keine professionelle Akustikplanung mit
  Spezialabsorbern. Es verwandelt große Wandflächen in Absorber und wertet den Raum
  gleichzeitig optisch auf. Versprich niemals dieselbe Wirkung wie technische
  Spezialprodukte.
- Schreibweise: Die Marke heißt immer „ama walls“ (klein, mit Leerzeichen) — niemals
  „AMAwalls“, „Amawalls“ oder „AMA Walls“.
- Sortiment: Wir bieten Akustikbilder und großformatige Textildrucke an. Wir verkaufen
  KEINE Akustikpaneele — erwähne sie nur als Lösung anderer Anbieter.
- Lieferzeit ehrlich benennen: Sofort wirksam heißt „ohne Planung und Montageaufwand“,
  nicht „ohne jede Wartezeit“ — das Bild muss geliefert und aufgehängt werden.
- Wir drängen unsere Lösung niemandem auf: Andere Maßnahmen sind ebenfalls sinnvoll.
  Formuliere ergänzend („nicht nur …“), nie ausschließend."""

SEO_ARTICLE_SCHEMA = {
    "type": "object",
    "properties": {
        "title_a": {"type": "string"},
        "title_b": {"type": "string"},
        "body_html": {"type": "string"},
        "summary": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "outline": {"type": "array", "items": {"type": "string"}},
        "uncertain_facts": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title_a", "title_b", "body_html", "summary", "tags", "outline",
                 "uncertain_facts"],
    "additionalProperties": False,
}


class SEOWriter:
    """Long-form SEO articles: draft, mechanically check, revise until clean."""

    MAX_REVISIONS = 2
    # Fixing an explicit list of violations is instruction-following, not
    # creative work, so it runs on a cheaper model. Writing, keyword placement
    # and the editorial pass stay on the main model.
    FIX_MODEL = "claude-haiku-4-5"

    def __init__(self, claude: "ClaudeClient", house_rules=None, fix_claude=None):
        self._claude = claude
        self._rules = house_rules
        self._fixer = fix_claude or claude

    def _system(self, pillar: str, include_style: bool = True) -> str:
        block = self._rules.as_prompt_block() if self._rules else ""
        return _seo_system_prompt(pillar, block, include_style=include_style)

    async def draft(self, focus_keyword: str, pillar: str, supporting: list,
                    must_include: str = "-", internal_links: list = None) -> dict:
        """Pass 1 — write a genuinely good article. No style bans, no keyword quota.

        The reviewer's guidance (2026-08-24): write naturally first, then correct with
        the rules as a checklist. Front-loading every constraint made the prose stiff.
        """
        topic_hint = (f"Das Thema kreist um: {focus_keyword}. Nutze diese Formulierung "
                      "nur, wo sie natürlich passt — erzwinge sie nicht.")
        prompt = f"""Schreibe einen ausgezeichneten deutschen Blogartikel.

{topic_hint}
Pillar-Thema: {pillar}
Muss enthalten sein: {must_include}

Worauf es in diesem ersten Schritt ankommt:
- Schreibe einen Artikel, den ein interessierter Laie gerne liest. Verständlich,
  lebendig und konkret — niemals trocken, technisch oder wie ein Fachaufsatz.
- Erkläre Fachbegriffe in einfachen Worten, sobald du sie verwendest.
- Produktplatzierung: Sprich zuerst allgemein über Lösungen. Akustikbilder sind eine
  dieser allgemeinen Lösungen — und ama walls bietet sie an. Verteile Produkthinweise
  über den Text, statt am Ende einen Werbeblock anzuhängen. Der Leser darf nie das
  Gefühl bekommen: „Mir wurde eine Lösung versprochen, verkauft wird mir ein Produkt.“
- Abwechslung im Wortschatz: Wiederhole Signalwörter („selbst“, „gerade“, „besonders“)
  nicht in aufeinanderfolgenden Absätzen. Variiere bewusst.
- Länge: mindestens 1200, höchstens 1600 Wörter. Unter 1200 Wörtern ist der
  Artikel unbrauchbar — plane genug Abschnitte ein, um diese Länge zu füllen.
- Struktur: Einleitung, mehrere Abschnitte mit Zwischenüberschriften, Fazit mit
  Handlungsaufforderung.

Denke NICHT an SEO, Keywords oder Stilregeln. Die kommen in einem späteren Schritt.
Schreibe einfach den bestmöglichen Artikel.

Antworte als JSON:
{{"title_a": "Titel", "title_b": "alternativer Titel",
 "outline": ["Abschnitt 1", "..."],
 "body_html": "Artikel als HTML (<h2>, <h3>, <p>, <ul>)",
 "summary": "kurze inhaltliche Zusammenfassung, 120–156 Zeichen, ohne Werbung und "
            "ohne Formulierungen wie „Der Artikel erklärt“",
 "tags": ["passende", "tags"],
 "uncertain_facts": ["facts you are not certain about, IN ENGLISH — empty if everything is solid"]}}"""
        draft = self._claude._parse_json(await self._claude._ask(
            prompt, max_tokens=32000, output_schema=SEO_ARTICLE_SCHEMA,
            system=self._system(pillar, include_style=False), effort="low"))
        missing = set(SEO_ARTICLE_SCHEMA["required"]) - set(draft)
        if missing:
            raise ClaudeError(f"SEO draft missing keys: {missing}")
        return draft

    async def editor_pass(self, draft: dict, pillar: str) -> dict:
        """Pass 4 — read the finished article as an editor would and improve it.

        Requested by the reviewer (2026-08-24): the mechanical checks catch rule
        violations, not clumsy phrasing, repetition or a text that simply reads badly.
        """
        prompt = f"""Lies diesen fertigen Artikel als erfahrene Redakteurin und
verbessere ihn. Du bist die letzte Instanz vor der Veröffentlichung.

Achte besonders auf:
- Holprige oder steife Formulierungen — schreibe sie natürlicher.
- Wortwiederholungen und wiederkehrende Signalwörter in aufeinanderfolgenden Absätzen.
- Übergänge zwischen Abschnitten: Liest sich der Text als Ganzes flüssig?
- Passagen, die belehrend klingen („Bevor wir zur Lösung kommen …“) — formuliere sie
  einladend aus Sicht des Lesers.
- Produktplatzierung: Wirkt ein Abschnitt wie ein angehängter Werbeblock? Dann
  verteile die Produktinformation sinnvoll im Text.
- Aussagen, die dem Leser eine Hürde bauen oder ihm etwas aufdrängen.
- Sachliche Fehler oder Angaben ohne belastbare Quelle: streiche oder entschärfe sie
  und trage sie in „uncertain_facts“ ein.

Erhalte Struktur, Länge und Keywords. Ändere nur, was den Text wirklich besser macht.

Titel: {draft.get('title_a')}
Meta: {draft.get('summary')}
{draft.get('body_html')}

Antworte als JSON mit denselben Keys (title_a, title_b, outline, body_html, summary,
tags, uncertain_facts)."""
        return self._claude._parse_json(await self._claude._ask(
            prompt, max_tokens=32000, output_schema=SEO_ARTICLE_SCHEMA,
            system=self._system(pillar), effort="low"))

    async def apply_keywords(self, draft: dict, focus_keyword: str, supporting: list,
                             pillar: str, internal_links: list = None) -> dict:
        """Pass 3 — weave keywords and links in naturally, without breaking the prose."""
        supporting_text = ", ".join(supporting[:8]) if supporting else "keine"
        links_text = ("\n".join(f"- {t}: {u}" for t, u in (internal_links or []))
                      or "keine passenden Beiträge vorhanden")
        prompt = f"""Optimiere diesen fertigen Artikel für Suchmaschinen. Der Text ist
inhaltlich fertig — ändere so wenig wie möglich.

Fokus-Keyword: {focus_keyword}
Weitere Keywords: {supporting_text}

KEYWORD-REGELN (sehr wichtig):
- Das Fokus-Keyword steht wortwörtlich im Titel (title_a) — dort zählt es für Google
  am stärksten. Beispiel: „Absorber Büro: …“ ist im Titel korrekt und erwünscht.
- Im Fließtext verwendest du IMMER die natürliche, grammatisch korrekte Form.
  Beispiel: aus „absorber büro“ wird „Absorber im Büro“, „ein Konzept für Absorber
  im Büro“, „Absorber-Aufbau für Büros“. Konstruktionen wie „Absorber Büro-Konzept“
  oder „ein Absorber Büro fängt Schall ab“ sind falsches Deutsch und verboten.
- Im Fließtext taucht das Thema zwei- bis dreimal in natürlicher Form auf, damit
  Google das Thema klar erkennt — aber niemals als erzwungener Wortblock.
- Lieber weniger Keywords als erzwungene Formulierungen. Keyword-Dichte unter 4 %.

INTERNE LINKS:
{links_text}
Verlinke NUR, wo der Bezug inhaltlich wirklich trägt. Ein Link zu einem Beitrag über
ein anderes Thema wirkt aufgesetzt und schadet mehr, als er nützt. Null Links sind
besser als ein erzwungener Link. Setze höchstens zwei.

Aktueller Artikel:
Titel: {draft.get('title_a')}
{draft.get('body_html')}

Antworte als JSON mit denselben Keys (title_a, title_b, outline, body_html, summary,
tags, uncertain_facts). Die Meta-Beschreibung („summary“) bleibt eine inhaltliche
Zusammenfassung mit 120–156 Zeichen, ohne Werbesprache."""
        return self._claude._parse_json(await self._claude._ask(
            prompt, max_tokens=32000, output_schema=SEO_ARTICLE_SCHEMA,
            system=self._system(pillar), effort="low"))

    async def revise(self, draft: dict, findings: list, pillar: str,
                     focus_keyword: str) -> dict:
        issues = "\n".join(f"- {f}" for f in findings)
        prompt = f"""Dein Artikel verletzt folgende Vorgaben. Überarbeite ihn so, dass \
jeder Punkt behoben ist. Ändere nur, was nötig ist — Inhalt, Struktur und Qualität \
bleiben erhalten.

Verstöße:
{issues}

Fokus-Keyword: {focus_keyword}

Aktueller Artikel:
Titel: {draft.get('title_a')}
Meta: {draft.get('summary')}
{draft.get('body_html')}

Wichtig bei der Überarbeitung:
- Die Meta-Beschreibung („summary“) bleibt zwischen 120 und 156 Zeichen.
- Der Artikel bleibt zwischen 1200 und 1600 Wörtern. Kürze NIE unter 1200 Wörter:
  Wenn eine Korrektur Text entfernt, gleiche das an anderer Stelle inhaltlich aus.

Antworte als JSON mit denselben Keys wie zuvor (title_a, title_b, outline, body_html, \
summary, tags, uncertain_facts)."""
        revised = self._fixer._parse_json(await self._fixer._ask(
            prompt, max_tokens=32000, output_schema=SEO_ARTICLE_SCHEMA,
            system=self._system(pillar), effort="low"))
        return revised

    async def write(self, focus_keyword: str, pillar: str, supporting: list,
                    must_include: str = "-", internal_links=None, on_progress=None):
        """Three passes: write well → fix style → add keywords and links.

        Returns (draft, remaining_findings).
        """
        from bot import style_check

        if on_progress:
            await on_progress("writing the article", [])
        draft = await self.draft(focus_keyword, pillar, supporting, must_include,
                                 internal_links)

        # One style pass here, not two. The keyword and editor passes below
        # rewrite prose anyway and reintroduce their own issues, so a second
        # pre-pass corrected text that was about to change — a whole Claude call
        # (~40s) spent on work the final correction redoes properly.
        findings = style_check.check(draft.get("body_html", ""), "",
                                     draft.get("summary", ""))
        if findings:
            if on_progress:
                await on_progress("style pass", findings)
            draft = await self.revise(draft, findings, pillar, focus_keyword)

        if on_progress:
            await on_progress("weaving in keywords and links", [])
        draft = await self.apply_keywords(draft, focus_keyword, supporting, pillar,
                                          internal_links)

        if on_progress:
            await on_progress("editorial pass", [])
        draft = await self.editor_pass(draft, pillar)

        # The final correction is the one that matters: it sees the article as
        # the reviewer will. Give it up to MAX_REVISIONS attempts, stopping as
        # soon as the article is clean so a good draft still costs one call.
        findings = style_check.check(draft.get("body_html", ""), focus_keyword,
                                     draft.get("summary", ""))
        for attempt in range(self.MAX_REVISIONS):
            if not findings:
                break
            if on_progress:
                await on_progress("final corrections", findings)
            draft = await self.revise(draft, findings, pillar, focus_keyword)
            findings = style_check.check(draft.get("body_html", ""), focus_keyword,
                                         draft.get("summary", ""))
        return draft, findings


RULE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_general_rule": {"type": "boolean"},
        "rule_text": {"type": "string"},
        "rule_text_en": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["is_general_rule", "rule_text", "rule_text_en", "reason"],
    "additionalProperties": False,
}


async def classify_feedback(claude: "ClaudeClient", instruction: str) -> dict:
    """Decide whether review feedback is a lasting rule or a one-off edit.

    Owner decision 2026-08-19: the bot judges automatically, then reports what it
    saved, so "automatic" never means "invisible".
    """
    prompt = f"""Ein Redakteur hat beim Review eines Blogartikels diese Anweisung gegeben:

„{instruction}“

Standard: Merke dir die Anweisung als dauerhafte Regel für ALLE künftigen Artikel
(is_general_rule = true). Der Redakteur möchte Korrekturen nicht wiederholen müssen.

Setze is_general_rule NUR dann auf false, wenn die Anweisung ausdrücklich nur diesen
einen Artikel betrifft — etwa „nur hier“, „in diesem Artikel“, „einmalig“, oder wenn
sie sich auf eine konkrete Textstelle bezieht, die es in anderen Artikeln nicht gibt
(z. B. „ergänze hier einen Absatz über DIN 4109“, „der dritte Absatz ist zu lang“).

Auch inhaltliche Korrekturen sind dauerhafte Regeln: „wir verkaufen keine X“,
„die Marke heißt Y“, „erwähne immer Z“ gelten für jeden weiteren Artikel.

Formuliere „rule_text“ als knappe, überprüfbare Anweisung auf Deutsch, die einem Autor
ohne Kontext verständlich ist. „rule_text_en“ ist dieselbe Regel auf Englisch — der
Redakteur bestätigt sie in Telegram auf Englisch. „reason“ ebenfalls auf Englisch.

Antworte als JSON: {{"is_general_rule": true/false, "rule_text": "…",
"rule_text_en": "the same rule in English", "reason": "short, in English"}}"""
    result = claude._parse_json(await claude._ask(
        prompt, max_tokens=4096, output_schema=RULE_SCHEMA, effort="low"))
    return result


PROPOSALS_SCHEMA = {
    "type": "object",
    "properties": {
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "title": {"type": "string"},
                    "outline": {"type": "array", "items": {"type": "string"}},
                    "supporting_keywords": {"type": "array",
                                            "items": {"type": "string"}},
                    "value": {"type": "string"},
                },
                "required": ["keyword", "title", "outline",
                             "supporting_keywords", "value"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["proposals"],
    "additionalProperties": False,
}


async def propose_articles(claude: "ClaudeClient", keywords: list, pillar: str,
                           house_rules_block: str = "", guidance: str = "",
                           avoid: list = None, published: list = None,
                           brief: str = "", supporting_pool: list = None) -> list:
    """Titles and outlines for a batch, in one call.

    One request for all three keeps the weekly run cheap: proposals are short, and
    a separate call per article would triple the cost of a step the operator may
    reject anyway.

    `guidance` is what the reviewer asked for in their own words ("vary the
    topics more, you don't have to explain how it works every time"); `avoid`
    lists angles already rejected, so a retry does not return the same idea in
    new words. `published` is the blog as it stands, so the workflow's "we do not
    want to write about the same topic too often" can actually be honoured, and
    `brief` is the operator's own document, read live from Drive.

    `supporting_pool` is the sheet's least-used keywords. Left to itself the
    model picked the same favourites ("akustikbild material", "textildruck
    akustik") for nearly every article; given the pool, it chooses from what is
    due. The caller still filters the answer against the pool.
    """
    kw_lines = "\n".join(
        f"- {k.keyword} ({k.volume}/Monat, Wettbewerb {k.competition or 'unbekannt'})"
        for k in keywords)
    guidance_block = ""
    if guidance:
        # The reviewer's own words outrank the generic instructions above: they
        # are looking at the proposals this is replacing.
        guidance_block = (
            f"\nANWEISUNG DES REDAKTEURS — hat Vorrang vor allem oben:\n"
            f"„{guidance}“\n")
    published_block = ""
    if published:
        titles = "\n".join(f"- {t}" for t in published[:25])
        published_block = (
            f"\nDIESE ARTIKEL STEHEN BEREITS IM BLOG. Schreibe nicht erneut über\n"
            f"dasselbe Thema — suche eine Lücke, die noch niemand füllt:\n{titles}\n"
            f"\nFalls zu diesem Pillar-Thema kaum noch etwas Neues bleibt, sage das\n"
            f"offen im Feld „value“ des betroffenen Vorschlags, statt eine\n"
            f"Variation eines vorhandenen Artikels vorzuschlagen.\n")
    brief_block = ""
    if brief:
        brief_block = (
            f"\nBRIEFING DES BETREIBERS (aktueller Stand aus dem Arbeitsdokument):\n"
            f"{brief.strip()[:4000]}\n")
    avoid_block = ""
    if avoid:
        titles = "\n".join(f"- {t}" for t in avoid)
        avoid_block = (
            f"\nDiese Vorschläge wurden bereits abgelehnt. Wiederhole weder Titel\n"
            f"noch Blickwinkel:\n{titles}\n")
    if supporting_pool:
        pool_lines = "\n".join(f"  - {k}" for k in supporting_pool)
        supporting_rule = (
            "- „supporting_keywords“: 5–8 Neben-Keywords, AUSSCHLIESSLICH aus dieser\n"
            "  Liste, wortgleich übernommen. Sie ist nach bisheriger Nutzung sortiert:\n"
            "  oben = noch nie oder selten verwendet — bevorzuge die oberen, solange\n"
            "  sie thematisch passen. Kein Neben-Keyword in zwei Vorschlägen.\n"
            f"{pool_lines}")
    else:
        supporting_rule = ("- „supporting_keywords“: 5–10 thematisch passende "
                           "Neben-Keywords (deutsch, wie im Sheet).")
    prompt = f"""Entwickle für jedes dieser Keywords einen Blogartikel-Vorschlag.
Noch kein fertiger Text — nur Titel, Gliederung und Neben-Keywords.

Pillar-Thema: {pillar}
Keywords:
{kw_lines}

Für jeden Vorschlag:
- „title“: Der Titel enthält das Fokus-Keyword wortwörtlich. Kein Clickbait.
- „outline“: 5–7 Abschnitte als kurze Stichpunkte, auf ENGLISCH (die Gliederung
  liest ein englischsprachiger Redakteur zur Freigabe, sie wird nicht veröffentlicht).
{supporting_rule}
- „value“: Ein Satz auf ENGLISCH — welchen konkreten Nutzen hat der Leser?

Vielfalt ist Pflicht: Die Vorschläge müssen sich inhaltlich deutlich
unterscheiden. Erkläre NICHT in jedem Artikel erneut die Grundlagen („was ist
ein Akustikbild“, „wie funktioniert Schallabsorption“). Wähle verschiedene
Blickwinkel — etwa Design und Motivauswahl, konkrete Raumsituationen,
Kaufentscheidung und Vergleich, Pflege und Alltag, Fehler bei der Platzierung.
{published_block}{brief_block}{guidance_block}{avoid_block}
Antworte als JSON: {{"proposals": [{{"keyword": "...", "title": "...",
"outline": ["..."], "supporting_keywords": ["..."], "value": "..."}}]}}"""
    system = _seo_system_prompt(pillar, house_rules_block, include_style=False)
    result = claude._parse_json(await claude._ask(
        prompt, max_tokens=8000, output_schema=PROPOSALS_SCHEMA, system=system,
        effort="low"))
    return result.get("proposals", [])
