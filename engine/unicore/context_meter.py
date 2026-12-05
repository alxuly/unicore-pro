"""How full the model's context is: one reading for the top bar, /compact and /context.

The numbers come from the endpoint's own usage report (prompt_tokens of the last request, engine.context_meter);
until it reports, only the window is known and the meter shows `0/131k`. The auto-compaction threshold
(compact_settings.py) is drawn as the warm end of the bar; the colour turns warm 15 points before it and hot at it.
"""
import math

CELLS = 8
WARM_BEFORE = 15


def short(number):
    """37012 -> '37k', 131072 -> '131k', 950 -> '950', 1048576 -> '1.0M' (decimal, as token counts are read)."""
    if number < 1000:
        return str(number)
    if number < 1000000:
        return str(round(number / 1000)) + 'k'
    return '{:.1f}M'.format(number / 1000000)


def reading(agent):
    """{'tokens': int|None, 'window': int|None, 'percent': int|None, 'threshold': int|None}."""
    tokens = window = threshold = None
    probe = getattr(agent, 'context_meter', None) if agent is not None else None
    try:
        meter = probe() if callable(probe) else None
    except Exception:  # noqa: BLE001
        meter = None
    if isinstance(meter, dict):
        if type(meter.get('prompt_tokens')) is int:
            tokens = meter['prompt_tokens']
        if type(meter.get('window')) is int and meter['window'] > 0:
            window = meter['window']
    if window is None and callable(getattr(agent, 'effective_window', None)):
        try:
            value = agent.effective_window()
            window = value if type(value) is int and value > 0 else None
        except Exception:  # noqa: BLE001
            window = None
    if window is None:
        profile = getattr(getattr(agent, 'provider', None), 'profile', None)
        value = getattr(profile, 'context_window', None)
        if type(value) is int and value > 0:
            window = value
    settings = getattr(getattr(agent, 'compaction', None), 'settings', None)
    if settings is not None and type(getattr(settings, 'threshold', None)) is int:
        from .extreme import threshold as _extreme_threshold
        threshold = _extreme_threshold(settings.threshold)
    percent = min(999, round(100 * tokens / window)) if tokens is not None and window else None
    return {'tokens': tokens, 'window': window, 'percent': percent, 'threshold': threshold}


def level(value):
    """'ok' | 'warm' | 'hot' for the colour of the meter."""
    percent, threshold = value['percent'], value['threshold']
    if percent is None:
        return 'ok'
    limit = threshold if threshold is not None else 95
    if percent >= limit:
        return 'hot'
    return 'warm' if percent >= limit - WARM_BEFORE else 'ok'


def numbers(value):
    """'37k/131k · 28%' or '0/131k' before the endpoint reported; '' without a known window."""
    if not value['window']:
        return ''
    if value['tokens'] is None:
        return '0/' + short(value['window'])
    return short(value['tokens']) + '/' + short(value['window']) + ' · ' + str(value['percent']) + '%'


def sentence(value):
    """For /compact and /context: the same reading in words."""
    if not value['window']:
        return 'размер окна модели неизвестен'
    if value['tokens'] is None:
        return 'окно ' + short(value['window']) + ' токенов; модель ещё не сообщила размер запроса в этом запуске'
    return 'занято ' + numbers(value) + ' окна (по ответу модели: {} из {} токенов)'.format(value['tokens'], value['window'])


def bar(value, cells=CELLS):
    """[(style, text)]: filled cells, then empty ones; empty cells past the threshold are drawn in the warm style."""
    percent = value['percent'] or 0
    filled = min(cells, int(math.floor(percent * cells / 100 + 0.5)))
    if percent and not filled:
        filled = 1                       # anything used shows at least one cell
    threshold = value['threshold']
    zone = cells if threshold is None else min(cells, int(math.floor(threshold * cells / 100)))
    style = 'class:meter.' + level(value)
    parts = [(style, '▰' * filled)]
    if filled < zone:
        parts.append(('class:meter.empty', '▱' * (zone - filled)))
    if max(filled, zone) < cells:
        parts.append(('class:meter.zone', '▱' * (cells - max(filled, zone))))
    return parts


def fragments(value, room, handler=None):
    """Top-bar fragments that fit in `room` cells: bar and numbers, numbers only, the percent, or nothing."""
    text = numbers(value)
    if not text:
        return []
    style = 'class:meter.' + level(value) if value['percent'] is not None else 'class:meter.text'
    tail = [(style, ' ' + text)]
    pieces = (bar(value) + tail, [(style, text)],
              [(style, (str(value['percent']) + '%') if value['percent'] is not None else text)])
    for option in pieces:
        if sum(len(fragment[1]) for fragment in option) <= room:
            return [fragment + ((handler,) if handler is not None else ()) for fragment in option]
    return []
