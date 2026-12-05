"""One typeface for the whole interface — /fonts (29.11: «как будто у нас разные шрифты»).

Why it looked like several fonts
--------------------------------
The interface drew its marks from half a dozen Unicode blocks: ✓ ✗ ✦ ✎ ❐ (dingbats), ◐ ◆ ▸ ◈ (geometric shapes),
⇄ ⇧ ⤓ ↯ (arrows), ⚠ ⚡ (symbols). A terminal draws a character its font lacks with another font — Apple Symbols,
Segoe UI Symbol, an emoji font — so those marks came out thinner, bolder, taller or in colour next to the letters.
Measured on the fonts people actually use (scripts/font_coverage.py): IBM Plex Mono has no ● ■ ▲, Geist Mono no ✓,
Cascadia no ✗ ✦ ✎, Consolas only the old WGL4 set; ✦ ✎ ❐ ⤓ were missing almost everywhere.

What this module does
---------------------
- FONTS: the fonts /fonts offers, each with the marks it really has (measured, or the WGL4 list for Consolas and
  conservative sets for the Mac fonts we cannot measure here).
- CHAINS: for every mark the interface uses, the next best marks of the same meaning (✓ → √ → +, ◐ → ● → •, ╭ → ┌).
- table(): each mark → the first mark of its chain the chosen font has, with the same cell width (⚡ is two cells,
  so it becomes «» »). install() applies it to everything written to the terminal, so every screen, old and new,
  stays in one font; copying and saved text keep the original characters.
- «Как в терминале» (the default) takes UNICORE_FONT when set, else guesses the font from the terminal (Windows Terminal → Cascadia, Terminal.app →
  SF Mono, Ghostty/WezTerm → JetBrains Mono); unknown terminals and SSH (Termius) get the marks every monospace font
  has, which is what makes a phone screen look like one font.
- STYLES: italic. Cascadia Code's italic is a cursive script and terminals without an italic face slant letters
  by themselves — both read as yet another font. «С душой» (default) keeps italic only for the model's thoughts
  and quotes; «Строгое» drops it; «Выразительное» is how it was.

The font itself belongs to the terminal (Termius, Windows Terminal, Terminal.app…); /fonts says where to switch it
and adapts the marks to it at once.
"""
from __future__ import annotations

import os
import re
import sys
import threading

# Every decorative mark the interface uses → marks of the same meaning, best first. ASCII always closes a chain.
CHAINS = {
    '✓': '√+', '✗': '×x', '◉': '●○•', '✦': '◆◊*', '◈': '◆◊•', '◆': '◊•', '◇': '◊○o',
    '◐': '●•', '◓': '·', '◑': '●•', '◒': '·',            # a spinner without ◐: a pulse ● · ● ·
    '●': '•', '○': '◦o', '◦': '○o', '■': '▪█', '□': '▫·', '▪': '■•', '▫': '□·',
    '▸': '▶►›>', '▹': '▷›>', '▶': '►›', '◀': '◄‹', '▴': '▲↑', '▾': '▼↓', '▲': '▴↑', '△': '▲↑', '▼': '▾↓',
    '✎': '≡»', '❐': '□▫≡↳»', '⤓': '↓', '⇄': '↔~', '⇧': '↑', '⇪': '↑', '⇈': '↑', '↯': '»', '↳': '└',
    '⚠': '!', '⚡': '»', '⏎': '↵<', '⋯': '…', '▰': '█', '▱': '░',
    '╭': '┌', '╮': '┐', '╰': '└', '╯': '┘', '━': '─', '┃': '│', '┊': '┆¦', '┆': '┊¦',
    '▍': '▌', '▎': '▌', '▂': '▄', '▔': '▀', '▛': '█', '▜': '█', '▙': '█', '▟': '█',
    '❯': '›>', '⏵': '▶►›>', '✻': '*', '✢': '*', '✳': '*', '✶': '*', '✽': '*', '⏺': '●•', '⎿': '└',
}

# Drawn as a colour emoji by many terminals even when the font has it: always replaced.
EMOJI = '⚡'

# Windows Glyph List 4 — what Consolas, Lucida Console and Courier New are guaranteed to have (only the marks above).
WGL4 = '·×–—•…‹›«»←↑→↓↔√≈≠≤≥−─│┌┐└┘├┤┬┴┼═║╔╗╚╝▀▄█▌▐░▒▓■□▪▫▲►▼◄◊○●◦¦≡'
# Box drawing beyond WGL4: every font that draws boxes at all has these (Liberation Mono aside).
BOX = '╭╮╯╰━┃┆┊'

