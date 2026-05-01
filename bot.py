"""
My7Speaking Bot — Automatisation complète (version Ollama/gratuite)
Objectif : accumuler 31h de log time sur my7speaking.com

Usage:
    python bot.py
    python bot.py --headless          # sans fenêtre visible
    python bot.py --rate 0.90         # 90% de bonnes réponses
    python bot.py --max-quizzes 50    # s'arrête après 50 quiz
    python bot.py --model mistral     # changer le modèle Ollama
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

# ═══════════════════════════════════════════════════════════
#  CONFIG — Modifie ici
# ═══════════════════════════════════════════════════════════

EMAIL    = ""
PASSWORD = ""

BASE_URL            = "https://user.7speaking.com"
CORRECT_ANSWER_RATE = 0.99   # 85% bonnes réponses
WHISPER_MODEL       = "base" # tiny|base|small
HEADLESS            = False

OLLAMA_URL   = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3"

# Délais humains
THINK = (5.0, 10.0)  # réflexion avant de répondre (contribue au log time)
CLICK = (0.3, 0.9)    # micro-délai avant clic
NAV   = (1.5, 3.0)    # attente navigation

# ═══════════════════════════════════════════════════════════
#  Logging coloré
# ═══════════════════════════════════════════════════════════

def log(msg, level="INFO"):
    c = {"INFO":"\033[94m","OK":"\033[92m","WARN":"\033[93m","ERR":"\033[91m","STEP":"\033[95m"}
    print(f"{c.get(level,'')}[{level}] {msg}\033[0m")

def rand(*args):
    return random.uniform(*args)

def human_sleep(lo, hi):
    time.sleep(rand(lo, hi))

def maybe_wrong(correct_idx, total):
    """Retourne l'index à cliquer (bon ou faux selon le taux)."""
    if random.random() < CORRECT_ANSWER_RATE:
        return correct_idx
    others = [i for i in range(total) if i != correct_idx]
    return random.choice(others) if others else correct_idx

# ═══════════════════════════════════════════════════════════
#  Ollama API
# ═══════════════════════════════════════════════════════════

def ollama(prompt: str) -> str:
    """Envoie un prompt à Ollama et retourne la réponse texte."""
    try:
        r = requests.post(OLLAMA_URL, json={
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False
        }, timeout=60)
        r.raise_for_status()
        return r.json()["response"].strip()
    except Exception as e:
        log(f"Ollama erreur: {e}", "ERR")
        raise

def ask_mcq(question: str, choices: list) -> int:
    """QCM → retourne l'index (0-based) de la bonne réponse."""
    numbered = "\n".join(f"{i+1}. {c}" for i, c in enumerate(choices))
    prompt = f"""English quiz question:

{question}

Choices:
{numbered}

Reply ONLY with JSON, no explanation, no markdown: {{"correct": <number 1-based>, "why": "<short reason>"}}"""
    raw = re.sub(r"```json|```", "", ollama(prompt)).strip()
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    data = json.loads(raw)
    return int(data["correct"]) - 1

def ask_fill_blank(question: str, hint_text: str) -> str:
    """
    Compléter la phrase → retourne le mot manquant.
    Interprète intelligemment l'indice selon son contenu :
      - "Use 'break' in the right tense."  → conjugue break → "broke"
      - "A word beginning with an d"        → mot commençant par d
      - "b"                                 → mot commençant par b
      - ""                                  → contexte seul
    """
    # Nettoie le préfixe "Indice :" du texte
    hint_clean = re.sub(r"^Indice\s*:\s*", "", hint_text, flags=re.IGNORECASE).strip()

    if hint_clean:
        hint_block = f"""Hint: {hint_clean}

Follow the hint carefully:
- If the hint says to use a word in a specific tense (e.g. "Use 'break' in the right tense"), conjugate it correctly (e.g. "broke", "broken").
- If the hint gives a starting letter, the word must start with that letter.
- If the hint is a full instruction, apply it literally."""
    else:
        hint_block = "No hint provided. Use context to find the best word."

    prompt = f"""You are an English language expert. Find the single missing word for the blank (____) in this sentence.

Sentence: {question}

{hint_block}

Rules:
- Return ONE single word only — the exact word that fills the blank
- Do NOT return the full sentence
- Reply ONLY with JSON, no markdown: {{"word": "<single word>"}}"""

    raw = re.sub(r"```json|```", "", ollama(prompt)).strip()
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    word = json.loads(raw)["word"].strip().strip('"').strip("'")
    # Sécurité : si le modèle renvoie une phrase, prendre le premier mot
    if " " in word:
        word = word.split()[0]
    return word

