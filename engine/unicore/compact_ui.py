"""/compact and the visible side of context compaction (TUI and plain terminal).

The banner itself belongs to the interface (``announce(kind, title, detail)``, banner_ui.py); without it a
transcript notice is shown. A one-line entry always stays in the transcript.
"""
from datetime import datetime, timezone
import threading
import time

from .attempts import RecoveryRequired
from .compact_settings import CompactSettingError, SOURCES
from .context_summary import FAILED_EVENT, FAILURE_TEXT, SUMMARY_EVENT, messages_word

USAGE = ('/compact now [что сохранить подробно] — сжать сейчас · /autocompact 90% | off — порог автосжатия '
         '(50–95% окна; то же /compact at 90) · /compact keep 2 — сколько последних запросов оставлять целиком')
STEP = 'сжимаю историю…'
_NOTHING = 'Сжимать нечего: последние {keep} {word} остаются целиком, а более ранней истории нет или она уже в сводке.'


def _percent_line(payload):
    before, after = payload.get('before_percent'), payload.get('after_percent')
    head = '{}% → {}%'.format(before, after) if type(before) is int and type(after) is int else 'готово'
    return head + ' · ' + messages_word(int(payload.get('messages') or 0)) + ' в сводке'


def _when(created_at):
    try:
        moment = datetime.fromisoformat(created_at).astimezone()
    except (TypeError, ValueError):
        return ''
    now = datetime.now(timezone.utc).astimezone()
    return moment.strftime('%H:%M' if moment.date() == now.date() else '%d.%m %H:%M')


def summary_line(payload):
    trigger = 'вручную' if payload.get('trigger') == 'manual' else 'авто'
    unknown = payload.get('unknown_actions') or 0
    extra = ' · {} с неизвестным исходом сохранены дословно'.format(unknown) if unknown else ''
    return 'Сжатие истории (' + trigger + '): ' + _percent_line(payload) + extra + '. Полная история сохранена; /compact — настройки.'


def failure_line(payload):
    reason = FAILURE_TEXT.get(payload.get('reason'), 'ошибка')
    return ('Сводка истории не получена: ' + reason + '. Применено обычное сокращение старых результатов '
            'инструментов; полная история сохранена.')


def _finish_step(tui, ok, line):
    """Close the live 'сжимаю историю…' row of the work panel with its outcome."""
    for step in reversed(getattr(tui, '_steps', None) or []):
        if step.get('line') == STEP and step.get('state') == 'run':
            step['state'], step['line'] = ('ok' if ok else 'fail'), line
            break


def compact_event(tui, kind, payload):
    """TUI: called on the interface thread for context.* events."""
    if kind == 'context.compacting':
        tui._compacting_since = time.monotonic()
        starter = getattr(tui, '_step_started', None)
        if callable(starter):
            starter(STEP)            # the work panel shows «◐ сжимаю историю… · N с» while the summary call runs
        tui.app.invalidate()
    elif kind == SUMMARY_EVENT:
        tui._compacting_since = None
        _finish_step(tui, True, 'история сжата: ' + _percent_line(payload))
        announce = getattr(tui, 'announce', None)
        if callable(announce):
            try:
                announce('compact', 'СЖАТИЕ', 'история сжата: ' + _percent_line(payload), log=False)   # the ▸ line below is the record
            except Exception:  # noqa: BLE001 - the transcript line below still records it
                pass
        tui.notice('  ▸ ' + summary_line(payload))
    elif kind == FAILED_EVENT:
        tui._compacting_since = None
        _finish_step(tui, False, 'сводка не получена: ' + FAILURE_TEXT.get(payload.get('reason'), 'ошибка'))
        if payload.get('trigger') != 'manual':      # the manual command reports its own outcome
            tui.notice('  ▸ ' + failure_line(payload))


def plain_event_line(kind, payload):
    if kind == SUMMARY_EVENT:
        return summary_line(payload)
    if kind == FAILED_EVENT and payload.get('trigger') != 'manual':
        return failure_line(payload)
    if kind == 'context.compacting':
        return 'Сжимаю историю…'
    return None


def status_text(agent):
    compactor = getattr(agent, 'compaction', None) if agent is not None else None
    if compactor is None:
        return 'Сжатие истории недоступно для этого исполнителя (Office-исполнители и служебные сессии сжимаются только детерминированно).'
    settings = compactor.settings
    lines = ['Сжатие истории',
             'Порог автосжатия: ' + settings.describe_threshold() + ' (' + SOURCES.get(settings.source, settings.source) + ')'
             + ' · последние ' + str(settings.keep_turns) + ' ' + _turns(settings.keep_turns) + ' остаются целиком']
    from .context_meter import reading, sentence
    lines.append('Сейчас: ' + sentence(reading(agent)) + '.')
    try:
        summary, failure = compactor.last_events(agent.store, agent.session_id)
    except Exception:  # noqa: BLE001
        summary = failure = None
    if summary is not None:
        payload = summary['payload']
        lines.append('Последнее сжатие: ' + _when(summary['created_at']) + ' · ' +
                     ('вручную' if payload.get('trigger') == 'manual' else 'авто') + ' · ' + _percent_line(payload))
    else:
        lines.append('Последнее сжатие: ещё не было в этой сессии.')
    if failure is not None:
        lines.append('Последняя неудача: ' + _when(failure['created_at']) + ' · ' +
                     FAILURE_TEXT.get(failure['payload'].get('reason'), 'ошибка'))
    lines.append('Исходная история не меняется: сводка заменяет старые сообщения только в запросе к модели.')
    lines.append(USAGE)
    return '\n'.join(lines)


