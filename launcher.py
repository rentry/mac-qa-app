"""
launcher.py — PyInstaller entry point for AccessibilityAuditor.app (macOS)

Spawn-loop fix strategy:
  PyInstaller on macOS re-executes the entire frozen binary for every
  subprocess (asyncio/multiprocessing workers). We must detect that case
  and exit immediately before any UI or server code runs.

  Detection order (most to least reliable):
    1. '--multiprocessing-fork' in sys.argv  → Python multiprocessing worker
    2. '_MP_WORKER' env var set              → our own explicit marker
    3. sys.frozen + no display available    → headless worker context
  Any match → call freeze_support() and exit; the worker runs its own logic.
"""

# ── STEP 1: worker-process guard — must be before everything else ─────────────
import sys, os

# PyInstaller multiprocessing workers receive this flag
_is_worker = (
    "--multiprocessing-fork" in sys.argv
    or os.environ.get("_MP_WORKER") == "1"
)

if _is_worker:
    # Let the multiprocessing machinery do its thing and stop here
    import multiprocessing
    multiprocessing.freeze_support()
    # freeze_support() will call sys.exit() if this is a worker process;
    # if it returns we still don't want to run the launcher
    sys.exit(0)

# ── STEP 2: single-instance lock — prevent double-launches ───────────────────
import fcntl, tempfile

_LOCK_PATH = os.path.join(tempfile.gettempdir(), "accessibility_auditor.lock")
_lock_file = open(_LOCK_PATH, "w")
try:
    fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    # Another instance is already running — just open the browser and exit
    import webbrowser
    webbrowser.open("http://localhost:5000/audit_gui.html")
    sys.exit(0)

# ── STEP 3: now safe to import everything else ────────────────────────────────
import multiprocessing
multiprocessing.freeze_support()
try:
    multiprocessing.set_start_method("fork")
except RuntimeError:
    pass

import threading
import time
import webbrowser
from pathlib import Path


# ── Resource path (works frozen + dev) ───────────────────────────────────────
def resource_path(rel: str) -> str:
    if getattr(sys, "frozen", False):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


# ── Setup window ──────────────────────────────────────────────────────────────
def run_setup_window(on_complete):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Accessibility Auditor — First-time Setup")
    root.geometry("480x260")
    root.resizable(False, False)
    root.configure(bg="#1e1e2e")

    root.update_idletasks()
    x = (root.winfo_screenwidth() - 480) // 2
    y = (root.winfo_screenheight() - 260) // 2
    root.geometry(f"480x260+{x}+{y}")
    root.lift()
    root.attributes("-topmost", True)

    pad = dict(padx=30)

    tk.Label(root, text="Setting up Accessibility Auditor",
             bg="#1e1e2e", fg="#e8eaf2",
             font=("SF Pro Display", 16, "bold")).pack(pady=(28, 4), **pad)
    tk.Label(root, text="Installing required tools. This only happens once.\nIf prompted, click Install to allow Xcode Command Line Tools to install.",
             bg="#1e1e2e", fg="#7a8099",
             font=("SF Pro Text", 11), wraplength=420, justify="center").pack(**pad)

    status_var = tk.StringVar(value="Starting…")
    tk.Label(root, textvariable=status_var,
             bg="#1e1e2e", fg="#9ba5c9",
             font=("SF Pro Mono", 10),
             wraplength=420, justify="left").pack(pady=(18, 8), **pad, anchor="w")

    style = ttk.Style(root)
    style.theme_use("default")
    style.configure("S.Horizontal.TProgressbar",
                    troughcolor="#2a2f42", background="#4f8ef7",
                    bordercolor="#2a2f42", lightcolor="#4f8ef7",
                    darkcolor="#4f8ef7", thickness=8)

    progress_var = tk.IntVar(value=0)
    ttk.Progressbar(root, variable=progress_var, maximum=100,
                    style="S.Horizontal.TProgressbar",
                    length=420).pack(pady=(0, 6), **pad)

    pct_var = tk.StringVar(value="0%")
    tk.Label(root, textvariable=pct_var,
             bg="#1e1e2e", fg="#7a8099",
             font=("SF Pro Mono", 10)).pack(**pad, anchor="e")

    error_var = tk.StringVar(value="")
    tk.Label(root, textvariable=error_var,
             bg="#1e1e2e", fg="#f75f5f",
             font=("SF Pro Text", 10),
             wraplength=420, justify="left").pack(**pad, anchor="w")

    result = {"success": None}

    def progress_cb(msg, progress, done=False, error=None):
        def _update():
            status_var.set(msg)
            progress_var.set(progress)
            pct_var.set(f"{progress}%")
            if error:
                error_var.set(f"⚠ {error[-300:]}")
            if done:
                root.after(800, lambda: _finish(True))
            elif error:
                root.after(1500, lambda: _finish(False))
        root.after(0, _update)

    def _finish(success):
        result["success"] = success
        root.destroy()
        on_complete(success)

    import setup_checker
    setup_checker.set_progress_callback(progress_cb)

    def _do_setup():
        ok = setup_checker.run_setup()
        if not ok and result["success"] is None:
            root.after(0, lambda: _finish(False))

    threading.Thread(target=_do_setup, daemon=True).start()
    root.mainloop()


