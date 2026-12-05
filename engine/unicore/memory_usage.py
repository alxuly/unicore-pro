"""Which memory entries actually help (3.12).

Before, a full store sent its OLDEST entries to the archive: a key fact from the first week fell out of every
request while yesterday's trivia stayed. Now every entry has a small usage record — when it was added, how often a
turn touched it, when last — and the store keeps what is used:

- touched: after each turn, an entry whose content words overlap the turn (the person's request and the agent's
  answer) by enough counts as used; memory_search finding it counts too (more: the agent went looking for it);
- usefulness = hits halved every HALF_LIFE_DAYS since the last use, plus a grace for new entries (they have had no
  chance to be used yet);
- eviction takes the least useful entry; an archived entry the agent keeps finding (PROMOTE_HITS) comes back.

Kept as usage.json next to each store (0600): hashes of entries and numbers, no text. Counted locally, no model.
"""
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

HALF_LIFE_DAYS = 30.0
NEW_GRACE_DAYS = 7.0          # a new entry is protected for about a week
NEW_GRACE = 1.5
SEARCH_HIT = 1.0
TOUCH_HIT = 0.5
PROMOTE_HITS = 2.0            # an archived entry found this often comes back into the store
MIN_SHARED = 2                # content words an entry must share with the turn
MIN_SHARE = 0.34              # ... and this share of its own content words

_STOP = frozenset('''и в во на с со к ко по о об от до за из у а но или же ли бы то это как что чтобы для при не нет да
все всё его её их мы вы ты он она они там тут так уже ещё еще есть был была было были будет надо нужно можно the a an
and or of to in on for with is are be by at it this that from as not use when all any each your you'''.split())


def stems(text):
    return {word[:5] for word in re.findall(r'\w+', str(text).casefold()) if len(word) > 3 and word not in _STOP}


def key(entry):
    return hashlib.sha256(' '.join(str(entry).split()).casefold().encode('utf-8')).hexdigest()[:16]


class Usage:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=str(self.path.parent), prefix='.usage-')
        try:
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                json.dump(data, out)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except OSError:
            try:
                os.unlink(temporary)
            except OSError:
                pass

    def added(self, entries, now=None):
        """Remember when entries first appeared (new entries get their grace)."""
        now = time.time() if now is None else now
        data = self.load()
        changed = False
        for entry in entries:
            item = data.setdefault(key(entry), {})
            if 'added' not in item:
                item['added'] = now
                changed = True
        if changed:
            self.save(data)

    def hit(self, entries, amount, now=None):
        now = time.time() if now is None else now
        if not entries:
            return
        data = self.load()
        for entry in entries:
            item = data.setdefault(key(entry), {'added': now})
            item['hits'] = round(decayed(item, now) + amount, 3)
            item['last'] = now
        self.save(data)

    def forget(self, keep):
        """Drop the records of entries that are neither in the store nor in its archive."""
        alive = {key(entry) for entry in keep}
        data = self.load()
        pruned = {k: v for k, v in data.items() if k in alive}
        if len(pruned) != len(data):
            self.save(pruned)


def decayed(item, now):
    hits = float(item.get('hits') or 0.0)
    last = float(item.get('last') or item.get('added') or now)
    return hits * math.pow(0.5, max(0.0, now - last) / 86400.0 / HALF_LIFE_DAYS)


def usefulness(item, now):
    if not item:
        return 0.0
    score = decayed(item, now)
    added = item.get('added')
    if isinstance(added, (int, float)):
        age = max(0.0, now - added) / 86400.0
        if age < NEW_GRACE_DAYS:
            score += NEW_GRACE * (1 - age / NEW_GRACE_DAYS)
    return score


def least_useful(entries, records, keep, now=None):
    """Index of the entry to move to the archive: the least useful; among equals the oldest (the store's order)."""
    now = time.time() if now is None else now
    best = None
    for index, entry in enumerate(entries):
        if entry is keep:
            continue
        score = usefulness(records.get(key(entry)), now)
        if best is None or score < best[0] - 1e-9:
            best = (score, index)
    return None if best is None else best[1]


def touched(entries, text):
    """Entries whose content words overlap the turn's text enough to count as used."""
    words = stems(text)
    if not words:
        return []
    out = []
    for entry in entries:
        own = stems(entry)
        shared = len(own & words)
        if own and shared >= MIN_SHARED and shared / len(own) >= MIN_SHARE:
            out.append(entry)
    return out
