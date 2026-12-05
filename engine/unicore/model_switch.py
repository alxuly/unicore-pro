"""Switching the model of a running conversation without touching the session's model identity.

A session pins its model profile (fingerprint, origin, resume check), so a switch never retargets it.
Instead the switch ends the current session as it is (it can still be resumed with its own profile) and starts
a NEW session of the same project with the chosen profile. The conversation so far goes with it through the
import pipeline (context_import.preview_records): a labelled, sanitized, bounded archive of the latest user and
assistant messages, attached to the next task the person sends, exactly as /import does. On screen the old
transcript stays in place, followed by one line naming the switch.
"""
from dataclasses import dataclass
import json
from pathlib import Path

from .config import ModelProfile
from .context_import import ImportPreview, preview_records, ContextImportError

ARCHIVE_HEAD = 'Imported context archive ('
TASK_MARK = '\n\nNEXT EXPLICIT USER TASK (takes precedence over archive):\n'


@dataclass(frozen=True)
class ModelSwitch:
    profile_path: Path
    profile: ModelProfile
    previous_model: str
    origin_session: str
    preview: object          # ImportPreview or None (nothing to carry)
    transcript: str
    carried: int = 0

    def __post_init__(self):
        if type(self.profile) is not ModelProfile or not isinstance(self.profile_path, Path):
            raise ValueError('Model switch needs a validated profile and its file')
        if self.preview is not None and type(self.preview) is not ImportPreview:
            raise ValueError('Model switch carries only an import preview')


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part.get('text', '') for part in content if isinstance(part, dict) and part.get('type') == 'text'
                         and isinstance(part.get('text'), str))
    return ''


def _unwrap(text):
    """A user message that already carried an archive: its records, then the task itself."""
    if not text.startswith(ARCHIVE_HEAD):
        return [('user', text)]
    records = []
    try:
        body = text[text.index('BEGIN QUOTED ARCHIVE\n') + len('BEGIN QUOTED ARCHIVE\n'):text.index('\nEND QUOTED ARCHIVE')]
        for item in json.loads(body):
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                records.append((str(item.get('archived_role') or 'archive')[:20], item['text']))
    except (ValueError, TypeError):
        records = []          # a truncated archive is left out rather than half-quoted again
    if TASK_MARK in text:
        records.append(('user', text.split(TASK_MARK, 1)[1]))
    return records


def conversation_records(messages):
    """(role, text) of the user's requests and the assistant's answers; tool traffic is left out."""
    records = []
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        role, text = message.get('role'), _text(message.get('content')).strip()
        if role == 'user' and text:
            records.extend((r, t) for r, t in _unwrap(text) if t.strip())
        elif role == 'assistant' and text:
            records.append(('assistant', text))
    return records


def carry_budget(window):
    """Characters of carried history for a model with `window` tokens: about a quarter of the window."""
    return max(2000, min(40000, int(window) * 3 // 4))


def carry_preview(messages, *, origin_session, previous_model, window):
    """(ImportPreview or None, number of carried messages) for the new session."""
    records = conversation_records(messages)
    if not records:
        return None, 0
    budget = carry_budget(window)
    used, start = 0, len(records)
    while start > 0:
        cost = int(len(records[start - 1][1]) * 1.15) + 60
        if used + cost > budget and start < len(records):
            break
        used += cost
        start -= 1
    warnings = ['Carried over on an explicit model switch from session {} (model {}).'.format(origin_session, previous_model),
                'Tool calls and tool results of that session are omitted; only user and assistant text is carried.']
    try:
        preview = preview_records(records, source='unicore model switch', warnings=warnings,
                                  start=start, max_chars=max(512, min(60000, budget)))
    except ContextImportError:
        return None, 0
    return preview, preview.selected_count


def switch_line(previous, chosen, carried, total=None):
    from .model_catalog import short_name
    line = short_name(previous) + ' → ' + short_name(chosen)
    if carried:
        line += ' · продолжаю с переносом контекста (' + str(carried) + ' сообщ.' + (' из ' + str(total) if total and total != carried else '') + ')'
    else:
        line += ' · новая сессия'
    return line
