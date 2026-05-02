"""
My7Speaking Bot — Automatisation complète (version Ollama/gratuite)
Objectif : accumuler 31h de log time sur my7speaking.com

Usage:
    python bot.py
    python bot.py --headless              # sans fenêtre visible
    python bot.py --rate 0.90             # 90% de bonnes réponses
    python bot.py --max-quizzes 50        # s'arrête après 50 quiz
    python bot.py --model mistral         # changer le modèle Ollama
    python bot.py --whisper small         # meilleure transcription audio

Prérequis :
    pip install playwright requests openai-whisper torch
    playwright install firefox
    ollama pull llama3
"""

import asyncio
import random
import time
import re
import os
import json
import argparse
import tempfile
import traceback
import requests
from pathlib import Path

from playwright.async_api import async_playwright, Page

# ═══════════════════════════════════════════════════════════════════════════════
#  CONFIG — Modifie ici
# ═══════════════════════════════════════════════════════════════════════════════

EMAIL    = ""
PASSWORD = ""

BASE_URL            = "https://user.7speaking.com"
CORRECT_ANSWER_RATE = 0.99    # 0.99 = presque toujours correct (1% d'erreur volontaire)
WHISPER_MODEL       = "base"  # tiny | base | small | medium
HEADLESS            = False

OLLAMA_URL   = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3"

# Délais humains (en secondes)
THINK = (5.0, 12.0)   # temps de "réflexion" avant de répondre — contribue au log time
CLICK = (0.3, 0.9)    # micro-pause avant chaque clic
NAV   = (1.5, 3.0)    # attente après navigation


# ═══════════════════════════════════════════════════════════════════════════════
#  LOGGING COLORÉ
# ═══════════════════════════════════════════════════════════════════════════════

def log(msg: str, level: str = "INFO") -> None:
    colors = {
        "INFO":  "\033[94m",
        "OK":    "\033[92m",
        "WARN":  "\033[93m",
        "ERR":   "\033[91m",
        "STEP":  "\033[95m",
        "DEBUG": "\033[90m",
    }
    reset = "\033[0m"
    print(f"{colors.get(level, '')}[{level}] {msg}{reset}")

def human_sleep(lo: float, hi: float) -> None:
    time.sleep(random.uniform(lo, hi))

def maybe_wrong(correct_idx: int, total: int) -> int:
    """Retourne l'index à cliquer — bon ou volontairement faux selon CORRECT_ANSWER_RATE."""
    if random.random() < CORRECT_ANSWER_RATE:
        return correct_idx
    others = [i for i in range(total) if i != correct_idx]
    return random.choice(others) if others else correct_idx


# ═══════════════════════════════════════════════════════════════════════════════
#  OLLAMA — Appel API et parsing JSON
# ═══════════════════════════════════════════════════════════════════════════════

def ollama_raw(prompt: str) -> str:
    """Envoie un prompt à Ollama et retourne la réponse brute."""
    r = requests.post(OLLAMA_URL, json={
        "model":  OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
    }, timeout=90)
    r.raise_for_status()
    return r.json()["response"].strip()

def parse_json_from_response(raw: str) -> dict:
    """
    Extrait le premier objet JSON valide d'une réponse Ollama.
    Gère : blocs ```json```, texte avant/après, JSON imbriqués.
    """
    # Supprime les blocs markdown
    cleaned = re.sub(r"```(?:json)?", "", raw).strip()
    # Cherche tous les candidats {...} dans l'ordre d'apparition
    for match in re.finditer(r'\{[^{}]*\}', cleaned, re.DOTALL):
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            continue
    # Dernier recours : parse direct
    return json.loads(cleaned)

def ollama_json(prompt: str, retries: int = 3) -> dict:
    """
    Envoie un prompt, parse la réponse en JSON.
    Réessaie jusqu'à `retries` fois en cas d'échec de parsing.
    """
    last_err = None
    for attempt in range(retries):
        try:
            raw = ollama_raw(prompt)
            log(f"  [Ollama attempt {attempt+1}] raw tail: {raw[-300:]}", "DEBUG")
            return parse_json_from_response(raw)
        except Exception as e:
            last_err = e
            log(f"  Ollama parse error (attempt {attempt+1}): {e}", "WARN")
            time.sleep(1)
    raise RuntimeError(f"Ollama échoué après {retries} tentatives : {last_err}")


# ═══════════════════════════════════════════════════════════════════════════════
#  PROMPTS — MCQ, FILL, AUDIO
# ═══════════════════════════════════════════════════════════════════════════════

# ── MCQ ────────────────────────────────────────────────────────────────────────

def ask_mcq(question: str, choices: list) -> int:
    """
    QCM → index 0-based de la bonne réponse.

    Stratégie : prompt en chaîne de pensée (Chain-of-Thought).
    On force le modèle à analyser chaque choix avant de conclure,
    ce qui réduit drastiquement les erreurs de llama3.
    """
    numbered = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(choices))

    prompt = f"""You are an expert English teacher grading a student quiz.

## Question
{question}

## Answer choices
{numbered}

## Your task
Think step by step BEFORE giving your final answer:

STEP 1 — Understand the question:
What grammatical structure or vocabulary concept is being tested?
(verb tense, collocation, preposition, synonym, word form, etc.)

STEP 2 — Analyse each choice:
For each numbered choice, write one line explaining why it is correct or incorrect.
Consider: grammar, spelling, meaning, collocation, register.

STEP 3 — Eliminate wrong answers:
Cross out choices that are clearly wrong.

STEP 4 — Pick the best answer:
Among the remaining choices, which one is the most natural and correct in English?

## Output
After your reasoning, write your final answer on the LAST LINE as valid JSON with no extra text:
{{"correct": <number 1-based>, "reason": "<one short sentence>"}}"""

    data = ollama_json(prompt)
    idx = int(data["correct"]) - 1
    return max(0, min(idx, len(choices) - 1))


# ── FILL ───────────────────────────────────────────────────────────────────────