def _turns(number):
    from .context_summary import plural
    return plural(number, 'запрос', 'запроса', 'запросов')


def autocompact_arguments(arguments):
    """/autocompact 90% | 90 | off | (nothing) -> the /compact arguments that do the same."""
    text = ' '.join(str(arguments or '').split())
    return 'status' if text in ('', 'status') else 'at ' + text


def parse(arguments):
    """('status'|'at'|'keep'|'now', value)."""
    text = ' '.join(str(arguments or '').split())
    if text in ('', 'status'):
        return 'status', None
    head, _, rest = text.partition(' ')
    if head in ('at', 'auto'):
        return 'at', rest
    if head == 'keep' and rest.isdigit():
        return 'keep', rest
    if head == 'now':
        return 'now', rest
    return 'now', text          # any other text is the focus hint of a manual compaction


def apply_setting(agent, action, value):
    compactor = getattr(agent, 'compaction', None)
    if compactor is None:
        raise CompactSettingError(status_text(agent))
    if action == 'at':
        compactor.settings.set_threshold(value)
        return ('Порог автосжатия: ' + compactor.settings.describe_threshold() + '. Сохранено для следующих сессий; '
                'отметка на шкале контекста вверху.')
    compactor.settings.set_keep(value)
    return 'Целиком остаются последние ' + str(compactor.settings.keep_turns) + ' ' + _turns(compactor.settings.keep_turns) + '. Сохранено.'


def result_text(result, agent):
    if result.get('ok'):
        return None          # the summary event already showed the banner and the transcript line
    reason = result.get('reason')
    if reason == 'nothing':
        keep = result.get('keep', 2)
        return _NOTHING.format(keep=keep, word=_turns(keep))
    if reason == 'unavailable':
        return status_text(agent)
    return 'Сжатие не выполнено: ' + FAILURE_TEXT.get(reason, str(reason)) + '. История не изменена.'


def compact_command(tui, arguments):
    """TUI /compact. Settings apply at once; a manual compaction runs between tasks in a worker thread."""
    agent = tui.agent
    action, value = parse(arguments)
    if action == 'status':
        tui.notice(status_text(agent)); return True
    if action in ('at', 'keep'):
        try:
            tui.notice(apply_setting(agent, action, value))
        except (CompactSettingError, OSError) as exc:
            tui.notice('Настройка не изменена. ' + str(exc)); return False
        return True
    if getattr(agent, 'compaction', None) is None:
        tui.notice(status_text(agent)); return False
    if tui.state.busy or tui.pending is not None or tui.state.closing:
        tui.notice('Сжать вручную можно между задачами. Ввод сохранён.'); return False
    tui.terminal.cancel_event.clear()
    tui.state.busy, tui.state.streamed = True, False
    tui._turn_started = tui._compacting_since = time.monotonic()
    tui._activity_tool = ''
    tui._steps, tui._step_count, tui._writing = [], 0, False

    def work():
        try:
            outcome = agent.compact_now(value)
            text = result_text(outcome, agent)
        except KeyboardInterrupt:
            text = 'Сжатие остановлено. История не изменена.'
        except RecoveryRequired:
            text = 'Сжатие не выполнено: сначала разберите незавершённое действие в /recover. История не изменена.'
        except Exception as exc:  # noqa: BLE001 - shown to the person; nothing was changed
            text = 'Сжатие не выполнено: ' + (str(exc) or type(exc).__name__)

        def done():
            tui.state.busy = False
            tui._compacting_since = None
            if text:
                tui.notice(text)
            if tui.state.closing:
                tui.exit_with_draft(result=0)
            else:
                tui.app.invalidate()
        tui._dispatch(done)
    tui.worker = threading.Thread(target=work, name='unicore-compact', daemon=False)
    tui.worker.start()
    tui.app.invalidate()
    return True


def plain_compact(agent, arguments):
    """Plain terminal /compact: synchronous."""
    action, value = parse(arguments)
    if action == 'status':
        return status_text(agent)
    if action in ('at', 'keep'):
        try:
            return apply_setting(agent, action, value)
        except (CompactSettingError, OSError) as exc:
            return 'Настройка не изменена. ' + str(exc)
    if getattr(agent, 'compaction', None) is None:
        return status_text(agent)
    try:
        return result_text(agent.compact_now(value), agent) or ''
    except KeyboardInterrupt:
        return 'Сжатие остановлено. История не изменена.'
    except RecoveryRequired:
        return 'Сжатие не выполнено: сначала разберите незавершённое действие в /recover. История не изменена.'
    except Exception as exc:  # noqa: BLE001
        return 'Сжатие не выполнено: ' + (str(exc) or type(exc).__name__)
