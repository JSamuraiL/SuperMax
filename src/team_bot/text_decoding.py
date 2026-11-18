"""Bounded plain-text decoding; never replace unreadable bytes silently."""


def decode_text(raw):
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16')
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            # Legacy Russian Windows text. This is a fallback, not universal
            # encoding detection; binary/control-heavy data still fails closed.
            text = raw.decode('cp1251')
    if any(ord(c) < 32 and c not in '\n\r\t' for c in text) or '\x7f' in text:
        raise ValueError('binary_text')
    return text