def parse_hint(hint_raw: str) -> dict:
    """
    Analyse le texte brut de l'indice et retourne un dict structuré :
    {
        "full":    texte complet nettoyé,
        "letter":  première lettre si mentionnée (sinon ""),
        "length":  nombre de lettres si mentionné (sinon 0),
        "word":    mot à conjuguer/transformer si mentionné (sinon ""),
        "tense":   indication de temps verbal (sinon ""),
        "type":    "letter" | "length" | "word_form" | "definition" | "unknown"
    }
    """
    # Nettoie le préfixe "Indice :" (français) ou "Hint :" (anglais)
    clean = re.sub(r"^(Indice|Hint)\s*:\s*", "", hint_raw, flags=re.IGNORECASE).strip()

    result = {
        "full":   clean,
        "letter": "",
        "length": 0,
        "word":   "",
        "tense":  "",
        "type":   "unknown",
    }

    if not clean:
        return result

    # Type 1 : lettre initiale — "beginning with an s" / "starting with d" / juste "s"
    m = re.search(
        r"(?:beginning|starting)\s+with\s+(?:an?\s+)?([a-zA-Z])\b"
        r"|^([a-zA-Z])$",
        clean, re.IGNORECASE
    )
    if m:
        result["letter"] = (m.group(1) or m.group(2)).lower()
        result["type"]   = "letter"
        return result

    # Type 2 : nombre de lettres — "4-letter word" / "4 lettres" / "(5)"
    m = re.search(r"(\d+)\s*(?:-\s*)?(?:letter|lettre)", clean, re.IGNORECASE)
    if not m:
        m = re.search(r"\((\d+)\)", clean)
    if m:
        result["length"] = int(m.group(1))
        result["type"]   = "length"
        # Peut aussi contenir une lettre
        m2 = re.search(r"(?:beginning|starting)\s+with\s+(?:an?\s+)?([a-zA-Z])", clean, re.IGNORECASE)
        if m2:
            result["letter"] = m2.group(1).lower()
        return result

    # Type 3 : mot à conjuguer/transformer — "use 'break'" / "verb: break"
    m = re.search(r"(?:use|verb|word)[:\s]+['\"]?([a-zA-Z]+)['\"]?", clean, re.IGNORECASE)
    if m:
        result["word"] = m.group(1).lower()
        result["type"] = "word_form"
        # Cherche l'indication de temps
        tense_m = re.search(
            r"(past|present|future|perfect|continuous|passive|tense|simple|gerund|participle)",
            clean, re.IGNORECASE
        )
        if tense_m:
            result["tense"] = tense_m.group(1).lower()
        return result

    # Type 4 : définition/synonyme — tout le reste est une instruction
    result["type"] = "definition"
    return result


def build_hint_block(hint_info: dict) -> str:
    """Construit le bloc d'instructions de l'indice pour le prompt Ollama."""
    if not hint_info["full"]:
        return "No hint provided. Use grammar and context to find the best word."

    lines = [f'HINT: "{hint_info["full"]}"', "", "Hint interpretation:"]

    if hint_info["type"] == "letter":
        lines.append(f'→ The missing word MUST start with the letter "{hint_info["letter"].upper()}".')
        lines.append("  Only consider words that begin with this letter.")

    elif hint_info["type"] == "length":
        lines.append(f'→ The missing word has exactly {hint_info["length"]} letters.')
        if hint_info["letter"]:
            lines.append(f'→ It also starts with "{hint_info["letter"].upper()}".')

    elif hint_info["type"] == "word_form":
        lines.append(f'→ The missing word is a form of "{hint_info["word"]}".')
        if hint_info["tense"]:
            lines.append(f'→ Use the {hint_info["tense"]} form.')
        lines.append(
            '  Examples: if the word is "break" and tense is past → "broke"; '
            'if passive past → "broken"; gerund → "breaking".'
        )

    elif hint_info["type"] == "definition":
        lines.append("→ The hint is a definition, synonym, or instruction. Apply it literally.")
        lines.append(f'  Hint says: "{hint_info["full"]}"')

    return "\n".join(lines)


def ask_fill_blank(question: str, hint_raw: str) -> str:
    """
    Phrase à trou → retourne le mot manquant (str).

    Gère tous les types d'indices :
      - Lettre initiale  : "A word beginning with an s"  → "suit", "show", ...
      - Nombre lettres   : "A 4-letter word"             → compte les lettres
      - Conjugaison      : "Use 'break' in past tense"   → "broke"
      - Définition       : "A synonym for 'fall'"        → "drop", "decline", ...
      - Instruction      : "Use the passive voice"       → forme passive
    """
    hint_info  = parse_hint(hint_raw)
    hint_block = build_hint_block(hint_info)

    prompt = f"""You are an expert English teacher completing a fill-in-the-blank exercise.

## Sentence (the blank is marked with ____)
{question}

## {hint_block}

## Your task — think step by step:

STEP 1 — Analyse the sentence:
What part of speech fills the blank? (noun, verb, adjective, adverb, preposition...)
What does the context tell you about the meaning needed?

STEP 2 — Apply the hint:
Based on the hint type, narrow down your candidates.
{"IMPORTANT: Your answer MUST start with the letter: " + hint_info["letter"].upper() + "." if hint_info["letter"] else ""}
{"IMPORTANT: Your answer MUST have exactly " + str(hint_info["length"]) + " letters." if hint_info["length"] else ""}
{"IMPORTANT: Transform the word \"" + hint_info["word"] + "\" into the correct form." if hint_info["word"] else ""}

STEP 3 — Verify:
Does your chosen word fit grammatically? Does it make the sentence natural?
{"Does it start with " + hint_info["letter"].upper() + "?" if hint_info["letter"] else ""}
{"Does it have " + str(hint_info["length"]) + " letters?" if hint_info["length"] else ""}

STEP 4 — Final answer:
Write your final answer on the LAST LINE as valid JSON with no extra text:
{{"word": "<single word>", "reason": "<one short sentence>"}}

RULES:
- ONE single word only — no spaces, no phrases
- Do NOT include the full sentence in "word"
- Lower case unless it is a proper noun"""

    data    = ollama_json(prompt)
    word    = data["word"].strip().strip('"').strip("'").lower()

    # Sécurité 1 : si le modèle renvoie plusieurs mots, choisir le bon
    if " " in word:
        tokens = word.split()
        if hint_info["letter"]:
            candidates = [t for t in tokens if t.startswith(hint_info["letter"])]
            word = candidates[0] if candidates else tokens[0]
        else:
            word = tokens[0]

    # Sécurité 2 : vérification de la lettre initiale
    if hint_info["letter"] and word and not word.startswith(hint_info["letter"]):
        log(f"  ⚠ Lettre attendue '{hint_info['letter']}' mais mot '{word}' → demande correction", "WARN")
        # Relance avec contrainte renforcée
        prompt2 = f"""The missing word in this sentence must start with the letter "{hint_info["letter"].upper()}".

Sentence: {question}

Give me one single English word starting with "{hint_info["letter"].upper()}" that fills the blank correctly.

Reply ONLY with JSON: {{"word": "<single word starting with {hint_info['letter'].upper()}>"}}"""
        try:
            data2 = ollama_json(prompt2)
            word2 = data2["word"].strip().lower().split()[0]
            if word2.startswith(hint_info["letter"]):
                word = word2
        except Exception:
            pass

    return word


