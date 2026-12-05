"""The office workflow as lanes for the person: role, lane name and state of every executor of the current turn.

Display only, built from the coordinator's lifecycle receipts (ultra.py). It never decides anything: a lane that
says «патч проверен» means a verifier executor reported PASS on that exact patch, not that the result is correct.
"""
import re
import time

from .terminal_ui import clean

ROLE_LABELS = {'explore': 'Разведка', 'implement': 'Реализация', 'verify': 'Проверка'}
_ENDED = {'failed': 'сбой', 'cancelled': 'остановлено', 'limited': 'лимит шагов', 'interrupted': 'прервано'}
_ID = re.compile('[0-9a-f]{32}')


def _name(text, limit=40):
    text = ' '.join(clean(str(text or '')).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


class LaneBoard:
    def __init__(self):
        self.turn = None
        self.lanes = {}          # session_id -> {'role', 'lane', 'state', 'tone', 'printed'}

    def begin(self, turn):
        if turn != self.turn:
            self.turn, self.lanes = turn, {}

    def observe(self, kind, payload):
        """Lines («Разведка · src/api — готово») for lanes whose state the person should see now."""
        ident = payload.get('session_id')
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            return []
        if kind == 'ultra.child_created':
            if len(self.lanes) >= 64:
                return []
            role = payload.get('role') if payload.get('role') in ROLE_LABELS else 'implement'
            lane = payload.get('lane') or ''
            if not lane and role == 'verify' and payload.get('review') in self.lanes:
                lane = self.lanes[payload['review']]['lane']
            self.lanes[ident] = {'role': role, 'lane': _name(lane or payload.get('goal', ''), 40 if lane else 32),
                                 'state': 'в работе', 'tone': 'run', 'printed': None, 'started': time.monotonic(),
                                 'number': len(self.lanes) + 1}
            return []
        row = self.lanes.get(ident)
        changed = []
        if kind == 'ultra.child_result' and row is not None:
            status = payload.get('status')
            if status == 'completed':
                if row['role'] == 'verify':
                    verdict = payload.get('verdict')
                    row['state'], row['tone'] = {'pass': ('пройдено', 'ok'), 'fail': ('не пройдено', 'fail')}.get(
                        verdict, ('без вердикта', 'warn'))
                    target = self.lanes.get(payload.get('review'))
                    if target is not None and verdict in ('pass', 'fail') and target['tone'] != 'done':
                        target['state'], target['tone'] = (('патч проверен', 'ok') if verdict == 'pass' else
                                                           ('проверка не пройдена', 'fail'))
                        changed.append(payload['review'])
                else:
                    row['state'], row['tone'] = ('готово', 'ok') if row['role'] == 'explore' else ('патч готов', 'ok')
            else:
                row['state'], row['tone'] = _ENDED.get(status, 'исход неизвестен'), 'fail'
            changed.insert(0, ident)
        elif kind == 'ultra.child_inspected' and row is not None and row['role'] == 'implement' and row['tone'] == 'ok' \
                and row['state'] == 'патч готов':
            row['state'] = 'патч просмотрен'
        elif kind == 'ultra.integration_intent' and row is not None:
            row['state'], row['tone'] = 'применяется', 'run'
        elif kind == 'ultra.integration_complete' and row is not None:
            row['state'], row['tone'] = 'применено', 'done'
            changed.append(ident)
        for key in changed:
            lane = self.lanes[key]
            if lane['tone'] != 'run' and 'ended' not in lane:
                lane['ended'] = time.monotonic()
        lines = []
        for key in changed:
            lane = self.lanes[key]
            if lane['printed'] != lane['state']:
                lane['printed'] = lane['state']
                lines.append(self.line(lane))
        return lines

    @staticmethod
    def line(lane):
        return ROLE_LABELS[lane['role']] + (' · ' + lane['lane'] if lane['lane'] else '') + ' — ' + lane['state']

    def rows(self):
        """(tone, line) for the work panel: 'run', 'ok', 'done', 'warn' or 'fail'."""
        return [(lane['tone'], self.line(lane)) for lane in self.lanes.values()]

    def summary(self):
        if not self.lanes:
            return ''
        counts = {}
        for lane in self.lanes.values():
            counts[lane['role']] = counts.get(lane['role'], 0) + 1
        parts = [ROLE_LABELS[role] + ' ' + str(counts[role]) for role in ROLE_LABELS if role in counts]
        running = sum(lane['tone'] == 'run' for lane in self.lanes.values())
        return ' · '.join(parts) + (' — в работе ' + str(running) if running else ' — все линии завершены')


def lane_event(tui, kind, payload):
    """TUI hook (runs on the interface loop): lanes into the work panel, the banner and, after each of the main
    agent's tool steps, into the dialogue."""
    board = tui.__dict__.setdefault('_lanes', LaneBoard())
    if kind == 'ultra.auto_route':
        # unicore started the executors itself (ultra_router.py): say why, in the band and in the dialogue.
        from .ultra_router import announce_line
        line = announce_line(payload)
        announce = getattr(tui, 'announce', None)
        try:
            if callable(announce):
                announce('office', 'WORKFLOW', line, log=False)
        except Exception:  # noqa: BLE001 - decoration; the dialogue line below still says it
            pass
        tui.state.append(('\n' if not tui.state.transcript.endswith('\n') else '') + '  Workflow · ' + line +
                         ' · /ultra auto off — выключить\n')
        tui._refresh_transcript()
        return
    if kind.startswith('ultra.'):
        if kind == 'ultra.child_created':
            board.begin(getattr(tui, '_turn_started', None))
        started = kind == 'ultra.child_created' and not board.lanes
        before = board.summary()
        lines = board.observe(kind, payload)
        board.__dict__.setdefault('pending', []).extend(lines)
        summary = board.summary()
        if summary and summary != before and not tui.state.busy:     # while working, the table under the input says it
            announce = getattr(tui, 'announce', None)
            if callable(announce):
                try:
                    announce('office', 'WORKFLOW', summary)
                except Exception:  # noqa: BLE001 - the banner is decoration; the lanes stay in the work panel
                    pass
            elif started:
                board.header = True       # no banner here: a heading over the first lane lines instead
    elif kind == 'tool_result' and not payload.get('session_id') and board.__dict__.get('pending'):
        text = ''.join('  ◆ ' + line + '\n' for line in board.pending)
        if board.__dict__.pop('header', False):
            text = '  Workflow · линии исполнителей:\n' + text
        board.pending = []
        tui.state.append(('\n' if not tui.state.transcript.endswith('\n') else '') + text)
        tui._refresh_transcript()


ICONS = {'run': '◐', 'ok': '✓', 'done': '✓', 'warn': '?', 'fail': '✗'}


def lane_rows(tui):
    """The office as a small table under the input: a progress line, then № · role · task · state · time."""
    board = tui.__dict__.get('_lanes')
    if board is None or not board.lanes or board.turn != getattr(tui, '_turn_started', None):
        return []
    style = {'run': 'class:work.live', 'fail': 'class:work.fail'}
    lanes = list(board.lanes.values())
    finished = sum(lane['tone'] in ('ok', 'done') for lane in lanes)
    checked = sum(lane['state'] in ('патч проверен', 'применено') for lane in lanes if lane['role'] == 'implement')
    width = 24
    filled = round(width * finished / max(1, len(lanes)))
    rows = [('class:work.header', 'WORKFLOW  ' + '█' * filled + '░' * (width - filled) + '  готово %d из %d · проверено %d'
             % (finished, len(lanes), checked))]
    now = time.monotonic()
    for lane in lanes[-6:]:
        seconds = int((lane.get('ended') or now) - lane.get('started', now))
        text = '%s %-2d %-11s %-34s %-22s %4d с' % (ICONS.get(lane['tone'], '·'), lane.get('number', 0), ROLE_LABELS[lane['role']],
                                                  _name(lane['lane'] or '—', 34), lane['state'], seconds)
        rows.append((style.get(lane['tone'], 'class:work.done'), text))
    return rows


MODE_CONFIRM = {'single': 'Режим: один агент — всё делает одна модель.',
                'multi': 'Режим: Workflow — задачу делят исполнители, вы проверяете их правки.',
                'auto': 'Режим: авто — агент сам выбирает, звать ли исполнителей.'}


def mode_changed(tui, quiet=False):
    """After the person changes the mode: a banner when ultra is now on (banner_ui.py, when present),
    otherwise one line saying which mode is on now — before, /mode single answered nothing at all."""
    if not getattr(getattr(tui, 'modes', None), 'ultra', False):
        if not quiet:
            modes = getattr(tui, 'modes', None)
            auto = getattr(getattr(modes, 'policy', None), 'selection', None) == 'auto'
            mode = 'auto' if auto else str(getattr(modes, 'mode', '') or '')
            text = MODE_CONFIRM.get(mode)
            if text:
                try:
                    tui.notice(text)
                except Exception:  # noqa: BLE001 - decoration only
                    pass
        return
    announce = getattr(tui, 'announce', None)
    text = 'Агент сам решает, когда звать исполнителей · /mode single — выключить'
    try:
        announce('ultra', 'PRO', text) if callable(announce) else tui.notice('Pro: ' + text)
    except Exception:  # noqa: BLE001 - decoration only
        pass
