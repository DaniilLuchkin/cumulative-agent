"""Capture real UI states and audit them; manual visual review remains mandatory."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "mobile": {"width": 390, "height": 844}}


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory(prefix="cumulative-ui-") as directory:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        env = dict(os.environ, UI_TEST_PORT=str(port), UI_TEST_TOKEN=token,
                   UI_TEST_DATABASE=str(Path(directory) / "ui.sqlite3"))
        base = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (Path(directory) / "server.log").open("w+") as log:
            process = subprocess.Popen([sys.executable, str(ROOT / "scripts/ui_fixture.py")], cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError("Isolated UI fixture exited before readiness:\n" + log.read()[-6000:])
                    try:
                        with opener.open(base + "/health", timeout=1) as response:
                            if response.status == 200:
                                break
                    except (OSError, urllib.error.URLError):
                        time.sleep(.1)
                else:
                    raise TimeoutError("Isolated UI fixture did not become healthy")
                yield base, token
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def capture(page, output, name, results, failures):
    page.evaluate("document.fonts.ready")
    screenshot = output / (name + ".png")
    page.screenshot(path=str(screenshot), full_page=False, animations="disabled")
    geometry = page.evaluate((ROOT / "scripts/ui/audit.js").read_text())
    page.add_script_tag(path=str(ROOT / "scripts/ui/node_modules/axe-core/axe.min.js"))
    accessibility = page.evaluate("""async () => {
      const result = await axe.run(document, {runOnly: {type: 'tag', values: ['wcag2a','wcag2aa','wcag21aa','wcag22aa']}});
      const simplify = items => items.map(({id,impact,description,helpUrl,nodes}) => ({id,impact,description,helpUrl,nodes: nodes.map(({target,failureSummary}) => ({target,failureSummary}))}));
      return {violations: simplify(result.violations), incomplete: simplify(result.incomplete), passes: result.passes.length};
    }""")
    problems = []
    if geometry["documentOverflow"] or geometry["contentOverflow"] or geometry["overflowing"]:
        problems.append("horizontal overflow")
    if any(row["spread"] > 1 or row["draftDelta"] > 1 for row in geometry["alignments"]):
        problems.append("task title / draft alignment")
    if any(control["ratio"] < 3 for control in geometry["controlContrast"]):
        problems.append("non-text control contrast below 3:1")
    problems.extend("axe: " + violation["id"] for violation in accessibility["violations"])
    results.append({"name": name, "screenshot": screenshot.name, "geometry": geometry, "accessibility": accessibility, "problems": problems})
    failures.extend(name + ": " + problem for problem in problems)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screen", choices=("tasks", "settings", "resources", "task-editor"), default="tasks")
    parser.add_argument("--theme", choices=("both", "dark", "light"), default="both")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/ui/latest")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {"created_at": datetime.now(timezone.utc).isoformat(), "screen": args.screen,
              "visual_review": "pending: open screenshots and record critique in review.md",
              "style_hashes": {name: hashlib.sha256((ROOT / "src/cumulative_agent/web" / name).read_bytes()).hexdigest() for name in ("app.css", "design-tokens.css")},
              "captures": [], "failures": []}
    try:
        with fixture() as (base, token), sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=os.environ.get("CHROMIUM_PATH"), args=["--disable-dev-shm-usage"])
            report["chromium"] = browser.version
            for size, viewport in VIEWPORTS.items():
                for theme in (("dark", "light") if args.theme == "both" else (args.theme,)):
                    context = browser.new_context(viewport=viewport, device_scale_factor=1, is_mobile=size == "mobile", has_touch=size == "mobile", locale="ru-RU", timezone_id="Europe/Moscow", reduced_motion="reduce", bypass_csp=True)
                    # CSP bypass is confined to this synthetic browser so axe can run.
                    # The application itself still serves its production CSP unchanged.
                    context.add_init_script("localStorage.setItem('agent-theme', " + json.dumps(theme) + ")")
                    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
                    context.route("https://telegram.org/**", lambda route: route.fulfill(status=200, content_type="text/javascript", body=""))
                    page = context.new_page()
                    page.on("pageerror", lambda error: report["failures"].append("JavaScript: " + str(error)))
                    page.on("response", lambda response: report["failures"].append("HTTP " + str(response.status) + ": " + response.url) if response.status >= 400 else None)
                    page.goto(base + "/app")
                    page.get_by_label("Токен доступа", exact=True).fill(token)
                    page.get_by_role("button", name="Открыть задачи", exact=True).click()
                    expect(page.locator("#task-list .project-toggle").first).to_be_visible()
                    for project in ("ui-demo", "ui-empty"):
                        page.locator(f'.task-project[data-project-id="{project}"] .project-toggle').click()
                    expect(page.locator(".task-card")).to_have_count(6)
                    prefix = f"{size}-{theme}-"
                    if args.screen in ("settings", "resources"):
                        page.locator("#open-settings").click()
                        expect(page.locator("#settings-content .settings-section").first).to_be_visible()
                        if args.screen == "resources":
                            page.get_by_role("button", name="Ресурсы", exact=True).click()
                            expect(page.locator(".compact-model-row").first).to_be_visible()
                        capture(page, output, prefix + args.screen, report["captures"], report["failures"])
                    else:
                        if args.screen == "tasks":
                            capture(page, output, prefix + "tasks", report["captures"], report["failures"])
                            page.locator("#open-settings").focus()
                            page.keyboard.press("Tab")
                            page.keyboard.press("Shift+Tab")
                            expect(page.locator("#open-settings")).to_be_focused()
                            assert page.locator("#open-settings").evaluate("el => el.matches(':focus-visible')")
                            capture(page, output, prefix + "tasks-focus", report["captures"], report["failures"])
                        page.get_by_role("button", name="Настройки проекта: Личное", exact=True).click()
                        page.locator(".resource-dialog").get_by_role("button", name="+ Задача", exact=True).click()
                        expect(page.locator("#editor")).to_be_visible()
                        page.locator("#task-title").fill("Новое напоминание")
                        expect(page.locator("#task-ai")).not_to_be_checked()
                        expect(page.locator("#agent-task-settings")).to_be_hidden()
                        capture(page, output, prefix + "editor-human", report["captures"], report["failures"])
                        page.locator("#task-ai").check()
                        expect(page.locator("#agent-task-settings")).to_be_visible()
                        capture(page, output, prefix + "editor-ai", report["captures"], report["failures"])
                        page.locator("#close-editor").click()
                        expect(page.locator("#editor")).to_be_hidden()
                    context.close()
            browser.close()
    except Exception as error:
        report["failures"].append(type(error).__name__ + ": " + str(error))
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    (output / "review.md").write_text("# Визуальная проверка: ожидает просмотра\n\nОткройте desktop и mobile PNG. Автоматические проверки не заменяют визуальный анализ.\n\n- Композиция и выравнивание: \n- Типографика и отступы: \n- Контраст и синий акцент: \n- Переполнение и длинные тексты: \n- Состояния, фокус, клавиатура и мобильный вид: \n- Обнаруженные проблемы и исправления: \n- Повторная проверка (команда, артефакты): \n- Итог: pending / verified / blocked (с причиной).\n")
    print(json.dumps({"output": str(output), "captures": len(report["captures"]), "failures": report["failures"], "visual_review": report["visual_review"]}, ensure_ascii=False))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
