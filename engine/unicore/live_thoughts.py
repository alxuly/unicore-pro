"""«Думаю»: the model's reasoning in the dialogue while it arrives, behind a button.

A reasoning model sends its thoughts before the answer (``reasoning_content`` / ``reasoning`` of the stream, or a
``<think>…</think>`` block at the start of the text). They are shown as one line — «✻ Думаю…  ▸ показать» — that a
click or Ctrl-T opens: the text then grows live under it. When the answer starts the line becomes «✻ Думал 12 с».
Thoughts live in memory only: they are not written to the journal, not sent back to the model, not copied with
the answer, and are gone when the session is closed. A model that sends no reasoning shows no button.
"""
import time

from .terminal_ui import clean

THINK = '  ✻ '           # the button line
BODY = '    ┆ '          # a line of the opened thoughts
KEEP = 24000             # characters of one block kept in memory
SHOWN = 6000             # ... and shown when the block is open (the newest)
BLOCKS = 40


class ThinkFilter:
    """Splits a streamed answer that starts with <think>…</think> into ('thought', text) and ('text', text) parts.
    Only a block at the very start counts: the same tags later in an answer are the answer's own text."""
    OPEN, CLOSE = '<think>', '</think>'

    def __init__(self):
        self.state, self.held = 'start', ''

    def feed(self, chunk):
        out = []
        self.held += chunk
        while self.held:
            if self.state == 'start':
                body = self.held.lstrip()
                if not body:
                    return out                               # only blank so far
                if body.startswith(self.OPEN):
                    self.state, self.held = 'think', body[len(self.OPEN):]
                elif self.OPEN.startswith(body):
                    return out                               # could still become <think>
                else:
                    self.state = 'text'
            elif self.state == 'think':
                at = self.held.find(self.CLOSE)
                if at >= 0:
                    if self.held[:at]:
                        out.append(('thought', self.held[:at]))
                    self.state, self.held = 'text', self.held[at + len(self.CLOSE):].lstrip('\n')
                    continue
                keep = next((n for n in range(len(self.CLOSE) - 1, 0, -1) if self.held.endswith(self.CLOSE[:n])), 0)
                if len(self.held) > keep:
                    out.append(('thought', self.held[:len(self.held) - keep]))
                self.held = self.held[len(self.held) - keep:]
                return out
            else:
                out.append(('text', self.held))
                self.held = ''
        return out

    def flush(self):
        """What is still held when the answer ends (an unfinished tag is plain text)."""
        held, self.held = self.held, ''
        if not held:
            return []
        return [('thought' if self.state == 'think' else 'text', held)]


def seconds_text(value):
    from .transcript_style import seconds_text as shared
    return shared(value)


def header(block):
    """The button line of a block."""
    if block['live']:
        head = 'Думаю…'
    else:
        head = 'Думал ' + seconds_text(block['seconds'])
    return THINK + head + ('  ▾ скрыть' if block['open'] else '  ▸ показать') + ' · Ctrl-T'


def render(block):
    """The block's lines in the dialogue: the button, and under it the thoughts when open."""
    text = header(block)
    if block['open']:
        body = block['text'].strip('\n')
        cut = len(body) > SHOWN
        if cut:
            body = body[-SHOWN:]
            body = body[body.find('\n') + 1:] if '\n' in body[:400] else body
        lines = [line.rstrip() for line in clean(body).split('\n')]
        if cut:
            lines.insert(0, '… начало скрыто')
        if not any(line.strip() for line in lines):
            lines = ['…']
        text += ''.join('\n' + BODY + line for line in lines)
    return text


class LiveThoughts:
    """The thought blocks of this run and their place in the dialogue (TUIState does the text surgery)."""

    def __init__(self, state):
        self.state = state
        self.blocks = []          # oldest first: {'text', 'open', 'live', 'started', 'seconds', 'shown'}
        self.open = False         # the person's choice; new blocks follow it

    def live(self):
        return self.blocks[-1] if self.blocks and self.blocks[-1]['live'] else None

    def _redraw(self, block, at=None):
        new = render(block)
        if not self.state.replace_last(block['shown'], new, ui=True, at=at):
            return False
        block['shown'] = new
        return True

    def add(self, chunk, now=None):
        """A piece of reasoning arrived. True when the dialogue changed."""
        now = time.monotonic() if now is None else now
        block = self.live()
        if block is None:
            block = {'text': '', 'open': self.open, 'live': True, 'started': now, 'seconds': 0.0, 'shown': ''}
            self.blocks.append(block)
            del self.blocks[:-BLOCKS]
            block['text'] = chunk
            block['shown'] = render(block)
            text = self.state.transcript
            self.state.append(('\n' if text and not text.endswith('\n') else '') + block['shown'] + '\n', ui=True)
            return True
        block['text'] = (block['text'] + chunk)[-KEEP:]
        return self._redraw(block) if block['open'] else False

    def finish(self, now=None):
        """The answer (or a step) started: the live block becomes «Думал N с». True when the dialogue changed."""
        block = self.live()
        if block is None:
            return False
        now = time.monotonic() if now is None else now
        block['live'], block['seconds'] = False, max(0.0, now - block['started'])
        return self._redraw(block)

    def toggle(self, index=None, at=None):
        """Open or close a block (the newest by default); the choice also applies to the blocks to come."""
        if not self.blocks:
            self.open = not self.open
            return False
        block = self.blocks[-1 if index is None else index]
        block['open'] = not block['open']
        if not self._redraw(block, at=at):
            block['open'] = not block['open']
            return False
        self.open = block['open']
        return True

    def block_at(self, lines, number, ui_lines):
        """(index, block) of the button on dialogue line `number`, counting buttons from the end; else None."""
        if number not in ui_lines or not 0 <= number < len(lines) or not lines[number].startswith(THINK):
            return None
        after = sum(1 for n in range(number + 1, len(lines)) if n in ui_lines and lines[n].startswith(THINK))
        index = len(self.blocks) - 1 - after
        if 0 <= index < len(self.blocks) and self.blocks[index]['shown'].split('\n', 1)[0] == lines[number]:
            return index, self.blocks[index]
        return None

    def reset(self):
        self.blocks = []