# ── AUDIO MCQ ─────────────────────────────────────────────────────────────────

def ask_audio_mcq(transcript: str, question: str, choices: list) -> int:
    """Compréhension orale → index 0-based de la bonne réponse."""
    numbered = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(choices))
    has_transcript = bool(transcript and transcript.strip() and transcript != "audio non disponible")

    audio_section = (
        f'## Audio transcript\n"{transcript}"'
        if has_transcript
        else "## Audio transcript\n(unavailable — use your English knowledge)"
    )

    prompt = f"""You are an expert English teacher grading a listening comprehension exercise.

{audio_section}

## Question
{question}

## Answer choices
{numbered}

## Your task
{"Base your answer on what the transcript says." if has_transcript else "Since the transcript is unavailable, use the question context and your English knowledge."}

STEP 1 — What does the transcript say about this topic? (or what does the question imply?)
STEP 2 — Eliminate choices that contradict the transcript or are factually wrong.
STEP 3 — Pick the best remaining choice.

Write your final answer on the LAST LINE as valid JSON:
{{"correct": <number 1-based>, "reason": "<one short sentence>"}}"""

    data = ollama_json(prompt)
    idx  = int(data["correct"]) - 1
    return max(0, min(idx, len(choices) - 1))


# ═══════════════════════════════════════════════════════════════════════════════
#  WHISPER — Transcription audio
# ═══════════════════════════════════════════════════════════════════════════════

_whisper_model_cache = None

def get_whisper_model():
    global _whisper_model_cache
    if _whisper_model_cache is None:
        import whisper
        log(f"Chargement du modèle Whisper '{WHISPER_MODEL}'...", "INFO")
        _whisper_model_cache = whisper.load_model(WHISPER_MODEL)
    return _whisper_model_cache

def transcribe_audio(path: str) -> str:
    """Transcrit un fichier audio en texte anglais via Whisper."""
    try:
        model  = get_whisper_model()
        result = model.transcribe(path, language="en", fp16=False)
        return result["text"].strip()
    except Exception as e:
        log(f"Whisper erreur: {e}", "WARN")
        return ""

async def download_audio_file(page: Page, src: str) -> str:
    """Télécharge un fichier audio et retourne son chemin temporaire."""
    audio_bytes = await page.evaluate(f"""
        async () => {{
            const response = await fetch("{src}");
            const buffer   = await response.arrayBuffer();
            return Array.from(new Uint8Array(buffer));
        }}
    """)
    suffix = ".mp3" if ".mp3" in src.lower() else ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(bytes(audio_bytes))
        return f.name


# ═══════════════════════════════════════════════════════════════════════════════
#  CLIC ROBUSTE
# ═══════════════════════════════════════════════════════════════════════════════

async def robust_click(page: Page, element, label: str = "") -> bool:
    """
    Clic fiable en 4 tentatives progressives :
      1. Playwright natif + scroll  (propre, déclenche tous les events React)
      2. Click avec force=True      (ignore les éléments partiellement couverts)
      3. JS MouseEvent dispatch     (contourne les overlays/wrappers React)
      4. JS .click() direct         (dernier recours absolu)
    Retourne True dès qu'une tentative réussit.
    """
    if element is None:
        log(f"  robust_click: élément None ({label})", "WARN")
        return False

    # ── Tentative 1 : Playwright natif ────────────────────────────────────────
    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.2)
        await element.click(timeout=6000)
        log(f"  ✓ clic natif: {label}", "INFO")
        return True
    except Exception as e1:
        log(f"  ✗ clic natif échoué ({label}): {type(e1).__name__}", "WARN")

    # ── Tentative 2 : click forcé ─────────────────────────────────────────────
    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.4)
        await element.click(force=True, timeout=6000)
        log(f"  ✓ clic forcé: {label}", "INFO")
        return True
    except Exception as e2:
        log(f"  ✗ clic forcé échoué ({label}): {type(e2).__name__}", "WARN")

    # ── Tentative 3 : JS MouseEvent complet ──────────────────────────────────
    try:
        await element.evaluate("""el => {
            el.scrollIntoView({block: 'center'});
            ['mouseenter','mouseover','mousedown','mouseup','click'].forEach(type => {
                el.dispatchEvent(new MouseEvent(type, {
                    bubbles: true, cancelable: true, view: window
                }));
            });
        }""")
        log(f"  ✓ clic JS MouseEvent: {label}", "INFO")
        return True
    except Exception as e3:
        log(f"  ✗ clic JS MouseEvent échoué ({label}): {type(e3).__name__}", "WARN")

    # ── Tentative 4 : JS .click() direct ─────────────────────────────────────
    try:
        await element.evaluate("el => el.click()")
        log(f"  ✓ clic JS direct: {label}", "INFO")
        return True
    except Exception as e4:
        log(f"  ✗ clic JS direct échoué ({label}): {type(e4).__name__}", "ERR")

    return False

async def robust_click_selector(page: Page, selector: str, timeout: int = 5000) -> bool:
    """Attend un sélecteur visible et clique dessus avec robust_click."""
    try:
        el = await page.wait_for_selector(selector, state="visible", timeout=timeout)
        if el and await el.is_enabled():
            return await robust_click(page, el, selector[:60])
    except Exception:
        pass
    return False


