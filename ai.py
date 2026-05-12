# ═══════════════════════════════════════════════════════════
#  ai.py — Intelligence artificielle du bot
#           • Ollama  : répond aux questions (MCQ, fill, audio)
#           • Whisper : transcrit l'audio en texte
# ═══════════════════════════════════════════════════════════

import re
import json
import time
import tempfile
import os

import requests

import config
from utils import log


# ───────────────────────────────────────────────────────────
#  OLLAMA — Appel API + parsing JSON robuste
# ───────────────────────────────────────────────────────────

def ollama_raw(prompt: str) -> str:
    """Envoie un prompt à Ollama, retourne la réponse brute."""
    r = requests.post(config.OLLAMA_URL, json={
        "model":  config.OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
    }, timeout=180)   # 3 min — llama3 + CoT peut être lent
    r.raise_for_status()
    return r.json()["response"].strip()


def parse_json(raw: str) -> dict:
    """
    Extrait le premier JSON valide d'une réponse Ollama.
    Stratégie : cherche les candidats {...} en partant de la fin
    (le JSON final vient après le raisonnement CoT).
    """
    cleaned    = re.sub(r"```(?:json)?\s*", "", raw).strip()
    candidates = list(re.finditer(r'\{[^{}]{1,600}\}', cleaned, re.DOTALL))
    for m in reversed(candidates):
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            continue
    return json.loads(cleaned)   # dernier recours


def ollama_json(prompt: str, fallback_prompt: str = "", retries: int = 2) -> dict:
    """
    Envoie un prompt, parse la réponse JSON.
    En cas d'échec, relance avec fallback_prompt (plus simple) jusqu'à retries fois.
    """
    last_err = None
    for attempt in range(1 + retries):
        p = prompt if attempt == 0 else (fallback_prompt or prompt)
        try:
            raw = ollama_raw(p)
            log(f"  [Ollama raw tail]: ...{raw[-250:]}", "DEBUG")
            return parse_json(raw)
        except Exception as e:
            last_err = e
            log(f"  Ollama parse error (attempt {attempt+1}): {e}", "WARN")
            time.sleep(1)
    raise RuntimeError(f"Ollama échoué après {1+retries} tentatives : {last_err}")


# ───────────────────────────────────────────────────────────
#  MCQ — Question à choix multiple
# ───────────────────────────────────────────────────────────

def ask_mcq(question: str, choices: list) -> int:
    """
    QCM → index 0-based de la bonne réponse.
    Prompt Chain-of-Thought : analyse chaque choix avant de conclure.
    """
    numbered = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(choices))

    prompt = f"""You are an expert English teacher grading a student quiz.

## Question
{question}

## Answer choices
{numbered}

Think step by step:
STEP 1 — What grammar rule or vocabulary concept is tested?
STEP 2 — For each choice, is it correct or incorrect, and why?
STEP 3 — Which ONE choice is the best answer?

Write your final answer on the LAST LINE as JSON:
{{"correct": <number 1-based>, "reason": "<one sentence>"}}"""

    fallback = (
        f"English quiz. Question: {question}\n"
        f"Choices: {', '.join(f'{i+1}={c}' for i,c in enumerate(choices))}\n"
        f'Reply ONLY: {{"correct": <number 1-based>}}'
    )

    data = ollama_json(prompt, fallback)
    idx  = int(data["correct"]) - 1
    return max(0, min(idx, len(choices) - 1))


# ───────────────────────────────────────────────────────────
#  FILL — Analyse d'indice + complétion de phrase
# ───────────────────────────────────────────────────────────

