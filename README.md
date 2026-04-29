# Accessibility Auditor — macOS App

A self-contained macOS desktop app that runs website accessibility audits
using pa11y and Lighthouse, with a browser-based GUI.

---

## Project structure

```
AccessibilityAuditor/
├── launcher.py               ← App entry point (PyInstaller target)
├── audit_server.py           ← Flask backend (audit logic)
├── audit_gui.html            ← Browser-based GUI frontend
├── setup_checker.py          ← First-run dependency installer
├── AccessibilityAuditor.spec ← PyInstaller build config
├── build_mac.sh              ← One-command build script
└── README.md                 ← This file
```

---

## For developers: building the app

You only need to do this when you want to create a new `.app` to distribute.
You need a Mac with Python 3.10+ installed.

```bash
# From the project directory:
chmod +x build_mac.sh
./build_mac.sh
```

This produces:
- `dist/AccessibilityAuditor.app` — the double-clickable app
- `dist/AccessibilityAuditor.zip` — ready to share with teammates

The build takes 1–3 minutes. You only need to rebuild when the code changes.

---

## For teammates: installing

1. Download and unzip `AccessibilityAuditor.zip`
2. Drag `AccessibilityAuditor.app` to your Applications folder
3. Double-click to open

**First launch only:** A setup window will appear and automatically install:
- Homebrew (if not already installed)
- Node.js
- pa11y
- Lighthouse
- Python dependencies
- Playwright's Chromium browser

This takes about 2–5 minutes and only happens once. After that, the app
opens instantly every time.

> **macOS Gatekeeper note:** On first open, macOS may show a warning saying
> the app "cannot be opened because the developer cannot be verified."
> To get past this: right-click (or Control-click) the app → Open → Open.
> You only need to do this once.

> **Note:** On first launch, macOS may show a "Privacy & Security" notification
> saying the app "was prevented from modifying apps." This is normal — it occurs
> because the setup process installs required tools (Homebrew, Node.js, pa11y,
> Lighthouse). It does not indicate a problem and will not appear again after
> the first run.

---

## Where output files go

Audit results (CSV files and pa11y HTML reports) are saved to:

```
~/Library/Application Support/AccessibilityAuditor/
```

You can open this folder in Finder with:
```
open ~/Library/Application\ Support/AccessibilityAuditor/
```

---

## Running in development (without building)

If you want to run the app directly without building a `.app`:

```bash
# Install dependencies
pip3 install flask flask-cors requests beautifulsoup4 playwright
playwright install chromium
npm install -g pa11y lighthouse

# Start the server
python3 audit_server.py

# Open the GUI
open audit_gui.html
```

---

## Troubleshooting

**"Port 5000 already in use"**
Another process (often macOS AirPlay Receiver) is using port 5000.
Go to System Settings → General → AirDrop & Handoff → turn off AirPlay Receiver.
Or change `PORT = 5000` in `launcher.py` to `5001` and rebuild.

**Setup fails at Node.js / Homebrew**
Homebrew installation requires an internet connection and may ask for your
Mac password in the terminal. If it fails, install Node.js manually from
https://nodejs.org, then relaunch the app.

**pa11y or Lighthouse not found after setup**
Open Terminal and run:
```bash
npm install -g pa11y lighthouse
```
Then relaunch the app.

**Playwright Chromium missing**
```bash
python3 -m playwright install chromium
```