# ═══════════════════════════════════════════════════════════════════════════════
#  LOGIN
# ═══════════════════════════════════════════════════════════════════════════════

async def login(page: Page) -> None:
    log("Connexion à My7Speaking...", "STEP")
    await page.goto(BASE_URL, wait_until="networkidle")
    await asyncio.sleep(2)

    # Clique sur le bouton de connexion s'il existe
    for sel in [
        "a[href*='login']", "a[href*='connexion']",
        "button:has-text('Se connecter')", "a:has-text('Se connecter')",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, "bouton login")
            await asyncio.sleep(1.5)
            break

    # Rempli l'identifiant
    for sel in [
        "#l_input", "input[name='username']", "input[type='email']",
        "input[name='email']", "input[placeholder*='username']",
        "input[placeholder*='mail']", "#email", "#username",
    ]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            await inp.click()
            await inp.fill(EMAIL)
            log(f"Identifiant rempli via: {sel}", "OK")
            break

    await asyncio.sleep(0.5)

    # Rempli le mot de passe
    for sel in ["input[type='password']", "input[name='password']", "#password"]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            await inp.fill(PASSWORD)
            log("Mot de passe rempli", "OK")
            break

    await asyncio.sleep(0.5)

    # Soumet le formulaire
    for sel in [
        "button[type='submit']", "input[type='submit']",
        "button:has-text('Connexion')", "button:has-text('Se connecter')",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, "submit login")
            break

    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(3)

    if "login" in page.url.lower() or "connexion" in page.url.lower():
        log("⚠ Login possiblement échoué — vérifie les identifiants", "WARN")
    else:
        log("Connecté !", "OK")


# ═══════════════════════════════════════════════════════════════════════════════
#  NAVIGATION VERS LES QUIZ
# ═══════════════════════════════════════════════════════════════════════════════

async def go_to_thematic_news(page: Page) -> None:
    log("Navigation → News thématiques", "STEP")
    await page.goto(
        f"{BASE_URL}/workshop/news-based-lessons/video-by-topics",
        wait_until="networkidle",
    )
    await asyncio.sleep(2)
    log("Sur la page News thématiques", "OK")


async def pick_random_theme(page: Page) -> bool:
    """Clique sur une thématique aléatoire parmi les cards de la page."""
    log("Sélection d'une thématique aléatoire...", "STEP")

    try:
        await page.wait_for_selector("a[href*='/video-by-theme/']", timeout=8000)
    except Exception:
        log("Timeout attente thèmes", "WARN")

    themes  = await page.query_selector_all("a[href*='/video-by-theme/']")
    visible = [t for t in themes if await t.is_visible()]

    if not visible:
        log("Aucune thématique trouvée", "WARN")
        return False

    pick = random.choice(visible)
    name = (await pick.inner_text()).strip()
    log(f"Thème choisi: {name[:50]}", "OK")

    await robust_click(page, pick, f"thème: {name[:30]}")
    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True


async def pick_unfinished_quiz(page: Page) -> bool:
    """
    Sélectionne un quiz non terminé dans la thématique courante.
    Filtre les cards qui ont un indicateur de complétion (check vert/bleu).
    """
    log("Recherche d'un quiz non terminé...", "STEP")
    log(f"URL actuelle: {page.url}", "INFO")

    await asyncio.sleep(3)  # laisser React finir le rendu

    # Compte les cards disponibles
    count = await page.evaluate(
        "document.querySelectorAll(\"div[class*='plainItem']\").length"
    )
    log(f"Cards trouvées via JS: {count}", "INFO")

    if count == 0:
        log("Aucun quiz dans ce thème", "WARN")
        return False

    # Récupère toutes les cards
    cards = await page.query_selector_all("div[class*='plainItem']")
    visible_cards = [c for c in cards if await c.is_visible()]

    if not visible_cards:
        log("Aucune card visible", "WARN")
        return False

    # Filtre les cards non terminées (sans icône de complétion)
    unfinished = []
    for card in visible_cards:
        html = await card.evaluate("el => el.outerHTML")
        is_done = any(kw in html for kw in [
            "completed", "fa-check-circle", "check--done",
            "color:rgb(0,188", "turquoise", "done",
        ])
        if not is_done:
            unfinished.append(card)

    pool = unfinished if unfinished else visible_cards
    pick = random.choice(pool[:15])
    title = (await pick.inner_text()).strip()
    log(f"Quiz sélectionné: {title[:70]}", "OK")

    ok = await robust_click(page, pick, f"card: {title[:30]}")
    if not ok:
        log("Clic card échoué", "WARN")
        return False

    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True


async def skip_to_test(page: Page) -> bool:
    """Passe la vidéo et clique sur 'Test de compréhension'."""
    log("Passage au test de compréhension...", "STEP")

    selectors = [
        "[class*='testTab']",
        "[class*='appBarTabs__testTab']",
        "[class*='test_tab']",
        "button:has-text('Test de compréhension')",
        "span:has-text('Test de compréhension')",
        "div:has-text('Test de compréhension')",
        "[role='tab']:has-text('Test')",
    ]

    for sel in selectors:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            human_sleep(*CLICK)
            ok = await robust_click(page, btn, "test de compréhension")
            if ok:
                await page.wait_for_load_state("networkidle")
                await asyncio.sleep(2)
                log("Test de compréhension lancé", "OK")
                return True

    log("Bouton 'Test de compréhension' non trouvé — peut-être déjà dessus", "WARN")
    return False


# ═══════════════════════════════════════════════════════════════════════════════
#  DÉTECTION DU TYPE DE QUESTION
# ═══════════════════════════════════════════════════════════════════════════════

async def detect_question_type(page: Page) -> str:
    """
    Retourne 'mcq' | 'fill' | 'audio' | 'unknown'.

    Priorité :
      1. audio  → présence d'une balise <audio>
      2. fill   → présence d'un input texte MUI (placeholder "Saisissez votre réponse")
      3. mcq    → présence de boutons dans .answer-container
    """
    # Audio
    has_audio = bool(await page.query_selector("audio"))

    # Fill-in : input MUI visible
    has_input = bool(await page.query_selector(
        "input.MuiInputBase-input, "
        "input[placeholder*='Saisissez'], "
        "input[placeholder*='votre'], "
        ".MuiTextField-root input"
    ))

    # MCQ : boutons de choix
    has_mcq = bool(await page.query_selector(
        "div[class*='answer-container'] button, "
        ".answer-container button, "
        "span[class*='question__customLabel'], "
        "span[class*='question_customLabel']"
    ))

    if has_audio:
        return "audio"
    if has_input:
        return "fill"
    if has_mcq:
        return "mcq"
    return "unknown"


