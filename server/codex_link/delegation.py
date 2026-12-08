"""Read the desktop's cross-chat prompt envelope without forwarding tool metadata."""
from dataclasses import dataclass
import re


DELEGATION_TOOLS = {
    'codex_app': ('create_thread', 'send_message_to_thread', 'handoff_thread'),
    'cloud_threads': ('send_message',),
}
OPEN = re.compile(r'\s*<codex_delegation>\s*<source_thread_id>\s*([A-Za-z0-9_-]{1,128})\s*</source_thread_id>'
                  r'\s*(?:<source_orbit_id>([^<]{0,256})</source_orbit_id>\s*)?<input>')
INNER = re.compile(r'\s*<codex_delegation_content version="1">\s*<source_orbit_id>[^<]{0,256}</source_orbit_id>'
                   r'\s*<task>')
SPACE = re.compile(r'\s*')
ENTITIES = {'&lt;': '<', '&gt;': '>', '&amp;': '&'}
ESCAPED = re.compile(r'&(?:lt|gt|amp);')


def delegation_tool(item):
    if not isinstance(item, dict):
        return False
    namespace = item.get('namespace')
    return (item.get('type') == 'functionCallOutput' and isinstance(namespace, str)
            and item.get('name') in DELEGATION_TOOLS.get(namespace, ()))


def trim_end(text, start, end):
    while end > start and text[end - 1].isspace():
        end -= 1
    return end


@dataclass(frozen=True)
class Delegation:
    raw: str
    start: int
    end: int
    source_thread: str | None
    partial: bool

    @property
    def length(self):
        return self.end - self.start

    def chunk(self, offset, budget):
        # Cursor offsets address escaped input so even large prompts are decoded
        # one slice at a time. Six bytes covers JSON's worst case per character.
        start = self.start + offset
        end = min(self.end, start + (budget - 2) // 6)
        if end < self.end:
            amp = self.raw.rfind('&', max(start, end - 4), end)
            entity = ESCAPED.match(self.raw, amp) if amp >= 0 else None
            if entity and entity.end() > end:
                end = amp
        text = ESCAPED.sub(lambda match: ENTITIES[match[0]], self.raw[start:end])
        return text, end - self.start


def parse_delegation(value):
    partial_output = isinstance(value, dict) and value.get('truncated') is True
    raw = value.get('text') if isinstance(value, dict) else value
    if not isinstance(raw, str):
        return None
    if partial_output and raw and 0xd800 <= ord(raw[-1]) <= 0xdbff:
        raw = raw[:-1]  # The history tool's UTF-16 limit can bisect an emoji.
    head = OPEN.match(raw)
    if not head:
        return None
    inner = INNER.match(raw, head.end())
    if inner and head[2] is not None:
        return None
    start = inner.end() if inner else SPACE.match(raw, head.end()).end()
    closers = ['</codex_delegation>', '</input>']
    if inner:
        closers.extend(['</codex_delegation_content>', '</task>'])
    end = len(raw)
    for closer in closers:
        end = trim_end(raw, start, end)
        if not raw.endswith(closer, start, end):
            break
        end -= len(closer)
    else:
        if not inner:
            end = trim_end(raw, start, end)
        if raw.find('<', start, end) < 0:
            return Delegation(raw, start, end, None if inner or head[2] else head[1], False)
        return None
    if not partial_output:
        return None

    # The app's history tool may cap its output mid-prompt or mid-closing tag.
    end = raw.find('<', start)
    if end < 0:
        end = len(raw)
        amp = raw.rfind('&', max(start, end - 4))
        if amp >= 0:
            tail = raw[amp:end]
            if tail not in ENTITIES and any(entity.startswith(tail) for entity in ENTITIES):
                end = amp
    elif not raw.startswith(closers[-1], end) and not closers[-1].startswith(raw[end:]):
        return None
    return Delegation(raw, start, end, None if inner or head[2] else head[1], True)
