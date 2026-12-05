"""How fast the model answered, from the requests themselves (2.12: «кол-во токенов в секунду» in the model state).

llama.cpp's llama-server sends `timings` with its answer (prompt_per_second, predicted_per_second, the counts and
the cache reuse); other servers send `usage` only, then the generation speed is completion_tokens over the time from
the first streamed piece to the end. Kept in memory for this run: the last answer and an average of the last ten.
"""
import threading
import time

_lock = threading.Lock()
_last = {}
_recent = []          # [(tokens, seconds)] of the last answers, for an average


def record(usage, timings, first, ended, model=''):
    """One finished answer. first/ended: monotonic seconds of its first streamed piece and its end (None — unknown)."""
    entry = {'at': time.time(), 'model': str(model or '')}
    if isinstance(timings, dict) and isinstance(timings.get('predicted_per_second'), (int, float)):
        entry.update(source='llama.cpp',
                     generation=float(timings.get('predicted_per_second') or 0.0),
                     prompt=float(timings.get('prompt_per_second') or 0.0) or None,
                     tokens=int(timings.get('predicted_n') or 0),
                     prompt_tokens=int(timings.get('prompt_n') or 0),
                     cached=int(timings.get('cache_n') or 0) or None,
                     seconds=float(timings.get('predicted_ms') or 0.0) / 1000.0 or None)
    else:
        tokens = (usage or {}).get('completion_tokens') if isinstance(usage, dict) else None
        if type(tokens) is not int or tokens <= 0 or first is None or ended is None or ended - first < 0.05:
            return
        seconds = ended - first
        entry.update(source='измерено', generation=tokens / seconds, prompt=None, tokens=tokens,
                     prompt_tokens=(usage or {}).get('prompt_tokens'), cached=None, seconds=seconds)
    if not entry.get('generation'):
        return
    with _lock:
        _last.clear()
        _last.update(entry)
        if entry.get('tokens') and entry.get('seconds'):
            _recent.append((entry['tokens'], entry['seconds']))
            del _recent[:-10]


def last():
    with _lock:
        return dict(_last)


def average():
    """Tokens per second over the last answers (by total tokens over total time), or None."""
    with _lock:
        tokens = sum(t for t, _ in _recent)
        seconds = sum(s for _, s in _recent)
    return tokens / seconds if tokens and seconds else None


def reset():
    with _lock:
        _last.clear()
        _recent.clear()