# Regex pour contraintes mécaniques (lettre initiale, longueur)
# que l'on peut vérifier programmatiquement APRÈS la réponse d'Ollama.
def _extract_hard_constraints(hint_clean: str) -> dict:
    """
    Extrait uniquement les contraintes vérifiables mécaniquement :
      - lettre initiale
      - longueur exacte
    Ces deux-là seront vérifiées en post-traitement.
    """
    h = {"letter": "", "length": 0}

    m = re.search(
        r"(?:beginning|starting|begins|starts)\s+with\s+(?:an?\s+)?([a-zA-Z])\b",
        hint_clean, re.IGNORECASE
    )
    if m:
        h["letter"] = m.group(1).lower()
    elif re.fullmatch(r"[a-zA-Z]", hint_clean):
        h["letter"] = hint_clean.lower()

    m = re.search(r"(\d+)\s*[-\s]?(?:letter|lettre)s?", hint_clean, re.IGNORECASE)
    if not m:
        m = re.search(r"\((\d+)\)", hint_clean)
    if m:
        h["length"] = int(m.group(1))

    return h


def parse_hint(hint_raw: str) -> dict:
    """
    Nettoie l'indice brut et extrait les contraintes mécaniques vérifiables.
    L'interprétation sémantique est déléguée à Ollama dans ask_fill_blank.
    """
    clean = re.sub(r"^(Indice|Hint)\s*:\s*", "", hint_raw, flags=re.IGNORECASE).strip()
    clean = clean.rstrip("?.!")
    hard  = _extract_hard_constraints(clean)
    return {
        "full":   clean,
        "letter": hard["letter"],
        "length": hard["length"],
        # word/tense/relation gardés pour compatibilité avec quiz.py qui importe parse_hint
        "word": "", "tense": "", "relation": "", "extra": "",
    }


def _check_constraints(word: str, h: dict) -> list:
    """
    Vérifie les contraintes mécaniques dures (lettre initiale, longueur).
    Retourne la liste des violations (vide = OK).
    """
    violations = []
    if h["letter"] and not word.startswith(h["letter"]):
        violations.append(f'must start with "{h["letter"].upper()}" (yours starts with "{word[0].upper()}")')
    if h["length"] and len(word) != h["length"]:
        violations.append(f'must have exactly {h["length"]} letters (yours has {len(word)})')
    return violations