# ── Flat button helper ────────────────────────────────────────────────────────
# On macOS, tk.Button is drawn by the native Aqua theme, which ignores the
# `bg` option. The result is a white button with our light `fg` text on it —
# unreadable. A Label honours bg/fg on every platform, so we build buttons
# from Labels and wire up mouse + keyboard activation ourselves.
def flat_button(parent, text, command, bg, fg, hover_bg, font=("SF Pro Text", 11)):
    import tkinter as tk

    btn = tk.Label(parent, text=text, bg=bg, fg=fg, font=font,
                   padx=12, pady=5, cursor="hand2", takefocus=1,
                   highlightthickness=2, highlightbackground=parent["bg"],
                   highlightcolor="#9ec2ff")

    def _invoke(_event=None):
        command()
        return "break"

    btn.bind("<Button-1>", _invoke)
    btn.bind("<Return>", _invoke)
    btn.bind("<space>", _invoke)
    btn.bind("<Enter>", lambda e: btn.configure(bg=hover_bg))
    btn.bind("<Leave>", lambda e: btn.configure(bg=bg))
    return btn


# ── Server bootstrap ──────────────────────────────────────────────────────────
PORT = 5000

def _configure_playwright_path():
    """
    Point Playwright at the system browser installation, not the bundle.

    When frozen by PyInstaller, Playwright looks for browsers relative to
    its own package path inside the .app bundle — where they don't exist.
    The actual browsers were installed to ~/.cache/ms-playwright by the
    setup step. Setting PLAYWRIGHT_BROWSERS_PATH before any playwright
    import tells it where to look.

    We try the standard cache location first, then fall back to wherever
    `playwright install` put them (readable from `playwright install --dry-run`).
    """
    # Standard location used by `playwright install` on macOS
    standard = Path.home() / "Library" / "Caches" / "ms-playwright"
    # Some versions use ~/.cache instead
    alt = Path.home() / ".cache" / "ms-playwright"

    for candidate in (standard, alt):
        if candidate.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(candidate)
            return

    # Neither found — let Playwright fail naturally with its own error message
    # rather than a confusing path error
    pass


def start_server():
    bundle_dir = resource_path("")
    if bundle_dir not in sys.path:
        sys.path.insert(0, bundle_dir)

    # Must be called before audit_server (which imports playwright) is loaded
    _configure_playwright_path()

    # Working dir — just use home so any relative fallback paths land somewhere sensible
    os.chdir(Path.home())

    import audit_server
    from flask import send_file

    html_path = resource_path("audit_gui.html")

    @audit_server.app.route("/audit_gui.html")
    def _serve_html():
        return send_file(html_path)

    @audit_server.app.route("/")
    def _root():
        return send_file(html_path)

    threading.Thread(
        target=lambda: audit_server.app.run(
            host="127.0.0.1", port=PORT, debug=False, use_reloader=False
        ),
        daemon=True,
    ).start()

    import socket
    for _ in range(40):
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.25)
    return False


