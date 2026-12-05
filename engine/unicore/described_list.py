"""A choice list with a description of the highlighted choice underneath, in a box that never changes size.

Menus showed «label — long explanation» on every row, so rows wrapped and the window jumped when text changed.
Here rows stay short; the panel below follows the cursor; its height is fixed to the longest description wrapped
at the current width, so moving the cursor never resizes the window and every text fits.
"""
import textwrap

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.layout import HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.widgets import RadioList


def _lines(text, width):
    rows = []
    for paragraph in str(text).split('\n'):
        rows.extend(textwrap.wrap(paragraph, width=max(10, width), break_long_words=True, break_on_hyphens=False) or [''])
    return rows


def described_list(items, default=None, *, width=None, dialog_width=90):
    """items: (value, label, description). Returns (RadioList, container with the list and the panel)."""
    items = list(items)
    choices = RadioList([(value, label) for value, label, _ in items], default=default)
    texts = {value: description for value, _, description in items}

    def panel_width():
        if width is not None:
            return width
        try:
            from prompt_toolkit.application import get_app
            columns = get_app().output.get_size().columns
        except Exception:  # noqa: BLE001 - no running app (tests)
            columns = 100
        # the dialog's own width (minus its frame and padding), or the terminal when that is narrower
        return max(20, min(dialog_width, columns - 8) - 8)

    def current():
        value = choices.values[choices._selected_index][0]
        return texts.get(value, '')

    def fragments():
        rows = _lines(current(), panel_width() - 2)
        out = []
        for index, row in enumerate(rows):
            out.append(('class:describe.mark', '▎ ' if index == 0 else '  '))
            out.append(('class:describe', row))
            out.append(('', '\n'))
        return FormattedText(out[:-1])

    def height():
        rows = max((len(_lines(text, panel_width() - 2)) for text in texts.values()), default=1)
        return Dimension.exact(rows)

    panel = Window(FormattedTextControl(fragments), height=height, wrap_lines=False, style='class:describe')
    rule = Window(height=1, char='─', style='class:describe.rule')
    return choices, HSplit([choices, rule, panel])
