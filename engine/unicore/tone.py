"""Адаптивность (/settings) — the agent's wording follows the person's own (1.12: «если пользователь официально,
то агент официально, если с матом — с матом»).

off    — a neutral, even tone whatever the person writes;
light  — (default) a little: formal ↔ casual, short ↔ detailed; strong words only now and then if they use them;
full   — mirrors the register fully: formality, slang, emoji, swearing the way they swear.
Only the wording of replies changes: what the agent does, its precision and its rules stay the same; code, commits,
files and docs stay professional. A request-only note (engine._decorate_request) — the saved history never changes.
"""
from __future__ import annotations

LEVELS = (('off', 'выключена', 'ровный нейтральный тон, что бы вы ни писали'),
          ('light', 'чуть-чуть', 'официально — официально, просто — просто; крепкое слово изредка, если вы сами так пишете'),
          ('full', 'полностью', 'зеркалит ваш стиль: официоз, сленг, эмодзи, мат — как у вас'))
NAMES = {key: name for key, name, _ in LEVELS}

_RULES = ("Only the wording of your replies changes: the work, its precision, honesty and every other rule stay the same. "
          "Never insult or mock the person or anyone else, no slurs. Code, commit messages, file contents, comments "
          "and docs stay neutral and professional. Reply in the person's language.")

NOTES = {
    'light': "# Tone: adapt a little to the person\nMatch their register lightly: a formal message gets a formal, "
             "polite answer; a casual one — a plain, relaxed and shorter answer. If they swear, an occasional strong "
             "word is fine, never more than they do. " + _RULES,
    'full': "# Tone: mirror the person\nMirror the register and manner of their latest messages: formality or "
            "familiarity, slang, emoji, length, energy. If they swear, you may swear the same way and about as much, "
            "naturally — it is how they talk and they asked for it. If they are formal, be formal. " + _RULES,
}


def level() -> str:
    from . import runtime_settings
    value = runtime_settings.get('adapt') or 'light'
    return value if value in NAMES else 'light'


def note(state_dir=None):
    """The tone note of a request: the level, plus how the person usually writes (style.py) when it is known — so a
    new session answers in their manner from its first message."""
    base = NOTES.get(level())
    if base is None or state_dir is None:
        return base
    try:
        from .style import note as style_note
        measured = style_note(state_dir)
    except Exception:  # noqa: BLE001 - the measured style is an extra
        measured = ''
    return base + ('\n' + measured if measured else '')


def describe() -> str:
    key = level()
    return NAMES[key] + ' · ' + dict((k, about) for k, _, about in LEVELS)[key]


def next_level() -> str:
    keys = [key for key, _, _ in LEVELS]
    return keys[(keys.index(level()) + 1) % len(keys)]
