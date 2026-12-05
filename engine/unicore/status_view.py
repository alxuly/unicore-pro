"""Human wording of the session state for the bottom lines of the full-screen interface.

The authoritative, technical status stays in TerminalUI.status_line() (shown by /status); here the same
facts become a few short Russian words. Presentation only.
"""
EFFORT = 'усилие: макс.'          # the interface preset; nothing is sent to the model (see /effort)
EFFORT_CHOICE = 'Максимальное (по умолчанию)'
MODE_WORDS = {'single': 'один агент', 'multi': 'Workflow', 'auto': 'авто'}


def mode_word(mode, managed_office=False):
    """'один агент' / 'офис' / 'авто'; a managed office session says so first."""
    mode = str(mode or '')
    word = MODE_WORDS.get(mode, mode)
    if managed_office and mode != 'multi':
        return 'офис HOST · ' + word if word else 'офис HOST'
    return word


def _plural(count, one, few, many):
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def office_summary(ui):
    """One line about the office: executors, patches, the declared check. '' when there is nothing yet."""
    children = list(getattr(ui, 'children', {}).values())
    parts = []
    if children:
        done = sum(status == 'completed' for status in children)
        active = sum(status in ('created', 'running') for status in children)
        stopped = sum(status in ('failed', 'cancelled', 'limited', 'interrupted') for status in children)
        if active:
            parts.append('исполнители: ' + str(active) + ' в работе' + (', ' + str(done) + ' готово' if done else ''))
        else:
            parts.append('исполнители ' + str(done) + '/' + str(len(children)) + ' готовы')
        if stopped:
            parts.append(str(stopped) + ' ' + _plural(stopped, 'остановлен', 'остановлены', 'остановлено'))
    progress = getattr(ui, 'patch_progress', None)
    rows = list(getattr(progress, 'children', {}).values()) if progress is not None else []
    prepared = sum(bool(row.prepared or row.applied) for row in rows)
    applied = sum(bool(row.applied) for row in rows)
    if prepared:
        parts.append('патчи ' + str(applied) + '/' + str(prepared) + ' применены')
        unconfirmed = sum(bool(row.intent) for row in rows)
        if unconfirmed:
            parts.append(str(unconfirmed) + ' без подтверждения')
    verifications = list(getattr(ui, 'verifications', {}).values())
    for state, words in (('failed', 'проверка не пройдена'), ('unknown', 'исход проверки неизвестен'),
                         ('stale', 'проверка устарела'), ('not_run', 'проверка не выполнена')):
        count = sum(value == state for value in verifications)
        if count:
            parts.append(words + (' (' + str(count) + ')' if count > 1 else ''))
            break
    else:
        if verifications and all(value == 'passed' for value in verifications):
            parts.append('проверка пройдена')
    return 'Workflow · ' + ' · '.join(parts) if parts else ''


def compact_parts(ui):
    """The status for the narrow layout: the same facts as status_line(), in the words of the wide layout."""
    parts, office = [], False
    for kind, text in ui.status_parts():
        if kind == 'mode':
            text = mode_word(text)
        elif kind == 'effort':
            continue
        elif kind == 'autonomy':
            head = text.split(' · ', 1)[0]
            text = 'DEFAULT' + text[len(head):] if head == 'Ask' else text      # the name of the wide layout's badge
        elif kind in ('verification', 'patches', 'swarm'):
            office = True
            continue
        if text:
            parts.append(text)
    summary = office_summary(ui) if office else ''
    return parts + ([summary] if summary else [])
