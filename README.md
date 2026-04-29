# 🤖 My7Speaking Bot
 
Bot d'automatisation pour accumuler des heures sur **my7speaking.com**. Utilise **Playwright** (navigateur),
**Ollama** (intelligence, 100% local et gratuit), et **Whisper** (audio → texte).
 
---
 
## Prérequis
 
- Python 3.10+
- [Ollama](https://ollama.com) installé et en cours d'exécution
- Un modèle Ollama téléchargé (ex: `llama3`)
 
---
 
## Installation
 
```bash
# 1. Crée et active le venv
python -m venv venv
source venv/bin/activate
 
# 2. Installe les dépendances Python
pip install -r requirements.txt
 
# 3. Installe le navigateur Playwright
playwright install chromium
 
# 4. Installe Ollama (Arch Linux)
yay -S ollama
sudo systemctl enable --now ollama
ollama pull llama3
```
 
---
 
## Configuration
 
Ouvre `bot.py` et remplis la section CONFIG :
 
```python
EMAIL    = "ton-email@epitech.eu"
PASSWORD = "ton-mot-de-passe"
 
OLLAMA_MODEL = "llama3"  # modèle à utiliser
```
 
---
 
## Utilisation
 
```bash
# Lancement basique
python bot.py
 
# Sans fenêtre visible
python bot.py --headless
 
# Limiter le nombre de quiz
python bot.py --max-quizzes 50
 
# Changer le taux de bonnes réponses
python bot.py --rate 0.90
 
# Utiliser un autre modèle Ollama
python bot.py --model mistral
```
 
| Option | Description | Défaut |
|--------|-------------|--------|
| `--headless` | Sans fenêtre visible | false |
| `--max-quizzes` | Nombre max de quiz | illimité |
| `--rate` | Taux de bonnes réponses (0.0–1.0) | 0.85 |
| `--model` | Modèle Ollama à utiliser | llama3 |
 
---
 
## Fonctionnement
 
```
Login
  │
  └─ Boucle principale
       │
       ├─ Va dans "News thématiques"
       ├─ Choisit un thème aléatoire
       ├─ Choisit un quiz non terminé
       ├─ Passe la vidéo → lance le test
       │
       └─ Pour chaque question :
            │
            ├─ Audio détecté ? → Télécharge → Whisper transcrit → texte
            │
            ├─ Détecte le type (QCM / texte à trou / audio)
            ├─ Envoie à Ollama → reçoit la bonne réponse
            │
            ├─ 85% chance → clique bonne réponse
            │  15% chance → clique mauvaise réponse (simule humain)
            │
            ├─ Délai aléatoire 45–75s (réflexion)
            └─ Clique Suivant → question suivante
```
 
---
 
## Modèles Ollama recommandés
 
| Modèle | Qualité | Vitesse | Commande |
|--------|---------|---------|----------|
| `llama3` | ⭐⭐⭐⭐ | Moyen | `ollama pull llama3` |
| `llama3.2` | ⭐⭐⭐⭐ | Rapide | `ollama pull llama3.2` |
| `mistral` | ⭐⭐⭐ | Rapide | `ollama pull mistral` |
| `gemma3` | ⭐⭐⭐⭐ | Moyen | `ollama pull gemma3` |
 
---
 
## Notes importantes
 
- Le bot ouvre un vrai navigateur visible (pas headless par défaut)
- Les délais sont aléatoires pour simuler un humain
- Le taux d'erreur volontaire (15%) évite la détection
- Ollama tourne entièrement en local, aucun coût, aucune clé API
- Whisper fonctionne hors ligne une fois téléchargé
 
---
 
## Dépannage
 
**Ollama ne répond pas** → Vérifie que le service tourne : `sudo systemctl status ollama`
 
**"Aucun choix trouvé"** → Les sélecteurs ne correspondent pas au site. Inspecte le DOM avec F12.
 
**Erreur Whisper** → `pip install openai-whisper` puis `pip install torch`
 
**Playwright warning "OS not supported"** → Normal sur Arch, le build Ubuntu fonctionne quand même.