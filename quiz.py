# ═══════════════════════════════════════════════════════════
#  quiz.py — Logique des questions et boucle quiz
#            • Extraction DOM (question, choix, indice, audio)
#            • Réponses MCQ / fill / audio
#            • Boucle run_quiz + close_quiz_results
# ═══════════════════════════════════════════════════════════

import asyncio
import random
import os
import tempfile

from playwright.async_api import Page

import config
from utils import log, human_sleep, maybe_wrong
from ai import (ask_mcq, ask_fill_blank, ask_audio_mcq,
                parse_hint, transcribe_audio)
from browser import robust_click, dismiss_overlays, spa_goto


# ───────────────────────────────────────────────────────────
#  DÉTECTION DU TYPE DE QUESTION
# ───────────────────────────────────────────────────────────

async def detect_question_type(page: Page) -> str:
    """
    Retourne 'mcq' | 'fill' | 'audio' | 'unknown'.
    Priorité : audio > fill > mcq.
    """
    # Seulement un lecteur audio DANS la carte de la question
    # (le lecteur de la vidéo/news peut rester dans le DOM et fausser la détection)
    if await page.query_selector(
        "div[class*='question-container'] audio, div.question audio, form.question__form audio"
    ):
        return "audio"

    if await page.query_selector(
        "input.MuiInputBase-input, input[placeholder*='Saisissez'], "
        "input[placeholder*='votre'], .MuiTextField-root input"
    ):
        return "fill"

    if await page.query_selector(
        "div[class*='answer-container'] button, .answer-container button, "
        "span[class*='question__customLabel'], span[class*='question_customLabel']"
    ):
        return "mcq"

    return "unknown"


# ───────────────────────────────────────────────────────────
#  EXTRACTION DES ÉLÉMENTS DE PAGE
# ───────────────────────────────────────────────────────────

async def get_question_text(page: Page) -> str:
    """Extrait le texte de la question (h2.question__title sur 7speaking)."""
    for sel in [
        "h2[class*='question__title']", "h2[class*='question_title']",
        ".question__title", "h2.MuiTypography-h2",
        "[class*='question-container'] h2", "h2.MuiTypography-root",
    ]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            t = (await el.inner_text()).strip()
            if t and len(t) > 5:
                return t

    return await page.evaluate("""
        () => {
            const h2s = [...document.querySelectorAll('h2')];
            const q   = h2s.find(el => el.offsetParent && el.innerText.trim().length > 5);
            return q ? q.innerText.trim() : '';
        }
    """)


async def get_choices(page: Page) -> list:
    """
    Extrait les choix de réponse MCQ.
    DOM : div.answer-container > button > span.question__customLabel
    Retourne [{"text": str, "element": ElementHandle}]
    """
    SKIP = {"Valider","Suivant","Next","OK","Continuer","Retour","Précédent","Skip","Terminer"}

    # Essai 1 : spans customLabel dans answer-container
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
        btn_handle = await span.evaluate_handle("el => el.closest('button')")
        el = btn_handle.as_element() if btn_handle else span
        results.append({"text": t, "element": el})
    if len(results) >= 2:
        return results

    # Essai 2 : boutons directs dans answer-container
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


