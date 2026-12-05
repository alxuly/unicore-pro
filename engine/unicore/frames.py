"""How long the interface takes to draw a frame (2.12: «чтобы визуально более 30 фпс»).

tui.before_render / after_render time every frame; the last 120 are kept. UNICORE_RENDER_LOG=<file> appends every
frame's milliseconds there (measurements, tests). «Состояние модели» shows the frame time and what it allows.
"""
import os
import threading
import time

_lock = threading.Lock()
_frames = []
_log = os.environ.get('UNICORE_RENDER_LOG', '')


def frame(seconds):
    with _lock:
        _frames.append((time.monotonic(), seconds))
        del _frames[:-120]
    if _log:
        try:
            with open(_log, 'a', encoding='ascii') as handle:
                handle.write('%.3f\n' % (seconds * 1000))
        except OSError:
            pass


def summary():
    """{'median_ms', 'worst_ms', 'fps_possible', 'frames'} over the last frames, or None."""
    with _lock:
        values = sorted(seconds for _, seconds in _frames)
    if not values:
        return None
    median = values[len(values) // 2]
    return {'median_ms': median * 1000, 'worst_ms': values[-1] * 1000,
            'fps_possible': (1.0 / median) if median > 0 else None, 'frames': len(values)}