def ask_fill_blank(question: str, hint_raw: str) -> str:
    """
    Phrase à trou → retourne le mot manquant.

    Architecture à deux étapes :
      ÉTAPE 1 — Ollama interprète librement l'indice dans le contexte de la phrase
                et liste des candidats. Il comprend aussi bien :
                  • "write 'read' in the correct tense"     → read/read(past) → "read"
                  • "A 6-letter word beginning with f (singular)" → flight/friend/…
                  • "A synonym for 'fall'"                  → drop/descend/…
                  • "Use the -ing form of 'go'"             → going
                  • "A word beginning with s"               → scared/surprised/…

      ÉTAPE 2 — Vérification mécanique : lettre initiale + longueur.
                Si violation → relance Ollama avec les candidats invalides exclus.
    """
    h     = parse_hint(hint_raw)
    clean = h["full"]

    log(f"  Indice → '{clean}' | lettre={h['letter'] or '-'} | longueur={h['length'] or '-'}", "INFO")

    # ── Étape 1 : prompt principal ───────────────────────────
    # On donne question + indice complet à Ollama sans re-parser.
    # On lui demande de raisonner explicitement sur ce que l'indice implique.

    hard_constraints = ""
    if h["letter"] and h["length"]:
        hard_constraints = (
            f'\nIMPORTANT: The word MUST start with "{h["letter"].upper()}" '
            f'AND have exactly {h["length"]} letters. Count every letter.'
        )
    elif h["letter"]:
        hard_constraints = (
            f'\nIMPORTANT: The word MUST start with "{h["letter"].upper()}". '
            f'Any other starting letter is wrong.'
        )
    elif h["length"]:
        hard_constraints = (
            f'\nIMPORTANT: The word MUST have exactly {h["length"]} letters. Count carefully.'
        )

    prompt = f"""You are solving an English fill-in-the-blank exercise.

Sentence : {question}
Hint     : {clean}
{hard_constraints}

Your job:
STEP 1 — Read the hint carefully. What does it tell you to do?
         Examples of what hints mean:
         • "write 'read' in the correct tense"  → you must conjugate the verb 'read' to fit the sentence
         • "A synonym for 'fall'"               → find a word that means the same as 'fall'
         • "Use the -ing form of 'go'"          → the answer is 'going'
         • "A 6-letter word beginning with f"   → find a word with 6 letters starting with F
         • "opposite of 'fast'"                 → find an antonym of fast
         • "A word beginning with s"            → the answer starts with S
         • Any other instruction               → follow it literally

STEP 2 — Apply the hint to the sentence. What is the grammatical context?
         (subject/tense/number/part of speech required by the blank)

STEP 3 — List 4-6 candidate words that satisfy BOTH the hint AND the sentence context.
         For each, briefly note why it does or doesn't fit.

STEP 4 — Pick the ONE best word. If the hint specifies hard constraints (letter, length),
         double-check: count the letters of your answer, verify the first letter.

Write your final answer on the LAST LINE as JSON:
{{"word": "<single word>", "hint_understood_as": "<what you understood the hint to mean>", "why": "<one sentence>"}}

RULES: one word · no spaces · lower case unless proper noun"""

    fallback = (
        f'Sentence: {question}\n'
        f'Hint: {clean}\n'
        f'Reply ONLY: {{"word": "<single word that satisfies the hint>"}}'
    )

    data = ollama_json(prompt, fallback)
    word = data.get("word", "").strip().strip('"').strip("'").lower()

    log(f"  Ollama interprète l'indice comme: '{data.get('hint_understood_as', '?')}'", "INFO")
    log(f"  → Mot proposé: '{word}'", "INFO")

    # Nettoie si plusieurs mots retournés
    if " " in word:
        tokens = word.split()
        def score(t: str) -> int:
            s = 0
            if h["letter"] and t.startswith(h["letter"]): s += 2
            if h["length"] and len(t) == h["length"]:     s += 2
            return s
        word = max(tokens, key=score)

    # ── Étape 2 : vérification mécanique ────────────────────
    violations = _check_constraints(word, h)

    if violations:
        viol_str = " AND ".join(violations)
        log(f"  ⚠ Contraintes violées par '{word}': {viol_str} → relance", "WARN")

        # Aide Ollama à trouver des mots respectant les contraintes mécaniques
        seed_hint = ""
        if h["letter"] and h["length"]:
            seed_hint = (
                f'Think of ALL English words you know that start with '
                f'"{h["letter"].upper()}" and have exactly {h["length"]} letters '
                f'(e.g. {h["length"]}-letter words: count them). '
                f'List at least 6 such words, then pick the one that fits the sentence and the hint.'
            )
        elif h["letter"]:
            seed_hint = (
                f'List 6 English words starting with "{h["letter"].upper()}" '
                f'that could fit the sentence, then pick the best one.'
            )
        elif h["length"]:
            seed_hint = (
                f'List 6 English words with exactly {h["length"]} letters '
                f'that could fit the sentence, then pick the best one.'
            )

        retry_prompt = f"""Fill in the blank in this English sentence:
{question}

Hint: {clean}

Your previous answer "{word}" is WRONG because it {viol_str}.
DO NOT use "{word}" again.

{seed_hint}

After listing candidates, pick the ONE word that:
1. Satisfies the hint: "{clean}"
2. Fits the sentence grammatically and semantically
3. Respects the hard constraints: {viol_str.replace("must", "").strip()}

Reply ONLY with valid JSON on a single line:
{{"word": "<correct single word>", "letter_count": <number>, "first_letter": "<letter>"}}"""

        try:
            data2    = ollama_json(retry_prompt)
            w2       = data2.get("word", "").strip().lower().split()[0]
            viol2    = _check_constraints(w2, h)
            if not viol2:
                log(f"  ✓ Relance réussie: '{w2}'", "INFO")
                word = w2
            else:
                log(f"  ✗ Relance échouée ({w2}, violations: {viol2}) → garde '{word}'", "WARN")
        except Exception as e:
            log(f"  ✗ Erreur relance: {e}", "WARN")

    return word
    clean = re.sub(r"^(Indice|Hint)\s*:\s*", "", hint_raw, flags=re.IGNORECASE).strip()
    clean = clean.rstrip("?.!")

    h = {
        "full":     clean,
        "letter":   "",
        "length":   0,
        "word":     "",
        "tense":    "",
        "relation": "",
        "extra":    "",
    }
    if not clean:
        return h

    # ── Lettre initiale ──────────────────────────────────────
    m = re.search(
        r"(?:beginning|starting|begins|starts)\s+with\s+(?:an?\s+)?([a-zA-Z])\b",
        clean, re.IGNORECASE
    )
    if m:
        h["letter"] = m.group(1).lower()
    elif re.fullmatch(r"[a-zA-Z]", clean):
        h["letter"] = clean.lower()

    # ── Longueur (nombre de lettres) ─────────────────────────
    m = re.search(r"(\d+)\s*[-\s]?(?:letter|lettre)s?", clean, re.IGNORECASE)
    if not m:
        m = re.search(r"\((\d+)\)", clean)
    if m:
        h["length"] = int(m.group(1))

    # ── Mot de base entre guillemets ─────────────────────────
    m = re.search(r"['\u2018\u2019\u201c\u201d\"]([a-zA-Z]+)['\u2018\u2019\u201c\u201d\"]", clean)
    if m:
        candidate = m.group(1).lower()
        stopwords = {"a", "an", "the", "this", "that", "it",
                     "he", "she", "we", "they", "i", "you"}
        if candidate not in stopwords:
            h["word"] = candidate

    # ── Relation sémantique ──────────────────────────────────
    if re.search(r"synonym", clean, re.IGNORECASE):
        h["relation"] = "synonym"
    elif re.search(r"opposite|antonym", clean, re.IGNORECASE):
        h["relation"] = "antonym"

    # ── Temps verbal / forme grammaticale ────────────────────
    for kw, val in [
        ("past participle", "past_participle"),
        ("past tense",      "past"),
        ("preterit",        "past"),
        ("simple past",     "past"),
        ("present perfect", "present_perfect"),
        ("present tense",   "present"),
        ("present",         "present"),
        ("perfect",         "past_participle"),
        ("continuous",      "continuous"),
        ("progressive",     "continuous"),
        ("-ing form",       "continuous"),
        ("gerund",          "gerund"),
        ("passive",         "passive"),
        ("correct form",    "correct_form"),
        ("right form",      "correct_form"),
        ("right tense",     "correct_form"),
    ]:
        if kw in clean.lower():
            h["tense"] = val
            break

    # ── Extra : nuances grammaticales ────────────────────────
    for pattern in [
        r"in the singular", r"singular form", r"plural form", r"in the plural",
        r"comparative", r"superlative", r"infinitive", r"imperative",
        r"third person", r"first person", r"negative form",
    ]:
        m = re.search(pattern, clean, re.IGNORECASE)
        if m:
            h["extra"] += (" " + m.group(0).strip()).strip()

    h["extra"] = h["extra"].strip()
    return h


