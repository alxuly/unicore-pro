"""Which local model this computer can hold, and with what context window.

Three things are measured, nothing is guessed from a model's name:
  - the computer: memory, the graphics card and its memory (NVIDIA by nvidia-smi, any card on Windows by the
    registry, AMD on Linux by sysfs; on Apple Silicon memory is shared between the two);
  - the model file: its size and, from the GGUF header, the largest context it was trained for and the size of
    its attention cache per token (layers × key/value width) — the memory a context window costs;
  - the window asked for.
need = file + cache(window) + a working buffer. The verdict: «gpu» — all of it in graphics memory (fast),
«split» — part in ordinary memory (slower), «cpu» — no graphics card (slow), «no» — will not fit.
These are estimates (the runner's own overhead differs by a few hundred megabytes); they are for choosing,
and the labels say «~».
"""
import os
import struct
import sys
from pathlib import Path

WINDOWS = (16384, 32768, 65536, 131072, 262144, 524288)
DEFAULT_CAP = 131072          # offered by default at most; a larger window is the person's explicit choice
BUFFER_GB = 0.7               # compute buffers of the runner next to the weights and the cache
ORDER = {'gpu': 0, 'split': 1, 'cpu': 2, 'no': 3}
WORDS = {'gpu': 'целиком в видеопамяти — быстро', 'split': 'часть в обычной памяти — медленнее',
         'cpu': 'без видеокарты — медленно', 'no': 'не хватит памяти'}
_SCALAR = {0: 'B', 1: 'b', 2: 'H', 3: 'h', 4: 'I', 5: 'i', 6: 'f', 7: '?', 10: 'Q', 11: 'q', 12: 'd'}
_MAX_HEADER = 64 * 1024 * 1024


# ------------------------------------------------------------------------------------------------ the computer

def _windows_cards():
    """[(name, bytes)] from the display class of the registry: the only place Windows keeps more than 4 GB right."""
    cards = []
    try:
        import winreg
        root = r'SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as parent:
            for index in range(16):
                try:
                    with winreg.OpenKey(parent, '%04d' % index) as key:
                        name = ''
                        try:
                            name = str(winreg.QueryValueEx(key, 'DriverDesc')[0])
                        except OSError:
                            pass
                        size = 0
                        for value in ('HardwareInformation.qwMemorySize', 'HardwareInformation.MemorySize'):
                            try:
                                raw = winreg.QueryValueEx(key, value)[0]
                            except OSError:
                                continue
                            size = int.from_bytes(raw, 'little') if isinstance(raw, bytes) else int(raw)
                            if size:
                                break
                        if size and 'basic' not in name.lower():
                            cards.append((name, size))
                except OSError:
                    continue
    except (ImportError, OSError, ValueError):
        pass
    return cards


def _linux_cards():
    cards = []
    try:
        for card in sorted(Path('/sys/class/drm').glob('card[0-9]')):
            total = card / 'device' / 'mem_info_vram_total'
            if total.is_file():
                size = int(total.read_text().strip() or 0)
                if size:
                    cards.append(('AMD', size))
    except (OSError, ValueError):
        pass
    return cards


_seen = {}


def hardware(fresh=False):
    """{'memory': GB|None, 'gpu': name, 'vram': GB|None, 'unified': bool} of this computer. Asking the graphics
    driver takes a moment: the answer is kept for a minute unless `fresh`."""
    import time
    if not fresh and _seen and time.monotonic() - _seen['at'] < 60:
        return dict(_seen['value'])
    value = _hardware()
    _seen.update(at=time.monotonic(), value=value)
    return dict(value)