# ═══════════════════════════════════════════════════════════════════════════════
#  EXTRACTION DES ÉLÉMENTS DE PAGE
# ═══════════════════════════════════════════════════════════════════════════════

async def get_question_text(page: Page) -> str:
    """
    Extrait le texte de la question depuis le DOM 7speaking.
    Sélecteur principal : h2 avec classe question__title (MuiTypography).
    """
    for sel in [
        "h2[class*='question__title']",
        "h2[class*='question_title']",
        ".question__title",
        "h2.MuiTypography-h2",
        "[class*='question-container'] h2",
        "[class*='question_container'] h2",
        "h2.MuiTypography-root",
    ]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            t = (await el.inner_text()).strip()
            if t and len(t) > 5:
                return t

    # Fallback JS : premier h2 visible avec du contenu
    return await page.evaluate("""
        () => {
            const h2s = [...document.querySelectorAll('h2')];
            const q   = h2s.find(el => el.offsetParent && el.innerText.trim().length > 5);
            return q ? q.innerText.trim() : '';
        }
    """)


async def get_choices(page: Page) -> list:
    """
    Extrait les choix de réponse (MCQ).

    DOM 7speaking :
      <div class="MuiCardContent-root answer-container">
        <button class="MuiButton-containedSecondary ...">
          <span class="question__customLabel">comes</span>
        </button>
        ...
      </div>

    Retourne une liste de dicts : [{"text": str, "element": ElementHandle}]
    """
    SKIP_LABELS = {
        "Valider", "Suivant", "Next", "OK",
        "Continuer", "Retour", "Précédent", "Skip", "Terminer",
    }

    # ── Essai 1 : spans question__customLabel dans answer-container ────────────
    spans = await page.query_selector_all(
        "div[class*='answer-container'] span[class*='question__customLabel'], "
        "div[class*='answer-container'] span[class*='question_customLabel'], "
        ".answer-container span[class*='customLabel']"
    )
    results = []
    for span in spans:
        if not await span.is_visible():
            continue
        t = (await span.inner_text()).strip()
        if not t or t in SKIP_LABELS:
            continue
        # Remonte au bouton parent pour pouvoir cliquer
        btn_handle = await span.evaluate_handle("el => el.closest('button')")
        el = btn_handle.as_element() if btn_handle else span
        results.append({"text": t, "element": el})
    if len(results) >= 2:
        return results

    # ── Essai 2 : boutons directs dans answer-container ────────────────────────
    btns = await page.query_selector_all(
        "div[class*='answer-container'] button, "
        ".answer-container button"
    )
    results = []
    for btn in btns:
        if not await btn.is_visible():
            continue
        t = (await btn.inner_text()).strip()
        if not t or t in SKIP_LABELS:
            continue
        results.append({"text": t, "element": btn})
    if len(results) >= 2:
        return results

    return []


async def get_fill_input_and_hint(page: Page) -> tuple:
    """
    Retourne (input_element, hint_raw_text).

    DOM 7speaking pour les questions fill-in :
      <form class="question__form">
        <div class="MuiCardContent-root answer-container">
          <input class="MuiInputBase-input" placeholder="Saisissez votre réponse" />
        </div>
        <div class="clue_n_transition__container">
          <h6 class="question__clue MuiTypography-subtitle2">
            <span class="textFix">Indice :</span>
            <span>A word beginning with an s</span>   ← TEXTE DE L'INDICE
          </h6>
        </div>
      </form>

    Stratégies d'extraction de l'indice (du plus précis au plus général) :
      1. h6[class*='question__clue'] → innerText complet
      2. [class*='clue_n_transition'] → innerText du conteneur
      3. Élément feuille contenant "Indice"
      4. Classe CSS hint/indice/clue générique
    """
    # ── Trouve l'input ─────────────────────────────────────────────────────────
    inp = None
    for sel in [
        "input.MuiInputBase-input",
        "input[placeholder*='Saisissez']",
        "input[placeholder*='votre']",
        ".MuiTextField-root input",
        "input[type='text']",
    ]:
        candidate = await page.query_selector(sel)
        if not candidate or not await candidate.is_visible():
            continue
        # Exclut les champs de login
        autocomplete = await candidate.get_attribute("autocomplete") or ""
        if autocomplete in ("username", "email", "password"):
            continue
        inp = candidate
        break

    if not inp:
        return None, ""

    # ── Extrait l'indice via JS — plusieurs stratégies ─────────────────────────
    hint_raw = await page.evaluate("""
        () => {
            // Stratégie 1 : h6 avec classe question__clue (sélecteur exact du DOM screenshot)
            const clue = document.querySelector(
                'h6[class*="question__clue"], [class*="question_clue"]'
            );
            if (clue && clue.offsetParent) {
                return clue.innerText.trim();
            }

            // Stratégie 2 : conteneur clue_n_transition (parent de l'h6)
            const clueContainer = document.querySelector(
                '[class*="clue_n_transition"], [class*="clue-container"]'
            );
            if (clueContainer && clueContainer.offsetParent) {
                return clueContainer.innerText.trim();
            }

            // Stratégie 3 : tout élément visible contenant "Indice"
            const allEls = [
                ...document.querySelectorAll('h6, p, span, div, li, small, label')
            ];
            const byWord = allEls.find(el =>
                el.offsetParent !== null &&
                el.innerText.trim().toLowerCase().startsWith('indice')
            );
            if (byWord) return byWord.innerText.trim();

            // Stratégie 4 : classe générique hint/indice/clue
            const generic = document.querySelector(
                '[class*="hint"], [class*="indice"], [class*="clue"], [class*="tip"]'
            );
            if (generic && generic.offsetParent) {
                return generic.innerText.trim();
            }

            return "";
        }
    """)

    log(f"  Indice brut extrait: '{hint_raw}'", "INFO")
    return inp, hint_raw


