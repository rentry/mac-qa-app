#!/bin/bash
# build_mac.sh
#
# Builds AccessibilityAuditor.app for macOS.
# Run this from the project root directory:
#
#   chmod +x build_mac.sh
#   ./build_mac.sh
#
# Output: dist/AccessibilityAuditor.app
# Distribute that .app file (or zip it) to teammates.

set -e

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Accessibility Auditor — macOS build"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

# ── 1. Check Python ────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    echo "✗ python3 not found. Install from https://python.org"
    exit 1
fi
PYTHON=$(command -v python3)
echo "✓ Python: $($PYTHON --version)"

# ── 2. Install build-time Python dependencies ──────────────────────────────────
echo ""
echo "→ Installing Python build dependencies…"
$PYTHON -m pip install --quiet \
    pyinstaller \
    flask \
    flask-cors \
    requests \
    beautifulsoup4 \
    playwright

echo "✓ Python packages ready"

# ── 3. Check all required source files are present ────────────────────────────
REQUIRED=("launcher.py" "audit_server.py" "setup_checker.py" "audit_gui.html" "qa_checks.py" "page_auditor.py" "issue_grouping.py" "audit_auth.py" "login_window.py" "audit_cache.py" "wcag.py" "AccessibilityAuditor.spec")
for f in "${REQUIRED[@]}"; do
    if [ ! -f "$f" ]; then
        echo "✗ Missing required file: $f"
        exit 1
    fi
done
echo "✓ All source files present"

# ── 4. Clean previous build ────────────────────────────────────────────────────
echo ""
echo "→ Cleaning previous build…"
rm -rf build dist
echo "✓ Clean"

# ── 5. Run PyInstaller ─────────────────────────────────────────────────────────
echo ""
echo "→ Building .app bundle (this takes 1–3 minutes)…"
echo ""
$PYTHON -m PyInstaller AccessibilityAuditor.spec --noconfirm

# ── 6. Verify output ───────────────────────────────────────────────────────────
APP="dist/AccessibilityAuditor.app"
if [ ! -d "$APP" ]; then
    echo ""
    echo "✗ Build failed — $APP not found."
    exit 1
fi

# ── 7. Optional: create a zip for easy sharing ────────────────────────────────
echo ""
echo "→ Creating zip for distribution…"
cd dist
zip -qr "AccessibilityAuditor.zip" "AccessibilityAuditor.app"
cd ..
SIZE=$(du -sh "dist/AccessibilityAuditor.zip" | cut -f1)

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  ✓ Build complete!"
echo ""
echo "  App:  dist/AccessibilityAuditor.app"
echo "  Zip:  dist/AccessibilityAuditor.zip ($SIZE)"
echo ""
echo "  Share the .zip with teammates."
echo "  They unzip it, double-click the .app,"
echo "  and setup runs automatically on first launch."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

# ── 8. Optionally open the dist folder ────────────────────────────────────────
open dist/ 2>/dev/null || true