async def get_fill_input_and_hint(page: Page) -> tuple:
    """
    Retourne (input_element, hint_raw_text).

    DOM 7speaking confirmé :
      <h6 class="question__clue MuiTypography-subtitle2">
        <span class="textFix">Indice :</span>
        <span>A word beginning with an o</span>
      </h6>
    """
    inp = None
    for sel in ["input.MuiInputBase-input", "input[placeholder*='Saisissez']",
                "input[placeholder*='votre']", ".MuiTextField-root input", "input[type='text']"]:
        candidate = await page.query_selector(sel)
        if not candidate or not await candidate.is_visible():
            continue
        autocomplete = await candidate.get_attribute("autocomplete") or ""
        if autocomplete in ("username", "email", "password"):
            continue
        inp = candidate
        break

    if not inp:
        return None, ""

    hint_raw = await page.evaluate("""
        () => {
            // 1. h6.question__clue — sélecteur exact du DOM 7speaking
            const c1 = document.querySelector('h6[class*="question__clue"], h6[class*="question_clue"]');
            if (c1 && c1.offsetParent) return c1.innerText.trim();

            // 2. Conteneur clue_n_transition
            const c2 = document.querySelector('[class*="clue_n_transition"], [class*="clue-container"]');
            if (c2 && c2.offsetParent) return c2.innerText.trim();

            // 3. Tout élément dont le texte commence par "Indice"
            const found = [...document.querySelectorAll('h6,h5,p,span,div,li,small,label')]
                .find(el => el.offsetParent && el.innerText.trim().toLowerCase().startsWith('indice'));
            if (found) return found.innerText.trim();

            // 4. Classe CSS générique
            const gen = document.querySelector('[class*="hint"],[class*="indice"],[class*="clue"],[class*="tip"]');
            return (gen && gen.offsetParent) ? gen.innerText.trim() : "";
        }
    """)

    log(f"  Indice brut extrait: '{hint_raw}'", "INFO")
    return inp, hint_raw


async def get_audio_src(page: Page) -> str:
    """Extrait le src de la balise <audio>."""
    audio = await page.query_selector(
        "div[class*='question-container'] audio, div.question audio, form.question__form audio"
    ) or await page.query_selector("audio")
    if not audio:
        return ""
    src = await audio.get_attribute("src")
    if not src:
        src = await audio.evaluate("el => el.currentSrc || el.src || ''")
    return src or ""


async def download_audio_file(page: Page, src: str) -> str:
    """Télécharge un fichier audio, retourne le chemin temporaire."""
    audio_bytes = await page.evaluate(f"""
        async () => {{
            const r   = await fetch("{src}");
            const buf = await r.arrayBuffer();
            return Array.from(new Uint8Array(buf));
        }}
    """)
    suffix = ".mp3" if ".mp3" in src.lower() else ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(bytes(audio_bytes))
        return f.name


# ───────────────────────────────────────────────────────────
#  RÉPONDRE AUX QUESTIONS
# ───────────────────────────────────────────────────────────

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
        log(f"  → Ollama recommande #{correct+1}: {choices[correct]['text'][:40]}", "INFO")
    except Exception as e:
        log(f"Ollama MCQ erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*config.THINK)
    human_sleep(*config.CLICK)

    ok = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:40])
    log(f"  {'✓' if idx == correct else '✗ (volontaire)'} Répondu: '{choices[idx]['text'][:50]}'",
        "OK" if idx == correct else "WARN")
    if not ok:
        log("  Clic MCQ échoué !", "ERR")


async def answer_fill(page: Page, q_num: int) -> None:
    """Répond à une question de complétion de phrase."""
    question       = await get_question_text(page)
    inp, hint_raw  = await get_fill_input_and_hint(page)
    if not inp:
        log(f"FILL Q#{q_num}: input non trouvé", "WARN")
        return

    hint_info = parse_hint(hint_raw)
    log(f"FILL: {question[:100]}", "INFO")
    log(f"  Indice : '{hint_raw}'", "INFO")

    try:
        word = ask_fill_blank(question, hint_raw)
        log(f"  → Ollama propose: '{word}'", "INFO")
    except Exception as e:
        log(f"FILL Ollama erreur: {e}", "ERR")
        word = hint_info["word"] or hint_info["letter"] or "the"

    if random.random() >= config.CORRECT_ANSWER_RATE:
        log(f"  ✗ Fausse réponse volontaire ({word} → xxwrong)", "WARN")
        word = "xxwrong"
    else:
        log(f"  ✓ Mot final: '{word}'", "OK")

    human_sleep(*config.THINK)

    # Saisie React-compatible : inp.fill() ne déclenche pas onChange React
    await inp.click()
    await asyncio.sleep(0.3)
    await inp.evaluate("el => { el.value=''; el.dispatchEvent(new Event('input',{bubbles:true})); }")
    await asyncio.sleep(0.2)
    await inp.type(word, delay=random.randint(90, 160))
    await asyncio.sleep(0.4)
    await inp.evaluate("""el => {
        el.dispatchEvent(new Event('input',  {bubbles:true}));
        el.dispatchEvent(new Event('change', {bubbles:true}));
        el.dispatchEvent(new KeyboardEvent('keyup', {bubbles:true}));
    }""")
    await asyncio.sleep(0.5)
    log(f"  Saisi: '{word}'", "OK")


