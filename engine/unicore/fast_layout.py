"""prompt_toolkit's row and column sharing, remembered (2.12: «юникор быстрее в терминале, больше 30 кадров»).

HSplit/VSplit share their height/width among children one cell per step, round-robin by weight — for every
frame and every frame border (a frame is three VSplits); on a wide window that was thousands of steps per
container per frame, the largest single cost of drawing. The result depends only on the space and on each child's
(min, preferred, max, weight), so it is computed once per such set and reused. The steps themselves are
prompt_toolkit's, unchanged: the same sizes come out.
"""
import functools

from prompt_toolkit.layout import containers
from prompt_toolkit.layout.dimension import sum_layout_dimensions
from prompt_toolkit.utils import take_using_weights

_installed = False


@functools.lru_cache(maxsize=4096)
def _share(total, mins, preferred, maxes, weights, grow_to_max):
    sum_min, sum_pref, sum_max = sum(mins), sum(preferred), sum(maxes)
    if sum_min > total:
        return None
    sizes = list(mins)
    child = take_using_weights(items=list(range(len(mins))), weights=list(weights))
    i = next(child)
    stop = min(total, sum_pref)
    current = sum(sizes)
    while current < stop:
        if sizes[i] < preferred[i]:
            sizes[i] += 1
            current += 1
        i = next(child)
    if grow_to_max:
        stop = min(total, sum_max)
        while current < stop:
            if sizes[i] < maxes[i]:
                sizes[i] += 1
                current += 1
            i = next(child)
    return tuple(sizes)


def _key(dimensions):
    total = sum_layout_dimensions(dimensions)
    # prompt_toolkit compares against the summed dimension (its min/preferred/max already clipped)
    return (tuple(d.min for d in dimensions), tuple(d.preferred for d in dimensions),
            tuple(d.max for d in dimensions), tuple(d.weight for d in dimensions), total)


def _widths(self, width):
    children = self._all_children
    if not children:
        return []
    dimensions = [c.preferred_width(width) for c in children]
    mins, preferred, maxes, weights, total = _key(dimensions)
    if total.min > width:
        return None
    if total.preferred < sum(preferred) or total.max < sum(maxes):
        return _ORIGINAL['w'](self, width)          # summed dimensions clipped: the exact original path
    result = _share(width, mins, preferred, maxes, weights, True)
    return list(result) if result is not None else None


def _heights(self, write_position):
    if not self.children:
        return []
    width, height = write_position.width, write_position.height
    dimensions = [c.preferred_height(width, height) for c in self._all_children]
    mins, preferred, maxes, weights, total = _key(dimensions)
    if total.min > height:
        return None
    if total.preferred < sum(preferred) or total.max < sum(maxes):
        return _ORIGINAL['h'](self, write_position)
    from prompt_toolkit.application.current import get_app
    result = _share(height, mins, preferred, maxes, weights, not get_app().is_done)
    return list(result) if result is not None else None


_ORIGINAL = {}


def install():
    global _installed
    if _installed:
        return
    _ORIGINAL['w'] = containers.VSplit._divide_widths
    _ORIGINAL['h'] = containers.HSplit._divide_heights
    containers.VSplit._divide_widths = _widths
    containers.HSplit._divide_heights = _heights
    _installed = True
