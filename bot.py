"""
My7Speaking Bot — Automatisation complète (version Ollama/gratuite)
Objectif : accumuler 31h de log time sur my7speaking.com
 
Usage:
    python bot.py
    python bot.py --headless          # sans fenêtre visible
    python bot.py --rate 0.90         # 90% de bonnes réponses
    python bot.py --max-quizzes 50    # s'arrête après 50 quiz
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
PASSWORD = ""  # met ton password ici
 
BASE_URL            = "https://user.7speaking.com"
CORRECT_ANSWER_RATE = 0.85   # 85% bonnes réponses
WHISPER_MODEL       = "base" # tiny|base|small
HEADLESS            = False
 
OLLAMA_URL   = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3"  # ou llama3.2, mistral, gemma, etc.
 
# Délais humains
THINK = (45.0, 75.0)  # réflexion avant de répondre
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
    # Extraire le premier objet JSON trouvé
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    data = json.loads(raw)
    return int(data["correct"]) - 1
 
def ask_fill_blank(question: str, hint_tuple) -> str:
    """
    Compléter la phrase a trou.
    hint_tuple = (hint_full_text, first_letter)  ou  string legacy
    """
    if isinstance(hint_tuple, tuple):
        hint_full, letter = hint_tuple
    else:
        hint_full, letter = hint_tuple, ""

    letter_constraint = f"The missing word MUST start with the letter '{letter}'." if letter else ""
    hint_line = f"Hint from the exercise: {hint_full}" if hint_full and hint_full.strip() != "Indice :" else ""

    prompt = f"""You are an English language expert. Complete the blank in this English sentence.

Sentence: {question}
{hint_line}
{letter_constraint}

