# ═══════════════════════════════════════════════════════════
#  browser.py — Contrôle du navigateur Firefox
#               • Clic robuste (4 tentatives)
#               • Login
#               • Navigation : thèmes → quiz
# ═══════════════════════════════════════════════════════════

import asyncio
import random

from playwright.async_api import Page

import config
from utils import log, human_sleep


# ───────────────────────────────────────────────────────────
#  CLIC ROBUSTE
# ───────────────────────────────────────────────────────────

async def robust_click(page: Page, element, label: str = "") -> bool:
    """
    Clic fiable en 4 tentatives progressives :
      1. Playwright natif + scroll  (propre, déclenche tous les events React)
      2. Click avec force=True      (ignore les éléments partiellement couverts)
      3. JS MouseEvent dispatch     (contourne les overlays React)
      4. JS .click() direct         (dernier recours absolu)
    Retourne True dès qu'une tentative réussit.
    """
    if element is None:
        log(f"  robust_click: élément None ({label})", "WARN")
        return False

    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.2)
        await element.click(timeout=6000)
        log(f"  ✓ clic natif: {label}", "INFO")
        return True
    except Exception as e:
        log(f"  ✗ clic natif échoué ({label}): {type(e).__name__}", "WARN")

    try:
        await element.scroll_into_view_if_needed()
        await asyncio.sleep(0.4)
        await element.click(force=True, timeout=6000)
        log(f"  ✓ clic forcé: {label}", "INFO")
        return True
    except Exception as e:
        log(f"  ✗ clic forcé échoué ({label}): {type(e).__name__}", "WARN")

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
    except Exception as e:
        log(f"  ✗ clic JS MouseEvent échoué ({label}): {type(e).__name__}", "WARN")

    try:
        await element.evaluate("el => el.click()")
        log(f"  ✓ clic JS direct: {label}", "INFO")
        return True
    except Exception as e:
        log(f"  ✗ clic JS direct échoué ({label}): {type(e).__name__}", "ERR")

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


# Compteur global d'échecs consécutifs pour détecter une déconnexion silencieuse
_consecutive_click_failures = 0
MAX_CLICK_FAILURES_BEFORE_RELOGIN = 6


def reset_click_failures() -> None:
    global _consecutive_click_failures
    _consecutive_click_failures = 0


def record_click_failure() -> int:
    """Incrémente le compteur et retourne la valeur courante."""
    global _consecutive_click_failures
    _consecutive_click_failures += 1
    return _consecutive_click_failures


def get_click_failures() -> int:
    return _consecutive_click_failures


# ───────────────────────────────────────────────────────────
#  DÉTECTION SESSION / RECONNEXION AUTO
# ───────────────────────────────────────────────────────────

LOGIN_URL = "https://user.7speaking.com/"
_LOGIN_INDICATORS = ["login", "connexion", "signin", "sign-in", "auth"]

def _url_is_login(url: str) -> bool:
    """Retourne True si l'URL correspond à la page de connexion."""
    url_lower = url.lower()
    return any(kw in url_lower for kw in _LOGIN_INDICATORS)


async def is_logged_in(page: Page) -> bool:
    """
    Vérifie si la session est toujours active.
    Critères : URL pas sur login ET au moins un élément authentifié visible.
    """
    if _url_is_login(page.url):
        return False
    # Cherche un élément qui n'existe qu'une fois connecté
    for sel in [
        "[class*='userMenu']", "[class*='user-menu']", "[class*='avatar']",
        "a[href*='/user/progress']", "a[href*='/workshop']",
        "[class*='navbar'] [class*='profil']",
    ]:
        el = await page.query_selector(sel)
        if el and await el.is_visible():
            return True
    # Si l'URL est clairement sur le site (pas login) c'est probablement OK
    return "7speaking.com" in page.url and not _url_is_login(page.url)


