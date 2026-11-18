"""Small untrusted-text grammar → allowlisted Telegram HTML, never raw HTML."""
import html
import re

from .security import redact


MARKERS = (("**", "b"), ("__", "i"), ("~~", "s"), ("||", "tg-spoiler"), ("`", "code"))
TAGS = r"b|i|s|tg-spoiler|code|pre|blockquote"


def spans(text, tags=(), depth=0):
    """Yield literal text plus trusted tags. Code is opaque; unmatched markers literal."""
    if depth >= 8:
        yield text, tags
        return
    index = 0
    start = 0
    while index < len(text):
        match = None
        for marker, tag in MARKERS:
            if text.startswith(marker, index):
                end = text.find(marker, index + len(marker))
                if end > index + len(marker):
                    match = marker, tag, end
                    break
        if not match:
            index += 1
            continue
        marker, tag, end = match
        if index > start:
            yield text[start:index], tags
        inside = text[index + len(marker):end]
        if tag == "code":
            yield inside, (tag,)
        else:
            yield from spans(inside, tags + (tag,), depth + 1)
        index = end + len(marker)
        start = index
    if start < len(text):
        yield text[start:], tags


def table_lists(text):
    """Fallback for pipe tables even when the model ignores the no-table instruction."""
    lines = text.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        if index + 1 < len(lines) and "|" in lines[index] and re.fullmatch(
            r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*", lines[index + 1]
        ):
            headers = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                cells = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
                if len(cells) == 2:
                    yield "• " + cells[0] + " — " + cells[1] + "\n"
                else:
                    yield "• " + "; ".join(f"{headers[n]}: {cell}" if n < len(headers) else cell
                                             for n, cell in enumerate(cells)) + "\n"
                index += 1
        else:
            yield lines[index]
            index += 1


def chunks(text: str, limit: int = 4096) -> list[str]:
    """Split by visible UTF-16 length; close/reopen every trusted tag per part."""
    if limit < 2:
        raise ValueError("limit must be at least 2")
    result, buffer = [], []
    size = 0
    active = ()

    def close():
        nonlocal buffer, active, size
        if size:
            buffer.extend(f"</{tag}>" for tag in reversed(active))
            result.append("".join(buffer))
        buffer, active, size = [], (), 0

    def emit(value, tags):
        nonlocal active, size
        for char in value:
            weight = 2 if ord(char) > 0xffff else 1
            if size + weight > limit:
                close()
            if tags != active:
                shared = 0
                while shared < min(len(tags), len(active)) and tags[shared] == active[shared]:
                    shared += 1
                buffer.extend(f"</{tag}>" for tag in reversed(active[shared:]))
                buffer.extend(f"<{tag}>" for tag in tags[shared:])
                active = tags
            buffer.append(html.escape(char, quote=False))
            size += weight

    code = False
    # Keep fenced code intact: do not convert pipe tables or inline markers inside it.
    prose = []

    def emit_prose():
        for line in table_lists("".join(prose)):
            quoted = line.startswith("> ") or line.rstrip("\r\n") == ">"
            value = line[2:] if line.startswith("> ") else line[1:] if quoted else line
            for literal, tags in spans(value, ("blockquote",) if quoted else ()):
                emit(literal, tags)
        prose.clear()

    for line in redact(text).splitlines(keepends=True):
        if re.fullmatch(r"```[\w+-]*\s*", line.strip()):
            emit_prose()
            close()
            code = not code
        elif code:
            emit(line, ("pre",))
        else:
            prose.append(line)
    emit_prose()
    close()
    return result or ["(пустой ответ)"]


def plain(rendered: str) -> str:
    # Strip only tags emitted by us, BEFORE unescaping literal untrusted HTML.
    return html.unescape(re.sub(rf"</?(?:{TAGS})>", "", rendered))
