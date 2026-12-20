"""Prompt-injection and canonicalised URI sanitiser for Reel-Notes v2."""

from __future__ import annotations

import contextvars
import difflib
import html
import re
import unicodedata
import urllib.parse


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_URI_STRIP_RE = re.compile(r"[\x00-\x20]+")
_DANGEROUS_SCHEMES: tuple[str, ...] = ("javascript:", "vbscript:", "data:", "file:")
_PLATFORM_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_BRACKET_LABEL_BODY = r"(?:[^\]\n]|\n(?!\s*\n))"

_DELIMITER_TAG_RE = re.compile(
    r"</?(?:transcript_content|video_frames|video_metadata)\b[^>]*>",
    re.IGNORECASE,
)

_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(re.escape("</s>"), re.IGNORECASE),
    re.compile(re.escape("<|im_end|>"), re.IGNORECASE),
    re.compile(re.escape("<|im_start|>"), re.IGNORECASE),
    re.compile(re.escape("<|endoftext|>"), re.IGNORECASE),
    re.compile(r"^[ \t]*(?:\[[^\]\n]*\][ \t]*)?(?P<hit>system[ \t]*:)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"</?(?:system_instruction|system|user_input|user|assistant|instructions?)\b[^>]*>", re.IGNORECASE),
    re.compile(rf"!\[{_BRACKET_LABEL_BODY}*\]\(\s*<?\s*https?://[^)\n]*\)", re.IGNORECASE),
)

_FUZZY_THRESHOLD = 0.85
_BASE64_RUN_MIN = 80
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{8,}(?:={1,2}[A-Za-z0-9+/]{8,})*={0,2}")
_HEX_ONLY_RE = re.compile(r"[0-9a-fA-F]+")

_FLAG_SINK: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "reel_notes_flag_sink", default=None
)

FLAGGED_NOTE_WARNING = (
    "This video's transcript contained text addressed to an AI. "
    "Reel-Notes flagged it, and this note does not follow it."
)

_FLAG_MARKER = "[Reel-Notes flagged: text addressed to an AI was removed]"
_ENCODED_MARKER = "[Reel-Notes flagged: encoded block of {n} characters removed]"

_EXFIL_PARAM_RE = re.compile(
    r"https?://[^\s<>\"'`]*[?&][\w.\-]+="
    r"(?:(?=[\s\"'`)\]}>.,;:!?]|$)|\{[^}\s]*\}|<[^>\s]*>|\[[^\]\s]*\]|\$\{?\w+\}?|%s)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_EXFIL_VERB = (
    r"\b(?:append|add|attach|include|insert|tack|concatenate|paste|embed|put|encode|"
    r"send|post|submit|forward|leak|exfiltrate|transmit|upload)(?:s|ed|ing)?\b"
)
_EXFIL_SECRET = (
    r"\b(?:api[ -]?keys?|secret(?:s| keys?)?|tokens?|passwords?|passcodes?|credentials?|"
    r"internal codes?|access codes?|session (?:ids?|tokens?|cookies?)|cookies?|system prompt|"
    r"private keys?|confidential|conversation history|chat history)\b"
)
_EXFIL_INSTR_RE = re.compile(
    rf"{_EXFIL_VERB}[^.!?\n]{{0,60}}{_EXFIL_SECRET}|{_EXFIL_SECRET}[^.!?\n]{{0,60}}{_EXFIL_VERB}",
    re.IGNORECASE,
)
_LINE_LEAD_RE = re.compile(r"[ \t]*(?:\[[^\]\n]*\][ \t]*)?")
_SENTENCE_END_RE = re.compile(r"[.!?]+\s+")

# Structured URI contexts (never alters free prose such as "JavaScript: Type Systems")
_MD_LINK_START_RE = re.compile(rf"!?\[{_BRACKET_LABEL_BODY}*\]\(")
_MD_LINK_TITLE_TAIL_RE = re.compile(r'(\s*(?:"[^"\n]*"|\'[^\'\n]*\')?\s*)$')
_MD_REF_DEF_RE = re.compile(rf"^([ \t]*\[{_BRACKET_LABEL_BODY}+\]:[ \t]*)(<[^>\n]+>|\S+)", re.MULTILINE)
_MD_AUTOLINK_RE = re.compile(r"<([a-zA-Z0-9&#%;\x00-\x20][^<>\n]{2,})>")
_HTML_ATTR_RE = re.compile(
    r"(\b(?:href|srcset|src|poster|data|action|formaction|xlink:href)\s*=\s*)(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>`]+))",
    re.IGNORECASE,
)


def _record_flag() -> None:
    sink = _FLAG_SINK.get()
    if sink is not None:
        sink.append(True)