# ── Main ──────────────────────────────────────────────────────────────────────
def launch():
    import setup_checker

    def _start_app():
        ready = start_server()
        if not ready:
            import tkinter.messagebox as mb
            mb.showerror("Server Error",
                         "Could not start the audit server on port 5000.\n"
                         "Is another process using that port?")
            sys.exit(1)
        threading.Timer(0.6, lambda: webbrowser.open(
            f"http://localhost:{PORT}/audit_gui.html")).start()

        # The menubar window runs on the main thread.
        # We also need to service folder-picker requests from the main thread
        # (macOS requires all UI dialogs on the main thread).
        # tkinter's after() lets us poll the queue without blocking the event loop.
        import tkinter as tk
        import audit_server

        root_ref = [None]

        def _poll_picker():
            audit_server.run_folder_picker_if_requested()
            if root_ref[0]:
                root_ref[0].after(200, _poll_picker)

        def _run_with_picker(port):
            root = tk.Tk()
            root_ref[0] = root
            root.title("Accessibility Auditor")
            root.geometry("300x120")
            root.resizable(False, False)
            root.configure(bg="#161920")

            root.update_idletasks()
            x = root.winfo_screenwidth() - 320
            root.geometry(f"300x120+{x}+40")
            root.lift()

            tk.Label(root, text="◉  Accessibility Auditor running",
                     bg="#161920", fg="#3dd68c",
                     font=("SF Pro Text", 11, "bold")).pack(pady=(16, 6), padx=16, anchor="w")
            tk.Label(root, text=f"Server at http://localhost:{port}",
                     bg="#161920", fg="#7a8099",
                     font=("SF Pro Mono", 9)).pack(padx=16, anchor="w")

            btn_frame = tk.Frame(root, bg="#161920")
            btn_frame.pack(pady=10, padx=16, fill="x")

            flat_button(btn_frame, "Open in Browser",
                        lambda: webbrowser.open(f"http://localhost:{port}/audit_gui.html"),
                        bg="#4f8ef7", fg="#ffffff", hover_bg="#3a7ee6"
                        ).pack(side="left", padx=(0, 8))

            flat_button(btn_frame, "Quit", root.destroy,
                        bg="#2a2f42", fg="#e8eaf2", hover_bg="#3a3f52"
                        ).pack(side="left")

            root.protocol("WM_DELETE_WINDOW", root.destroy)
            root.after(200, _poll_picker)
            root.mainloop()
            root_ref[0] = None

        _run_with_picker(PORT)
        sys.exit(0)

    def _after_setup(success):
        if not success:
            import tkinter.messagebox as mb
            step = setup_checker.last_error.get("step") or "Setup did not finish."
            detail = (setup_checker.last_error.get("message") or "").strip()
            if len(detail) > 500:
                detail = "…" + detail[-500:]
            if "axe-core" in step or "Lighthouse" in step or "npm" in step:
                fix = "In Terminal, run:\n  npm install -g axe-core lighthouse"
            elif "Node" in step or "Homebrew" in step:
                fix = "Install Node.js from https://nodejs.org, then reopen the app."
            elif "Chromium" in step or "Playwright" in step:
                fix = "In Terminal, run:\n  python3 -m playwright install chromium"
            else:
                fix = "Reopen the app to try again."
            mb.showerror("Setup Failed",
                         f"{step}\n\n{detail}\n\n{fix}".replace("\n\n\n\n", "\n\n"))
            sys.exit(1)
        _start_app()

    if setup_checker.needs_setup():
        run_setup_window(_after_setup)
    else:
        _start_app()


if __name__ == "__main__":
    launch()