def ask_audio_mcq(transcript: str, question: str, choices: list) -> int:
    """Compréhension orale → index de la bonne réponse."""
    numbered = "\n".join(f"{i+1}. {c}" for i, c in enumerate(choices))
    prompt = f"""Audio transcript: "{transcript}"

Question: {question}

Choices:
{numbered}

Reply ONLY with JSON, no explanation, no markdown: {{"correct": <number 1-based>}}"""
    raw = re.sub(r"```json|```", "", ollama(prompt)).strip()
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    return int(json.loads(raw)["correct"]) - 1

# ═══════════════════════════════════════════════════════════
#  Whisper
# ═══════════════════════════════════════════════════════════

_whisper_model = None

def get_whisper():
    global _whisper_model
    if _whisper_model is None:
        import whisper
        _whisper_model = whisper.load_model(WHISPER_MODEL)
    return _whisper_model

def transcribe(path: str) -> str:
    try:
        m = get_whisper()
        return m.transcribe(path, language="en")["text"].strip()
    except Exception as e:
        log(f"Whisper erreur: {e}", "WARN")
        return ""

async def download_audio(page: Page, src: str) -> str:
    """Télécharge un audio et retourne le chemin temporaire."""
    audio_bytes = await page.evaluate(f"""
        async () => {{
            const r = await fetch("{src}");
            const buf = await r.arrayBuffer();
            return Array.from(new Uint8Array(buf));
        }}
    """)
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        f.write(bytes(audio_bytes))
        return f.name

# ═══════════════════════════════════════════════════════════
#  Clic robuste — cœur du fix
# ═══════════════════════════════════════════════════════════

async def robust_click(page: Page, element, label: str = "") -> bool:
    """
    Clic fiable en 3 tentatives successives :
      1. Playwright natif  (le plus propre, déclenche tous les events)
      2. scroll + click    (si l'élément est hors viewport)
      3. JS dispatchEvent  (dernier recours, contourne les overlays)
    Retourne True si au moins une tentative a réussi.
    """
    if element is None:
        return False

    # Tentative 1 : clic Playwright standard
    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.15)
        await element.click(timeout=5000)
        log(f"  ✓ clic natif: {label}", "INFO")
        return True
    except Exception as e1:
        log(f"  clic natif échoué ({label}): {e1}", "WARN")

    # Tentative 2 : scroll explicite puis click avec force
    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)
        await element.click(force=True, timeout=5000)
        log(f"  ✓ clic forcé: {label}", "INFO")
        return True
    except Exception as e2:
        log(f"  clic forcé échoué ({label}): {e2}", "WARN")

    # Tentative 3 : JS dispatchEvent MouseEvent (contourne les overlays React)
    try:
        await element.evaluate("""el => {
            el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
            el.dispatchEvent(new MouseEvent('mouseup',   {bubbles: true, cancelable: true}));
            el.dispatchEvent(new MouseEvent('click',     {bubbles: true, cancelable: true}));
        }""")
        log(f"  ✓ clic JS events: {label}", "INFO")
        return True
    except Exception as e3:
        log(f"  clic JS échoué ({label}): {e3}", "ERR")

    return False

async def robust_click_selector(page: Page, selector: str, timeout: int = 4000) -> bool:
    """Cherche un sélecteur et clique dessus avec robust_click."""
    try:
        el = await page.wait_for_selector(selector, state="visible", timeout=timeout)
        if el and await el.is_enabled():
            return await robust_click(page, el, selector)
    except Exception:
        pass
    return False

# ═══════════════════════════════════════════════════════════
#  Login
# ═══════════════════════════════════════════════════════════

