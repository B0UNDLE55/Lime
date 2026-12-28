import json
import os
import time
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

load_dotenv()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.1-flash-lite"]
RISKY_WORDS = [
    "submit", "apply", "pay", "buy", "delete", "send",
    "login", "log in", "sign in", "order", "confirm",
]
NOTES_FILE = "lime_notes.md"


def load_notes(max_chars=2500):
    if not os.path.exists(NOTES_FILE):
        return "No saved notes yet."
    with open(NOTES_FILE, "r", encoding="utf-8") as f:
        text = f.read().strip()
    return text[-max_chars:] if text else "No saved notes yet."


def save_note(goal, url, debrief):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"\n## {ts} | {goal}\n- Source: {url}\n- Debrief: {debrief}\n"
    with open(NOTES_FILE, "a", encoding="utf-8") as f:
        f.write(entry)


def ask_gemini(prompt, json_mode=True):
    config = (
        types.GenerateContentConfig(response_mime_type="application/json")
        if json_mode else None
    )
    last_err = None
    for model in MODELS:
        try:
            resp = client.models.generate_content(
                model=model, contents=prompt, config=config
            )
            return resp.text
        except Exception as e:
            last_err = e
            msg = str(e)
            if "503" in msg or "429" in msg or "UNAVAILABLE" in msg:
                time.sleep(1.5)
                continue
            raise
    raise last_err


def scan_elements(page):
    for attempt in range(3):
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
            return page.evaluate("""() => {
                const els = Array.from(document.querySelectorAll('a, button, input, textarea, select'));
                return els.slice(0, 60).map((el, i) => ({
                    id: i,
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || el.placeholder || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 80)
                }));
            }""")
        except Exception:
            if attempt == 2:
                return []
            time.sleep(1)


def is_risky(text):
    t = (text or "").lower()
    return any(w in t for w in RISKY_WORDS)


def main():
    start_url = input("Website URL (Enter for duckduckgo.com): ").strip() or "https://duckduckgo.com"
    if not start_url.startswith("http"):
        start_url = "https://" + start_url
    silent = input("Run silently in background? (y/n, Enter for n): ").strip().lower() == "y"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=silent)
        page = browser.new_page()
        page.goto(start_url)
        print(f"Opened: {page.url}")

        while True:
            goal = input("\nWhat should Lime do next? (type 'go <url>' to switch site, 'quit' to exit): ").strip()
            if not goal:
                continue
            if goal.lower() in ("quit", "exit"):
                print("Closing Lime. Bye!")
                break
            if goal.lower().startswith("go "):
                new_url = goal[3:].strip()
                if not new_url.startswith("http"):
                    new_url = "https://" + new_url
                page.goto(new_url)
                print(f"Moved to: {page.url}")
                continue

            notes = load_notes()
            history = []

            for step in range(1, 9):
                elements = scan_elements(page)
                prompt = f"""
You are Lime, a careful web agent.
Current URL: {page.url}
User goal: {goal}
Past memory from lime_notes.md:
{notes}
Actions already taken this task: {history}
Visible elements: {json.dumps(elements)}

Return JSON with ONE action:
- {{"action": "type", "id": <int>, "text": "<str>", "enter": true/false, "reason": "<str>"}}
- {{"action": "click", "id": <int>, "reason": "<str>"}}
- {{"action": "done", "reason": "<str>"}}
"""
                raw = ask_gemini(prompt, json_mode=True)
                decision = json.loads(raw)
                if isinstance(decision, list):
                    decision = decision[0] if decision else {"action": "done", "reason": "Empty response"}
                action = decision.get("action")

                action = decision.get("action")
                print(f"\nStep {step} -> {decision}")

                if action == "done":
                    page_text = page.inner_text("body")[:3000]
                    debrief = ask_gemini(
                        f"User goal: {goal}\nPast notes:\n{notes}\nPage text:\n{page_text}\n"
                        "Give a short, clear answer/debrief. Mention if past notes show we already looked this up.",
                        json_mode=False,
                    )
                    print(f"\nLime: {debrief}")
                    save_note(goal, page.url, debrief)
                    print("Saved to lime_notes.md.")
                    break

                el_id = decision.get("id")
                target = next((e for e in elements if e["id"] == el_id), None)
                label = target["text"] if target else f"#{el_id}"

                if is_risky(label) or is_risky(decision.get("reason", "")):
                    ok = input(f"Pause: '{label}' looks sensitive. Allow? (y/n): ").strip().lower()
                    if ok != "y":
                        print("Skipped for safety.")
                        history.append(f"Skipped risky action on {label}")
                        break

                loc = page.locator("a, button, input, textarea, select").nth(el_id)
                if action == "type":
                    text = decision.get("text", "")
                    loc.fill(text)
                    if decision.get("enter"):
                        loc.press("Enter")
                        page.wait_for_timeout(1500)
                    history.append(f"Typed '{text}' into {label}")
                elif action == "click":
                    loc.click()
                    page.wait_for_timeout(1500)
                    history.append(f"Clicked {label}")

        browser.close()


if __name__ == "__main__":
    main()
