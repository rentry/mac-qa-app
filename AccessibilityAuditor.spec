# AccessibilityAuditor.spec
#
# PyInstaller spec for building AccessibilityAuditor.app on macOS.
# Run with:  pyinstaller AccessibilityAuditor.spec

import os
from PyInstaller.utils.hooks import collect_all, collect_submodules

block_cipher = None

# Collect everything flask, playwright, etc. need
datas = [
    ("audit_server.py",           "."),
    ("setup_checker.py",          "."),
    ("audit_gui.html",            "."),
    ("rthook_multiprocessing.py", "."),
    ("icon.icns",                 "."),
    ("qa_checks.py",              "."),
    ("page_auditor.py",           "."),
    ("issue_grouping.py",         "."),
    ("audit_auth.py",             "."),
    ("login_window.py",           "."),
    ("audit_cache.py",            "."),
    ("wcag.py",                   "."),
]

hiddenimports = (
    collect_submodules("flask") +
    collect_submodules("flask_cors") +
    collect_submodules("requests") +
    collect_submodules("bs4") +
    collect_submodules("playwright") +
    collect_submodules("xml") +
    collect_submodules("csv") +
    [
        "werkzeug",
        "werkzeug.serving",
        "werkzeug.routing",
        "jinja2",
        "click",
        "itsdangerous",
        "charset_normalizer",
        "certifi",
        "urllib3",
        "idna",
    ]
)

a = Analysis(
    ["launcher.py"],
    pathex=[os.path.abspath(".")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=["rthook_multiprocessing.py"],
    excludes=[
        "matplotlib", "numpy", "pandas", "scipy",
        "PIL", "cv2", "torch", "tensorflow",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AccessibilityAuditor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,          # No terminal window
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="AccessibilityAuditor",
)

app = BUNDLE(
    coll,
    name="AccessibilityAuditor.app",
    # Replace with your own .icns file path if you have one:
    icon="icon.icns",
    bundle_identifier="com.yourteam.accessibility-auditor",
    entitlements_file="entitlements.plist",
    info_plist={
        "CFBundleName": "Accessibility Auditor",
        "CFBundleDisplayName": "Accessibility Auditor",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleVersion": "1",
        "NSHighResolutionCapable": True,
        "NSAppleEventsUsageDescription": "Required to open the browser.",
        "LSUIElement": False,          # Set True to hide from Dock (menubar-only mode)
        "NSRequiresAquaSystemAppearance": False,
    },
)
