"""The accent colour on top of any theme (5.12: «клацать настройки, менять цвет темы»).

A theme keeps its page, text and quiet colours; the accent — the selection, the chips, the frame of what is chosen —
can be one of a dozen colours or the theme's own. Saved in /settings ('accent', «r;g;b» or empty) for every start;
picked by a click on a swatch under the theme tiles, by /theme accent <цвет> or with /settings.
"""
import re

ACCENTS = (
    ('', 'как в теме', None),
    ('pink', 'розовый', '255;111;181'),
    ('red', 'красный', '255;69;58'),
    ('orange', 'оранжевый', '255;159;10'),
    ('yellow', 'жёлтый', '255;214;10'),
    ('green', 'зелёный', '48;209;88'),
    ('mint', 'мятный', '102;212;207'),
    ('cyan', 'голубой', '100;210;255'),
    ('blue', 'синий', '10;132;255'),
    ('indigo', 'индиго', '94;92;230'),
    ('purple', 'фиолетовый', '191;90;242'),
    ('white', 'белый', '245;245;247'),
)
SWATCH = '  ●  '


def current():
    from . import runtime_settings
    return runtime_settings.get('accent') or None


def apply(palette):
    """The theme's palette with the chosen accent (the same dict when none is chosen)."""
    value = current()
    if not value or not isinstance(palette, dict):
        return palette
    return dict(palette, accent=value)


def parse(word):
    """'r;g;b' for a colour name (ru/en) or #rrggbb, '' for the theme's own, None when it is not a colour."""
    word = str(word or '').strip().lower().replace('ё', 'е')
    if word in ('', 'theme', 'off', 'тема', 'как в теме', 'сброс', 'нет', 'default'):
        return ''
    for key, name, value in ACCENTS:
        if value and word in (key, name.replace('ё', 'е')):
            return value
    found = re.fullmatch(r'#?([0-9a-f]{6})', word)
    if found:
        hex_ = found.group(1)
        return ';'.join(str(int(hex_[i:i + 2], 16)) for i in (0, 2, 4))
    return None


def name(value):
    for _key, title, rgb in ACCENTS:
        if rgb == (value or None):
            return title
    return '#' + ''.join('%02x' % int(part) for part in value.split(';')) if value else 'как в теме'


def choose(value):
    from . import runtime_settings
    runtime_settings.set_value('accent', value or None)


def command(tui, word):
    """/theme accent <цвет>."""
    value = parse(word)
    if value is None:
        tui.notice('Цвет акцента: ' + ', '.join(title for _k, title, _v in ACCENTS) + ' или #rrggbb.')
        return False
    choose(value)
    tui.notice('Цвет акцента: ' + name(value) + '.')
    tui.app.invalidate()
    return True


def swatches(tui):
    """A row of clickable swatches for the theme picker: a click recolours the interface at once."""
    from prompt_toolkit.layout import Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.mouse_events import MouseEventType

    def click(value):
        def handler(event):
            if event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            choose(value or '')
            tui.app.invalidate()
            return None
        return handler

    def fragments():
        chosen = current()
        out = [('class:hint', ' Цвет акцента: ')]
        for _key, title, value in ACCENTS:
            on = (value or None) == chosen
            if value is None:
                out.append(('class:tiles.chosen bold' if on else 'class:hint', ' [как в теме] ' if on else '  как в теме  ', click(value)))
                continue
            colour = '#' + ''.join('%02x' % int(part) for part in value.split(';'))
            out.append((colour + (' bold reverse' if on else ''), ' ◉ ' if on else ' ● ', click(value)))
        return out
    return Window(FormattedTextControl(fragments), height=1, dont_extend_height=True)
