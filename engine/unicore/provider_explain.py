"""Plain-language explanation of a failed model request for the terminal UI.

Input is the already sanitized ProviderError text (never headers or request data). Output never
claims a success or a non-execution that the journal does not record.
"""
import re

_RULES = (
    (r'delta\.role=', 'Сервер прислал потоковый ответ в формате, который прежняя сборка не принимала '
                      '(поле role). В этой сборке такой формат поддержан.'),
    (r'HTTP status 410|end of life', 'Провайдер снял эту модель с обслуживания (410). Она больше не ответит: выберите другую '
                                     'модель в профиле (/models) и начните новую сессию.'),
    (r'HTTP status 401', 'Сервер не принял ключ API (401). Проверьте ключ в переменной окружения профиля.'),
    (r'HTTP status 403', 'Доступ к модели запрещён для этого ключа (403).'),
    (r'HTTP status 404', 'Сервер не нашёл модель или адрес (404). Проверьте model и base_url в профиле.'),
    (r'HTTP status 429', 'Сервер ограничил частоту запросов (429), повторы не помогли. Подождите минуту.'),
    (r'(?i)context (length|window|size)|max_model_len|prompt is too long|n_ctx|exceeds the available context',
     'Запрос длиннее, чем принимает эта модель на этом сервере. Если сервер назвал свой предел, [unicore] его '
     'запомнил и сжимает историю раньше. Сожмите историю (/compact now) и отправьте сообщение ещё раз.'),
    (r'HTTP status 4\d\d', 'Сервер отклонил запрос.'),
    (r'HTTP status 5\d\d', 'Сервер модели не справился (5xx), повторы не помогли.'),
    (r'truncated by max_output', 'Ответ несколько раз подряд упёрся в лимит max_output, хотя [unicore] просил '
                                 'модель продолжать частями. Поднимите лимит в /settings (у моделей с рассуждениями '
                                 'часть лимита уходит на размышления) или разбейте задачу.'),
    (r'filtered or unsupported', 'Сервер завершил ответ с неподдерживаемой причиной (фильтр или иное).'),
    (r'stream timed out', 'Модель замолчала дольше, чем разрешено (timeout профиля), или писала один ответ больше получаса.'),
    (r'connection failed or timed out', 'Нет ответа от сервера: соединение не удалось или истекло время ожидания.'),
    (r'ended before \[DONE\]|ended without a completion', 'Соединение оборвалось до конца ответа.'),
    (r'did not return a streaming SSE', 'Сервер ответил не в потоковом формате (SSE).'),
    (r'Missing API key environment variable', 'Ключ API не задан: переменная окружения из профиля пуста.'),
    (r'request cancelled', 'Запрос остановлен вами.'),
    (r'reused a tool ID|invalid tool ID', 'Сервер модели прислал вызов инструмента с повторным или некорректным номером. '
                                           '[unicore] такие ответы не принимает, чтобы не перепутать действия. '
                                           'Начните новую сессию; если повторяется — этот сервер несовместим.'),
    (r'unknown or invalid tool', 'Модель попросила инструмент, которого нет в этой сессии.'),
    (r'invalid or oversized|invalid or excessive', 'Ответ модели слишком большой или имеет неверную форму.'),
)


def explain(error_text):
    """(what happened, technical detail) in Russian; detail is the original sanitized text."""
    text = ' '.join(str(error_text or '').split())[:400]
    raw = re.sub(r'^(Alpha failed|Ошибка выполнения):\s*', '', text)
    for pattern, message in _RULES:
        if re.search(pattern, raw):
            return message, raw
    return 'Запрос к модели завершился ошибкой.', raw


def card(error_text, *, refused, blocked):
    """The short card shown once in the dialogue after a failed model request."""
    what, detail = explain(error_text)
    lines = ['', '━━ Модель не ответила ━━', what, 'Подробно: ' + detail]
    if blocked:
        lines.append('Задача остановлена до разбора: /recover. Ваше сообщение вернётся в поле ввода.')
    else:
        lines.append('Инструменты не запускались. Сообщение снова в поле ввода — Enter, чтобы отправить.')
    return '\n'.join(lines)