# --- coverage ---
# Measured with fontTools on the real font files (scripts/font_coverage.py), only the characters of CHAINS.
MEASURED = {
    'dejavu': '¦·»×•…‹›↑↓↔↯↳↵⇄⇈⇧⇪√≡⋯⏎─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟■□▪▫▰▱▲△▴▶▷▸▹►▼▾◀◄◆◇◈◊○●◐◑◒◓◦⚠⚡✎✓✗✢✦✳✶✻✽❐❯',
    'cascadia': '¦·»×•…‹›↑↓↔√≡⏎─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟■□▪▫▰▱▲△▴▶▷▸▹►▼▾◀◄◆◇◈◊○●◐◑◒◓◦✓❯',
    'jetbrains': '¦·»×•…‹›↑↓↔⇧⇪√≡⋯⏎─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟■□▪▫▲△▴▶▷▸▹►▼▾◀◄◆◇◈◊○●◦⚠⚡✓✗✶❯',
    'fira': '¦·»×•…‹›↑↓↔↳⇧⇪√≡⏎─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟■□▪▫▲▶►▼◀◄◆◇◊○●◐◑◒◓✓',
    'plex': '¦·»×•…‹›↑↓↔↳⇄√─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟◊✓',
    'geist': '¦·»×•…‹›↑↓↔↳↵⇧√⏎─━│┃┆┊┌┐└┘╭╮╯╰▀▂▄█▌▍▎░▔▙▛▜▟▲△▶▷▼◀◊○●',
}

# (id, name, what it is like, where to get it). Coverage: MEASURED, or the sets below for fonts we cannot measure.
FONTS = [
    ('auto', 'Как в терминале', 'Значки подбираются под шрифт вашего терминала.', ''),
    ('plex', 'IBM Plex Mono', 'Строгий, но с душой: инженерная чёткость и тёплые, живые буквы, прекрасная кириллица. '
             'Рекомендую.', 'github.com/IBM/plex/releases'),
    ('jetbrains', 'JetBrains Mono', 'Спокойный и очень читаемый, самый полный набор значков, хорошая кириллица.',
                  'jetbrains.com/lp/mono'),
    ('cascadia', 'Cascadia Mono', 'Встроен в Windows Terminal: аккуратный, слегка округлый.',
                 'github.com/microsoft/cascadia-code/releases'),
    ('fira', 'Fira Code', 'Дружелюбный, с лигатурами: => и != рисуются одним знаком.', 'github.com/tonsky/FiraCode/releases'),
    ('geist', 'Geist Mono', 'Современный минимализм.', 'vercel.com/font'),
    ('menlo', 'Menlo / SF Mono', 'Стандартные на Mac.', ''),
    ('consolas', 'Consolas', 'Стандартный в Windows (cmd, старая консоль, VS Code).', ''),
    ('dejavu', 'DejaVu Sans Mono', 'Стандартный в Linux, очень полный набор значков.', ''),
    ('safe', 'Не знаю · Termius · другой', 'Только знаки, которые есть в любом моноширинном шрифте: всё '
             'гарантированно одним шрифтом, где бы вы ни подключались.', ''),
]
GUESSED = {'menlo': WGL4 + BOX + '▂▍▎▔▶◀◆◇', 'consolas': WGL4, 'safe': WGL4 + BOX}
NAMES = {key: name for key, name, _, _ in FONTS}

STYLES = [
    ('soul', 'С душой', 'Курсив только у мыслей модели и цитат; подсказки и код — прямым.'),
    ('strict', 'Строгое', 'Без курсива совсем: в некоторых терминалах курсив выглядит как другой шрифт.'),
    ('expressive', 'Выразительное', 'Курсив у подсказок, комментариев в коде, мыслей и цитат — как было.'),
]
SOUL_ITALIC = ('think.text', 'thought.italic', 'transcript.quote')

_lock = threading.Lock()
_cache: dict = {}
_preview = {'font': None, 'style': None}


# ---------------------------------------------------------------- which font

def coverage(font: str) -> str:
    return MEASURED.get(font) or GUESSED.get(font) or GUESSED['safe']


_terminal: list = []


def terminal(env=None, platform=None) -> tuple[str, str]:
    """(the terminal in words, the font it most likely draws with). The process's own answer is kept: it is asked
    on every write to the terminal."""
    if env is None and platform is None:
        if not _terminal:
            _terminal.append(_detect(os.environ, sys.platform))
        return _terminal[0]
    return _detect(os.environ if env is None else env, platform or sys.platform)


def _detect(env, platform) -> tuple[str, str]:
    program = env.get('TERM_PROGRAM', '') or env.get('LC_TERMINAL', '')
    told = env.get('UNICORE_FONT', '')
    if told in NAMES and told != 'auto':
        return 'шрифт из UNICORE_FONT', told
    if env.get('WT_SESSION'):
        return 'Windows Terminal', 'cascadia'
    if program == 'Apple_Terminal':
        return 'Терминал macOS', 'menlo'
    if program in ('iTerm.app', 'iTerm2'):
        return 'iTerm2', 'menlo'
    if program == 'vscode':
        return 'терминал VS Code', 'menlo' if platform == 'darwin' else 'consolas' if platform == 'win32' else 'dejavu'
    if program.lower() == 'ghostty' or env.get('GHOSTTY_RESOURCES_DIR'):
        return 'Ghostty', 'jetbrains'
    if program == 'WezTerm' or env.get('WEZTERM_PANE'):
        return 'WezTerm', 'jetbrains'
    if env.get('SSH_CONNECTION') or env.get('SSH_CLIENT') or env.get('SSH_TTY'):
        return 'подключение по SSH (Termius и т. п.)', 'safe'
    if platform == 'win32':
        return 'консоль Windows', 'consolas'
    return 'неизвестный терминал', 'safe'


