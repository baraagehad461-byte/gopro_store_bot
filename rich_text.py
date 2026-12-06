"""Safe rendering of Telegram formatting entities."""
from html import escape
from urllib.parse import urlsplit

TAGS = {"bold": ("<b>", "</b>"), "italic": ("<i>", "</i>"),
        "underline": ("<u>", "</u>"), "strikethrough": ("<s>", "</s>"),
        "spoiler": ("<tg-spoiler>", "</tg-spoiler>"), "code": ("<code>", "</code>"),
        "pre": ("<pre>", "</pre>"), "blockquote": ("<blockquote>", "</blockquote>"),
        "expandable_blockquote": ("<blockquote expandable>", "</blockquote>")}

def capture(message, *, caption=False):
    text = getattr(message, "caption" if caption else "text", None) or ""
    entities = getattr(message, "caption_entities" if caption else "entities", None) or []
    return render_entities(text, entities)

def render_entities(text, entities):
    boundaries = {0: 0}
    offset = 0
    for index, char in enumerate(text, 1):
        offset += 2 if ord(char) > 65535 else 1
        boundaries[offset] = index
    spans = []
    for ent in entities:
        try:
            get = ent.get if isinstance(ent, dict) else lambda key, default=None: getattr(ent, key, default)
            start, end = get("offset"), get("offset") + get("length")
            kind = get("type")
            tags = TAGS.get(kind)
            if kind == "text_link":
                url = get("url") or ""
                parsed = urlsplit(url)
                if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or any(ord(c) < 32 for c in url):
                    continue
                tags = ('<a href="' + escape(url, quote=True) + '">', "</a>")
            if tags and start in boundaries and end in boundaries and end > start:
                spans.append((boundaries[start], boundaries[end], tags))
        except (ValueError, TypeError, AttributeError):
            continue
    spans.sort(key=lambda s: (s[0], -s[1]))
    stack, accepted = [], []
    for span in spans:
        start, end, tags = span
        while stack and start >= stack[-1][1]:
            stack.pop()
        if stack and (end > stack[-1][1] or stack[-1][2][0] in ("<code>", "<pre>") or tags[0] in ("<code>", "<pre>")):
            continue
        accepted.append(span)
        stack.append(span)
    starts = {}
    for span in accepted:
        starts.setdefault(span[0], []).append(span)
    out, active = [], []
    for pos in range(len(text) + 1):
        while active and active[-1][1] == pos:
            out.append(active.pop()[2][1])
        for span in starts.get(pos, []):
            out.append(span[2][0])
            active.append(span)
        if pos < len(text):
            out.append(escape(text[pos]))
    return "".join(out)

def rich_suffix(message, separator="|"):
    text = getattr(message, "text", None) or ""
    if separator not in text:
        return escape(text)
    prefix, suffix = text.split(separator, 1)
    cut = len((prefix + separator).encode("utf-16-le")) // 2
    entities = []
    for ent in getattr(message, "entities", None) or []:
        start, end = ent.offset, ent.offset + ent.length
        if end <= cut:
            continue
        entities.append({"type": ent.type, "offset": max(start, cut) - cut,
                         "length": end - max(start, cut), "url": getattr(ent, "url", None)})
    return render_entities(suffix, entities).strip()