async def answer_audio(page: Page, q_num: int) -> None:
    """Répond à une question de compréhension orale."""
    log(f"AUDIO Q#{q_num}: détection du lecteur...", "STEP")
    src        = await get_audio_src(page)
    transcript = ""

    if src:
        log(f"  Audio src: {src[:80]}", "INFO")
        try:
            path       = await download_audio_file(page, src)
            transcript = transcribe_audio(path)
            os.unlink(path)
            log(f"  Transcription: '{transcript[:120]}'", "OK")
        except Exception as e:
            log(f"  Erreur audio: {e}", "WARN")
    else:
        log("  Pas de src audio trouvé", "WARN")

    question = await get_question_text(page)
    choices  = await get_choices(page)
    if not choices:
        log(f"AUDIO Q#{q_num}: aucun choix trouvé", "WARN")
        return

    try:
        correct = ask_audio_mcq(transcript or "audio non disponible", question,
                                [c["text"] for c in choices])
        log(f"  → Ollama recommande #{correct+1}: {choices[correct]['text'][:40]}", "INFO")
    except Exception as e:
        log(f"  Ollama AUDIO erreur: {e}", "ERR")
        correct = 0

    idx = maybe_wrong(correct, len(choices))
    human_sleep(*config.THINK)
    human_sleep(*config.CLICK)
    ok = await robust_click(page, choices[idx]["element"], choices[idx]["text"][:40])
    log(f"  {'✓' if idx == correct else '✗'} Audio répondu: '{choices[idx]['text'][:50]}'",
        "OK" if ok else "WARN")


# ───────────────────────────────────────────────────────────
#  BOUTON VALIDER / SUIVANT
# ───────────────────────────────────────────────────────────

