# ═══════════════════════════════════════════════════════════
#  utils.py — Utilitaires partagés (log, sleep, helpers)
# ═══════════════════════════════════════════════════════════

import random
import time

import config


def log(msg: str, level: str = "INFO") -> None:
    """Log coloré dans le terminal."""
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
    """Pause aléatoire entre lo et hi secondes."""
    time.sleep(random.uniform(lo, hi))


def maybe_wrong(correct_idx: int, total: int) -> int:
    """
    Retourne l'index à cliquer.
    Avec probabilité CORRECT_ANSWER_RATE → retourne le bon index.
    Sinon → retourne un index incorrect aléatoire (erreur volontaire).
    """
    if random.random() < config.CORRECT_ANSWER_RATE:
        return correct_idx
    others = [i for i in range(total) if i != correct_idx]
    return random.choice(others) if others else correct_idx