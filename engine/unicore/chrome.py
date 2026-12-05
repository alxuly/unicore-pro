"""The finish of every window in one place: rounded corners, a title that sits on the frame line as a tab, and
radio lists marked with ● instead of ( ) / (*).

prompt_toolkit draws frames with square corners and puts the title between two «|» bars («─|Тема|─»), and its
radio lists look like a 1990s form. These patches change only characters, never sizes: a frame keeps its cells,
so no layout moves. Installed once, before the interface is built (tui.py); UNICORE_PLAIN_FRAMES=1 keeps the
stock look (a terminal font without the rounded corner glyphs).
"""
import os

ROUND = {'┌': '╭', '┐': '╮', '└': '╰', '┘': '╯'}
_done = []


def _soften(container):
    from prompt_toolkit.layout import Window
    from prompt_toolkit.layout.layout import walk
    for item in walk(container, skip_hidden=False):
        if isinstance(item, Window) and isinstance(item.char, str):
            if item.char == '|':
                item.char = '─'                 # the title is a tab on the frame line, not a box inside it
            elif item.char in ROUND:
                item.char = ROUND[item.char]


def install():
    if _done or os.environ.get('UNICORE_PLAIN_FRAMES') == '1':
        return
    _done.append(True)
    from prompt_toolkit.widgets import base

    frame_init = base.Frame.__init__

    def frame(self, *args, **kwargs):
        frame_init(self, *args, **kwargs)
        try:
            _soften(self.container)
        except Exception:  # noqa: BLE001 - the stock frame is still a frame
            pass
    base.Frame.__init__ = frame

    radio_init = base.RadioList.__init__

    def radio(self, values, default=None, **kwargs):
        kwargs.setdefault('open_character', '')
        kwargs.setdefault('select_character', '●')
        kwargs.setdefault('close_character', '')
        radio_init(self, values, default, **kwargs)
    base.RadioList.__init__ = radio

    check_init = base.CheckboxList.__init__

    def check(self, values, default_values=None, **kwargs):
        kwargs.setdefault('open_character', '')
        kwargs.setdefault('select_character', '✓')
        kwargs.setdefault('close_character', '')
        check_init(self, values, default_values, **kwargs)
    base.CheckboxList.__init__ = check
