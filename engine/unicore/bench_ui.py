"""The full-screen side of the benchmark (bench.py) and of measured learning (self_measure.py).

/bench [tasks]   run the suite (or 'id1,id2' / a kind) in a background thread; a progress line in the footer, the
                 Russian table in the dialogue at the end, with Δ against the previous run
/bench last      the last saved result      /bench list   the tasks      /bench stop   stop after the current step
/self verify     measure the newest rule / skill change now (with and without it), keep or roll back

Both use the session's model profile and provider (terminal.bench_setup, set by cli.py for plain local sessions);
every task runs in a throwaway copy, never in the person's project.
"""
import threading

NOT_HERE = 'Бенчмарк доступен в обычной локальной сессии (не в Office и не в управляемой копии).'


def _setup(tui):
    return getattr(getattr(tui, 'terminal', None), 'bench_setup', None)


def _running(tui):
    job = tui.__dict__.get('_bench_job')
    return job is not None and job['thread'].is_alive()


def _progress(tui, text):
    def show():
        if hasattr(tui, '_toast'):
            tui._toast(text, 900)
    tui._dispatch(show)


def _start(tui, name, work):
    """Run work(cancel) in a daemon thread; at most one bench job at a time."""
    if _running(tui):
        tui.notice('Бенчмарк уже идёт: ' + tui._bench_job['name'] + '. /bench stop — остановить.')
        return False
    cancel = threading.Event()
    thread = threading.Thread(target=work, args=(cancel,), name='unicore-bench', daemon=True)
    tui._bench_job = {'name': name, 'cancel': cancel, 'thread': thread}
    thread.start()
    return True


def _finish(tui, text):
    def done():
        if hasattr(tui, '_toast'):
            tui._toast('Бенчмарк · готово', 3)
        if not getattr(getattr(tui, 'state', None), 'closing', False):
            tui.notice(text)
    tui._dispatch(done)


def command(tui, arguments):
    from . import bench
    setup = _setup(tui)
    argument = ' '.join(str(arguments).split())
    if argument == 'list':
        tui.notice(bench.list_text())
        return True
    if setup is None:
        tui.notice(NOT_HERE)
        return False
    if argument == 'last':
        tui.notice(bench.last_text(setup['state_dir']))
        return True
    if argument == 'stop':
        job = tui.__dict__.get('_bench_job')
        if not _running(tui):
            tui.notice('Бенчмарк сейчас не идёт.')
            return False
        job['cancel'].set()
        tui.notice('Бенчмарк · останавливаю после текущего шага; готовые задачи сохранятся.')
        return True
    try:
        tasks = bench.select_tasks(argument or None, bench.DEFAULT_SUITE)
    except ValueError as exc:
        tui.notice(str(exc))
        return False
    profile = setup['profile']

    def work(cancel):
        import time
        started = time.time()

        def progress(done, total, task, row):
            if row is None:
                _progress(tui, 'Бенчмарк · ' + str(done + 1) + '/' + str(total) + ' · ' + task.id + ' …')
            elif row.get('tps'):
                _progress(tui, 'Бенчмарк · ' + str(done + 1) + '/' + str(total) + ' · ' + task.id + ' '
                          + ('✓' if row['passed'] else '✗') + ' · ' + bench._tps(row['tps'], row.get('tps_estimated')) + ' ток/с')
        try:
            rows = bench.run_suite(tasks, profile=profile, provider_factory=setup['provider_factory'],
                                   semaphore=setup.get('semaphore'), learned_from=setup['state_dir'],
                                   cancel=cancel, progress=progress)
            if not rows:
                _finish(tui, 'Бенчмарк остановлен до первой задачи; ничего не сохранено.')
                return
            record = bench.make_record(rows, profile=profile, started=started, repeat=1, use_memory=True,
                                       cancelled=cancel.is_set(), suite='' if argument else bench.DEFAULT_SUITE)
            previous = bench.previous_comparable(setup['state_dir'], record)
            path = bench.save_run(setup['state_dir'], record)
            _finish(tui, bench.table(record, previous) + '\nФайл: ' + str(path))
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the interface
            _finish(tui, 'Бенчмарк: сбой ' + type(exc).__name__ + ': ' + ' '.join(str(exc).split())[:160])
    if _start(tui, 'бенчмарк ' + (argument or 'все задачи'), work):
        tui.notice('Бенчмарк · ' + bench.tasks_word(len(tasks)) + ' во временных копиях (ваш проект не затрагивается); '
                   'прогресс внизу, итог — таблицей здесь. /bench stop — остановить.')
        return True
    return False


def verify(tui):
    """/self verify: bench the newest rule / skill change with and without it; keep or roll back."""
    from . import self_measure
    setup = _setup(tui)
    memory = getattr(getattr(tui, 'terminal', None), 'memory', None)
    if setup is None or memory is None:
        tui.notice('Проверка самообучения недоступна в этом запуске (нужны память и обычная локальная сессия).')
        return False
    state_dir = setup['state_dir']
    target = self_measure.verify_target(state_dir, memory)
    if target is None:
        tui.notice('Проверять нечего: с последнего бэкапа правила и скиллы агента не менялись. /self backups — список.')
        return False

    def work(cancel):
        def progress(phase, done, total, task, row):
            if row is None:
                _progress(tui, 'Проверка самообучения · ' + phase + ' · ' + str(done + 1) + '/' + str(total) + ' · ' + task.id)
        try:
            row = self_measure.measure(state_dir, target, profile=setup['profile'],
                                       provider_factory=setup['provider_factory'], semaphore=setup.get('semaphore'),
                                       cancel=cancel, progress=progress, memory=memory)
        except Exception as exc:  # noqa: BLE001
            _finish(tui, 'Проверка самообучения: сбой ' + type(exc).__name__ + ': ' + ' '.join(str(exc).split())[:160])
            return
        if row['decision'] == 'cancelled':
            self_measure.add_pending(state_dir, target)
            _finish(tui, 'Проверка самообучения остановлена; изменение осталось и ждёт проверки (/self verify).')
            return
        self_measure.drop_pending(state_dir, target)
        if not row.get('line'):
            _finish(tui, 'Проверять нечего: изменение уже совпадает с бэкапом.')
            return

        def done():
            from .self_review import announce_learning
            if hasattr(tui, '_toast'):
                tui._toast('Проверка самообучения · готово', 3)
            shown = announce_learning(tui, row['line'])
            details = ('Самообучение · ' + row['line'] + '\nЗадачи: ' + ', '.join(row.get('tasks') or [])
                       + ('\nНе прошли с изменением: ' + ', '.join(row['failed_with']) if row.get('failed_with') else '')
                       + ('\nПричина отката: ' + row['reason'] + ' · вернуть: /self rollback ' + str(row.get('way_back') or '')
                          if row['decision'] == 'rolled_back' else ''))
            if not shown or row['decision'] == 'rolled_back' or row.get('failed_with'):
                tui.notice(details)
        tui._dispatch(done)
    if _start(tui, 'проверка самообучения', work):
        tui.notice('Проверка самообучения · изменение после бэкапа ' + target + ': задачи бенчмарка без него и с ним; '
                   'прогресс внизу.')
        return True
    return False