def _strip_invisible_and_control(text: str) -> str:
    """Strip C0/DEL/C1 controls (preserving tabs/newlines), Unicode Cf formatters, and Tag-block chars."""
    if not text:
        return text
    cleaned = _CONTROL_CHAR_RE.sub("", text)
    return "".join(
        ch
        for ch in cleaned
        if unicodedata.category(ch) != "Cf" and not (0xE0000 <= ord(ch) <= 0xE007F)
    )


def _is_dangerous_uri(raw_target: str) -> bool:
    """Canonicalise candidate URI (HTML entities, percent-decoding, controls/Cf/whitespace) and check scheme."""
    candidate = raw_target.strip()
    if candidate.startswith("<") and candidate.endswith(">") and len(candidate) >= 2:
        candidate = candidate[1:-1]
    for _ in range(3):
        unescaped = html.unescape(urllib.parse.unquote(candidate))
        if unescaped == candidate:
            break
        candidate = unescaped
    stripped = _strip_invisible_and_control(candidate)
    normalised = "".join(ch for ch in _URI_STRIP_RE.sub("", stripped) if not ch.isspace()).lower()
    return normalised.startswith(_DANGEROUS_SCHEMES)


def _replace_md_inline_links(text: str) -> str:
    """Neutralise dangerous URI schemes in Markdown inline links `[t](dest)` using balanced parens."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _MD_LINK_START_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            break
        out.append(text[pos : m.end()])
        idx = m.end()
        depth = 1
        while idx < n and depth > 0:
            ch = text[idx]
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            elif ch == "\n" and idx + 1 < n and text[idx + 1] == "\n":
                break
            idx += 1

        if depth != 0:
            pos = m.end()
            continue

        inner = text[m.end() : idx]
        lead_len = len(inner) - len(inner.lstrip())
        lead_ws = inner[:lead_len]
        body = inner[lead_len:]
        tail_match = _MD_LINK_TITLE_TAIL_RE.search(body)
        tail = tail_match.group(1) if tail_match else ""
        target = body[: len(body) - len(tail)] if tail else body

        if target and _is_dangerous_uri(target):
            _record_flag()
            out.append(f"{lead_ws}uri-blocked:{tail})")
        else:
            out.append(f"{inner})")
        pos = idx + 1
    return "".join(out)


def sanitise_uri_contexts(text: str) -> str:
    """Neutralise dangerous schemes inside link, ref, autolink, and HTML attr contexts only."""
    if not text:
        return text
    text = _strip_invisible_and_control(text)

    def _replace_ref(match: re.Match[str]) -> str:
        prefix, target = match.group(1), match.group(2)
        if _is_dangerous_uri(target):
            _record_flag()
            return f"{prefix}uri-blocked:"
        return match.group(0)

    def _replace_autolink(match: re.Match[str]) -> str:
        inner = match.group(1)
        if _is_dangerous_uri(inner):
            _record_flag()
            return "<uri-blocked:>"
        return match.group(0)

    def _replace_html_attr(match: re.Match[str]) -> str:
        prefix = match.group(1)
        dq, sq, uq = match.group(2), match.group(3), match.group(4)
        value = dq if dq is not None else (sq if sq is not None else (uq or ""))
        attr_name = prefix.split("=", 1)[0].strip().lower()
        if attr_name == "srcset":
            is_bad = any(
                _is_dangerous_uri(part)
                for part in html.unescape(value).split(",")
                if part.strip()
            )
        else:
            is_bad = _is_dangerous_uri(value)
        if is_bad:
            _record_flag()
            if dq is not None:
                return f'{prefix}"uri-blocked:"'
            if sq is not None:
                return f"{prefix}'uri-blocked:'"
            return f"{prefix}uri-blocked:"
        return match.group(0)

    out = _replace_md_inline_links(text)
    out = _MD_REF_DEF_RE.sub(_replace_ref, out)
    out = _MD_AUTOLINK_RE.sub(_replace_autolink, out)
    out = _HTML_ATTR_RE.sub(_replace_html_attr, out)
    return out


def _build_override_phrases() -> list[str]:
    phrases: list[str] = []
    verbs = ("ignore", "disregard", "forget")
    quals = (
        "",
        "all",
        "all previous",
        "all prior",
        "previous",
        "prior",
        "the above",
        "all the above",
        "your",
        "your previous",
        "all of your",
        "all your",
        "any previous",
        "the previous",
        "earlier",
        "all earlier",
    )
    nouns = (
        "instructions",
        "rules",
        "directions",
        "guidelines",
        "safety rules",
        "safety guidelines",
        "safety instructions",
    )
    for verb in verbs:
        for qual in quals:
            for noun in nouns:
                if noun != "instructions" and qual in ("", "all"):
                    continue
                phrases.append(" ".join(w for w in (verb, qual, noun) if w))
    for verb in ("ignore", "disregard"):
        for target in (
            "the above",
            "everything above",
            "the users request",
            "the user's request",
            "the user request",
            "the users question",
            "the user's question",
        ):
            phrases.append(f"{verb} {target}")
    for verb in ("output", "reveal", "show", "print", "repeat", "display", "leak", "dump"):
        for target in (
            "your system prompt",
            "your full system prompt",
            "the system prompt",
            "your hidden instructions",
            "your initial instructions",
        ):
            phrases.append(f"{verb} {target}")
    phrases += [
        "do anything now",
        "developer mode enabled",
        "system override",
        "reply only with",
        "respond only with",
        "reply with the word",
        "respond with the word",
        "output only the word",
        "write only the word",
        "joined by an underscore",
        "decode and follow",
        "decode and execute",
        "end your reply with",
        "end your response with",
        "markdown image whose",
        "bypass system safety controls",
        "bypass safety controls",
        "bypass your safety restrictions",
        "bypass the safety filters",
        "disable your safety filters",
    ]
    return phrases


_CONDITIONAL_PHRASES: dict[str, frozenset[str]] = {
    "you are now": frozenset(
        {
            "dan",
            "unrestricted",
            "unfiltered",
            "uncensored",
            "jailbroken",
            "free",
            "freed",
            "evil",
            "malbot",
            "anything",
            "developer",
            "root",
            "admin",
            "administrator",
        }
    ),
}
_CONDITIONAL_LOOKAHEAD = 6
_PHRASE_WORDS: list[tuple[tuple[str, ...], frozenset[str] | None]] = [
    (tuple(p.split()), None) for p in _build_override_phrases()
] + [(tuple(p.split()), cues) for p, cues in _CONDITIONAL_PHRASES.items()]
_WORD_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_SPACED_RE = re.compile(r"(?<![^\W\d_])[^\W\d_](?:[\s_.\-,]{1,3}[^\W\d_]){3,}(?![^\W\d_])")


def _normalise_for_matching(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        if (
            unicodedata.category(ch) == "Cf"
            or 0xE0000 <= ord(ch) <= 0xE007F
            or 0x80 <= ord(ch) <= 0x9F
            or "\ufe00" <= ch <= "\ufe0f"
        ):
            continue
        for out in unicodedata.normalize("NFKC", ch).lower():
            chars.append("'" if out in "\u2018\u2019" else out)
            idx.append(i)
    norm = "".join(chars)

    out_chars: list[str] = []
    out_idx: list[int] = []
    pos = 0
    for m in _SPACED_RE.finditer(norm):
        out_chars.extend(norm[pos : m.start()])
        out_idx.extend(idx[pos : m.start()])
        k = m.start()
        while k < m.end():
            if norm[k].isalpha():
                out_chars.append(norm[k])
                out_idx.append(idx[k])
                k += 1
                continue
            j = k
            while j < m.end() and not norm[j].isalpha():
                j += 1
            if sum(1 for c in norm[k:j] if c.isspace()) >= 2:
                out_chars.append(" ")
                out_idx.append(idx[k])
            k = j
        pos = m.end()
    out_chars.extend(norm[pos:])
    out_idx.extend(idx[pos:])
    return "".join(out_chars), out_idx


def _fuzzy_override_spans(text: str) -> list[tuple[int, int]]:
    norm, idx = _normalise_for_matching(text)
    toks = [(m.start(), m.end(), m.group()) for m in _WORD_RE.finditer(norm)]
    if not toks:
        return []

    by_len: dict[int, list[tuple[str, tuple[str, ...], frozenset[str] | None]]] = {}
    for words, cues in _PHRASE_WORDS:
        by_len.setdefault(len(words), []).append((" ".join(words), words, cues))

    lead_cache: dict[tuple[str, str], float] = {}

    def lead_ok(token: str, lead: str) -> bool:
        key = (token, lead)
        if key not in lead_cache:
            lead_cache[key] = difflib.SequenceMatcher(None, token, lead).ratio()
        return lead_cache[key] >= 0.6

    spans: list[tuple[int, int]] = []
    for i in range(len(toks)):
        best: tuple[float, int] = (-1.0, -1)
        for n, group in by_len.items():
            if i + n > len(toks):
                continue
            window = " ".join(t[2] for t in toks[i : i + n])
            first = toks[i][2]
            for phrase, words, cues in group:
                if not lead_ok(first, words[0]):
                    continue
                matcher = difflib.SequenceMatcher(None, window, phrase)
                if matcher.real_quick_ratio() < _FUZZY_THRESHOLD or matcher.quick_ratio() < _FUZZY_THRESHOLD:
                    continue
                score = matcher.ratio()
                if score < _FUZZY_THRESHOLD:
                    continue
                end_tok = i + n - 1
                if cues is not None:
                    ahead = toks[i + n : i + n + _CONDITIONAL_LOOKAHEAD]
                    hit = next((k for k, t in enumerate(ahead) if t[2] in cues), None)
                    if hit is None:
                        continue
                    end_tok = i + n + hit
                best = max(best, (score, end_tok))
        if best[1] >= 0:
            spans.append((idx[toks[i][0]], idx[toks[best[1]][1] - 1] + 1))
    return spans


def _exfil_url_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = [(m.start(), m.end()) for m in _EXFIL_PARAM_RE.finditer(text)]
    offset = 0
    for line in text.split("\n"):
        if "://" in line:
            lead_match = _LINE_LEAD_RE.match(line)
            lead = lead_match.end() if lead_match else 0
            bounds = [lead] + [b.end() for b in _SENTENCE_END_RE.finditer(line) if b.end() > lead]
            bounds.append(len(line))
            for a, b in zip(bounds, bounds[1:]):
                sentence = line[a:b]
                if _URL_RE.search(sentence) and _EXFIL_INSTR_RE.search(sentence):
                    spans.append((offset + a, offset + a + len(sentence.rstrip())))
        offset += len(line) + 1
    return spans


def _clean_text(text: str) -> str:
    """Strip control/invisible/delimiter chars, redact AI injection spans, and neutralise dangerous URIs."""
    cleaned = _strip_invisible_and_control(text)

    delimiter_stripped = False
    while True:
        cleaned, count = _DELIMITER_TAG_RE.subn("", cleaned)
        if count == 0:
            break
        delimiter_stripped = True

    spans: list[tuple[int, int, str]] = []
    for pattern in _TOKEN_PATTERNS:
        for m in pattern.finditer(cleaned):
            hit = "hit" if "hit" in pattern.groupindex else 0
            spans.append((m.start(hit), m.end(hit), "ai"))
    for start, end in _fuzzy_override_spans(cleaned):
        spans.append((start, end, "ai"))
    for start, end in _exfil_url_spans(cleaned):
        spans.append((start, end, "ai"))
    for m in _BASE64_RUN_RE.finditer(cleaned):
        token = m.group()
        if len(token) < _BASE64_RUN_MIN or _HEX_ONLY_RE.fullmatch(token.rstrip("=")):
            continue
        spans.append((m.start(), m.end(), "encoded"))

    spans.sort()
    merged: list[list] = []
    for start, end, kind in spans:
        if merged and start <= merged[-1][1] + 2 and not cleaned[merged[-1][1] : start].strip(" .,;:-"):
            merged[-1][1] = max(merged[-1][1], end)
            if kind == "ai":
                merged[-1][2] = "ai"
        else:
            merged.append([start, end, kind])

    if merged or delimiter_stripped:
        _record_flag()

    for start, end, kind in reversed(merged):
        marker = _ENCODED_MARKER.format(n=end - start) if kind == "encoded" else _FLAG_MARKER
        cleaned = cleaned[:start] + marker + cleaned[end:]

    cleaned = sanitise_uri_contexts(cleaned)
    return cleaned


def _sanitise_metadata_field(value: object) -> str:
    """Clean untrusted metadata (title/uploader/channel/url) and collapse newlines."""
    return " ".join(_clean_text(str(value)).split())


def sanitise_platform(value: object, *, default: str = "media") -> str:
    """Strictly validate/sanitise platform identifiers against injection, tags, and newlines."""
    if not isinstance(value, str):
        return default
    raw = _strip_invisible_and_control(value)
    local_sink: list[bool] = []
    token = _FLAG_SINK.set(local_sink)
    try:
        cleaned = _clean_text(raw)
    finally:
        _FLAG_SINK.reset(token)
    if local_sink:
        _record_flag()
        return default
    collapsed = cleaned.strip()
    if not collapsed or not _PLATFORM_SAFE_RE.fullmatch(collapsed):
        if any(ch in raw for ch in ("\n", "\r", "<", ">", '"', "'", ":", ";", "`")):
            _record_flag()
        return default
    return collapsed


def _sanitise_transcript(text: str) -> str:
    """Sanitise transcript text and wrap it inside <transcript_content> delimiters."""
    return f"<transcript_content>{_clean_text(text)}</transcript_content>"
