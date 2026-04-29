# rthook_multiprocessing.py — PyInstaller runtime hook
#
# Runs inside every process the frozen app spawns, before any app code.
# If this is a multiprocessing worker, freeze_support() will handle it
# and never return. If it does return, we're the main process — fine.

import multiprocessing
import os
import sys

# Mark worker processes explicitly so launcher.py can detect them
if "--multiprocessing-fork" in sys.argv:
    os.environ["_MP_WORKER"] = "1"

multiprocessing.freeze_support()

# Force fork mode so subprocesses don't re-run the launcher entry point
try:
    multiprocessing.set_start_method("fork")
except RuntimeError:
    pass
