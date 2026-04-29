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
 
EMAIL    = "" #met ton e mail ici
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
 
def ask_fill_blank(question: str, hint_letter: str) -> str:
    """Compléter la phrase → retourne le mot manquant."""
    hint_info = f"The missing word starts with '{hint_letter}'." if hint_letter else ""
    prompt = f"""Complete this English sentence. {hint_info}
 
Sentence: {question}
 
Reply ONLY with JSON, no explanation, no markdown: {{"word": "<the missing word>"}}"""
    raw = re.sub(r"```json|```", "", ollama(prompt)).strip()
    match = re.search(r'\{.*?\}', raw, re.DOTALL)
    if match:
        raw = match.group()
    return json.loads(raw)["word"]
 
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
    # Les cards sont des liens avec images et titres
    themes = await page.query_selector_all("a[href*='/workshop/news-based-lessons/video-by-topics/']")
    visible = [t for t in themes if await t.is_visible()]
    if not visible:
        # Fallback sur toutes les cards cliquables avec image
        visible = await page.query_selector_all(".MuiCard-root a, [class*='card'] a, figure a")
        visible = [v for v in visible if await v.is_visible()]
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
    all_items = await page.query_selector_all(
        "a[href*='/lesson/'], a[href*='/cours/'], a[href*='/quiz/'], "
        "[class*='lesson-item'] a, [class*='course-card'] a, .lesson a, article a"
    )
    unfinished = []
    for item in all_items:
        if not await item.is_visible():
            continue
        parent_html = await item.evaluate("el => el.closest('article,li,div')?.outerHTML || ''")
        is_done = any(kw in parent_html.lower() for kw in [
            "completed", "done", "check", "fa-check", "finished",
            "terminé", "bg-success", "text-success", "color:rgb(0,188"
        ])
        if not is_done:
            unfinished.append(item)
 
    if not unfinished:
        log("Tous les quiz de ce thème sont terminés, changement de thème...", "WARN")
        return False
 
    pick = random.choice(unfinished[:10])
    title = await pick.inner_text()
    log(f"Quiz sélectionné: {title.strip()[:60]}", "OK")
    await pick.click()
    await page.wait_for_load_state("networkidle")
    await asyncio.sleep(2)
    return True
 