def _build_constraints_block(h: dict) -> str:
    """
    Construit un bloc de contraintes clair et exhaustif à partir du dict hint.
    Toutes les contraintes détectées sont listées — aucune n'est ignorée.
    """
    lines = []

    if h["word"] and h["relation"] == "synonym":
        lines.append(f'• The missing word is a SYNONYM of "{h["word"]}" (same meaning, different word).')
    elif h["word"] and h["relation"] == "antonym":
        lines.append(f'• The missing word is the OPPOSITE of "{h["word"]}".')
    elif h["word"] and h["tense"]:
        tense_desc = {
            "past":             f'PAST TENSE of "{h["word"]}" (e.g. go→went, break→broke, be→was/were)',
            "past_participle":  f'PAST PARTICIPLE of "{h["word"]}" (e.g. go→gone, break→broken, be→been)',
            "present_perfect":  f'PAST PARTICIPLE of "{h["word"]}" used in present perfect',
            "present":          f'PRESENT TENSE of "{h["word"]}" (correct conjugation for the subject)',
            "continuous":       f'-ING form of "{h["word"]}" (e.g. run→running)',
            "gerund":           f'-ING form of "{h["word"]}"',
            "passive":          f'PASSIVE form of "{h["word"]}"',
            "correct_form":     (
                f'CORRECT grammatical form of "{h["word"]}" for this sentence.\n'
                f'  Forms of "be": am/is/are/was/were/been/being\n'
                f'  Forms of "have": have/has/had\n'
                f'  Forms of "do": do/does/did'
            ),
        }.get(h["tense"], f'correct form of "{h["word"]}" ({h["tense"]})')
        lines.append(f'• The missing word is the {tense_desc}.')
    elif h["word"]:
        lines.append(f'• The missing word is a form of "{h["word"]}" — choose the form that fits the sentence.')

    if h["letter"]:
        lines.append(f'• It MUST start with the letter "{h["letter"].upper()}" — any other starting letter is WRONG.')

    if h["length"]:
        lines.append(f'• It has EXACTLY {h["length"]} letters — count carefully.')

    if h["extra"]:
        lines.append(f'• Additional constraint: {h["extra"]}.')

    if not lines:
        # Indice libre : on le passe tel quel comme instruction
        lines.append(f'• Hint: "{h["full"]}" — follow this instruction literally to find the word.')

    return "\n".join(lines)


