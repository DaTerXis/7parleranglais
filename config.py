# ═══════════════════════════════════════════════════════════
#  config.py — Toute la configuration du bot en un seul endroit
#  Modifie uniquement ce fichier pour personnaliser le bot.
# ═══════════════════════════════════════════════════════════

# Identifiants My7Speaking
try:
    from config_local import EMAIL, PASSWORD   # fichier local, ignoré par git
except ImportError:
    EMAIL    = ""   # crée config_local.py avec EMAIL = "..." et PASSWORD = "..."
    PASSWORD = ""

# URL de base du site
BASE_URL = "https://user.7speaking.com"

# Ollama — LLM local
OLLAMA_URL   = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3"   # llama3 | mistral | gemma3 | llama3.2

# Whisper — transcription audio
WHISPER_MODEL = "base"    # tiny | base | small | medium

# Comportement du bot
CORRECT_ANSWER_RATE = 0.99   # 0.99 = 99% de bonnes réponses (1% erreur volontaire)
HEADLESS            = False  # True = sans fenêtre visible

# Délais humains (secondes) — contribuent au log time
THINK = (1.0, 2.0)   # pause "réflexion" avant de répondre
CLICK = (0.3, 0.9)    # micro-pause avant chaque clic
NAV   = (1.5, 3.0)    # attente après navigation