async def login(page: Page):
    log("Connexion à My7Speaking...", "STEP")
    await page.goto(BASE_URL, wait_until="networkidle")
    await asyncio.sleep(2)

    for sel in ["a[href*='login']", "a[href*='connexion']",
                "button:has-text('Se connecter')", "a:has-text('Se connecter')"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, "bouton login")
            await asyncio.sleep(1.5)
            break

    for sel in ["#l_input", "input[name='username']", "input[type='email']",
                "input[name='email']", "input[placeholder*='username']",
                "input[placeholder*='mail']", "#email", "#username"]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            await inp.click()
            await inp.fill(EMAIL)
            log(f"Identifiant rempli via: {sel}", "OK")
            break

    await asyncio.sleep(0.5)

    for sel in ["input[type='password']", "input[name='password']", "#password"]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            await inp.fill(PASSWORD)
            log("Mot de passe rempli", "OK")
            break

    await asyncio.sleep(0.5)

    for sel in ["button[type='submit']", "input[type='submit']",
                "button:has-text('Connexion')", "button:has-text('Se connecter')"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, "submit login")
            break

    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)

    if "login" in page.url.lower() or "connexion" in page.url.lower():
        log("Login possiblement échoué — vérifie les identifiants", "WARN")
    else:
        log("Connecté !", "OK")

# ═══════════════════════════════════════════════════════════
#  Navigation vers les quiz
# ═══════════════════════════════════════════════════════════

async def go_to_thematic_news(page: Page):
    log("Navigation → News thématiques", "STEP")
    await page.goto(f"{BASE_URL}/workshop/news-based-lessons/video-by-topics",
                    wait_until="networkidle")
    await asyncio.sleep(2)
    log("Sur la page News thématiques", "OK")

async def pick_random_theme(page: Page) -> bool:
    """Clique sur une thématique aléatoire parmi les cards."""
    log("Sélection d'une thématique aléatoire...", "STEP")

    try:
        await page.wait_for_selector("a[href*='/video-by-theme/']", timeout=8000)
    except Exception:
        log("Timeout attente thèmes", "WARN")

    themes = await page.query_selector_all("a[href*='/video-by-theme/']")
    visible = [t for t in themes if await t.is_visible()]

    if not visible:
        log("Aucune thématique trouvée", "WARN")
        return False

    pick = random.choice(visible)
    name = await pick.inner_text()
    log(f"Thème choisi: {name.strip()[:40]}", "OK")
    await robust_click(page, pick, "thème")
    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True

async def pick_unfinished_quiz(page: Page) -> bool:
    """Sélectionne un quiz non terminé dans la thématique."""
    log("Recherche d'un quiz non terminé...", "STEP")
    log(f"URL actuelle: {page.url}", "INFO")

    await asyncio.sleep(3)  # laisser React finir le rendu

    count = await page.evaluate("document.querySelectorAll(\"div[class*='plainItem']\").length")
    log(f"Cards trouvées via JS: {count}", "INFO")

    if count == 0:
        log("Aucun quiz trouvé dans ce thème", "WARN")
        return False

    # Récupère les cards via Playwright pour utiliser robust_click
    cards = await page.query_selector_all("div[class*='plainItem']")
    visible_cards = [c for c in cards if await c.is_visible()]

    if not visible_cards:
        log("Aucune card visible", "WARN")
        return False

    pick = random.choice(visible_cards[:10])
    title = await pick.inner_text()
    log(f"Quiz sélectionné: {title.strip()[:60]}", "OK")

    ok = await robust_click(page, pick, "card quiz")
    if not ok:
        log("Clic card échoué", "WARN")
        return False

    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True

