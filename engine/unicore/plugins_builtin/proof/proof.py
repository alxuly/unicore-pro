"""Правдомер (truth-meter) — the first [unicore] plugin.

It does NOT count spending (tokens, kWh, money — that is /statistic). It weighs words against deeds: at the end
of every turn it looks at the tool calls actually run that turn and at the model's answer. A result-claim verb
(«проверил», «записал», «тесты прошли», «реализовано», «подтверждено», …) with no MEASUREMENT in the same turn —
no file read, no command/test run, no request to a server — is counted as голословное (an unsupported claim).

State lives in <state>/proof.json, next to update.json: /git-update apply and rollback do not touch it. /proof
prints the running tally and the latest unsupported claims. A section is added to /statistic.

This file is loaded by plugins.load(); it registers everything through the plugin hooks and touches no bundled
module. A crash here is isolated by the loader and reported in words; it never blocks the agent.
"""
import json
import os
import re
import time

import unicore_plugins as plugins   # the plugin host module, injected by the loader's import machinery


# Tool names that count as a MEASUREMENT of reality (reading, running, asking) — not changes like write_file.
MEASUREMENTS = frozenset((
    'read_file', 'read_file_chunk', 'list_files', 'search_files', 'read_tool_history',
    'run_command', 'start_command', 'command_output',
    'web_search', 'web_fetch', 'session_search',
))

# Result-claim verbs. Stems kept tight to avoid false positives; Russian first, then a few English equivalents.
CLAIMS = re.compile(
    r'(?iu)\b('
    r'провер(ил|ила|ено|или)|'
    r'запис(ал|ала|ано)|'
    r'реализова(л|ла|но)|'
    r'подтверд(ил|ила|жено|или)|'
    r'исправ(ил|ила|лено|или)|'
    r'запуст(ил|ила|ило)|'
    r'собра(л|ла|но)|'
    r'выполн(ил|ила|ено)|'
    r'тест[а-я]*\s+(про(шли|шёл|шел)|зелен[а-я]+|passed)|'
    r'работает|сработало|готово|сделано|'
    r'verified|confirmed|implemented|tested|passed|fixed|done'
    r')\b')


def _state_file():
    base = plugins.state_dir()
    return os.path.join(base, 'proof.json') if base else None


def _load():
    path = _state_file()
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {'claims': 0, 'backed': 0, 'voices': 0, 'turns': 0, 'samples': []}


def _save(data):
    path = _state_file()
    if not path:
        return
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _claim_count(answer):
    """How many distinct result-claim verbs the answer makes (the same verb twice counts once)."""
    verbs = set()
    for match in CLAIMS.finditer(answer or ''):
        verbs.add(' '.join(match.group(0).split()).lower())
    return len(verbs)


def _one_line(answer):
    """The answer as one trimmed line for the samples list."""
    text = ' '.join((answer or '').split())
    return text if len(text) <= 100 else text[:99].rstrip() + '…'


def _on_turn_end(answer, actions):
    """One turn finished: count its claims, and whether any measurement backed them. A turn with claims and no
    measurement is голословный as a whole, so it adds ONE sample (a trimmed line of the answer), not one per verb."""
    count = _claim_count(answer)
    if not count:
        return
    measured = any(name in MEASUREMENTS for name in (actions or []))
    data = _load()
    data['turns'] = int(data.get('turns', 0)) + 1
    data['claims'] = int(data.get('claims', 0)) + count
    if measured:
        data['backed'] = int(data.get('backed', 0)) + count
    else:
        data['voices'] = int(data.get('voices', 0)) + count
        samples = list(data.get('samples', []))
        samples.append({'at': time.strftime('%Y-%m-%d %H:%M'), 'text': _one_line(answer)})
        data['samples'] = samples[-12:]          # keep only the latest dozen unsupported turns
    _save(data)


def _summary_lines(data):
    claims, backed, voices = int(data.get('claims', 0)), int(data.get('backed', 0)), int(data.get('voices', 0))
    # Labels with a colon, so the number needs no grammatical agreement («утверждений: 4», not «4 утверждений»).
    head = 'Правдомер · утверждений: %d · с замером: %d · голословных: %d' % (claims, backed, voices)
    return claims, backed, voices, head


def _proof_command(tui, arguments):
    """/proof — print the tally; /proof reset — forget it."""
    data = _load()
    if arguments.strip() == 'reset':
        _save({'claims': 0, 'backed': 0, 'voices': 0, 'turns': 0, 'samples': []})
        tui.notice('Правдомер обнулён.')
        return True
    claims, backed, voices, head = _summary_lines(data)
    lines = [head,
             'Голословное = глагол результата («проверил», «тесты прошли»…) без замера того же хода '
             '(чтение файла, запуск команды/теста, запрос к серверу).']
    samples = data.get('samples', [])
    if voices and samples:
        lines.append('')
        lines.append('Последние голословные:')
        for item in samples[-8:]:
            lines.append('  • ' + (item.get('at', '') + ' · ' if item.get('at') else '') + item.get('text', ''))
    elif not claims:
        lines.append('Пока нет завершённых ходов с утверждениями результата.')
    tui.notice('\n'.join(lines))
    return True


def _statistic_section(rows, session_id, conf):
    """The fourth thing /statistic shows: the truth-meter tally."""
    claims, backed, voices, head = _summary_lines(_load())
    if not claims:
        return 'Правдомер: утверждений результата пока не было (слова против дел — /proof).'
    return head + ' · подробнее: /proof'


plugins.register_command('/proof', _proof_command)
plugins.on_turn_end(_on_turn_end)
plugins.on_statistic(_statistic_section)
