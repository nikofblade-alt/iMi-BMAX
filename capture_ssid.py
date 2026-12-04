"""Captureur de session Pocket Option (à lancer sur TON ordinateur, pas sur Railway).

Ouvre un vrai navigateur. Tu te connectes toi-même : le script ne voit jamais ton
email ni ton mot de passe. Il intercepte uniquement la trame WebSocket d'authentification
et la copie dans le presse-papiers.

Usage :
    pip install playwright
    playwright install chromium
    python capture_ssid.py

Puis colle le résultat dans l'application iMi BMAX (onglet Compte).
"""
import argparse
import sys

from playwright.sync_api import sync_playwright

AUTH_PREFIX = '42["auth"'


def main():
    ap = argparse.ArgumentParser(description="Capture la session Pocket Option (SSID)")
    ap.add_argument("--url", default="https://pocketoption.com/en/login/", help="URL de connexion")
    ap.add_argument("--timeout", type=int, default=300, help="Secondes max pour te connecter (défaut 300)")
    args = ap.parse_args()
    found = {}

    def on_ws(ws):
        def on_sent(payload):
            if isinstance(payload, str) and payload.startswith(AUTH_PREFIX):
                found["ssid"] = payload
        ws.on("framesent", on_sent)

    print("=" * 60)
    print("  iMi BMAX · Captureur de session Pocket Option")
    print("=" * 60)
    print()
    print("Une fenêtre de navigateur va s'ouvrir.")
    print("1. Connecte-toi avec ton compte (démo ou réel).")
    print("2. Attends d'arriver sur le tableau de bord / trading.")
    print("3. Le script détecte automatiquement la session.")
    print()
    print(f"Timeout : {args.timeout} secondes")
    print("-" * 60)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        page.on("websocket", on_ws)
        page.goto(args.url, wait_until="domcontentloaded")

        waited = 0
        while "ssid" not in found and waited < args.timeout:
            page.wait_for_timeout(500)
            waited += 0.5
            if int(waited) % 15 == 0 and waited > 0:
                print(f"  … en attente de connexion ({int(waited)}s)")

        browser.close()

    if "ssid" not in found:
        print()
        print("❌ Aucune trame d'authentification capturée.")
        print("   Vérifie que tu es bien connecté et que la page trading s'est chargée.")
        sys.exit(1)

    ssid = found["ssid"]
    print()
    print("✅ Session capturée avec succès !")
    print()
    print(ssid)
    print()

    # Copie presse-papiers (Windows / macOS / Linux)
    copied = False
    try:
        import subprocess
        for cmd in (["clip"], ["pbcopy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            try:
                subprocess.run(cmd, input=ssid.encode(), check=True, timeout=3)
                copied = True
                break
            except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                continue
    except Exception:
        pass

    if copied:
        print("📋 Copié dans le presse-papiers. Colle-le dans iMi BMAX (Ctrl+V / Cmd+V).")
    else:
        print("⚠️  Impossible de copier automatiquement. Sélectionne et copie le texte ci-dessus.")


if __name__ == "__main__":
    main()
