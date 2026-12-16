"""
login_window.py — capture a logged-in session in a visible browser.

For sites with a login page (WordPress, Modern Campus, SSO, two-factor), the
user logs in by hand in a normal browser window. When they click "I'm logged
in" in the app, the window's cookies are saved (in memory only, never to
disk) and the audit reuses them.

Playwright's sync API must stay on the thread that started it, so the window
lives on its own thread and is driven with simple flags.
"""

import threading
import time

import audit_auth

_state = {
    "status": "idle",     # idle | open | saving | saved | cancelled | error
    "url": "",
    "message": "",
}
_finish = threading.Event()
_cancel = threading.Event()
_thread = None
_lock = threading.Lock()


def status() -> dict:
    return {**_state, **{"session": audit_auth.session_info()}}


def open_window(url: str) -> dict:
    global _thread
    with _lock:
        if _state["status"] in ("open", "saving"):
            return {"error": "A login window is already open"}
        _finish.clear()
        _cancel.clear()
        _state.update(status="open", url=url, message="Log in, then click “I’m logged in”.")
        _thread = threading.Thread(target=_run, args=(url,), daemon=True)
        _thread.start()
    return status()


def finish() -> dict:
    if _state["status"] != "open":
        return {"error": "No login window is open"}
    _state["status"] = "saving"
    _finish.set()
    for _ in range(100):           # wait up to 10s for the save
        if _state["status"] != "saving":
            break
        time.sleep(0.1)
    return status()


def cancel() -> dict:
    _cancel.set()
    _finish.set()
    return status()


def forget() -> dict:
    audit_auth.set_session(None)
    _state.update(status="idle", message="Saved login cleared.")
    return status()


def _run(url: str):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        _state.update(status="error", message="Playwright is not installed.")
        return

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            context = browser.new_context(viewport={"width": 1200, "height": 850})
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass  # the user can still navigate manually

            # Wait for "I'm logged in", Cancel, or the user closing the window.
            while not _finish.wait(0.5):
                if not browser.is_connected() or not context.pages:
                    _state.update(status="cancelled",
                                  message="Login window was closed before saving.")
                    break

            if _finish.is_set() and not _cancel.is_set() and browser.is_connected():
                final_url = context.pages[-1].url if context.pages else url
                state = context.storage_state()
                audit_auth.set_session(state, url)
                info = audit_auth.session_info()
                if info.get("cookies"):
                    _state.update(status="saved", url=final_url,
                                  message=f"Login saved ({info['cookies']} cookies for "
                                          f"{info['site']}). It's kept until the app quits.")
                else:
                    audit_auth.set_session(None)
                    _state.update(status="error",
                                  message="No login cookies were found for this site. "
                                          "Make sure you finished logging in.")
            elif _cancel.is_set():
                _state.update(status="cancelled", message="Login cancelled.")
            try:
                browser.close()
            except Exception:
                pass
    except Exception as e:
        _state.update(status="error", message=f"Could not open login window: {str(e)[:200]}")
