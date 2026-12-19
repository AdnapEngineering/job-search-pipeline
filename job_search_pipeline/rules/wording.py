"""How a posting words an ask: whether a match is a soft ask ("nice to have") or sits under a nice-to-have heading."""
import re

_MARKDOWN_NOISE_RE = re.compile(r'[\\*_`]')


def strip_markdown(text):
    """Drop markdown emphasis and escape characters that split phrases the regexes look for."""
    return _MARKDOWN_NOISE_RE.sub('', text)


SOFT_ASK_RE = re.compile(
    r'\b(familiarity|exposure|nice to have|nice-to-have|bonus|a plus|preferred|is a plus|desirable|desired|ideally|even better|good to have|optional'
    r'|(?:desire|willingness|willing|eager|interest|open) (?:to learn|in learning))\b'
)
_SOFT_SECTION_RE = re.compile(
    r'(?:nice[- ]to[- ]have|preferred|bonus|even better|desirable|desired|good to have|optional|additional qualifications'
    r'|what will set you apart|stand out)[^\n]{0,40}\n'
)
_REQ_SECTION_RE = re.compile(
    r'(?:required|must[- ]have|minimum|basic qualifications|what you(?:\x27ll|\u2019ll| will) need)[^\n]{0,40}\n'
)


def in_soft_section(desc, pos):
    preceding = desc[max(0, pos - 350):pos]
    soft_matches = list(_SOFT_SECTION_RE.finditer(preceding))
    if not soft_matches:
        return False
    last_soft_end = soft_matches[-1].end()
    return not _REQ_SECTION_RE.search(preceding[last_soft_end:])


def match_window(text, m):
    return text[max(0, m.start() - 80):m.end() + 60]


def is_soft_ask(text, m):
    """True when the match sits near 'nice to have'-style wording or inside a preferred section."""
    return bool(SOFT_ASK_RE.search(match_window(text, m))) or in_soft_section(text, m.start())


_SOFT_HEADING_START_RE = re.compile(
    r'(?:nice[- ]to[- ]have|preferred|bonus|even better|desirable|desired|good to have|optional|additional qualifications'
    r'|what will set you apart|(?:ways to |how to )?stand out)\b')


def under_soft_heading(text, pos):
    """Like in_soft_section, but only a line that reads as a heading counts, not a bullet that happens to end in
    "preferred"."""
    offset = max(0, pos - 350)
    *lines, _current = text[offset:pos].split('\n')
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip(' \t#*_')
        if _REQ_SECTION_RE.search(line + '\n'):
            return False
        if len(line) <= 80 and _SOFT_SECTION_RE.search(line + '\n') and (
                line.endswith(':') or _SOFT_HEADING_START_RE.match(line)):
            return True
    return False


def has_hard_ask(pattern, text):
    """True when pattern matches at least once outside a soft-ask window or preferred section."""
    return any(not is_soft_ask(text, m) for m in pattern.finditer(text))
