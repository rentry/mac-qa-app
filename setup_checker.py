"""
setup_checker.py

Handles first-run dependency detection and installation for macOS.

Installation order:
  1. Xcode Command Line Tools  (required by Homebrew; needs user to click a dialog)
  2. Homebrew
  3. Node.js  (via Homebrew)
  4. axe-core + Lighthouse  (via npm)
  5. Python packages  (flask, playwright, etc.)
  6. Playwright Chromium browser

Xcode CLT is the only step that requires user interaction (Apple's own
installer dialog). Everything else is fully silent.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_progress_cb = None

# The step and message of the last failure, so the launcher can show the
# real reason instead of a generic "some dependencies failed" dialog.
last_error = {"step": "", "message": ""}

# Where npm packages go when the global prefix isn't writable (common when
# Node came from the nodejs.org installer, which makes /usr/local root-owned).
USER_NPM_PREFIX = Path.home() / ".npm-global"

def set_progress_callback(fn):
    global _progress_cb
    _progress_cb = fn

def _report(msg: str, progress: int, done: bool = False, error: str = None):
    print(f"[setup] {msg}")
    if error:
        last_error["step"] = msg
        last_error["message"] = error
    if _progress_cb:
        _progress_cb(msg, progress, done, error)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _run(cmd: list, env: dict = None, timeout: int = 300) -> tuple:
    merged_env = os.environ.copy()
    merged_env["PATH"] = (
        "/opt/homebrew/bin:/opt/homebrew/sbin:"
        "/usr/local/bin:/usr/local/sbin:/usr/bin:/bin:"
        f"{USER_NPM_PREFIX / 'bin'}:"
        + merged_env.get("PATH", "")
    )
    if env:
        merged_env.update(env)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=merged_env,
            timeout=timeout,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", "Timed out"
    except FileNotFoundError:
        return 1, "", f"Command not found: {cmd[0]}"
    except Exception as e:
        return 1, "", str(e)


def _which(binary: str) -> str | None:
    for prefix in ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin",
                   str(USER_NPM_PREFIX / "bin")]:
        candidate = os.path.join(prefix, binary)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which(binary)


# ── Checks ─────────────────────────────────────────────────────────────────────

def check_xcode_clt() -> bool:
    rc, out, _ = _run(["xcode-select", "-p"])
    if rc != 0:
        return False
    path = out.strip()
    return bool(path) and os.path.isdir(path)

def check_homebrew() -> bool:
    return _which("brew") is not None

def check_node() -> bool:
    return _which("node") is not None

def check_npm() -> bool:
    return _which("npm") is not None

def _npm_global_root() -> Path | None:
    npm = _which("npm")
    if not npm:
        return None
    rc, out, _ = _run([npm, "root", "-g"], timeout=30)
    return Path(out.strip()) if rc == 0 and out.strip() else None

def check_axe_core() -> bool:
    # axe-core is a library, not a command, so look for its script file
    # rather than a binary on PATH.
    roots = [Path("/opt/homebrew/lib/node_modules"), Path("/usr/local/lib/node_modules"),
             Path.home() / ".npm-global/lib/node_modules"]
    npm_root = _npm_global_root()
    if npm_root:
        roots.insert(0, npm_root)
    return any((r / "axe-core" / "axe.min.js").exists() for r in roots)

def check_lighthouse() -> bool:
    return _which("lighthouse") is not None

def check_python_packages() -> bool:
    try:
        import flask, flask_cors, requests, bs4
        return True
    except ImportError:
        return False

def _configure_playwright_path():
    for candidate in [
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]:
        if candidate.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(candidate)
            return

def check_playwright() -> bool:
    _configure_playwright_path()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return os.path.isfile(p.chromium.executable_path)
    except Exception:
        return False


# ── Installers ─────────────────────────────────────────────────────────────────

def install_xcode_clt() -> bool:
    """
    Trigger Apple's Xcode CLT installer and wait for completion.
    This is the one step needing user interaction — Apple shows their own
    dialog asking the user to click Install.
    """
    _report("Xcode Command Line Tools not found.", 2)
    _report(
        "A dialog will appear asking you to install Xcode Command Line Tools. "
        "Please click Install and wait for it to finish, then the setup will continue automatically.",
        3
    )

    _run(["xcode-select", "--install"])

    # Poll until complete (up to 30 minutes)
    for i in range(180):
        time.sleep(10)
        if check_xcode_clt():
            _report("Xcode Command Line Tools installed ✓", 12)
            return True
        wait_mins = (i * 10) // 60
        wait_secs = (i * 10) % 60
        _report(
            f"Waiting for Xcode CLT installer… ({wait_mins}m {wait_secs:02d}s) "
            f"Please click Install in the dialog if it has appeared.",
            4 + min(i // 6, 8),
        )

    _report("Xcode CLT installation timed out.", 4, error=(
        "Installation did not complete within 30 minutes.\n"
        "Please run in Terminal:  xcode-select --install\n"
        "Then relaunch this app."
    ))
    return False


def install_homebrew() -> bool:
    _report("Installing Homebrew…", 14)
    script_url = "https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh"
    rc, out, err = _run(
        ["/bin/bash", "-c", f'NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL {script_url})"'],
        timeout=600,
    )
    if rc != 0:
        _report("Homebrew install failed.", 14, error=err[:300])
        return False
    # Apply shellenv so subsequent steps can find brew
    for brew_path in ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
        rc2, env_out, _ = _run(["/bin/bash", "-c", f"{brew_path} shellenv"])
        if rc2 == 0 and env_out:
            for line in env_out.splitlines():
                if line.startswith("export "):
                    parts = line[7:].split("=", 1)
                    if len(parts) == 2:
                        os.environ[parts[0]] = parts[1].strip('"\'')
            break
    _report("Homebrew installed ✓", 25)
    return True


def install_node() -> bool:
    _report("Installing Node.js via Homebrew…", 28)
    rc, out, err = _run(["brew", "install", "node"], timeout=600)
    if rc != 0:
        _report("Node.js install failed.", 28, error=err[:300])
        return False
    _report("Node.js installed ✓", 42)
    return True


def install_npm_packages() -> bool:
    npm = _which("npm")
    if not npm:
        _report("npm not found.", 45, error=(
            "npm was not found after Node.js installation.\n"
            "Please quit and relaunch the app to try again."
        ))
        return False
    for pkg, progress, label, present in [
        ("axe-core",   46, "axe-core",   check_axe_core),
        ("lighthouse", 54, "Lighthouse", check_lighthouse),
    ]:
        if present():
            _report(f"{label} already installed, skipping.", progress)
            continue
        _report(f"Installing {label}…", progress)
        rc, out, err = _run([npm, "install", "-g", pkg], timeout=600)
        if rc != 0 and ("EACCES" in err or "permission" in err.lower()):
            # Global folder isn't writable without sudo — install into the
            # user's own npm prefix instead (the app looks there too).
            _report(f"Installing {label} to {USER_NPM_PREFIX}…", progress)
            rc, out, err = _run([npm, "install", "-g", "--prefix",
                                 str(USER_NPM_PREFIX), pkg], timeout=600)
        if rc != 0:
            _report(f"{label} install failed.", progress, error=err[-600:])
            return False
        _report(f"{label} installed ✓", progress + 5)
    return True


def install_python_packages() -> bool:
    _report("Installing Python dependencies…", 65)
    packages = ["flask", "flask-cors", "requests", "beautifulsoup4", "playwright"]
    # Try with --break-system-packages first (needed on newer macOS/Python)
    for extra in [["--break-system-packages"], []]:
        pip = [sys.executable, "-m", "pip", "install", "--quiet"] + extra + packages
        rc, out, err = _run(pip, timeout=300)
        if rc == 0:
            _report("Python packages installed ✓", 75)
            return True
    _report("Python package install failed.", 65, error=err[:300])
    return False


def install_playwright_browser() -> bool:
    _report("Downloading Chromium browser for Playwright…", 78)
    install_path = Path.home() / "Library" / "Caches" / "ms-playwright"
    install_path.mkdir(parents=True, exist_ok=True)
    rc, out, err = _run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        env={"PLAYWRIGHT_BROWSERS_PATH": str(install_path)},
        timeout=600,
    )
    if rc != 0:
        _report("Playwright browser install failed.", 78, error=err[:300])
        return False
    _report("Chromium ready ✓", 93)
    return True


# ── Main entry point ───────────────────────────────────────────────────────────

def run_setup() -> bool:
    _report("Checking dependencies…", 1)

    if not check_xcode_clt():
        if not install_xcode_clt():
            return False
    else:
        _report("Xcode Command Line Tools ✓", 10)

    if not check_homebrew():
        if not install_homebrew():
            return False
    else:
        _report("Homebrew ✓", 22)

    if not check_node() or not check_npm():
        if not install_node():
            return False
    else:
        _report("Node.js ✓", 40)

    if not check_axe_core() or not check_lighthouse():
        if not install_npm_packages():
            return False
    else:
        _report("axe-core ✓  Lighthouse ✓", 63)

    if not check_python_packages():
        if not install_python_packages():
            return False
    else:
        _report("Python packages ✓", 73)

    if not check_playwright():
        if not install_playwright_browser():
            return False
    else:
        _report("Playwright Chromium ✓", 91)

    _report("All dependencies ready!", 100, done=True)
    return True


def needs_setup() -> bool:
    return not all([
        check_xcode_clt(),
        check_homebrew(),
        check_node(),
        check_npm(),
        check_axe_core(),
        check_lighthouse(),
        check_python_packages(),
        check_playwright(),
    ])