async def click_next_question(page: Page) -> bool:
    """Clique sur 'Valider' puis si besoin sur 'Suivant'."""
    LABELS = ["Valider", "Suivant", "Next", "Continuer", "Confirmer", "OK"]

    for label in LABELS:
        try:
            btn = await page.wait_for_selector(
                f"button:has-text('{label}')", state="visible", timeout=3000
            )
            if btn and await btn.is_enabled():
                human_sleep(0.3, 0.8)
                ok = await robust_click(page, btn, f"bouton '{label}'")
                if ok:
                    await asyncio.sleep(1.8)
                    log(f"→ '{label}' cliqué", "INFO")
                    return True
        except Exception:
            continue

    # Fallback : premier bouton primaire MUI activé
    try:
        btn = await page.query_selector("button.MuiButton-containedPrimary")
        if btn and await btn.is_visible() and await btn.is_enabled():
            human_sleep(0.3, 0.8)
            ok = await robust_click(page, btn, "MuiButton-containedPrimary")
            if ok:
                await asyncio.sleep(1.8)
                log("→ MuiButton-containedPrimary cliqué (fallback)", "INFO")
                return True
    except Exception:
        pass

    # Fallback JS
    result = await page.evaluate("""
        () => {
            const labels = ['Valider','Suivant','Next','OK','Continuer'];
            const b = [...document.querySelectorAll('button')].find(b =>
                !b.disabled && b.offsetParent && labels.includes(b.innerText.trim())
            );
            if (b) {
                ['mousedown','mouseup','click'].forEach(ev =>
                    b.dispatchEvent(new MouseEvent(ev, {bubbles:true,cancelable:true}))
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


# ───────────────────────────────────────────────────────────
#  BOUCLE QUIZ
# ───────────────────────────────────────────────────────────

async def dump_debug(page: Page, name: str) -> None:
    """Capture d'écran + HTML quand le bot est bloqué, pour diagnostiquer."""
    try:
        d = os.path.join(tempfile.gettempdir(), "7speaking_debug")
        os.makedirs(d, exist_ok=True)
        await page.screenshot(path=os.path.join(d, f"{name}.png"))
        with open(os.path.join(d, f"{name}.html"), "w") as f:
            f.write(await page.content())
        log(f"  Debug enregistré: {d}/{name}.png", "WARN")
    except Exception:
        pass


async def run_quiz(page: Page) -> int:
    """
    Boucle sur toutes les questions d'un quiz jusqu'à la fin.
    Anti-doublon : si même question détectée deux fois → écran de feedback → clic Suivant.
    Retourne le nombre de questions répondues.
    """
    count  = 0
    max_q  = 40
    last_q = ""
    stall  = 0
    intro_tries = 0

    async def is_done() -> bool:
        for sel in ["button:has-text('Terminer')", "[class*='result']", "[class*='score']",
                    "[class*='recap']", "[class*='completion']",
                    "h1:has-text('Résultat')", "h2:has-text('Score')"]:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                return True
        return False

    await asyncio.sleep(2.5)

    while count < max_q:
        await asyncio.sleep(1)
        await dismiss_overlays(page)   # pop-ups / visite guidée entre les sections

        if await is_done():
            log(f"Quiz terminé après {count} questions ✓", "OK")
            break

        qtype = await detect_question_type(page)
        cur_q = await get_question_text(page)

        # Écran intermédiaire (ex. "Welcome" entre deux sections) : pas une question
        has_answers = await page.locator(
            "div[class*='answer-container'] button:visible, input.MuiInputBase-input:visible"
        ).count()
        has_title = await page.locator("h2[class*='question__title']").count()
        if (not has_title and not has_answers) or cur_q.strip().lower() in ("welcome", "bienvenue"):
            intro_tries += 1
            if intro_tries == 1:
                await dump_debug(page, f"intro_q{count}")
            log(f"Écran intermédiaire ('{cur_q[:30]}') → recherche d'un bouton pour continuer", "WARN")
            await dismiss_overlays(page)
            for label in ["Commencer", "Démarrer", "Start", "C'est parti", "Continuer",
                          "Suivant", "Next", "OK"]:
                b = page.locator(f"button:has-text(\"{label}\")").last
                try:
                    if await b.is_visible() and await b.is_enabled():
                        await b.click(timeout=4000)
                        log(f"  → '{label}' cliqué", "INFO")
                        break
                except Exception:
                    pass
            await asyncio.sleep(2)
            if intro_tries > 5:
                log("Bloqué sur un écran intermédiaire → abandon du quiz", "ERR")
                break
            continue
        intro_tries = 0

        if cur_q and cur_q == last_q:
            log("⚠ Même question (feedback) → clic Suivant", "WARN")
            if stall == 1:
                await dump_debug(page, f"stall_q{count}")
            await click_next_question(page)
            await asyncio.sleep(2)
            stall += 1
            if stall > 5:
                log("Bloqué 5 tours → abandon du quiz", "ERR")
                break
            continue

        stall  = 0
        count += 1
        last_q = cur_q
        log(f"─── Q#{count} [{qtype.upper()}] {'─'*28}", "STEP")

        if qtype == "mcq":
            await answer_mcq(page, count)
        elif qtype == "fill":
            await answer_fill(page, count)
        elif qtype == "audio":
            await answer_audio(page, count)
        else:
            log(f"Type inconnu → tentative MCQ", "WARN")
            await answer_mcq(page, count)

        moved = await click_next_question(page)
        if not moved:
            await asyncio.sleep(2)
            if await is_done():
                break
            log("Aucun bouton trouvé, attente 4s...", "WARN")
            await asyncio.sleep(4)

    return count


async def close_quiz_results(page: Page) -> None:
    """Ferme l'écran de résultats et revient au listing."""
    for sel in ["button:has-text('Terminer')", "a:has-text('Terminer')",
                "button:has-text('Retour')", "a:has-text('Retour')",
                "button:has-text('Fermer')", "a:has-text('Fermer')",
                "a:has-text('Continuer')", "button:has-text('Continuer')",
                "[class*='close']", ".btn-back"]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            await robust_click(page, btn, f"fermer: {sel}")
            await page.wait_for_load_state("networkidle")
            await asyncio.sleep(2)
            return
    log("Bouton fermeture non trouvé → retour accueil (navigation interne)", "WARN")
    await spa_goto(page, "/home")