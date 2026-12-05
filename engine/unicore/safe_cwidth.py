"""Terminal cell width measured with the standard library only — no third-party `wcwidth`.

Why this module exists
----------------------
prompt_toolkit measures the width of every character it draws with the third-party `wcwidth`
package (`prompt_toolkit.utils.get_cwidth` → `_CHAR_SIZES_CACHE` → `wcwidth(ch)`). The build pinned
here, `wcwidth==0.9.2`, ships a **compiled C part** on Windows. That native code corrupted the process
while measuring characters during rendering, which surfaced as a whole family of failures that all trace
back to the same place in the draw loop (`fragment_list_width` → `get_cwidth`):

  * a hard native crash — `0xC0000005` (access violation) or `0xC0000409`, the window just closed;
  * impossible Python errors from a corrupted interpreter state, e.g.
    "'int' object does not support the context manager protocol" or "tuple has no width"
    (there is no `with` statement anywhere on that path — such an error can only come from corruption).

The earlier attempt set the environment variable `WCWIDTH_PYTHON=1` to force the pure-Python path, but
**nothing reads that variable** (not wcwidth, not prompt_toolkit), so the C part stayed active and the
crashes continued even with the antivirus fully paused.

The fix
-------
Replace the measurement with a small, pure-Python one built on `unicodedata` — CPython's own, stable,
and never a separate native module to crash. `install()` repoints the single name the whole program
funnels through (`prompt_toolkit.utils.wcwidth`) and clears the width cache, so every caller of
`get_cwidth` (prompt_toolkit's renderer, word_wrap, doctor, …) uses the safe measurement without any
of them needing to change. It is idempotent and safe to call more than once.

Accuracy: for ordinary text — Latin, Cyrillic, CJK, combining marks — this matches wcwidth cell for
cell. A few exotic emoji ZWJ sequences may differ by one column; that is a cosmetic wrap, never a crash,
and worth it to take the native code out of the draw loop entirely.
"""
from __future__ import annotations

import unicodedata

# Characters that occupy no column: combining marks (Mn/Me) and format characters (Cf, e.g. ZWJ/BOM).
_ZERO_WIDTH_CATEGORIES = frozenset(('Mn', 'Me', 'Cf'))
# East-Asian width classes that occupy two columns.
_WIDE_EAST_ASIAN = frozenset(('W', 'F'))

_installed = False


def char_width(char: str) -> int:
    """Columns a single character occupies in a fixed-width terminal (0, 1 or 2)."""
    code = ord(char)
    # NUL and the C0/C1 control ranges are never drawn with a width by prompt_toolkit.
    if code == 0 or code < 32 or 0x7F <= code < 0xA0:
        return 0
    if unicodedata.category(char) in _ZERO_WIDTH_CATEGORIES:
        return 0
    return 2 if unicodedata.east_asian_width(char) in _WIDE_EAST_ASIAN else 1


def cell_width(string: str) -> int:
    """Columns a string occupies. Mirrors wcwidth's contract: never negative."""
    if len(string) == 1:
        return char_width(string)
    return sum(char_width(ch) for ch in string)


def install() -> bool:
    """Point prompt_toolkit's width measurement at the stdlib implementation. Idempotent.

    Returns True if the patch is in place (now or already), False if prompt_toolkit could not be
    imported (then there is nothing to draw and nothing to patch)."""
    global _installed
    if _installed:
        return True
    try:
        from prompt_toolkit import utils as pt_utils
    except Exception:  # noqa: BLE001 — without prompt_toolkit there is no renderer to protect
        return False
    # _CharSizesCache.__missing__ looks up the module global `wcwidth` at call time, and every
    # get_cwidth binding in the program shares that one cache singleton — so replacing this single
    # name routes all width measurement through the stdlib, whoever imported get_cwidth.
    pt_utils.wcwidth = cell_width
    try:
        pt_utils._CHAR_SIZES_CACHE.clear()  # drop anything the native code may have already cached
    except Exception:  # noqa: BLE001
        pass
    _installed = True
    return True