async def skip_to_test(page: Page):
    """Passe la vidéo et clique sur 'Test de compréhension'."""
    log("Passage au test de compréhension...", "STEP")
    for sel in [
        "button:has-text('Test de compréhension')",
        "a:has-text('Test de compréhension')",
        "button:has-text('Passer au test')",
        "[class*='test'] button",
        "a[href*='test']",
        "button:has-text('Commencer')",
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
    """Retourne: 'mcq' | 'fill' | 'audio' | 'unknown'"""
    has_audio = bool(await page.query_selector("audio"))
    has_radio  = bool(await page.query_selector("input[type='radio'], [class*='choice'], [class*='answer']"))
    has_input  = bool(await page.query_selector("input[type='text']:not([type='hidden']), input.fill, [class*='fill']"))
 
    if has_audio:
        return "audio"
    if has_input:
        return "fill"
    if has_radio:
        return "mcq"
    return "unknown"
 
# ═══════════════════════════════════════════════════════════
#  Extraction des éléments de question
# ═══════════════════════════════════════════════════════════
 
async def get_question_text(page: Page) -> str:
    for sel in [
        "[class*='question-text']", "[class*='question_text']",
        ".question p", "h2.question", "[data-question]",
        "[class*='statement']", "[class*='enonce']",
        "p.question", ".quiz-question p", "[class*='quiz'] p",
    ]:
        els = await page.query_selector_all(sel)
        texts = []
        for el in els:
            t = (await el.inner_text()).strip()
            if t and len(t) > 5:
                texts.append(t)
        if texts:
            return " ".join(texts)
    body = await page.evaluate("document.body.innerText")
    lines = [l.strip() for l in body.split("\n") if len(l.strip()) > 10]
    return lines[0] if lines else ""
 
async def get_choices(page: Page) -> list:
    """Retourne liste de dicts {text, element}"""
    for sel in [
        "label[for*='answer']", "label[for*='choice']",
        "[class*='answer'] label", "[class*='choice'] label",
        "input[type='radio'] + label", "input[type='radio'] ~ span",
        ".option label", "[class*='option'] label",
        "button[class*='answer']", "button[class*='choice']",
        "[class*='answer-item']", "[class*='choice-item']",
        "li[class*='answer']", "li[class*='choice']",
    ]:
        els = await page.query_selector_all(sel)
        visible = []
        for el in els:
            if await el.is_visible():
                t = (await el.inner_text()).strip()
                if t:
                    visible.append({"text": t, "element": el})
        if len(visible) >= 2:
            return visible
    return []
 
async def get_fill_input_and_hint(page: Page):
    """Retourne (input_element, hint_letter)"""
    for sel in ["input[type='text']", "input.fill", "[class*='fill'] input", "[class*='blank'] input"]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            hint = ""
            for hsel in ["[class*='hint']", "[class*='indice']", "[class*='letter']", ".first-letter", "small"]:
                hel = await page.query_selector(hsel)
                if hel:
                    t = (await hel.inner_text()).strip()
                    if t:
                        hint = t[0].upper()
                        break
            return inp, hint
    return None, ""
 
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
    question  = await get_question_text(page)
    inp, hint = await get_fill_input_and_hint(page)
 
    if not inp:
        log("FILL: input non trouvé", "WARN")
        return
 
    log(f"FILL: {question[:80]} [indice: {hint}]", "INFO")
 
    try:
        word = ask_fill_blank(question, hint)
    except Exception as e:
        log(f"Ollama FILL erreur: {e}", "ERR")
        word = hint + "..." if hint else "the"
 
    if random.random() >= CORRECT_ANSWER_RATE:
        word = hint + "xyz" if hint else "wrong"
        log("✗ Fausse réponse volontaire", "WARN")
 
    human_sleep(*THINK)
    human_sleep(*CLICK)
    await inp.click()
    await inp.fill(word)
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
    """Clique sur Suivant / Valider."""
    for sel in [
        "button:has-text('Suivant')", "button:has-text('Next')",
        "button:has-text('Valider')", "button:has-text('Confirmer')",
        "button:has-text('OK')", "button:has-text('Continuer')",
        "[class*='next'] button", "[class*='submit'] button",
        "button[type='submit']", ".btn-next", ".btn-submit",
        "button:has-text('>')",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible() and await btn.is_enabled():
            human_sleep(0.5, 1.5)
            await btn.click()
            await asyncio.sleep(1.5)
            return True
    return False
 
# ═══════════════════════════════════════════════════════════
#  Gestion d'un quiz complet
# ═══════════════════════════════════════════════════════════
 
async def run_quiz(page: Page) -> int:
    """Passe toutes les questions d'un quiz. Retourne le nb de questions répondues."""
    count = 0
    max_q = 30
 
    async def is_quiz_done():
        for sel in [
            "button:has-text('Terminer')", "a:has-text('Terminer')",
            "[class*='result']", "[class*='score']", "[class*='recap']",
            "h1:has-text('Résultat')", "h2:has-text('Score')",
        ]:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                return True
        return False
 
    while count < max_q:
        await asyncio.sleep(1)
 
        if await is_quiz_done():
            log(f"Quiz terminé après {count} questions", "OK")
            break
 
        qtype = await detect_question_type(page)
        count += 1
        log(f"─── Q#{count} [{qtype}] ───────────────────────")
 
        if qtype == "mcq":
            await answer_mcq(page, count)
        elif qtype == "fill":
            await answer_fill(page, count)
        elif qtype == "audio":
            await answer_audio(page, count)
        else:
            log("Type de question inconnu, tentative MCQ...", "WARN")
            await answer_mcq(page, count)
 
        moved = await click_next_question(page)
        if not moved:
            await asyncio.sleep(2)
            if await is_quiz_done():
                break
            log("Pas de bouton Suivant trouvé, attente...", "WARN")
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