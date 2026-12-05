"""Explicit experimental Claude entry. Never a live-model provider or fallback."""
import json
import queue
import threading
import time
from pathlib import Path

CHECK_SCOPE = 'synthetic_combined_check'

LIVE_NOTICE = ('Экспериментальная интеграция Claude. Live отключён. '
               'Сторонний продукт с Agent SDK и входом claude.ai требует предварительного разрешения Anthropic. '
               'Такое разрешение не подтверждено. Авторизация подписки не проверена. '
               'Автоматической замены подписки на платный API нет.')
LOGIN_PLAN = (
    'Штатный вход этот интерфейс не запускает. Live недоступен.\n'
    '1. Для предложения входа claude.ai и лимитов подписки в стороннем продукте с Agent SDK нужно предварительное разрешение Anthropic. Оно не подтверждено.\n'
    '2. Исправление сети и успешный native auth-status сами по себе не разрешают такую интеграцию и не открывают live.\n'
    '3. Не переносить токены, cookies, Keychain или чужие профили. Автоматической подмены подписки платным API нет.\n'
    '4. Отдельный запуск неизменённого официального Claude Code рассматривается независимо: по применимым условиям, без ограничения встроенных способов авторизации. Это не SDK-оркестрация.\n'
    '5. Коммерческие условия и допустимый способ интеграции требуют отдельного согласования; этот интерфейс не принимает соглашения и не запускает вход.\n'
    'Официальные условия: https://code.claude.com/docs/en/legal-and-compliance\n'
    'Agent SDK: https://code.claude.com/docs/en/agent-sdk/overview'
)


class CleanupUncertain(RuntimeError):
    pass


def backend_class():
    from .project_tools.production_runtime.backend import CombinedOfflineSession
    return CombinedOfflineSession


def local_status(private_parent, *, runtime=None):
    try:
        result = backend_class()(Path(private_parent), **({'runtime': runtime} if runtime is not None else {})).status()
        availability = result.get('availability') if type(result) is dict else None
        if availability not in ('configured_unverified', 'unavailable'):
            availability = 'unavailable'
    except (ImportError, OSError, ValueError, RuntimeError):
        availability = 'unavailable'
    # Never display backend raw auth/status/error values.
    return dict(availability=availability, experimental=True, live_enabled=False,
                auth_checked=False, scope=CHECK_SCOPE)


def preparation_class():
    from .project_tools.production_runtime.backend import RuntimePreparation
    return RuntimePreparation


def preparation_status(private_parent, *, runtime=None):
    reasons = ('runtime_not_installed',)
    try:
        value = preparation_class()(Path(private_parent), **({'runtime': runtime} if runtime is not None else {})).status()
        if (type(value) is dict and value.get('state') == 'blocked' and
                value.get('scope') == 'production_preparation' and
                value.get('live_enabled') is False and
                value.get('auth_method_verified') is False and
                value.get('subscription_entitlement_verified') is False):
            readiness = value.get('readiness')
            raw = readiness.get('reasons') if type(readiness) is dict else None
            if (type(readiness) is dict and readiness.get('ready') is False and type(raw) is list and
                    0 < len(raw) <= 16 and all(type(x) is str for x in raw)):
                known = {'public_connector_unverified', 'immutable_settings_unverified',
                         'official_login_unverified', 'subscription_unverified', 'helper_policy_unverified',
                         'integration_unverified', 'runtime_not_installed'}
                reasons = tuple(x if x in known else 'integration_unverified' for x in raw)
            else:
                reasons = ('integration_unverified',)
        else:
            reasons = ('integration_unverified',)
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError):
        pass
    return {'state': 'blocked', 'scope': 'production_preparation',
            'live_enabled': False, 'auth_method_verified': False,
            'subscription_entitlement_verified': False,
            'permission_mode': {'requested': 'default', 'observed': None},
            'readiness': {'ready': False, 'reasons': list(reasons)}}


def status_text(private_parent, *, runtime=None):
    value = local_status(private_parent, runtime=runtime)
    availability = {'configured_unverified': 'настроен локально, доступность не проверена',
                    'unavailable': 'недоступен'}[value['availability']]
    preparation = preparation_status(private_parent, runtime=runtime)
    labels = {'public_connector_unverified': 'публичное сетевое подключение',
              'immutable_settings_unverified': 'неизменяемая политика настроек',
              'helper_policy_unverified': 'ограничения hooks и помощников авторизации',
              'official_login_unverified': 'штатный вход',
              'subscription_unverified': 'подписка и лимиты',
              'integration_unverified': 'сквозная production-приёмка',
              'runtime_not_installed': 'проверенный runtime не установлен'}
    blocked = ', '.join(labels[x] for x in preparation['readiness']['reasons'])
    return (LIVE_NOTICE + '\nRuntime: ' + availability +
            '\nPermissions: Manual (default), задан явно. Фактический режим проверяется при запуске.'
            '\nProduction: заблокирован. Не подтверждены: ' + blocked +
            '\nOFFLINE runtime-проверка: native CLI/SDK через собственный synthetic TLS endpoint, НЕ модель и НЕ подписка.'
            '\nТолько синтетический проект. Read/Edit/Write требуют отдельных подтверждений; результат — diff, без применения.'
            '\nПустой тестовый auth-профиль сохраняется после проверки. Это не профиль пользователя.'
            '\nShell/Bash, реальные проекты, вход и отправка обычных задач здесь недоступны.')