async def get_audio_src(page: Page) -> str:
    """Extrait le src de la balise <audio> si présente."""
    audio = await page.query_selector("audio")
    if not audio:
        return ""
    src = await audio.get_attribute("src")
    if not src:
        src = await audio.evaluate("el => el.currentSrc || el.src || ''")
    return src or ""


# ═══════════════════════════════════════════════════════════════════════════════
#  RÉPONDRE AUX QUESTIONS
# ═══════════════════════════════════════════════════════════════════════════════

async def answer_mcq(page: Page, q_num: int) -> None:
    """Répond à une question à choix multiple."""
    question = await get_question_text(page)
    choices  = await get_choices(page)

    if not choices:
        log(f"MCQ Q#{q_num}: aucun choix trouvé", "WARN")
        return

    log(f"MCQ: {question[:100]}", "INFO")
    log(f"Choix: {[c['text'][:35] for c in choices]}", "INFO")

    try:
        correct = ask_mcq(question, [c["text"] for c in choices])
        log(f"  → Ollama recommande choix #{correct+1}: {choices[correct]['text'][:40]}", "INFO")
    except Exception as e:
        log(f"Ollama MCQ erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*THINK)
    human_sleep(*CLICK)

    ok     = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:40])
    marker = "✓" if idx == correct else "✗ (volontaire)"
    level  = "OK" if idx == correct else "WARN"
    log(f"  {marker} Répondu: '{choices[idx]['text'][:50]}'", level)
    if not ok:
        log("  Clic MCQ échoué !", "ERR")


async def answer_fill(page: Page, q_num: int) -> None:
    """Répond à une question de complétion de phrase."""
    question         = await get_question_text(page)
    inp, hint_raw    = await get_fill_input_and_hint(page)

    if not inp:
        log(f"FILL Q#{q_num}: input non trouvé", "WARN")
        return

    # Parse l'indice pour l'affichage
    hint_info = parse_hint(hint_raw)
    log(f"FILL: {question[:100]}", "INFO")
    log(f"  Indice complet : '{hint_raw}'", "INFO")
    log(f"  Type indice    : {hint_info['type']}"
        + (f" | lettre={hint_info['letter']}" if hint_info['letter'] else "")
        + (f" | length={hint_info['length']}" if hint_info['length'] else "")
        + (f" | mot={hint_info['word']}"      if hint_info['word']   else ""), "INFO")

    try:
        word = ask_fill_blank(question, hint_raw)
        log(f"  → Ollama propose: '{word}'", "INFO")
    except Exception as e:
        log(f"Ollama FILL erreur: {e}", "ERR")
        # Fallback intelligent selon le type d'indice
        if hint_info["letter"]:
            word = hint_info["letter"] + "he"
        elif hint_info["word"]:
            word = hint_info["word"]
        else:
            word = "the"

    # Taux de fausse réponse volontaire
    if random.random() >= CORRECT_ANSWER_RATE:
        log(f"  ✗ Fausse réponse volontaire ({word} → xxwrong)", "WARN")
        word = "xxwrong"
    else:
        log(f"  ✓ Mot final: '{word}'", "OK")

    human_sleep(*THINK)

    # ── Saisie React-compatible ───────────────────────────────────────────────
    # inp.fill() ne déclenche PAS l'event onChange de React → Valider reste grisé.
    # Solution : vider + taper lettre par lettre + forcer les events React.

    # 1. Click pour focus
    await inp.click()
    await asyncio.sleep(0.3)

    # 2. Vide le champ en déclenchant l'event React
    await inp.evaluate("""el => {
        el.value = '';
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
    }""")
    await asyncio.sleep(0.2)

    # 3. Tape lettre par lettre (déclenche les events natifs que React écoute)
    await inp.type(word, delay=random.randint(90, 160))
    await asyncio.sleep(0.4)

    # 4. Force un dernier event pour s'assurer que React a mis à jour son état
    await inp.evaluate("""el => {
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        // Simule aussi un event de clavier pour les libs qui l'écoutent
        el.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true}));
    }""")
    await asyncio.sleep(0.5)
    log(f"  Saisi dans le champ: '{word}'", "OK")


async def answer_audio(page: Page, q_num: int) -> None:
    """
    Répond à une question de compréhension orale.
    1. Télécharge l'audio → transcrit avec Whisper → envoie à Ollama avec les choix.
    """
    log(f"AUDIO Q#{q_num}: détection du lecteur...", "STEP")
    src        = await get_audio_src(page)
    transcript = ""

    if src:
        log(f"  Audio src: {src[:80]}", "INFO")
        try:
            audio_path = await download_audio_file(page, src)
            transcript = transcribe_audio(audio_path)
            os.unlink(audio_path)
            log(f"  Transcription Whisper: '{transcript[:120]}'", "OK")
        except Exception as e:
            log(f"  Erreur téléchargement/transcription: {e}", "WARN")
    else:
        log("  Pas de src audio trouvé", "WARN")

    question = await get_question_text(page)
    choices  = await get_choices(page)

    if not choices:
        log(f"AUDIO Q#{q_num}: aucun choix trouvé", "WARN")
        return

    log(f"  Question: {question[:80]}", "INFO")
    log(f"  Choix: {[c['text'][:30] for c in choices]}", "INFO")

    try:
        correct = ask_audio_mcq(
            transcript or "audio non disponible",
            question,
            [c["text"] for c in choices],
        )
        log(f"  → Ollama recommande choix #{correct+1}: {choices[correct]['text'][:40]}", "INFO")
    except Exception as e:
        log(f"  Ollama AUDIO-MCQ erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*THINK)
    human_sleep(*CLICK)

    ok = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:40])
    log(f"  {'✓' if idx == correct else '✗'} Audio répondu: '{choices[idx]['text'][:50]}'",
        "OK" if ok else "WARN")


# ═══════════════════════════════════════════════════════════════════════════════
#  NAVIGATION ENTRE LES QUESTIONS
# ═══════════════════════════════════════════════════════════════════════════════