def _hardware():
    from . import local_models as local
    memory = local.memory_gb()
    nvidia = local.graphics_gb()
    if nvidia:
        return {'memory': memory, 'gpu': 'NVIDIA', 'vram': nvidia, 'unified': False}
    if sys.platform == 'darwin':
        apple = os.uname().machine == 'arm64' if hasattr(os, 'uname') else False
        return {'memory': memory, 'gpu': 'Apple Silicon' if apple else '', 'vram': None, 'unified': bool(apple and memory)}
    cards = _windows_cards() if os.name == 'nt' else _linux_cards()
    cards = [(name, size) for name, size in cards if size >= 3 * 1024 ** 3]      # smaller ones do not hold a model
    if cards:
        name, size = max(cards, key=lambda card: card[1])
        return {'memory': memory, 'gpu': name, 'vram': round(size / 1024 ** 3), 'unified': False}
    return {'memory': memory, 'gpu': '', 'vram': None, 'unified': False}


def hardware_line(hw):
    memory = 'память %s ГБ' % (hw['memory'] or '?')
    if hw['unified']:
        return 'Этот компьютер: ' + memory + ' (общая с графикой, Apple Silicon)'
    if hw['vram']:
        return 'Этот компьютер: ' + memory + ', видеокарта ' + (hw['gpu'] or '?') + ' · %d ГБ' % hw['vram']
    return 'Этот компьютер: ' + memory + ', видеокарты для моделей нет'


def budgets(hw):
    """(fast, total) GB: what fits in graphics memory, and what fits at all."""
    memory = hw['memory'] or 16
    if hw['unified']:
        return memory * 0.67, memory * 0.8
    if hw['vram']:
        return hw['vram'] * 0.92, hw['vram'] * 0.92 + max(0, memory - 4) * 0.8
    return 0.0, max(0, memory - 4) * 0.8


# ------------------------------------------------------------------------------------------------ the model file

def _value(stream, kind, budget):
    if kind in _SCALAR:
        code = '<' + _SCALAR[kind]
        return struct.unpack(code, stream.read(struct.calcsize(code)))[0]
    if kind == 8:
        length = struct.unpack('<Q', stream.read(8))[0]
        if length > 1024 * 1024:
            raise ValueError('string too long')
        return stream.read(length).decode('utf-8', 'replace')
    if kind == 9:
        inner, count = struct.unpack('<IQ', stream.read(12))
        if count > 4_000_000:
            raise ValueError('array too long')
        if inner in _SCALAR:
            width = struct.calcsize('<' + _SCALAR[inner])
            if count <= 256:
                return list(struct.unpack('<%d%s' % (count, _SCALAR[inner]), stream.read(width * count)))
            stream.seek(width * count, os.SEEK_CUR)
            return None
        if inner == 8:
            for _ in range(count):          # a vocabulary: skipped string by string
                length = struct.unpack('<Q', stream.read(8))[0]
                if length > 1024 * 1024:
                    raise ValueError('string too long')
                stream.seek(length, os.SEEK_CUR)
            return None
        raise ValueError('nested array')
    raise ValueError('unknown type')


def gguf_info(path):
    """What the header of a GGUF file says: {'size', 'name', 'arch', 'context', 'layers', 'width', 'heads',
    'kv_heads'} (missing numbers are None), or None when it is not a readable GGUF file."""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as stream:
            if stream.read(4) != b'GGUF':
                return None
            version, = struct.unpack('<I', stream.read(4))
            if version not in (2, 3):
                return None
            _tensors, count = struct.unpack('<QQ', stream.read(16))
            found = {}
            for _ in range(min(count, 4096)):
                length, = struct.unpack('<Q', stream.read(8))
                if length > 4096:
                    break
                key = stream.read(length).decode('utf-8', 'replace')
                kind, = struct.unpack('<I', stream.read(4))
                value = _value(stream, kind, _MAX_HEADER)
                if value is not None:
                    found[key] = value
                if stream.tell() > _MAX_HEADER:
                    break
    except (OSError, ValueError, struct.error, UnicodeError):
        return None
    arch = found.get('general.architecture')
    if not isinstance(arch, str):
        return {'size': size, 'name': '', 'arch': '', 'context': None, 'layers': None, 'width': None, 'heads': None, 'kv_heads': None}

    def number(name):
        value = found.get(arch + '.' + name)
        if isinstance(value, list):
            value = max((item for item in value if isinstance(item, int)), default=None)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None
    heads = number('attention.head_count')
    return {'size': size, 'name': str(found.get('general.name') or '')[:80], 'arch': arch,
            'context': number('context_length'), 'layers': number('block_count'), 'width': number('embedding_length'),
            'heads': heads, 'kv_heads': number('attention.head_count_kv') or heads}


