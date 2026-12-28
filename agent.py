import json
import os
import time
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright
from urllib.parse import parse_qs, urlparse
from youtube_transcript_api import YouTubeTranscriptApi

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


def extract_video_id(text):
    for token in (text or "").split():
        clean = token.strip("<>().,")
        if "youtube.com" in clean or "youtu.be" in clean:
            parsed = urlparse(clean if clean.startswith("http") else "https://" + clean)
            if "youtu.be" in parsed.netloc:
                vid = parsed.path.lstrip("/")
                if vid:
                    return vid
            vid = parse_qs(parsed.query).get("v", [None])[0]
            if vid:
                return vid
    return None


def route_task(goal):
    if extract_video_id(goal):
        return "media"
    raw = ask_gemini(
        f"Classify this user request into ONE word: notes, media, or web.\n"
        f"- notes: asking about past searches, saved notes, or memory only.\n"
        f"- media: asking directly about a YouTube video link already provided.\n"
        f"- web: anything needing a browser, search, or clicking a site.\n"
        f"Request: {goal}",
        json_mode=False,
    )
    choice = raw.strip().lower()
    return choice if choice in ("notes", "media", "web") else "web"


def notes_worker(goal):
    notes = load_notes()
    answer = ask_gemini(
        f"Answer using ONLY these past notes. Be brief and direct.\nNotes:\n{notes}\n\nQuestion: {goal}",
        json_mode=False,
    )
    print(f"\nLime [notes]: {answer}")


def media_worker(goal, video_url=None):
    vid = extract_video_id(video_url or goal)
    if not vid:
        print("No valid YouTube URL found.")
        return
    try:
        fetched = YouTubeTranscriptApi().fetch(vid)
        transcript_text = " ".join(item.text for item in fetched)[:12000]
    except Exception as e:
        print(f"Could not fetch transcript: {e}")
        return
    summary = ask_gemini(
        f"User goal: {goal}\n\nVideo transcript:\n{transcript_text}\n\n"
        "Give a clear, structured summary answering the user's request.",
        json_mode=False,
    )
    url = f"https://www.youtube.com/watch?v={vid}"
    print(f"\nLime [media]: {summary}")
    save_note(goal, url, summary)
    print("Saved to lime_notes.md.")


def is_single_url(text):
    return bool(text) and " " not in text and "." in text


def main():
    print("LIME ready. Type 'go <url>' to open a site, or 'quit' to exit.")
    pw = None
    browser = None
    page = None
    silent = None

    def close_browser():
        nonlocal pw, browser, page
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
            browser = None
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass
            pw = None
        page = None

    def ensure_browser(start_url="https://duckduckgo.com"):
        nonlocal pw, browser, page, silent
        if page is not None and not page.is_closed():
            return page
        close_browser()
        if silent is None:
            silent = input("Run browser silently in background? (y/n, Enter for n): ").strip().lower() == "y"
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=silent)
        page = browser.new_page()
        page.goto(start_url, wait_until="domcontentloaded", timeout=15000)
        print(f"Opened: {page.url}")
        return page

    try:
        while True:
            goal = input("\nWhat should Lime do? ").strip()
            if not goal:
                continue
            if goal.lower() in ("quit", "exit"):
                print("Closing Lime. Bye!")
                break

            if goal.lower().startswith("go "):
                target = goal[3:].strip().strip("<>")
                if is_single_url(target):
                    new_url = target if target.startswith("http") else "https://" + target
                    try:
                        if page is None or page.is_closed():
                            ensure_browser(new_url)
                        else:
                            page.goto(new_url, wait_until="domcontentloaded", timeout=15000)
                            print(f"Moved to: {page.url}")
                    except Exception as e:
                        print(f"Could not open URL: {e}")
                    continue

            worker = route_task(goal)
            print(f"[Router -> {worker}]")

            if worker == "notes":
                notes_worker(goal)
                continue
            if worker == "media":
                media_worker(goal)
                continue

            page = ensure_browser()
            notes = load_notes()
            history = []

            for step in range(1, 12):
                if page.is_closed():
                    print("Browser window was closed. Stopping task.")
                    break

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
- {{"action": "goto", "url": "<https://...>", "reason": "<str>"}}
- {{"action": "type", "id": <int>, "text": "<str>", "enter": true/false, "reason": "<str>"}}
- {{"action": "click", "id": <int>, "reason": "<str>"}}
- {{"action": "done", "reason": "<str>"}}
Notes:
- Use "goto" to navigate directly to a website (like https://www.youtube.com or https://duckduckgo.com).
- Once you land on the exact YouTube video page the user wanted, return "done".
"""
                raw = ask_gemini(prompt, json_mode=True)
                decision = json.loads(raw)
                if isinstance(decision, list):
                    decision = decision[0] if decision else {"action": "done", "reason": "Empty response"}
                action = decision.get("action")
                print(f"\nStep {step} -> {decision}")

                if action == "done":
                    if extract_video_id(page.url):
                        print("[Handoff -> media]")
                        media_worker(goal, video_url=page.url)
                    else:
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

                if action == "goto":
                    url = decision.get("url", "").strip()
                    if not url:
                        history.append("Ignored empty goto URL")
                        continue
                    if not url.startswith("http"):
                        url = "https://" + url
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(1500)
                        history.append(f"Went to {page.url}")
                    except Exception as e:
                        print(f"Could not open URL: {e}")
                        history.append(f"Failed goto {url}: {e}")
                    continue

                el_id = decision.get("id")
                target = next((e for e in elements if e["id"] == el_id), None)
                label = target["text"] if target else f"#{el_id}"

                if is_risky(label) or is_risky(decision.get("reason", "")):
                    ok = input(f"Pause: '{label}' looks sensitive. Allow? (y/n): ").strip().lower()
                    if ok != "y":
                        print("Cancelled for safety.")
                        history.append(f"User denied risky action on {label}")
                        break

                try:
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
                except Exception as e:
                    print(f"Action failed: {e}")
                    history.append(f"Failed {action} on {label}: {e}")
    finally:
        close_browser()


if __name__ == "__main__":
    main()
