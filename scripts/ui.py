"""Reproducible, development-only UI commands. Run from any directory."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv-ui/bin/python"


def run(args, **kwargs):
    subprocess.run([str(arg) for arg in args], cwd=ROOT, check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup", "check", "capture", "smoke", "notes"))
    args, rest = parser.parse_known_args()
    if args.command == "setup":
        if rest:
            parser.error("setup does not accept extra arguments")
        if not PYTHON.exists():
            venv.create(ROOT / ".venv-ui", with_pip=True)
        run([PYTHON, "-m", "pip", "install", "-r", "requirements-ui.txt"])
        run(["npm", "ci", "--prefix", "scripts/ui", "--no-audit", "--no-fund"])
        run([PYTHON, "-m", "playwright", "install", "chromium"])
    elif not PYTHON.exists():
        parser.error("Run python3 scripts/ui.py setup first")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    environment.setdefault("SCREENSHOTS_PATH", str(ROOT / "artifacts/ui/smoke"))
    if args.command in ("setup", "check"):
        if rest:
            parser.error("check does not accept extra arguments")
        run([PYTHON, "-c", """from playwright.sync_api import sync_playwright
from pathlib import Path
import os
assert Path('scripts/ui/node_modules/axe-core/axe.min.js').is_file(), 'Run ui setup to install axe-core'
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, executable_path=os.environ.get('CHROMIUM_PATH'), args=['--disable-dev-shm-usage'])
    print('Headless Chromium:', browser.version)
    browser.close()
"""], env=environment)
    else:
        script = {"capture": "scripts/ui_visual.py", "smoke": "tests/smoke_browser.py", "notes": "tests/smoke_notes.py"}[args.command]
        run([PYTHON, script, *rest], env=environment)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