async def skip_to_test(page: Page):
    """Clique sur 'Test de compréhension' pour passer la vidéo."""
    log("Passage au test de compréhension...", "STEP")
    for sel in [
        "[class*='testTab']",
        "[class*='appBarTabs__testTab']",
        "button:has-text('Test de compréhension')",
        "div:has-text('Test de compréhension')",
        "[role='button']:has-text('Test')",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            human_sleep(*CLICK)
            ok = await robust_click(page, btn, "test de compréhension")
            if ok:
                await page.wait_for_load_state("networkidle")
                await asyncio.sleep(2)
                log("Test de compréhension lancé", "OK")
                return True
    log("Bouton 'Test de compréhension' non trouvé", "WARN")
    return False

# ═══════════════════════════════════════════════════════════
#  Détection du type de question
# ═══════════════════════════════════════════════════════════

async def detect_question_type(page: Page) -> str:
    """
    Retourne: 'mcq' | 'fill' | 'audio' | 'unknown'
    Basé sur le DOM réel de user.7speaking.com (Material-UI / React).
    """
    has_audio = bool(await page.query_selector("audio"))

    # Fill : input MUI visible avec placeholder "Saisissez votre réponse"
    has_input = bool(await page.query_selector(
        "input.MuiInputBase-input, "
        "input[placeholder*='Saisissez'], "
        "input[placeholder*='votre'], "
        ".MuiTextField-root input"
    ))

    # MCQ : boutons de réponse dans l'answer-container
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

# ═══════════════════════════════════════════════════════════
#  Extraction des éléments de question
# ═══════════════════════════════════════════════════════════

async def get_question_text(page: Page) -> str:
    """
    DOM 7speaking : <h2 class="MuiTypography-root question__title ...">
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
            const q = h2s.find(el => el.offsetParent && el.innerText.trim().length > 10);
            return q ? q.innerText.trim() : '';
        }
    """)

async def get_choices(page: Page) -> list:
    """
    DOM 7speaking :
      <div class="answer-container">
        <button class="MuiButton-containedSecondary ...">
          <span class="question__customLabel">comes</span>
        </button>
      </div>
    """
    SKIP = {"Valider", "Suivant", "Next", "OK", "Continuer", "Retour", "Précédent", "Skip"}

    # 1. Essai précis : spans label dans answer-container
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
        if not t or t in SKIP:
            continue
        # Remonte au button parent pour le clic
        btn = await span.evaluate_handle("el => el.closest('button')")
        el = btn.as_element() if btn else span
        results.append({"text": t, "element": el})
    if len(results) >= 2:
        return results

    # 2. Fallback : tous les boutons visibles de l'answer-container
    btns = await page.query_selector_all(
        "div[class*='answer-container'] button, .answer-container button"
    )
    results = []
    for btn in btns:
        if not await btn.is_visible():
            continue
        t = (await btn.inner_text()).strip()
        if not t or t in SKIP:
            continue
        results.append({"text": t, "element": btn})
    if len(results) >= 2:
        return results

    return []

async def get_fill_input_and_hint(page: Page):
    """
    Retourne (input_element, hint_text_complet).
    DOM 7speaking :
      - input : <input class="MuiInputBase-input" placeholder="Saisissez votre réponse">
      - indice : texte contenant "Indice : Use 'break' in the right tense."
    """
    inp = None
    for sel in [
        "input.MuiInputBase-input",
        "input[placeholder*='Saisissez']",
        "input[placeholder*='votre']",
        ".MuiTextField-root input",
        "input[type='text']",
    ]:
        candidate = await page.query_selector(sel)
        if candidate and await candidate.is_visible():
            autocomplete = await candidate.get_attribute("autocomplete") or ""
            if autocomplete in ("username", "email", "password"):
                continue
            inp = candidate
            break

    if not inp:
        return None, ""

    # Cherche l'indice via JS — cherche un élément feuille contenant "Indice"
    hint_text = await page.evaluate("""
        () => {
            const all = [...document.querySelectorAll('p, span, div, li, small')];
            const el = all.find(el =>
                el.offsetParent !== null &&
                el.children.length === 0 &&
                el.innerText.trim().includes('Indice')
            );
            if (!el) {
                const hint = document.querySelector('[class*="hint"], [class*="indice"], [class*="clue"]');
                return hint ? hint.innerText.trim() : "";
            }
            return el ? el.innerText.trim() : "";
        }
    """)

    log(f"  Indice brut: '{hint_text}'", "INFO")
    return inp, hint_text

async def get_audio_src(page: Page) -> str:
    audio = await page.query_selector("audio")
    if audio:
        src = await audio.get_attribute("src")
        if not src:
            src = await audio.evaluate("el => el.currentSrc || el.src || ''")
        return src
    return ""