async def click_next_question(page: Page) -> bool:
    """
    Clique sur 'Valider' puis (si besoin) sur 'Suivant'.

    Stratégie :
      1. Cherche chaque label dans l'ordre avec wait_for_selector (timeout court)
      2. Vérifie que le bouton est enabled (pas grisé)
      3. Utilise robust_click pour le clic
      4. Fallback JS si tout échoue
    """
    LABELS = ["Valider", "Suivant", "Next", "Continuer", "Confirmer", "OK"]

    for label in LABELS:
        try:
            btn = await page.wait_for_selector(
                f"button:has-text('{label}')",
                state="visible",
                timeout=3000,
            )
            if btn and await btn.is_enabled():
                human_sleep(0.3, 0.8)
                ok = await robust_click(page, btn, f"bouton '{label}'")
                if ok:
                    await asyncio.sleep(1.8)
                    log(f"→ '{label}' cliqué avec succès", "INFO")
                    return True
        except Exception:
            continue

    # Fallback 1 : bouton primaire MUI activé
    try:
        btn = await page.query_selector("button.MuiButton-containedPrimary")
        if btn and await btn.is_visible() and await btn.is_enabled():
            human_sleep(0.3, 0.8)
            ok = await robust_click(page, btn, "MuiButton-containedPrimary")
            if ok:
                await asyncio.sleep(1.8)
                log("→ MuiButton-containedPrimary cliqué (fallback 1)", "INFO")
                return True
    except Exception:
        pass

    # Fallback 2 : JS — cherche n'importe quel bouton avec un label connu et activé
    result = await page.evaluate("""
        () => {
            const labels = ['Valider', 'Suivant', 'Next', 'OK', 'Continuer'];
            const btns   = [...document.querySelectorAll('button')];
            const b = btns.find(b =>
                !b.disabled &&
                b.offsetParent !== null &&
                labels.includes(b.innerText.trim())
            );
            if (b) {
                ['mousedown','mouseup','click'].forEach(ev =>
                    b.dispatchEvent(new MouseEvent(ev, {bubbles: true, cancelable: true}))
                );
                return b.innerText.trim();
            }
            return '';
        }
    """)
    if result:
        await asyncio.sleep(1.8)
        log(f"→ Fallback JS cliqué: '{result}'", "WARN")
        return True

    return False


# ═══════════════════════════════════════════════════════════════════════════════
#  GESTION D'UN QUIZ COMPLET
# ═══════════════════════════════════════════════════════════════════════════════

async def run_quiz(page: Page) -> int:
    """
    Boucle sur toutes les questions d'un quiz jusqu'à la fin.

    Anti-doublon : mémorise le texte de la dernière question traitée.
    Si la même question est détectée → on est sur l'écran de feedback
    → on clique 'Suivant' sans répondre à nouveau.

    Retourne le nombre de questions répondues.
    """
    count  = 0
    max_q  = 40       # sécurité anti-boucle infinie
    last_q = ""       # texte de la dernière question traitée
    stall  = 0        # compteur de tours sans progression

    async def is_quiz_done() -> bool:
        """Détecte la page de résultats / fin de quiz."""
        indicators = [
            "button:has-text('Terminer')",
            "[class*='result']",
            "[class*='score']",
            "[class*='recap']",
            "[class*='completion']",
            "h1:has-text('Résultat')",
            "h2:has-text('Score')",
            "h2:has-text('Félicitations')",
        ]
        for sel in indicators:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                return True
        return False

    # Petite pause pour laisser React charger la première question
    await asyncio.sleep(2.5)

    while count < max_q:
        await asyncio.sleep(1)

        # ── Fin du quiz ? ──────────────────────────────────────────────────────
        if await is_quiz_done():
            log(f"Quiz terminé après {count} questions ✓", "OK")
            break

        # ── Type et texte de la question courante ──────────────────────────────
        qtype = await detect_question_type(page)
        cur_q = await get_question_text(page)

        # ── Anti-doublon : même question qu'avant ──────────────────────────────
        if cur_q and cur_q == last_q:
            log("⚠ Même question détectée (écran feedback) → clic Suivant", "WARN")
            await click_next_question(page)
            await asyncio.sleep(2)
            stall += 1
            if stall > 5:
                log("Bloqué sur la même question depuis 5 tours → abandon du quiz", "ERR")
                break
            continue

        stall  = 0
        count += 1
        last_q = cur_q
        log(f"─── Q#{count} [{qtype.upper()}] {'─'*30}", "STEP")

        # ── Répond selon le type ───────────────────────────────────────────────
        if qtype == "mcq":
            await answer_mcq(page, count)
        elif qtype == "fill":
            await answer_fill(page, count)
        elif qtype == "audio":
            await answer_audio(page, count)
        else:
            log(f"Type de question inconnu '{qtype}' → tentative MCQ", "WARN")
            await answer_mcq(page, count)

        # ── Clique Valider / Suivant ───────────────────────────────────────────
        moved = await click_next_question(page)
        if not moved:
            await asyncio.sleep(2)
            if await is_quiz_done():
                break
            log("Aucun bouton de navigation trouvé, attente 4s...", "WARN")
            await asyncio.sleep(4)

    return count


async def close_quiz_results(page: Page) -> None:
    """Ferme l'écran de résultats et revient au listing des quiz."""
    close_selectors = [
        "button:has-text('Terminer')", "a:has-text('Terminer')",
        "button:has-text('Retour')",   "a:has-text('Retour')",
        "button:has-text('Fermer')",   "a:has-text('Fermer')",
        "a:has-text('Continuer')",     "button:has-text('Continuer')",
        "[class*='close']",            ".btn-back",
    ]
    for sel in close_selectors:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, f"fermer: {sel}")
            await page.wait_for_load_state("networkidle")
            await asyncio.sleep(2)
            return

    # Fallback : retour navigateur
    log("Bouton fermeture non trouvé → retour navigateur", "WARN")
    await page.go_back()
    await asyncio.sleep(2)


# ═══════════════════════════════════════════════════════════════════════════════
#  BOUCLE PRINCIPALE
# ═══════════════════════════════════════════════════════════════════════════════

