"""
My7Speaking Bot — Point d'entrée principal
==========================================
Objectif : accumuler 31h de log time sur my7speaking.com

Usage:
    python main.py
    python main.py --headless              # sans fenêtre visible
    python main.py --rate 0.90             # 90% de bonnes réponses
    python main.py --max-quizzes 50        # s'arrête après 50 quiz
    python main.py --model mistral         # changer le modèle Ollama
    python main.py --whisper small         # meilleure transcription audio

Prérequis:
    pip install playwright requests openai-whisper torch
    playwright install firefox
    ollama pull llama3
"""

import asyncio
import random
import argparse
import traceback

from playwright.async_api import async_playwright, Page

import config
from utils import log, human_sleep
from browser import (login, go_to_thematic_news, pick_random_theme,
                     pick_unfinished_quiz, skip_to_test,
                     ensure_logged_in, reset_click_failures,
                     record_click_failure, get_click_failures,
                     MAX_CLICK_FAILURES_BEFORE_RELOGIN)
from quiz import run_quiz, close_quiz_results


# ───────────────────────────────────────────────────────────
#  BOUCLE PRINCIPALE
# ───────────────────────────────────────────────────────────

TARGET_HOURS = 32.0   # Objectif en heures de log time


async def get_time_spent(page: Page) -> float:
    """
    Récupère le temps passé (en heures) depuis la page de progression.
    URL : https://user.7speaking.com/user/progress?to=timespent
    Retourne -1.0 en cas d'échec.
    """
    try:
        current_url = page.url
        await page.goto(
            "https://user.7speaking.com/user/progress?to=timespent",
            wait_until="networkidle",
            timeout=20000,
        )
        await asyncio.sleep(3)

        # Cherche le texte "XXhYY" dans les cards de progression
        time_text = await page.evaluate("""
            () => {
                // Cible la card "TEMPS PASSÉ" contenant un texte de forme "25h57"
                const allEls = [...document.querySelectorAll('*')];
                for (const el of allEls) {
                    if (el.children.length > 0) continue;   // feuilles uniquement
                    const t = el.innerText ? el.innerText.trim() : '';
                    if (/^\\d{1,3}h\\d{2}$/.test(t)) return t;
                }
                return '';
            }
        """)

        # Retourne à la page précédente
        await page.goto(current_url, wait_until="networkidle", timeout=20000)
        await asyncio.sleep(2)

        if not time_text:
            log("Temps passé non trouvé sur la page progression", "WARN")
            return -1.0

        parts = time_text.lower().split("h")
        hours   = float(parts[0])
        minutes = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        total   = hours + minutes / 60.0
        log(f"Temps passé détecté : {time_text} → {total:.2f}h", "INFO")
        return total

    except Exception as e:
        log(f"Erreur lecture temps passé: {e}", "WARN")
        return -1.0