# ═══════════════════════════════════════════════════════════
#  Répondre aux questions
# ═══════════════════════════════════════════════════════════

async def answer_mcq(page: Page, q_num: int):
    question = await get_question_text(page)
    choices  = await get_choices(page)
    if not choices:
        log("MCQ: aucun choix trouvé", "WARN")
        return

    log(f"MCQ: {question[:80]}", "INFO")
    log(f"Choix: {[c['text'][:30] for c in choices]}", "INFO")

    try:
        correct = ask_mcq(question, [c["text"] for c in choices])
    except Exception as e:
        log(f"Ollama MCQ erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*THINK)
    human_sleep(*CLICK)

    ok = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:30])
    marker = "✓" if idx == correct else "✗"
    log(f"{marker} Répondu: {choices[idx]['text'][:40]}", "OK" if idx == correct else "WARN")
    if not ok:
        log("Clic choix MCQ échoué", "ERR")

async def answer_fill(page: Page, q_num: int):
    question        = await get_question_text(page)
    inp, hint_text  = await get_fill_input_and_hint(page)

    if not inp:
        log("FILL: input non trouvé", "WARN")
        return

    log(f"FILL: {question[:80]}", "INFO")
    log(f"FILL indice: '{hint_text}'", "INFO")

    try:
        word = ask_fill_blank(question, hint_text)
    except Exception as e:
        log(f"Ollama FILL erreur: {e}", "ERR")
        word = "the"

    # 15% fausse réponse volontaire
    if random.random() >= CORRECT_ANSWER_RATE:
        log(f"✗ Fausse réponse volontaire ({word} → xxxwrong)", "WARN")
        word = "xxxwrong"
    else:
        log(f"✓ Mot trouvé: '{word}'", "OK")

    human_sleep(*THINK)

    # ── Saisie React-compatible ──────────────────────────────────────────────
    # inp.fill() ne déclenche pas onChange React → bouton Valider reste grisé.
    # On vide via dispatchEvent puis on tape lettre par lettre.
    await inp.click()
    await asyncio.sleep(0.3)
    await inp.evaluate("el => { el.value = ''; el.dispatchEvent(new Event('input', {bubbles:true})); }")
    await asyncio.sleep(0.2)
    await inp.type(word, delay=random.randint(80, 150))
    await asyncio.sleep(0.3)
    await inp.evaluate("""el => {
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
    }""")
    await asyncio.sleep(0.4)
    log(f"Saisi: '{word}'", "OK")

async def answer_audio(page: Page, q_num: int):
    log("AUDIO: détection du lecteur...", "STEP")
    src = await get_audio_src(page)
    transcript = ""

    if src:
        log(f"Audio src: {src[:60]}", "INFO")
        try:
            path = await download_audio(page, src)
            transcript = transcribe(path)
            os.unlink(path)
            log(f"Transcription: {transcript[:100]}", "OK")
        except Exception as e:
            log(f"Erreur audio: {e}", "WARN")
    else:
        log("Pas de src audio trouvé", "WARN")

    question = await get_question_text(page)
    choices  = await get_choices(page)

    if not choices:
        log("Audio-MCQ: aucun choix", "WARN")
        return

    try:
        correct = ask_audio_mcq(transcript or "audio non disponible", question,
                                 [c["text"] for c in choices])
    except Exception as e:
        log(f"Ollama AUDIO-MCQ erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*THINK)
    human_sleep(*CLICK)

    ok = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:30])
    log(f"Audio répondu: {choices[idx]['text'][:40]}", "OK" if ok else "WARN")

