"""Unicore's portable terminal runtime. Alpha is the coordinating agent."""

__version__ = '4.3.89'

import os as _os
# Character width: wcwidth 0.9.2 ships a C part that crashed Unicore on Windows while measuring characters
# during rendering — a native 0xC0000005/0xC0000409, and corrupted-state errors from the same spot in the draw
# loop («tuple has no width», «'int' object does not support the context manager protocol»). The real fix lives
# in safe_cwidth.install(): it measures width with the standard library (unicodedata) and takes wcwidth's native
# code out of the draw loop entirely; the TUI calls it at import. WCWIDTH_PYTHON is kept only as a harmless hint
# for any wcwidth build that might read it — nothing in the pinned wcwidth or prompt_toolkit actually does, which
# is why setting it alone never stopped the crashes.
_os.environ.setdefault("WCWIDTH_PYTHON", "1")