_chosen = {'at': -1.0, 'value': 'auto'}


def chosen() -> str:
    """The font chosen in /fonts (a preview wins). Asked hundreds of thousands of times a second while drawing, so
    the setting is read at most twice a second (2.12, the frame rate)."""
    if _preview['font']:
        return _preview['font'] if _preview['font'] in NAMES else 'auto'
    import time as _time
    now = _time.monotonic()
    if now - _chosen['at'] > 0.5:
        from . import runtime_settings
        value = runtime_settings.get('font') or 'auto'
        _chosen.update(at=now, value=value if value in NAMES else 'auto')
    return _chosen['value']


def forget_choice():
    _chosen['at'] = -1.0


def effective(font: str | None = None) -> str:
    """The font the marks are drawn for: the chosen one, or the terminal's for «Как в терминале»."""
    font = font or chosen()
    return terminal()[1] if font == 'auto' else font


def style() -> str:
    from . import runtime_settings
    value = _preview['style'] or runtime_settings.get('typeface') or 'soul'
    return value if value in dict((key, 0) for key, _, _ in STYLES) else 'soul'


# ---------------------------------------------------------------- marks

def _width(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth
    return sum(get_cwidth(char) for char in text)


def table(font: str) -> dict:
    """str.translate table: every mark the font lacks → its best replacement of the same width."""
    with _lock:
        if font in _cache:
            return _cache[font]
    have = set(coverage(font)) - set(EMOJI)
    out = {}
    for glyph, chain in CHAINS.items():
        if glyph in have:
            continue
        pick = next((char for char in chain if ord(char) < 256 or char in have), chain[-1])
        need, got = _width(glyph), _width(pick)
        if got > need:
            continue
        out[ord(glyph)] = pick + ' ' * (need - got)
    with _lock:
        _cache[font] = out
    return out


def mark(text: str, font: str | None = None) -> str:
    """Text as the screen shows it for a font (tests, previews)."""
    return str(text).translate(table(effective(font)))


def install(output) -> None:
    """Translate everything the interface writes to the terminal. Idempotent; never breaks writing."""
    if getattr(output, '_unicore_typeface', False):
        return
    original = output.write

    def write(data):
        if data.isascii():                    # most writes: nothing to translate (the frame rate, 2.12)
            return original(data)
        try:
            data = data.translate(table(effective()))
        except Exception:  # noqa: BLE001 - a broken table must never stop drawing
            pass
        return original(data)

    try:
        output.write = write
        output._unicore_typeface = True
    except (AttributeError, TypeError):
        pass


# ---------------------------------------------------------------- italic

_ITALIC = re.compile(r'(?<![\w-])italic(?![\w-])')


def styled(rules: dict, mode: str | None = None) -> dict:
    """Style rules with italic only where the chosen style keeps it."""
    mode = mode or style()
    if mode == 'expressive':
        return rules
    keep = SOUL_ITALIC if mode == 'soul' else ()
    out = {}
    for key, value in rules.items():
        if isinstance(value, str) and 'italic' in value and key not in keep:
            value = ' '.join(_ITALIC.sub('', value).split())
        out[key] = value
    return out


# ---------------------------------------------------------------- where to switch the font

def where(term: str) -> str:
    if term == 'Windows Terminal':
        return 'Windows Terminal: Ctrl+, → ваш профиль → Оформление → Начертание шрифта.'
    if term == 'Терминал macOS':
        return 'Терминал: Настройки → Профили → Текст → Шрифт → Изменить.'
    if term == 'iTerm2':
        return 'iTerm2: Settings → Profiles → Text → Font.'
    if term.startswith('терминал VS Code'):
        return 'VS Code: настройка terminal.integrated.fontFamily.'
    if term in ('Ghostty', 'WezTerm'):
        return term + ': строка font-family в его конфиге.'
    if term.startswith('подключение по SSH'):
        return 'Шрифт задаёт программа, через которую вы подключились: в Termius — настройки терминала, пункт Font.'
    return 'Шрифт меняется в настройках вашего терминала.'


def describe(font: str) -> str:
    term, guess = terminal()
    for key, name, about, link in FONTS:
        if key != font:
            continue
        if key == 'auto':
            return about + ' Сейчас: ' + term + ' → ' + NAMES.get(guess, guess) + '.'
        text = about + ' Значки интерфейса сразу подстроятся под него. ' + where(term)
        if link:
            text += ' Скачать: ' + link
        return text
    return ''


def summary() -> str:
    font, mode = chosen(), style()
    shown = NAMES[font] if font != 'auto' else 'как в терминале (' + NAMES.get(effective('auto'), '') + ')'
    return shown + ' · ' + dict((key, name) for key, name, _ in STYLES)[mode].lower()


def preview(font=None, style_mode=None) -> None:
    _preview['font'], _preview['style'] = font, style_mode