async def click_next_question(page: Page) -> bool:
    """
    Clique sur Valider puis (si besoin) sur Suivant.
    Utilise robust_click avec wait_for_selector pour éviter les timeouts 30s.
    """
    LABELS = ["Valider", "Suivant", "Next", "Continuer", "Confirmer", "OK"]

    for label in LABELS:
        try:
            btn = await page.wait_for_selector(
                f"button:has-text('{label}')",
                state="visible",
                timeout=3000
            )
            if btn and await btn.is_enabled():
                human_sleep(0.4, 1.0)
                ok = await robust_click(page, btn, label)
                if ok:
                    await asyncio.sleep(1.5)
                    log(f"→ '{label}' cliqué", "INFO")
                    return True
        except Exception:
            continue

    # Fallback : premier bouton primaire MUI activé
    try:
        btn = await page.query_selector("button.MuiButton-containedPrimary")
        if btn and await btn.is_visible() and await btn.is_enabled():
            human_sleep(0.4, 1.0)
            ok = await robust_click(page, btn, "MuiButton-containedPrimary")
            if ok:
                await asyncio.sleep(1.5)
                log("→ MuiButton-containedPrimary cliqué (fallback)", "INFO")
                return True
    except Exception:
        pass

    return False

# ═══════════════════════════════════════════════════════════
#  Gestion d'un quiz complet
# ═══════════════════════════════════════════════════════════

async def run_quiz(page: Page) -> int:
    """
    Passe toutes les questions d'un quiz.
    Anti double-question : mémorise le texte de la dernière question traitée.
    """
    count   = 0
    max_q   = 30
    last_q  = ""
    stall   = 0

    async def is_quiz_done():
        for sel in [
            "button:has-text('Terminer')",
            "[class*='result']", "[class*='score']", "[class*='recap']",
            "h1:has-text('Résultat')", "h2:has-text('Score')",
            "[class*='completion']",
        ]:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                return True
        return False

    await asyncio.sleep(2)

    while count < max_q:
        await asyncio.sleep(1)

        if await is_quiz_done():
            log(f"Quiz terminé après {count} questions ✓", "OK")
            break

        qtype = await detect_question_type(page)
        cur_q = await get_question_text(page)

        # Même question qu'avant → écran de feedback, on attend Suivant
        if cur_q and cur_q == last_q:
            log("Même question détectée → attente changement de page...", "WARN")
            await click_next_question(page)
            await asyncio.sleep(2)
            stall += 1
            if stall > 4:
                log("Bloqué sur la même question, on abandonne ce quiz", "ERR")
                break
            continue
        stall = 0

        count  += 1
        last_q  = cur_q
        log(f"─── Q#{count} [{qtype}] ───────────────────────")

        if qtype == "mcq":
            await answer_mcq(page, count)
        elif qtype == "fill":
            await answer_fill(page, count)
        elif qtype == "audio":
            await answer_audio(page, count)
        else:
            log("Type inconnu → tentative MCQ", "WARN")
            await answer_mcq(page, count)

        # Clique Valider puis Suivant
        moved = await click_next_question(page)
        if not moved:
            await asyncio.sleep(2)
            if await is_quiz_done():
                break
            # Dernier recours : clic JS sur le premier bouton de navigation activé
            fallback = await page.evaluate("""
                () => {
                    const labels = ['Valider','Suivant','Next','OK','Continuer'];
                    const btns = [...document.querySelectorAll('button')];
                    const b = btns.find(b =>
                        !b.disabled && b.offsetParent &&
                        labels.includes(b.innerText.trim())
                    );
                    if (b) {
                        b.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                        return b.innerText.trim();
                    }
                    return '';
                }
            """)
            if fallback:
                log(f"→ Fallback JS: '{fallback}'", "WARN")
                await asyncio.sleep(1.5)
            else:
                log("Aucun bouton trouvé, attente 3s...", "WARN")
                await asyncio.sleep(3)

    return count

async def close_quiz_results(page: Page):
    """Ferme l'écran de résultats pour revenir au listing."""
    for sel in [
        "button:has-text('Terminer')", "a:has-text('Terminer')",
        "button:has-text('Retour')", "a:has-text('Retour')",
        "button:has-text('Fermer')", "a:has-text('Fermer')",
        "a:has-text('Continuer')", "button:has-text('Continuer')",
        ".btn-back", "[class*='back'] a",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, sel)
            await page.wait_for_load_state("networkidle")
            await asyncio.sleep(2)
            return
    await page.go_back()
    await asyncio.sleep(2)

# ═══════════════════════════════════════════════════════════
#  Boucle principale
# ═══════════════════════════════════════════════════════════