def cache_gb(info, window, size_gb):
    """Memory of the attention cache for `window` tokens: exact from the header, else by the file's size."""
    if info and info.get('layers') and info.get('width') and info.get('heads'):
        per_token = info['layers'] * 2 * (info['width'] / info['heads'] * (info['kv_heads'] or info['heads'])) * 2   # 16-bit floats
        return per_token * window / 1024 ** 3
    return 0.013 * size_gb * window / 1024          # what the header gives for common 4-bit models, as a rule of thumb


def need_gb(size_bytes, window, info=None):
    size_gb = size_bytes / 1024 ** 3
    return size_gb * 1.02 + cache_gb(info, window, size_gb) + BUFFER_GB


def verdict(need, hw):
    fast, total = budgets(hw)
    if fast and need <= fast:
        return 'gpu'
    if need <= total:
        return 'split' if fast else 'cpu'
    return 'no'


def windows_for(size_bytes, hw, info=None):
    """[(window, verdict, need GB)] the model can be given: the usual sizes up to what it was trained for."""
    limit = info.get('context') if info else None
    sizes = [window for window in WINDOWS if not limit or window <= limit]
    if limit and limit >= 8192 and limit not in sizes and (not sizes or limit > sizes[-1]) and limit < WINDOWS[-1]:
        sizes.append(limit)                      # the model's own maximum, when it is not a round one
    if not sizes:
        sizes = [limit or WINDOWS[0]]
    return [(window, verdict(need_gb(size_bytes, window, info), hw), need_gb(size_bytes, window, info)) for window in sizes]


def best_window(rows):
    """The window to offer first: the largest that is fast (up to 128k), else the largest that fits (up to 32k)."""
    fast = [window for window, kind, _ in rows if kind == 'gpu' and window <= DEFAULT_CAP]
    if fast:
        return fast[-1]
    slower = [window for window, kind, _ in rows if kind in ('split', 'cpu') and window <= 32768]
    if slower:
        return slower[-1]
    return rows[0][0]


def window_label(window):
    return ('%dk' % (window // 1024)) if window % 1024 == 0 else str(window)


def rate(size_bytes, hw, info=None):
    """(verdict, best window, need GB at that window) for one model on this computer."""
    rows = windows_for(size_bytes, hw, info)
    window = best_window(rows)
    kind, need = next((kind, need) for size, kind, need in rows if size == window)
    return kind, window, need


def ranked(candidates, hw):
    """candidates: [{'kind': 'file'|'have'|'pull', 'name', 'size' (bytes), 'info'?}] → the same dicts with 'verdict',
    'window', 'need', best for this computer first: what runs fast (what is already here before downloads; the
    largest — the most capable — first), then what runs slower (the smallest first), what does not fit last."""
    rows = []
    for item in candidates:
        kind, window, need = rate(item['size'], hw, item.get('info'))
        rows.append(dict(item, verdict=kind, window=window, need=need))
    rows.sort(key=lambda row: (ORDER[row['verdict']], row['kind'] == 'pull',
                               -row['size'] if row['verdict'] == 'gpu' else row['size'], row['name'].lower()))
    return rows


def row_text(row):
    source = {'file': 'файл     ', 'have': 'в Ollama ', 'pull': 'скачать  '}[row['kind']]
    size = '%5.1f ГБ' % (row['size'] / 1024 ** 3)
    tail = WORDS[row['verdict']] + ('' if row['verdict'] == 'no' else ' · окно ' + window_label(row['window']))
    name = row['name'] if len(row['name']) <= 44 else '…' + row['name'][-43:]
    return '%s %s  %-44s %s' % (source, size, name, tail)
