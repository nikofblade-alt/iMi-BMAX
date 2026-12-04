# Capturer ta session Pocket Option (SSID)

Deux méthodes faciles :

## 1. Bookmarklet (recommandé – le plus simple)

1. Ouvre **iMi BMAX** → onglet **Compte**
2. Glisse le bouton vert **« 📌 Capturer session PO »** dans ta barre de favoris
3. Va sur [pocketoption.com](https://pocketoption.com) et connecte-toi
4. Clique sur le favori → la page se recharge → un popup vert apparaît avec ta session déjà **copiée**
5. Retourne dans iMi BMAX et colle (Ctrl+V)

Sur mobile : crée un favori quelconque, puis remplace son URL par le code affiché via le bouton « Voir le code ».

## 2. Script local (Playwright)

Sur ton ordinateur :

```bash
pip install playwright
playwright install chromium
python tools/capture_ssid.py
```

Une fenêtre de navigateur s’ouvre. Connecte-toi. Le script capture automatiquement le SSID et le copie dans le presse-papiers.

---

**Important**
- Ne partage jamais ton SSID avec quelqu’un d’autre.
- Le bot le stocke chiffré. Tu peux le supprimer avec « Se déconnecter ».
- Aucun mot de passe n’est demandé ni stocké.