async def main(max_quizzes: int, headless: bool):
    async with async_playwright() as pw:

        # ── Firefox — meilleure compatibilité log time que Chromium ──────────
        browser = await pw.firefox.launch(
            headless=headless,
            firefox_user_prefs={
                # Désactive la détection WebDriver
                "dom.webdriver.enabled": False,
                "useAutomationExtension": False,
                # Simule un vrai profil utilisateur
                "general.useragent.override": (
                    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                    "Gecko/20100101 Firefox/125.0"
                ),
                # L'onglet reste "actif" même en arrière-plan → le log time continue
                "dom.min_background_timeout_value": 10,
                "dom.timeout.throttling_delay": 0,
                # Désactive la mise en veille des onglets inactifs
                "dom.suspend_inactive_tabs": False,
                # Évite les indicateurs de session automatisée
                "browser.sessionstore.resume_from_crash": False,
                "privacy.trackingprotection.enabled": False,
            },
        )

        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                "Gecko/20100101 Firefox/125.0"
            ),
        )

        page = await context.new_page()

        # Maintient la visibilité de la page (évite que le site mette le timer en pause)
        await page.add_init_script("""
            Object.defineProperty(document, 'hidden',        {get: () => false});
            Object.defineProperty(document, 'visibilityState', {get: () => 'visible'});
            document.addEventListener('visibilitychange', e => e.stopImmediatePropagation(), true);
            window.addEventListener('blur', e => e.stopImmediatePropagation(), true);
        """)

        await login(page)

        quiz_count = 0
        theme_fails = 0

        while quiz_count < max_quizzes:
            try:
                await go_to_thematic_news(page)

                ok = await pick_random_theme(page)
                if not ok:
                    theme_fails += 1
                    if theme_fails > 5:
                        log("Impossible de trouver des thèmes. Arrêt.", "ERR")
                        break
                    await asyncio.sleep(3)
                    continue

                ok = await pick_unfinished_quiz(page)
                if not ok:
                    await page.go_back()
                    await asyncio.sleep(2)
                    continue

                human_sleep(*NAV)
                await skip_to_test(page)

                quiz_count += 1
                log(f"═══ QUIZ #{quiz_count}/{max_quizzes} ═══════════════════", "STEP")
                questions_done = await run_quiz(page)
                log(f"Quiz #{quiz_count} terminé — {questions_done} questions", "OK")

                await asyncio.sleep(2)
                await close_quiz_results(page)

                pause = random.uniform(10, 30)
                log(f"Pause {pause:.0f}s avant le prochain quiz...", "INFO")
                await asyncio.sleep(pause)

                theme_fails = 0

            except Exception as e:
                log(f"Erreur inattendue: {e}", "ERR")
                traceback.print_exc()
                await asyncio.sleep(5)
                try:
                    await page.goto(BASE_URL, wait_until="networkidle")
                    await asyncio.sleep(3)
                except Exception:
                    pass

        log(f"Bot terminé — {quiz_count} quiz complétés.", "OK")
        await browser.close()

# ═══════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="My7Speaking Bot (Ollama)")
    parser.add_argument("--headless",    action="store_true", help="Sans fenêtre visible")
    parser.add_argument("--max-quizzes", type=int, default=999, help="Nombre max de quiz (défaut: illimité)")
    parser.add_argument("--rate",        type=float, default=0.85, help="Taux de bonnes réponses (défaut: 0.85)")
    parser.add_argument("--model",       type=str, default="llama3", help="Modèle Ollama à utiliser (défaut: llama3)")
    args = parser.parse_args()

    CORRECT_ANSWER_RATE = args.rate
    HEADLESS = args.headless
    OLLAMA_MODEL = args.model

    log("My7Speaking Bot (Ollama) démarré", "STEP")
    log(f"Modèle Ollama: {OLLAMA_MODEL}", "INFO")
    log(f"Taux de bonnes réponses: {int(CORRECT_ANSWER_RATE*100)}%", "INFO")
    log(f"Max quiz: {args.max_quizzes}", "INFO")

    asyncio.run(main(args.max_quizzes, HEADLESS))