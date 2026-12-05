"""/statistic: how many tokens went where, and what a model on this computer cost in electricity.

Read-only over the session database (state/sessions.sqlite3): every answer of a model is an «assistant» event with
the endpoint's own usage report (prompt_tokens, completion_tokens) and, since R4.3.2, the request's wall time in
seconds. Nothing is sent anywhere.

Electricity is an estimate: generation time × the computer's power under load. The power is a guess per computer
(Apple Silicon ~35 W, a computer with a graphics card ~250 W) until the person states it: /statistic watts 180.
With a price per kWh (/statistic price 0.29 ₾) the cost is shown as well. Requests recorded before the time was
kept are estimated from their tokens at the speed measured on the timed ones.

  /statistic                 the report
  /statistic watts N         power of this computer under load, W
  /statistic price X [cur]   price of 1 kWh, e.g. «0.29 ₾» or «0.12 $»
  /statistic reset           forget the power and the price
"""
import ipaddress
import json
import os
import platform
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

SETTINGS = 'statistic.json'


def is_local(base_url):
    """A model on this computer or the home network (Ollama, LM Studio, llama.cpp, a Tailscale peer)."""
    try:
        parts = urlsplit(base_url or '')
        host = (parts.hostname or '').lower()
    except ValueError:
        return False
    if host in ('localhost', 'host.docker.internal') or host.endswith('.local') or host.endswith('.ts.net'):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return parts.port in (11434, 1234, 8080) and '.' not in host
    return address.is_loopback or address.is_private or address in ipaddress.ip_network('100.64.0.0/10')


def _int(value):
    return value if type(value) is int and value >= 0 else 0


def rows(database):
    """One dict per model answer: when, session, model, local, prompt, completion, seconds (None when not kept)."""
    path = Path(database)
    if not path.is_file():
        return []
    connection = sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=5)
    try:
        query = ("SELECT e.created_at, e.session_id, e.payload, s.profile FROM v2_events e JOIN v2_sessions s ON s.id = e.session_id "
                 "WHERE e.kind = 'assistant' ORDER BY e.seq")
        out = []
        for created, session, payload, profile in connection.execute(query):
            try:
                data, settings = json.loads(payload), json.loads(profile)
            except (TypeError, ValueError):
                continue
            usage = data.get('usage') if isinstance(data, dict) else None
            usage = usage if isinstance(usage, dict) else {}
            seconds = data.get('seconds') if isinstance(data, dict) else None
            out.append({'at': created, 'session': session, 'model': str(settings.get('model') or '?')[:80],
                        'local': is_local(settings.get('base_url')), 'prompt': _int(usage.get('prompt_tokens')),
                        'completion': _int(usage.get('completion_tokens')),
                        'seconds': float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0 else None})
        return out
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def settings(state):
    try:
        value = json.loads((Path(state) / SETTINGS).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state, value):
    target = Path(state) / SETTINGS
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, target)


def default_watts():
    if platform.system() == 'Darwin' and platform.machine() in ('arm64', 'aarch64'):
        return 35
    return 250


def tokens(count):
    if count >= 1_000_000:
        return ('%.2f' % (count / 1_000_000)).rstrip('0').rstrip('.') + ' млн'
    if count >= 10_000:
        return '%dk' % round(count / 1000)
    if count >= 1000:
        return ('%.1f' % (count / 1000)).rstrip('0').rstrip('.') + 'k'
    return str(count)


def plural(count, one, few, many):
    tail = count % 100
    if 11 <= tail <= 14:
        return many
    return one if count % 10 == 1 else (few if 2 <= count % 10 <= 4 else many)


def energy(kwh):
    if kwh >= 0.1:
        return '%.2f кВт·ч' % kwh
    return ('%.1f Вт·ч' % (kwh * 1000)) if kwh >= 0.001 else ('%.2f Вт·ч' % (kwh * 1000))


def money(value, currency):
    return (('< 0.01' if 0 < value < 0.01 else '%.2f' % value) + ' ' + currency).strip()


def duration(seconds):
    if seconds >= 3600:
        return '%.1f ч' % (seconds / 3600)
    if seconds >= 60:
        return '%d мин' % round(seconds / 60)
    return '%d с' % round(seconds)