def _check_constraints(word: str, h: dict) -> list:
    """
    Vérifie toutes les contraintes dures sur le mot retourné.
    Retourne la liste des contraintes violées (vide = tout OK).
    """
    violations = []
    if h["letter"] and not word.startswith(h["letter"]):
        violations.append(f'starts with "{h["letter"].upper()}" (got "{word[0].upper()}")')
    if h["length"] and len(word) != h["length"]:
        violations.append(f'has exactly {h["length"]} letters (got {len(word)})')
    return violations


def ask_fill_blank(question: str, hint_raw: str) -> str:
    """
    Phrase à trou → retourne le mot manquant.

    Pipeline :
      1. parse_hint()            → extrait TOUTES les contraintes (lettre, longueur,
                                   forme verbale, synonyme, extra…)
      2. _build_constraints_block() → traduit en instructions précises pour Ollama
      3. Prompt fusionné         → question + indice reformulé comme une complétion
                                   naturelle, CoT guidé par les contraintes
      4. _check_constraints()    → vérifie lettre initiale ET longueur
      5. Relance ciblée          → si violation, relance avec les contraintes violées
                                   en avant-plan et une liste de candidats possibles
    """
    h           = parse_hint(hint_raw)
    constraints = _build_constraints_block(h)

    log(f"  Indice parsé → lettre={h['letter'] or '-'} | longueur={h['length'] or '-'} "
        f"| mot={h['word'] or '-'} | tense={h['tense'] or '-'} "
        f"| relation={h['relation'] or '-'} | extra={h['extra'] or '-'}", "INFO")

    # Prompt principal : question + indice fusionnés en une complétion naturelle
    prompt = f"""You are solving an English fill-in-the-blank exercise.

Sentence: {question}

The hint tells you exactly what the missing word must be:
{constraints}

Think step by step:
STEP 1 — What is the semantic context of the sentence? What type of word fits the blank?
STEP 2 — Apply EVERY constraint from the hint simultaneously. List 3-5 candidate words.
STEP 3 — Eliminate candidates that violate any constraint (wrong letter, wrong length, wrong form...).
STEP 4 — Pick the ONE word that satisfies ALL constraints and makes the sentence grammatically correct.

Write your final answer on the LAST LINE as JSON:
{{"word": "<single word>", "letter_check": "<first letter of your word>", "length_check": <number of letters>, "why": "<one sentence>"}}

ABSOLUTE RULES:
- ONE word only, no spaces, no punctuation
- Lower case unless it is a proper noun
- The word MUST satisfy every constraint listed above"""

    fallback = (
        f'Fill the blank in: {question}\n'
        f'Constraints: {constraints}\n'
        f'Reply ONLY with valid JSON: {{"word": "<single word>"}}'
    )

    data = ollama_json(prompt, fallback)
    word = data.get("word", "").strip().strip('"').strip("'").lower()

    # Nettoie si plusieurs mots retournés
    if " " in word:
        tokens = word.split()
        # Préfère le token qui satisfait le plus de contraintes
        def score(t: str) -> int:
            s = 0
            if h["letter"] and t.startswith(h["letter"]): s += 2
            if h["length"] and len(t) == h["length"]:     s += 2
            return s
        word = max(tokens, key=score)

    # ── Vérification des contraintes dures ──────────────────
    violations = _check_constraints(word, h)

    if violations:
        log(f"  ⚠ Contraintes violées par '{word}': {violations} → relance ciblée", "WARN")

        # Construit un prompt de relance très focalisé
        viol_str = " AND ".join(violations)
        cands_prompt = ""
        if h["letter"] and h["length"]:
            cands_prompt = (
                f'Think of English words that start with "{h["letter"].upper()}" '
                f'AND have exactly {h["length"]} letters. '
                f'Examples of {h["length"]}-letter words starting with "{h["letter"].upper()}": '
                f'list 5 then pick the one that fits the sentence.'
            )
        elif h["letter"]:
            cands_prompt = f'Only consider words that start with "{h["letter"].upper()}".'
        elif h["length"]:
            cands_prompt = f'Only consider words with exactly {h["length"]} letters.'

        retry_prompt = f"""Fill in the blank in this sentence with ONE word:
{question}

Your previous answer "{word}" was WRONG because it does not satisfy: {viol_str}.

{cands_prompt}

Full constraints reminder:
{constraints}

{f'Hint (original): "{h["full"]}"' if h["full"] else ""}

Reply ONLY with valid JSON on a single line:
{{"word": "<correct word>", "why": "<why this satisfies all constraints>"}}"""

        try:
            data2    = ollama_json(retry_prompt)
            w2       = data2.get("word", "").strip().lower().split()[0]
            viol2    = _check_constraints(w2, h)
            if not viol2:
                log(f"  ✓ Relance réussie: '{w2}'", "INFO")
                word = w2
            else:
                log(f"  ✗ Relance échouée aussi ({w2}, violations: {viol2}) → garde '{word}'", "WARN")
        except Exception as e:
            log(f"  ✗ Erreur relance: {e}", "WARN")

    return word