async def main(max_quizzes: int, headless: bool) -> None:
    async with async_playwright() as pw:

        # ── Lancement Firefox ─────────────────────────────────────────────────
        # Firefox est préféré à Chromium :
        #   - Fingerprint différent → moins détecté comme bot
        #   - Le log time est comptabilisé (Chromium headless peut être ignoré)
        browser = await pw.firefox.launch(
            headless=headless,
            firefox_user_prefs={
                # Désactive les indicateurs WebDriver
                "dom.webdriver.enabled":                   False,
                "useAutomationExtension":                  False,
                # User-Agent réaliste
                "general.useragent.override": (
                    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                    "Gecko/20100101 Firefox/125.0"
                ),
                # Maintient les timers actifs même en arrière-plan
                # → le log time continue de s'accumuler
                "dom.min_background_timeout_value":        10,
                "dom.timeout.throttling_delay":            0,
                "dom.suspend_inactive_tabs":               False,
                "dom.timer.background_throttling.enabled": False,
                # Désactive la mise en veille des onglets inactifs
                "browser.sessionstore.resume_from_crash":  False,
                "privacy.trackingprotection.enabled":      False,
            },
        )

        context = await browser.new_context(
            viewport    = {"width": 1280, "height": 900},
            user_agent  = (
                "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                "Gecko/20100101 Firefox/125.0"
            ),
        )

        page = await context.new_page()

        # ── Script de maintien de la visibilité ───────────────────────────────
        # Empêche le site de détecter que l'onglet est en arrière-plan
        # ou que la fenêtre est hors-focus → le timer de log time continue.
        await page.add_init_script("""
            // Masque document.hidden → toujours "visible"
            Object.defineProperty(document, 'hidden', {
                get: () => false, configurable: true
            });
            Object.defineProperty(document, 'visibilityState', {
                get: () => 'visible', configurable: true
            });
            // Bloque l'event visibilitychange (empêche le site de réagir)
            document.addEventListener(
                'visibilitychange',
                e => { e.stopImmediatePropagation(); e.preventDefault(); },
                true
            );
            // Bloque l'event blur (fenêtre perd le focus)
            window.addEventListener(
                'blur',
                e => { e.stopImmediatePropagation(); e.preventDefault(); },
                true
            );
            // Empêche le Page Visibility API de retourner "hidden"
            document.addEventListener('visibilitychange', () => {}, true);
        """)

        # ── Login ─────────────────────────────────────────────────────────────
        await login(page)

        quiz_count  = 0
        theme_fails = 0
        total_q     = 0

        # ── Boucle principale ─────────────────────────────────────────────────
        while quiz_count < max_quizzes:
            try:
                # 1. Navigue vers les thématiques
                await go_to_thematic_news(page)

                # 2. Choisit un thème aléatoire
                ok = await pick_random_theme(page)
                if not ok:
                    theme_fails += 1
                    if theme_fails > 5:
                        log("Impossible de trouver des thèmes après 5 essais. Arrêt.", "ERR")
                        break
                    await asyncio.sleep(3)
                    continue

                # 3. Choisit un quiz non terminé
                ok = await pick_unfinished_quiz(page)
                if not ok:
                    log("Aucun quiz non terminé dans ce thème → retour", "WARN")
                    await page.go_back()
                    await asyncio.sleep(2)
                    continue

                # 4. Passe la vidéo
                human_sleep(*NAV)
                await skip_to_test(page)

                # 5. Lance le quiz
                quiz_count += 1
                log(f"═══ QUIZ #{quiz_count}/{max_quizzes} ══════════════════════", "STEP")
                questions_done = await run_quiz(page)
                total_q += questions_done
                log(
                    f"Quiz #{quiz_count} terminé — "
                    f"{questions_done} questions | total: {total_q}",
                    "OK"
                )

                # 6. Ferme les résultats
                await asyncio.sleep(2)
                await close_quiz_results(page)

                # 7. Pause aléatoire (comportement humain)
                pause = random.uniform(8, 25)
                log(f"Pause {pause:.0f}s avant le prochain quiz...", "INFO")
                await asyncio.sleep(pause)

                theme_fails = 0

            except Exception as e:
                log(f"Erreur inattendue dans la boucle principale: {e}", "ERR")
                traceback.print_exc()
                await asyncio.sleep(5)
                # Tente de revenir à l'accueil
                try:
                    await page.goto(BASE_URL, wait_until="networkidle")
                    await asyncio.sleep(3)
                except Exception:
                    pass

        log(
            f"Bot terminé — {quiz_count} quiz complétés, "
            f"{total_q} questions répondues au total.",
            "OK"
        )
        await browser.close()


# ═══════════════════════════════════════════════════════════════════════════════
#  POINT D'ENTRÉE CLI
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="My7Speaking Bot — accumule des heures de log time automatiquement"
    )
    parser.add_argument(
        "--headless", action="store_true",
        help="Lance Firefox sans fenêtre visible"
    )
    parser.add_argument(
        "--max-quizzes", type=int, default=999,
        help="Nombre maximum de quiz à compléter (défaut: illimité)"
    )
    parser.add_argument(
        "--rate", type=float, default=0.99,
        help="Taux de bonnes réponses entre 0 et 1 (défaut: 0.99)"
    )
    parser.add_argument(
        "--model", type=str, default="llama3",
        help="Modèle Ollama à utiliser (défaut: llama3)"
    )
    parser.add_argument(
        "--whisper", type=str, default="base",
        help="Modèle Whisper pour l'audio: tiny|base|small|medium (défaut: base)"
    )
    args = parser.parse_args()

    CORRECT_ANSWER_RATE = args.rate
    HEADLESS            = args.headless
    OLLAMA_MODEL        = args.model
    WHISPER_MODEL       = args.whisper

    log("═" * 55, "STEP")
    log("  My7Speaking Bot — démarrage", "STEP")
    log("═" * 55, "STEP")
    log(f"  Modèle Ollama  : {OLLAMA_MODEL}", "INFO")
    log(f"  Modèle Whisper : {WHISPER_MODEL}", "INFO")
    log(f"  Taux correct   : {int(CORRECT_ANSWER_RATE * 100)}%", "INFO")
    log(f"  Max quiz       : {args.max_quizzes}", "INFO")
    log(f"  Mode headless  : {HEADLESS}", "INFO")
    log("═" * 55, "STEP")

    asyncio.run(main(args.max_quizzes, HEADLESS))