Rules:
- Reply with ONE single word only (the word that fills the blank ____)
- The word must fit grammatically and semantically
- Do NOT include the full sentence, only the missing word
- Reply ONLY with JSON: {{"word": "<single missing word>"}}"""

    raw = re.sub(r"```json|```", "", ollama(prompt)).strip()
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    word = json.loads(raw)["word"].strip().strip('"').strip("'")
    # Sécurité : si Ollama renvoie une phrase entière, prendre le premier mot qui commence par la bonne lettre
    if " " in word:
        candidates = [w for w in word.split() if not letter or w.lower().startswith(letter.lower())]
        word = candidates[0] if candidates else word.split()[0]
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
#  Login
# ═══════════════════════════════════════════════════════════
 
async def login(page: Page):
    log("Connexion à My7Speaking...", "STEP")
    await page.goto(BASE_URL, wait_until="networkidle")
    await asyncio.sleep(2)
 
    for sel in ["a[href*='login']", "a[href*='connexion']", "button:has-text('Se connecter')", "a:has-text('Se connecter')"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await btn.click()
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
 
    for sel in ["button[type='submit']", "input[type='submit']", "button:has-text('Connexion')", "button:has-text('Se connecter')"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await btn.click()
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
    await page.goto(f"{BASE_URL}/workshop/news-based-lessons/video-by-topics", wait_until="networkidle")
    await asyncio.sleep(2)
    log("Sur la page News thématiques", "OK")
 
async def pick_random_theme(page: Page) -> bool:
    """Clique sur une thématique aléatoire parmi les cards."""
    log("Sélection d'une thématique aléatoire...", "STEP")
 
    # Attendre que les cards soient chargées
    try:
        await page.wait_for_selector("a[href*='/video-by-theme/']", timeout=8000)
    except:
        log("Timeout attente thèmes", "WARN")
 
    themes = await page.query_selector_all("a[href*='/video-by-theme/']")
    visible = [t for t in themes if await t.is_visible()]
 
    if not visible:
        log("Aucune thématique trouvée", "WARN")
        return False
 
    pick = random.choice(visible)
    name = await pick.inner_text()
    log(f"Thème choisi: {name.strip()[:40]}", "OK")
    await pick.click()
    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True
 
async def pick_unfinished_quiz(page: Page) -> bool:
    """Sélectionne un quiz non terminé dans la thématique."""
    log("Recherche d'un quiz non terminé...", "STEP")
    log(f"URL actuelle: {page.url}", "INFO")
 
    await asyncio.sleep(3)  # laisser React finir le rendu
 
    # Compter via JS comme dans la console du navigateur
    count = await page.evaluate("document.querySelectorAll(\"div[class*='plainItem']\").length")
    log(f"Cards trouvées via JS: {count}", "INFO")
 
    if count == 0:
        log("Aucun quiz trouvé dans ce thème", "WARN")
        return False
 
    # Cliquer sur une card aléatoire directement via JS
    clicked = await page.evaluate("""
        () => {
            const items = document.querySelectorAll("div[class*='plainItem']");
            if (items.length === 0) return '';
            const pick = items[Math.floor(Math.random() * Math.min(items.length, 10))];
            const title = pick.innerText;
            pick.click();
            return title;
        }
    """)
 
    if not clicked:
        log("Clic JS échoué", "WARN")
        return False
 
    log(f"Quiz sélectionné: {clicked.strip()[:60]}", "OK")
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
            await btn.click()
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

    # Fill : input MUI avec placeholder "Saisissez votre réponse"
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
    # Fallback JS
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
    On cible les spans pour le texte et on remonte au button pour cliquer.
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
        # Remonte au button parent
        btn = await span.evaluate_handle("el => el.closest('button')")
        el = btn.as_element() if btn else span
        results.append({"text": t, "element": el})
    if len(results) >= 2:
        return results

    # 2. Fallback : tous les boutons de l'answer-container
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
    Retourne (input_element, hint_full_text).
    DOM 7speaking :
      - input : <input class="MuiInputBase-input" placeholder="Saisissez votre réponse">
      - indice : un élément contenant "Indice : A word beginning with an d"
                 => on retourne le texte COMPLET pour donner max contexte à Ollama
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
            # Vérifie que ce n'est pas un champ de recherche ou login
            ph = await candidate.get_attribute("placeholder") or ""
            autocomplete = await candidate.get_attribute("autocomplete") or ""
            if autocomplete in ("username", "email", "password"):
                continue
            inp = candidate
            break

    if not inp:
        return None, ""

    # Cherche l'indice — peut contenir "Indice : A word beginning with an d"
    hint_full = ""
    hint_el = await page.evaluate_handle("""
        () => {
            // Cherche un élément visible qui contient "Indice"
            const all = [...document.querySelectorAll('p, span, div, li')];
            return all.find(el =>
                el.offsetParent &&
                el.children.length === 0 &&
                el.innerText.includes('Indice')
            ) || null;
        }
    """)
    if hint_el and hint_el.as_element():
        hint_full = (await hint_el.as_element().inner_text()).strip()

    # Extraction robuste de la lettre depuis l'indice
    letter = ""
    if hint_full:
        # "Indice : A word beginning with an d" => "d"
        m = re.search(r"beginning with an?\s+([a-zA-Z])", hint_full, re.IGNORECASE)
        if m:
            letter = m.group(1).lower()
        # "Indice : d" => "d"  (indice court = juste la lettre)
        elif re.match(r"Indice\s*:\s*([a-zA-Z])$", hint_full.strip()):
            letter = re.match(r"Indice\s*:\s*([a-zA-Z])", hint_full.strip()).group(1).lower()

    log(f"  Indice brut: '{hint_full}' → lettre: '{letter}'", "INFO")
    return inp, (hint_full, letter)
 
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
 
    try:
        await choices[idx]["element"].click()
        marker = "✓" if idx == correct else "✗"
        log(f"{marker} Répondu: {choices[idx]['text'][:40]}", "OK" if idx == correct else "WARN")
    except Exception as e:
        log(f"Erreur clic choix: {e}", "ERR")
 
async def answer_fill(page: Page, q_num: int):
    question          = await get_question_text(page)
    inp, hint_tuple   = await get_fill_input_and_hint(page)

    if not inp:
        log("FILL: input non trouvé", "WARN")
        return

    hint_full = hint_tuple[0] if isinstance(hint_tuple, tuple) else hint_tuple
    letter    = hint_tuple[1] if isinstance(hint_tuple, tuple) else ""
    log(f"FILL: {question[:80]}", "INFO")
    log(f"FILL indice: '{hint_full}' | lettre: '{letter}'", "INFO")

    try:
        word = ask_fill_blank(question, hint_tuple)
    except Exception as e:
        log(f"Ollama FILL erreur: {e}", "ERR")
        word = letter + "rop" if letter else "drop"   # fallback plausible

    # 15% de fausse réponse volontaire
    if random.random() >= CORRECT_ANSWER_RATE:
        wrong_word = (letter or "x") + "wrong"
        log(f"✗ Fausse réponse volontaire ({word} → {wrong_word})", "WARN")
        word = wrong_word
    else:
        log(f"✓ Mot trouvé: {word}", "OK")

    human_sleep(*THINK)

    # ── Saisie React-compatible ──────────────────────────────────────────────
    # inp.fill() ne déclenche pas les events React (onChange) → le bouton Valider
    # reste désactivé. Solution : cliquer, vider via triple-click + delete, puis
    # taper lettre par lettre avec dispatchEvent pour forcer React à réagir.
    await inp.click()
    await asyncio.sleep(0.3)

    # Vide le champ proprement
    await inp.evaluate("el => { el.value = ''; el.dispatchEvent(new Event('input', {bubbles:true})); }")
    await asyncio.sleep(0.2)

    # Tape lettre par lettre (déclenche les events natifs que React écoute)
    await inp.type(word, delay=random.randint(80, 150))
    await asyncio.sleep(0.3)

    # Force un dernier event input/change au cas où
    await inp.evaluate("""el => {
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
    }""")
    await asyncio.sleep(0.5)
    log(f"Saisi: {word}", "OK")
 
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
        correct = ask_audio_mcq(transcript or "audio non disponible", question, [c["text"] for c in choices])
    except Exception as e:
        log(f"Ollama AUDIO-MCQ erreur: {e}", "ERR")
        correct = 0
 
    idx = maybe_wrong(correct, len(choices))
    human_sleep(*THINK)
    human_sleep(*CLICK)
 
    try:
        await choices[idx]["element"].click()
        log(f"Audio répondu: {choices[idx]['text'][:40]}", "OK")
    except Exception as e:
        log(f"Erreur clic audio: {e}", "ERR")
 
async def click_next_question(page: Page) -> bool:
    """
    Clique sur Valider puis, si besoin, sur Suivant.
    Sur 7speaking le flux est :
      1. Répondre  →  cliquer "Valider"  (bouton rose MuiButton-containedPrimary)
      2. Feedback affiché  →  cliquer "Suivant" pour passer à la prochaine question
    On gère les deux en un seul appel.
    """
    LABELS = ["Valider", "Suivant", "Next", "Continuer", "Confirmer", "OK"]

    for label in LABELS:
        try:
            # Attend max 3s que le bouton soit activé (évite le timeout de 30s)
            btn = await page.wait_for_selector(
                f"button:has-text('{label}')",
                state="visible",
                timeout=3000
            )
            if btn and await btn.is_enabled():
                human_sleep(0.4, 1.0)
                await btn.click()
                await asyncio.sleep(1.5)
                log(f"→ '{label}' cliqué", "INFO")
                return True
        except Exception:
            continue

    # Fallback : cherche n'importe quel bouton primaire activé
    try:
        btn = await page.query_selector("button.MuiButton-containedPrimary")
        if btn and await btn.is_visible() and await btn.is_enabled():
            human_sleep(0.4, 1.0)
            await btn.click()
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
    Correctif double-question : on mémorise l'URL + texte de la question
    pour détecter si la page a vraiment changé avant de répondre à nouveau.
    """
    count     = 0
    max_q     = 30
    last_q    = ""   # texte de la dernière question traitée
    stall     = 0    # compteur de tours sans progression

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

    # Attend que la première question soit visible
    await asyncio.sleep(2)

    while count < max_q:
        await asyncio.sleep(1)

        if await is_quiz_done():
            log(f"Quiz terminé après {count} questions ✓", "OK")
            break

        # ── Détecte la question courante ──────────────────────────────────
        qtype   = await detect_question_type(page)
        cur_q   = await get_question_text(page)

        # Si même question qu'avant → on est sur l'écran de feedback "Valider"
        # ou la page n'a pas encore changé : on clique Suivant et on attend
        if cur_q and cur_q == last_q:
            log("Même question détectée → attente changement page...", "WARN")
            await click_next_question(page)
            await asyncio.sleep(2)
            stall += 1
            if stall > 4:
                log("Bloqué sur la même question, on passe", "ERR")
                break
            continue
        stall = 0

        # ── Nouvelle question ─────────────────────────────────────────────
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

        # ── Clique Valider puis Suivant ───────────────────────────────────
        moved = await click_next_question(page)
        if not moved:
            await asyncio.sleep(2)
            if await is_quiz_done():
                break
            # Dernier recours : cherche n'importe quel bouton activé
            fallback = await page.evaluate("""
                () => {
                    const btns = [...document.querySelectorAll('button')];
                    const b = btns.find(b => !b.disabled && b.offsetParent &&
                        ['Valider','Suivant','Next','OK','Continuer'].includes(b.innerText.trim()));
                    if (b) { b.click(); return b.innerText.trim(); }
                    return '';
                }
            """)
            if fallback:
                log(f"→ Fallback JS cliqué: '{fallback}'", "WARN")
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
            await btn.click()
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
        browser = await pw.chromium.launch(
            headless=headless,
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        """)
 
        page = await context.new_page()
 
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
                except:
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