async def ensure_logged_in(page: Page) -> bool:
    """
    Vérifie la session et reconnecte automatiquement si nécessaire.
    Retourne True si connecté (ou reconnecté), False si échec.
    """
    if await is_logged_in(page):
        return True

    log("⚠ Session expirée — reconnexion automatique...", "WARN")
    try:
        await login(page)
        if await is_logged_in(page):
            log("✓ Reconnexion réussie", "OK")
            return True
        else:
            log("✗ Reconnexion échouée", "ERR")
            return False
    except Exception as e:
        log(f"✗ Erreur lors de la reconnexion: {e}", "ERR")
        return False


# ───────────────────────────────────────────────────────────
#  LOGIN
# ───────────────────────────────────────────────────────────

async def login(page: Page) -> None:
    log("Connexion à My7Speaking...", "STEP")
    await page.goto(config.BASE_URL, wait_until="networkidle")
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
            await inp.fill(config.EMAIL)
            log(f"Identifiant rempli via: {sel}", "OK")
            break

    await asyncio.sleep(0.5)

    for sel in ["input[type='password']", "input[name='password']", "#password"]:
        inp = await page.query_selector(sel)
        if inp and await inp.is_visible():
            await inp.fill(config.PASSWORD)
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
    await asyncio.sleep(3)

    if "login" in page.url.lower() or "connexion" in page.url.lower():
        log("⚠ Login possiblement échoué — vérifie les identifiants", "WARN")
    else:
        log("Connecté !", "OK")


# ───────────────────────────────────────────────────────────
#  NAVIGATION VERS LES QUIZ
# ───────────────────────────────────────────────────────────

async def go_to_thematic_news(page: Page) -> None:
    log("Navigation → News thématiques", "STEP")
    await page.goto(
        f"{config.BASE_URL}/workshop/news-based-lessons/video-by-topics",
        wait_until="networkidle",
    )
    await asyncio.sleep(2)
    log("Sur la page News thématiques", "OK")


async def pick_random_theme(page: Page) -> bool:
    """Clique sur une thématique aléatoire parmi les cards."""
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
    """Sélectionne un quiz non terminé dans la thématique courante."""
    log("Recherche d'un quiz non terminé...", "STEP")
    log(f"URL actuelle: {page.url}", "INFO")
    await asyncio.sleep(3)

    count = await page.evaluate("document.querySelectorAll(\"div[class*='plainItem']\").length")
    log(f"Cards trouvées via JS: {count}", "INFO")
    if count == 0:
        log("Aucun quiz dans ce thème", "WARN")
        return False

    cards         = await page.query_selector_all("div[class*='plainItem']")
    visible_cards = [c for c in cards if await c.is_visible()]
    if not visible_cards:
        log("Aucune card visible", "WARN")
        return False

    # Filtre les cards non terminées (sans icône de complétion)
    unfinished = []
    for card in visible_cards:
        html    = await card.evaluate("el => el.outerHTML")
        is_done = any(kw in html for kw in [
            "completed", "fa-check-circle", "check--done",
            "color:rgb(0,188", "turquoise", "done",
        ])
        if not is_done:
            unfinished.append(card)

    pool  = unfinished if unfinished else visible_cards
    pick  = random.choice(pool[:15])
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
    for sel in [
        "[class*='testTab']", "[class*='appBarTabs__testTab']", "[class*='test_tab']",
        "button:has-text('Test de compréhension')", "span:has-text('Test de compréhension')",
        "div:has-text('Test de compréhension')", "[role='tab']:has-text('Test')",
    ]:
        btn = await page.query_selector(sel)
        if btn and await btn.is_visible():
            human_sleep(*config.CLICK)
            ok = await robust_click(page, btn, "test de compréhension")
            if ok:
                await page.wait_for_load_state("networkidle")
                await asyncio.sleep(2)
                log("Test de compréhension lancé", "OK")
                return True
    log("Bouton 'Test de compréhension' non trouvé — peut-être déjà dessus", "WARN")
    return False