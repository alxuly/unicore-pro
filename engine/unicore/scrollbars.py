"""Scrollbars only where something scrolls: a window whose whole text fits shows no bar and no arrows."""
import weakref

from prompt_toolkit.filters import Condition
from prompt_toolkit.layout.containers import Window, to_container
from prompt_toolkit.layout.margins import ConditionalMargin, ScrollbarMargin


def overflows(window):
    """True when the last frame of `window` did not show all of its text."""
    info = window.render_info
    if info is None:
        return False
    if window.vertical_scroll > 0 or getattr(window, 'vertical_scroll_2', 0) > 0:
        return True
    content, width, height = info.ui_content, info.window_width, info.window_height
    rows = 0
    for number in range(content.line_count):
        try:
            rows += content.get_height_for_line(number, width, window.get_line_prefix)
        except Exception:  # noqa: BLE001 - a line added after the frame
            rows += 1
        if rows > height:
            return True
    return False


_WINDOWS = weakref.WeakSet()


def _decide(window):
    window._bar_shown = overflows(window)
    return window._bar_shown


def settle(app):
    """after_render: a window whose text started or stopped overflowing in this frame gets one more frame,
    so its bar appears (or goes) without waiting for a key press."""
    try:
        visible = set(map(id, app.layout.visible_windows))
    except Exception:  # noqa: BLE001
        return
    for window in list(_WINDOWS):
        if id(window) not in visible:
            continue                     # a closed dialog keeps its last frame: it must not ask for redraws
        shown = getattr(window, '_bar_shown', None)
        if shown is not None and window.render_info is not None and overflows(window) != shown:
            app.invalidate()
            return


def auto_scrollbar(window):
    if getattr(window, '_auto_scrollbar', False):
        return
    window._auto_scrollbar = True
    _WINDOWS.add(window)
    scrolls = Condition(lambda: _decide(window))
    margins = []
    for margin in window.right_margins:
        if isinstance(margin, ScrollbarMargin):
            margin = ConditionalMargin(margin, filter=scrolls)
        elif isinstance(margin, ConditionalMargin) and isinstance(margin.margin, ScrollbarMargin):
            margin = ConditionalMargin(margin.margin, filter=margin.filter & scrolls)
        margins.append(margin)
    window.right_margins = margins


def auto_scrollbars(container):
    """Every window under `container` (a widget or a container) gets a scrollbar only while it overflows."""
    from prompt_toolkit.layout.layout import walk
    try:
        root = to_container(container)
    except ValueError:
        return
    for item in walk(root):
        if isinstance(item, Window) and item.right_margins:
            auto_scrollbar(item)