def check_parent(state_dir):
    return Path(state_dir) / 'claude-offline-checks'


def run_check(private_parent, cancel, approve, emit, *, working_copy=False, runtime=None):
    """Shared CLI/TUI pump. No automatic decision or model-controlled approval."""
    parent = Path(private_parent)
    if local_status(parent, runtime=runtime).get('availability') == 'unavailable':
        raise RuntimeError('Проверенный offline runtime недоступен. Ничего не запущено; fallback отсутствует.')
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    session = backend_class()(parent, **({"runtime": runtime} if runtime is not None else {}))
    terminal = None
    mode_verified = False
    try:
        if working_copy:
            session.enable_working_copy()
        session.start()
        deadline = time.monotonic() + 150
        while terminal is None:
            if cancel.is_set() or time.monotonic() >= deadline:
                session.cancel()
            try:
                event = session.next_event(timeout=.1)
            except queue.Empty:
                if session.join(0):
                    raise RuntimeError('Offline-проверка завершилась без итогового события.')
                continue
            if type(event) is not dict or set(event) != {'kind', 'data'}:
                raise RuntimeError('Некорректное событие offline-проверки.')
            kind, data = event['kind'], event['data']
            if type(kind) is not str or type(data) is not dict:
                raise RuntimeError('Некорректное событие offline-проверки.')
            if kind == 'permission_mode':
                if data != {'requested': 'default', 'observed': 'default'}:
                    session.cancel()
                    raise RuntimeError('Manual (default) не подтверждён native runtime. Действия заблокированы.')
                mode_verified = True
                emit(kind, {'requested': 'default', 'observed': 'default'})
                continue
            if kind == 'approval_required':
                if not mode_verified:
                    session.cancel()
                    raise RuntimeError('Подтверждение запрещено до проверки native режима Manual (default).')
                allowed = False
                try:
                    rid = data['request_id']
                    name = data['tool_name']
                    if name not in ('Read', 'Edit', 'Write') or type(rid) is not str:
                        raise ValueError()
                    arguments = {'scope': 'Только синтетический offline-проект; не live Claude',
                                 'request_id': rid, 'permission_mode': 'Manual (default)', 'input': json.loads(data['input_json'])}
                    seconds = data.get('timeout_seconds', 30)
                    if type(seconds) not in (int, float) or not 0 < seconds <= 30:
                        raise ValueError()
                    if not cancel.is_set():
                        allowed = approve('OFFLINE Claude · ' + name, arguments,
                                          timeout=max(.1, min(seconds - 1, 29))) is True
                    session.decide(rid, allowed and not cancel.is_set())
                except (KeyError, ValueError, TypeError):
                    session.cancel()
                    raise RuntimeError('Подтверждение отклонено: непроверяемое действие.')
            elif kind not in ('completed', 'failed', 'cancelled', 'cleanup_uncertain'):
                emit(kind, data)
            if kind == 'completed' and not mode_verified:
                session.cancel()
                raise RuntimeError('Проверка не может завершиться успешно без наблюдаемого Manual (default).')
            if kind in ('completed', 'failed', 'cancelled', 'cleanup_uncertain'):
                terminal = {'kind': kind, 'data': data}
        if not session.join(10):
            raise RuntimeError('Завершение offline worker не подтверждено.')
    finally:
        # A cancel/close exception must not skip cleanup or release the UI gate
        # as an ordinary task error. Only an explicit verified close is success.
        def try_cancel():
            try:
                session.cancel()
            except BaseException:
                pass
        def try_close():
            try:
                return session.close() is True
            except BaseException:
                return False
        if terminal is None or cancel.is_set():
            try_cancel()
        if not try_close():
            try:
                emit('phase', {'phase': 'Останавливается; ожидается завершение worker'})
            except BaseException:
                pass
            try_cancel()
            try:
                while session.running():
                    session.join(.2)  # UI stays busy until backend completion.
            except BaseException:
                raise CleanupUncertain('Состояние worker неизвестно. Новый запуск заблокирован.') from None
            if not try_close():
                raise CleanupUncertain('Очистка offline runtime не подтверждена. Не повторяйте проверку автоматически.')


    # Terminal outcomes are published only after native mode validation, worker
    # completion and verified cleanup. Never flash a success before finally().
    if terminal['kind'] == 'cleanup_uncertain':
        raise CleanupUncertain('Backend сообщил неопределённую очистку. Новый запуск заблокирован.')
    if working_copy and terminal['kind'] == 'completed':
        from .project_tools.reviewed_working_copy import CopyError
        copy_result = {'status': 'cancelled' if cancel.is_set() else 'declined',
                       'original_unchanged': True}
        if not cancel.is_set():
            request = session.working_copy_request()
            description = request.describe()
            # Separate host UI decision, never a model tool or reused Edit approval.
            allowed = approve('Создать рабочую копию выбранных файлов; исходный проект не изменится',
                              description, timeout=60) is True
            granted = request.confirm(description['plan_id'], description['digest'],
                                      allowed and not cancel.is_set())
            if granted and not cancel.is_set():
                try:
                    copy_result = request.publish(cancel)
                except CopyError as error:
                    # A locator is for inspection only, never ownership/delete or
                    # automatic replay authority. Commit may be uncertain on EIO.
                    copy_result = {'status': 'not-confirmed', 'original_unchanged': True,
                                   'retained_locator': error.retained_locator,
                                   'locator_is_ownership': False, 'automatic_retry': False}
                    terminal['kind'] = 'cancelled' if cancel.is_set() else 'failed'
            elif cancel.is_set():
                copy_result['status'] = 'cancelled'
        if cancel.is_set() and copy_result['status'] != 'committed-selected-file-copy':
            terminal['kind'] = 'cancelled'
        terminal['data']['selected_file_working_copy'] = copy_result
    emit(terminal['kind'], terminal['data'])
    return terminal