# ───────────────────────────────────────────────────────────
#  AUDIO — Whisper + MCQ sur transcription
# ───────────────────────────────────────────────────────────

_whisper_cache = None

def get_whisper():
    global _whisper_cache
    if _whisper_cache is None:
        import whisper
        log(f"Chargement Whisper '{config.WHISPER_MODEL}'...", "INFO")
        _whisper_cache = whisper.load_model(config.WHISPER_MODEL)
    return _whisper_cache


def transcribe_audio(path: str) -> str:
    """Transcrit un fichier audio en texte anglais via Whisper."""
    try:
        result = get_whisper().transcribe(path, language="en", fp16=False)
        return result["text"].strip()
    except Exception as e:
        log(f"Whisper erreur: {e}", "WARN")
        return ""


def ask_audio_mcq(transcript: str, question: str, choices: list) -> int:
    """Compréhension orale → index 0-based de la bonne réponse."""
    numbered = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(choices))
    has      = bool(transcript and transcript.strip() and transcript != "audio non disponible")

    audio_part = f'Transcript: "{transcript}"' if has else "Transcript: (unavailable)"
    prompt = (
        f"{audio_part}\n\n"
        f"Question: {question}\n\n"
        f"Choices:\n{numbered}\n\n"
        f"Which choice best answers the question based on the transcript?\n"
        f'Write your final answer on the LAST LINE as JSON:\n'
        f'{{"correct": <number 1-based>, "why": "<reason>"}}'
    )
    fallback = (
        f"Question: {question}. "
        f"Choices: {', '.join(f'{i+1}={c}' for i,c in enumerate(choices))}. "
        f'Reply ONLY: {{"correct": <number>}}'
    )

    data = ollama_json(prompt, fallback)
    idx  = int(data["correct"]) - 1
    return max(0, min(idx, len(choices) - 1))