async def main(max_quizzes: int, headless: bool) -> None:
    async with async_playwright() as pw:

        # ── Lancement Firefox ──────────────────────────────
        # Préféré à Chromium : fingerprint différent → moins détecté,
        # et le log time est comptabilisé même en arrière-plan.
        browser = await pw.firefox.launch(
            headless=headless,
            firefox_user_prefs={
                "dom.webdriver.enabled":                   False,
                "useAutomationExtension":                  False,
                "general.useragent.override": (
                    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                    "Gecko/20100101 Firefox/125.0"
                ),
                "dom.min_background_timeout_value":        10,
                "dom.timeout.throttling_delay":            0,
                "dom.suspend_inactive_tabs":               False,
                "dom.timer.background_throttling.enabled": False,
                "browser.sessionstore.resume_from_crash":  False,
                "privacy.trackingprotection.enabled":      False,
            },
        )

        context = await browser.new_context(
            viewport   = {"width": 1280, "height": 900},
            user_agent = (
                "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
                "Gecko/20100101 Firefox/125.0"
            ),
        )

        page = await context.new_page()

        # Script de maintien de la visibilité — empêche le site de
        # détecter que l'onglet est en arrière-plan (log time continue).
        await page.add_init_script("""
            Object.defineProperty(document, 'hidden',         {get: () => false,     configurable: true});
            Object.defineProperty(document, 'visibilityState',{get: () => 'visible', configurable: true});
            document.addEventListener('visibilitychange',
                e => { e.stopImmediatePropagation(); e.preventDefault(); }, true);
            window.addEventListener('blur',
                e => { e.stopImmediatePropagation(); e.preventDefault(); }, true);
        """)

        await login(page)

        quiz_count  = 0
        theme_fails = 0
        total_q     = 0

        while quiz_count < max_quizzes:
            try:
                # ── Vérification session avant chaque quiz ────────────
                if not await ensure_logged_in(page):
                    log("Impossible de se reconnecter après plusieurs essais. Arrêt.", "ERR")
                    break
                reset_click_failures()

                await go_to_thematic_news(page)

                ok = await pick_random_theme(page)
                if not ok:
                    theme_fails += 1
                    record_click_failure()
                    # Trop d'échecs consécutifs → probablement déconnecté
                    if get_click_failures() >= MAX_CLICK_FAILURES_BEFORE_RELOGIN:
                        log(f"⚠ {get_click_failures()} échecs consécutifs → vérification session", "WARN")
                        if not await ensure_logged_in(page):
                            log("Reconnexion impossible. Arrêt.", "ERR")
                            break
                        reset_click_failures()
                    if theme_fails > 5:
                        log("Impossible de trouver des thèmes après 5 essais. Arrêt.", "ERR")
                        break
                    await asyncio.sleep(3)
                    continue

                ok = await pick_unfinished_quiz(page)
                if not ok:
                    log("Aucun quiz non terminé dans ce thème → retour", "WARN")
                    record_click_failure()
                    if get_click_failures() >= MAX_CLICK_FAILURES_BEFORE_RELOGIN:
                        log(f"⚠ {get_click_failures()} échecs consécutifs → vérification session", "WARN")
                        if not await ensure_logged_in(page):
                            log("Reconnexion impossible. Arrêt.", "ERR")
                            break
                        reset_click_failures()
                    await page.go_back()
                    await asyncio.sleep(2)
                    continue

                reset_click_failures()
                human_sleep(*config.NAV)
                await skip_to_test(page)

                quiz_count += 1
                log(f"═══ QUIZ #{quiz_count}/{max_quizzes} ══════════════════════", "STEP")

                questions_done  = await run_quiz(page)
                total_q        += questions_done
                log(f"Quiz #{quiz_count} terminé — {questions_done} questions | total: {total_q}", "OK")

                await asyncio.sleep(2)
                await close_quiz_results(page)

                # ── Vérification objectif 32h ─────────────────────────
                time_spent = await get_time_spent(page)
                if time_spent >= 0:
                    remaining = TARGET_HOURS - time_spent
                    if remaining <= 0:
                        log(f"🎉 Objectif {TARGET_HOURS}h atteint ! "
                            f"Temps passé : {time_spent:.2f}h — arrêt du bot.", "OK")
                        break
                    else:
                        log(f"⏱ Progression : {time_spent:.2f}h / {TARGET_HOURS}h "
                            f"(encore {remaining:.2f}h)", "INFO")
                else:
                    log("Impossible de lire le temps passé, on continue quand même.", "WARN")

                pause = random.uniform(8, 25)
                log(f"Pause {pause:.0f}s avant le prochain quiz...", "INFO")
                await asyncio.sleep(pause)

                theme_fails = 0

            except Exception as e:
                log(f"Erreur inattendue: {e}", "ERR")
                traceback.print_exc()
                record_click_failure()
                await asyncio.sleep(5)

                # Tentative de reconnexion si trop d'erreurs
                if get_click_failures() >= MAX_CLICK_FAILURES_BEFORE_RELOGIN:
                    log("Trop d'erreurs consécutives → tentative de reconnexion", "WARN")
                    try:
                        if await ensure_logged_in(page):
                            reset_click_failures()
                        else:
                            log("Reconnexion impossible. Arrêt.", "ERR")
                            break
                    except Exception:
                        pass
                else:
                    try:
                        await page.goto(config.BASE_URL, wait_until="networkidle")
                        await asyncio.sleep(3)
                    except Exception:
                        pass

        log(f"Bot terminé — {quiz_count} quiz, {total_q} questions au total.", "OK")
        await browser.close()


# ───────────────────────────────────────────────────────────
#  CLI
# ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="My7Speaking Bot — accumule des heures de log time automatiquement"
    )
    parser.add_argument("--headless",    action="store_true",
                        help="Lance Firefox sans fenêtre visible")
    parser.add_argument("--max-quizzes", type=int,   default=999,
                        help="Nombre max de quiz (défaut: illimité)")
    parser.add_argument("--rate",        type=float, default=0.99,
                        help="Taux de bonnes réponses 0-1 (défaut: 0.99)")
    parser.add_argument("--model",       type=str,   default="llama3",
                        help="Modèle Ollama (défaut: llama3)")
    parser.add_argument("--whisper",     type=str,   default="base",
                        help="Modèle Whisper: tiny|base|small|medium (défaut: base)")
    args = parser.parse_args()

    # Applique les arguments CLI sur la config (override)
    config.CORRECT_ANSWER_RATE = args.rate
    config.HEADLESS            = args.headless
    config.OLLAMA_MODEL        = args.model
    config.WHISPER_MODEL       = args.whisper

    log("═" * 50, "STEP")
    log("  My7Speaking Bot — démarrage", "STEP")
    log("═" * 50, "STEP")
    log(f"  Modèle Ollama  : {config.OLLAMA_MODEL}",              "INFO")
    log(f"  Modèle Whisper : {config.WHISPER_MODEL}",             "INFO")
    log(f"  Taux correct   : {int(config.CORRECT_ANSWER_RATE*100)}%", "INFO")
    log(f"  Max quiz       : {args.max_quizzes}",                 "INFO")
    log(f"  Headless       : {config.HEADLESS}",                  "INFO")
    log("═" * 50, "STEP")

    asyncio.run(main(args.max_quizzes, config.HEADLESS))