def run_cli(args, state_dir):
    import sys
    from .cli import Terminal, display
    from .runtime_setup_cli import has_setup_flags, run_setup_cli
    if args.claude_action == 'runtime-setup':
        return run_setup_cli(args)
    if has_setup_flags(args):
        print('Параметры настройки разрешены только для runtime-setup. Ничего не запущено.', file=sys.stderr)
        return 2
    parent = getattr(args, 'output_parent', None) or check_parent(state_dir)
    if args.claude_action == 'auth-status':
        from .project_tools.production_runtime.native_auth_status import run_cli as auth_status_cli
        return auth_status_cli(args)
    runtime = None
    if getattr(args, 'runtime_profile', None) is not None:
        print('--runtime-profile используется только с явным auth-status; synthetic check не использует подписку.', file=sys.stderr)
        return 2
    if getattr(args, 'runtime_spec', None) is not None:
        if args.claude_action not in ('status', 'check', 'check-copy'):
            print('--runtime-spec не применяется к этому действию. Ничего не запущено.', file=sys.stderr)
            return 2
        try:
            from .project_tools.runtime_spec import load_runtime_spec
            runtime = load_runtime_spec(args.runtime_spec)
        except (ImportError, OSError, ValueError, RuntimeError):
            print('Явный runtime spec недоступен или некорректен. Fallback отсутствует.', file=sys.stderr)
            return 2
    if args.claude_action == 'diagnose-network':
        from .claude_transport_diagnostic import cli
        return cli()
    if args.claude_action == 'status':
        print(status_text(parent, runtime=runtime)); return 0
    if args.claude_action == 'login-plan':
        print(LOGIN_PLAN); return 0
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        print('Offline-проверке нужны интерактивные подтверждения. Ничего не запущено.', file=sys.stderr)
        return 2
    terminal = Terminal()
    print(LIVE_NOTICE + '\nPermissions: Manual (default) запрошен; ожидается native-подтверждение. Без auto/bypass.\nЗапускается только synthetic TLS runtime-проверка, не подписка. Пустой тестовый auth-профиль сохраняется.')
    def approve(name, arguments, *, timeout):
        return terminal.approve(name, arguments, timeout=timeout)
    def emit(kind, data):
        print(display(json.dumps({'offline_check': kind, 'data': data}, ensure_ascii=True)))
    import signal
    previous = {}; received = []
    def stop(signum, frame):
        received.append(signum); terminal.cancel_event.set()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig); signal.signal(sig, stop)
    try:
        result = run_check(parent, terminal.cancel_event, approve, emit,
                           **({"working_copy": True} if args.claude_action == "check-copy" else {}),
                           **({"runtime": runtime} if runtime is not None else {}))
        return 128 + received[0] if received else (0 if result['kind'] == 'completed' else 1)
    except KeyboardInterrupt:
        terminal.cancel_event.set(); return 130
    except (OSError, ValueError, RuntimeError) as error:
        print(display(str(error)), file=sys.stderr); return 1
    finally:
        for sig, handler in previous.items(): signal.signal(sig, handler)