def _when(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _sum(items):
    return (len(items), sum(r['prompt'] for r in items), sum(r['completion'] for r in items))


def electricity(items, watts):
    """(kWh, seconds measured, seconds estimated) for local answers; untimed ones at the speed of the timed ones."""
    timed = [r for r in items if r['seconds'] is not None]
    measured = sum(r['seconds'] for r in timed)
    produced = sum(r['completion'] for r in timed)
    speed = produced / measured if measured > 0 and produced > 0 else None       # tokens a second, as measured
    untimed = [r for r in items if r['seconds'] is None]
    estimated = sum(r['completion'] for r in untimed) / speed if speed else 0.0
    return (measured + estimated) * watts / 3_600_000, measured, estimated


def report(all_rows, session_id, conf, now=None):
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone()
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    periods = [('Эта сессия', [r for r in all_rows if r['session'] == session_id] if session_id else []),
               ('Сегодня', [r for r in all_rows if (_when(r['at']) or now) >= midnight]),
               ('7 дней', [r for r in all_rows if (_when(r['at']) or now) >= now - timedelta(days=7)]),
               ('30 дней', [r for r in all_rows if (_when(r['at']) or now) >= now - timedelta(days=30)]),
               ('Всё время', all_rows)]
    lines = ['Статистика токенов · ответов модели, токенов на входе (контекст) и на выходе (ответ)']
    groups = []                         # equal periods share one line: «Сегодня · 7 дней · 30 дней», not three copies
    for name, items in periods:
        if not items and name == 'Эта сессия':
            continue
        total = _sum(items)
        if groups and groups[-1][1] == total:
            groups[-1][0].append(name)
        else:
            groups.append(([name], total))
    labels = [' · '.join(names) for names, _ in groups]
    width = max([len(label) for label in labels if len(label) <= 16] + [10])
    for label, (_, (count, prompt, completion)) in zip(labels, groups):
        numbers = '%s %s · вход %s · выход %s' % (str(count).rjust(5), plural(count, 'ответ  ', 'ответа ', 'ответов'),
                                                 tokens(prompt).rjust(7), tokens(completion).rjust(7))
        if len(label) > width:              # several equal periods: their names on a line, the numbers under them
            lines += ['  ' + label + ':', '    ' + ' '.join(numbers.split())]
        else:
            lines.append('  %s  %s' % (label.ljust(width), numbers))
    month = periods[3][1]
    if month:
        by_model = {}
        for r in month:
            entry = by_model.setdefault((r['model'], r['local']), [0, 0, 0])
            entry[0] += 1; entry[1] += r['prompt']; entry[2] += r['completion']
        lines += ['', 'По моделям за 30 дней:']
        for (model, local), (count, prompt, completion) in sorted(by_model.items(), key=lambda kv: -(kv[1][1] + kv[1][2]))[:8]:
            lines.append('  %s%s — %d %s · вход %s · выход %s' % (model, ' (на этом компьютере)' if local else '', count,
                                                            plural(count, 'ответ', 'ответа', 'ответов'), tokens(prompt), tokens(completion)))
    watts = conf.get('watts') if isinstance(conf.get('watts'), (int, float)) else None
    guess = watts is None
    watts = watts or default_watts()
    price, currency = conf.get('price'), str(conf.get('currency') or '')
    lines += ['', 'Электричество (только модели на этом компьютере; облачные считает их владелец):']
    any_local = False
    energy_rows = []
    for name, items in periods:
        local = [r for r in items if r['local']]
        if not local:
            continue
        any_local = True
        value = electricity(local, watts)
        if energy_rows and energy_rows[-1][1] == value:
            energy_rows[-1][0].append(name)      # the same as the shorter period above: one line says it
        else:
            energy_rows.append(([name], value))
    for names, (kwh, measured, estimated) in energy_rows:
        cost = ' ≈ ' + money(kwh * price, currency) if isinstance(price, (int, float)) else ''
        note = ' (часть по оценке скорости)' if estimated else ''
        label = ' · '.join(names)
        text = '%s%s · генерация %s%s' % (energy(kwh), cost, duration(measured + estimated), note)
        lines += ['  ' + label + ':', '    ' + text] if len(label) > width else ['  %s  %s' % (label.ljust(width), text)]
    if not any_local:
        lines.append('  локальных ответов пока не было.')
    lines.append('  Мощность: %d Вт%s · цена: %s' % (watts, ' — примерная, уточните: /statistic watts N' if guess else '',
                                                    ('%s %s за кВт·ч' % (price, currency)).strip() if isinstance(price, (int, float)) else 'не задана — /statistic price 0.29 ₾'))
    lines.append('  Время запросов записывается с R4.3.2; раньше — оценка по скорости. Токены — как их сообщила модель.')
    try:
        from . import plugins              # a plugin (e.g. the truth-meter) may add its own section here
        for section in plugins.statistic_extra(all_rows, session_id, conf):
            lines += ['', section]
    except Exception:                      # noqa: BLE001 - a plugin never breaks /statistic
        pass
    return '\n'.join(lines)


def _number(text):
    try:
        value = float(text.replace(',', '.'))
    except ValueError:
        return None
    return value if value >= 0 else None


def command(tui, arguments=''):
    store = getattr(getattr(tui, 'agent', None), 'store', None)
    state = Path(store.path).parent if store is not None and getattr(store, 'path', None) else None
    if state is None and getattr(getattr(tui, 'args', None), 'state_dir', None):
        state = Path(tui.args.state_dir)
    if state is None:
        tui.notice('Статистика недоступна: не найдена папка сессий. Подключите модель (/models) и повторите.')
        return True
    words = (arguments or '').split()
    conf = settings(state)
    if words[:1] == ['watts']:
        value = _number(words[1]) if len(words) > 1 else None
        if value is None or not 1 <= value <= 5000:
            tui.notice('Мощность под нагрузкой в ваттах, например: /statistic watts 180 (Mac на M-чипе — 25–60, ПК с видеокартой — 150–450).')
            return True
        conf['watts'] = value
        _save(state, conf)
        tui.notice('Мощность для расчёта электричества: %g Вт.' % value)
        return True
    if words[:1] == ['price']:
        value = _number(words[1]) if len(words) > 1 else None
        if value is None:
            tui.notice('Цена 1 кВт·ч, например: /statistic price 0.29 ₾')
            return True
        conf['price'] = value
        conf['currency'] = ' '.join(words[2:])[:8]
        _save(state, conf)
        tui.notice('Цена: %g %s за кВт·ч.' % (value, conf['currency']))
        return True
    if words[:1] == ['reset']:
        _save(state, {})
        tui.notice('Мощность и цена забыты: снова примерная мощность, без цены.')
        return True
    if words:
        tui.notice('/statistic · /statistic watts N · /statistic price X ₾ · /statistic reset')
        return True
    tui.notice(report(rows(state / 'sessions.sqlite3'), getattr(tui, 'session_id', None), conf))
    return True
