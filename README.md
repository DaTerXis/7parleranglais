# 🤖 My7Speaking Bot

Bot d'automatisation pour accumuler des heures sur **my7speaking.com**. Utilise **Firefox/Playwright** (navigateur), **Ollama** (intelligence 100% locale et gratuite), et **Whisper** (transcription audio).

---

## Structure du projet

```
bot_7speaking/
├── main.py      — point d'entrée, boucle principale, CLI
├── config.py    — toute la configuration (identifiants, modèles, délais)
├── ai.py        — Ollama (MCQ / fill-in / audio) + Whisper
├── browser.py   — Firefox, clic robuste, login, navigation
├── quiz.py      — extraction DOM, réponses aux questions, boucle quiz
├── utils.py     — log coloré, human_sleep, helpers
└── requirements.txt
```

Le seul fichier à modifier pour personnaliser le bot est **`config.py`**.

---

## Prérequis

- Python 3.10+
- [Ollama](https://ollama.com) installé et en cours d'exécution
- Un modèle Ollama téléchargé (voir tableau ci-dessous)

---

## Installation

```bash
# 1. Crée et active le venv
python -m venv venv
source venv/bin/activate

# 2. Installe les dépendances Python
pip install -r requirements.txt

# 3. Installe le navigateur Firefox pour Playwright
playwright install firefox

# 4. Installe Ollama (Arch Linux)
yay -S ollama
sudo systemctl enable --now ollama
ollama pull llama3
```

---

## Configuration

Ouvre **`config.py`** et modifie les valeurs :

```python
EMAIL    = "ton-email@epitech.eu"
PASSWORD = "ton-mot-de-passe"

OLLAMA_MODEL  = "llama3"   # modèle Ollama à utiliser
WHISPER_MODEL = "base"     # tiny | base | small | medium

CORRECT_ANSWER_RATE = 0.99  # 0.99 = 99% bonnes réponses
```

---

## Utilisation

```bash
# Lancement basique
python main.py

# Sans fenêtre visible
python main.py --headless

# Limiter le nombre de quiz
python main.py --max-quizzes 50

# Changer le taux de bonnes réponses
python main.py --rate 0.90

# Utiliser un autre modèle Ollama
python main.py --model mistral

# Meilleure transcription audio (plus lent)
python main.py --whisper small
```

| Option | Description | Défaut |
|--------|-------------|--------|
| `--headless` | Sans fenêtre visible | false |
| `--max-quizzes` | Nombre max de quiz | illimité |
| `--rate` | Taux de bonnes réponses (0.0–1.0) | 0.99 |
| `--model` | Modèle Ollama | llama3 |
| `--whisper` | Modèle Whisper | base |

---

## Fonctionnement

```
main.py — Login Firefox
  │
  └─ Boucle principale
       │
       ├─ browser.py → News thématiques → thème aléatoire
       ├─ browser.py → Quiz non terminé → passe la vidéo
       │
       └─ quiz.py — Pour chaque question :
            │
            ├─ Détecte le type : MCQ / fill-in / audio
            │
            ├─ [MCQ]    → ai.py : ask_mcq()
            │              prompt Chain-of-Thought + cheat sheet grammaire
            │              → clique le bon choix
            │
            ├─ [FILL]   → quiz.py : extrait l'indice (h6.question__clue)
            │              ai.py : parse_hint() → fusionne question + indice
            │              ai.py : ask_fill_blank() + vérification lettre
            │              → tape le mot lettre par lettre (React-compatible)
            │
            ├─ [AUDIO]  → Télécharge l'audio
            │              ai.py : Whisper transcrit
            │              ai.py : ask_audio_mcq() sur la transcription
            │              → clique le bon choix
            │
            ├─ 99% → bonne réponse  /  1% → erreur volontaire (anti-détection)
            ├─ Délai humain aléatoire (contribue au log time)
            └─ Clique Valider → Suivant → question suivante
```

---

## Intelligence des réponses

### MCQ
Prompt Chain-of-Thought : Ollama analyse chaque choix avant de conclure, avec un cheat sheet de grammaire anglaise injecté automatiquement selon le concept détecté (tenses, articles, prepositions, conditionals...).

### Fill-in-the-blank
L'indice est **fusionné avec la question** pour former une phrase complète avant d'être envoyé à Ollama. Exemples :

| Indice brut | Traitement |
|-------------|------------|
| `"A word beginning with an s"` | contrainte lettre initiale + relance si fausse |
| `"Use the correct form of 'be'"` | mot cible extrait des guillemets → formes listées |
| `"Use 'break' in the past tense"` | conjugaison past tense fournie en exemple |
| `"A synonym for 'fall'"` | recherche sémantique |
| `"A 4-letter word"` | contrainte sur le nombre de lettres |

### Audio
Whisper transcrit l'audio localement (hors ligne), la transcription est passée à Ollama pour répondre au QCM de compréhension.

---

## Modèles Ollama recommandés

| Modèle | Qualité | Vitesse | Commande |
|--------|---------|---------|----------|
| `llama3` | ⭐⭐⭐⭐ | Moyen | `ollama pull llama3` |
| `llama3.2` | ⭐⭐⭐⭐ | Rapide | `ollama pull llama3.2` |
| `mistral` | ⭐⭐⭐ | Rapide | `ollama pull mistral` |
| `gemma3` | ⭐⭐⭐⭐ | Moyen | `ollama pull gemma3` |

> **Conseil** : `llama3.2` offre le meilleur compromis vitesse/qualité pour ce type de quiz.

---

## Notes importantes

- Le bot utilise **Firefox** (pas Chromium) — fingerprint différent, moins détectable, log time comptabilisé correctement
- Les délais entre les réponses sont aléatoires pour simuler un comportement humain
- Le script de visibilité empêche le site de détecter que la fenêtre est en arrière-plan (le timer continue)
- Ollama et Whisper tournent entièrement **en local** — aucun coût, aucune clé API
- Le clic utilise 4 tentatives progressives (natif → forcé → JS MouseEvent → JS direct)

---

## Dépannage

**Ollama ne répond pas**
```bash
sudo systemctl status ollama
sudo systemctl start ollama
```

**Timeout Ollama** → Les prompts Chain-of-Thought peuvent prendre jusqu'à 3 min avec llama3. Utilise `llama3.2` ou `mistral` pour plus de rapidité.

**"Aucun choix trouvé"** → Les sélecteurs CSS ne correspondent plus au site. Inspecte le DOM avec F12 et mets à jour `quiz.py`.

**Indice non détecté** → Le sélecteur cible `h6[class*="question__clue"]`. Si le DOM a changé, cherche l'élément contenant "Indice :" dans F12 et mets à jour `get_fill_input_and_hint()` dans `quiz.py`.

**Bouton Valider grisé après saisie** → La saisie React-compatible utilise `inp.type()` + `dispatchEvent`. Si le problème persiste, vérifie que l'input est bien ciblé par `input.MuiInputBase-input`.

**Erreur Whisper**
```bash
pip install openai-whisper
pip install torch
```

**Playwright "OS not supported"** → Normal sur Arch Linux, le build Ubuntu fonctionne quand même.