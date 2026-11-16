"""Shared content policy applied before data reaches the model, SQLite or traces.

Pattern matching is not DLP: it catches known credential formats and configured identifiers only.
"""

import hashlib
import hmac
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

POLICY_VERSION = "sanitize-v2"
MAX_INPUT_CHARS = 200_000
REDACTED = "[REDACTED]"

SECRET_PARAM_NAMES = frozenset(
    {
        "private_token",
        "access_token",
        "job_token",
        "token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "pwd",
        "signature",
        "sig",
        "auth",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
    }
)

_SECRET_PARAM = "|".join(re.escape(n) for n in sorted(SECRET_PARAM_NAMES, key=len, reverse=True))
_KEYWORD = r"password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|session[_-]?id"

_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z ]{0,40}PRIVATE KEY-----")
PEM_MAX_LINES = 200


def _redact_pem(text: str) -> tuple[str, int]:
    """Linear line scan: a BEGIN marker starts redaction until its END marker or PEM_MAX_LINES lines."""
    out: list[str] = []
    count, inside = 0, 0
    for line in text.split("\n"):
        if inside:
            inside -= 1
            if _PEM_END.search(line):
                inside = 0
            continue
        if _PEM_BEGIN.search(line):
            out.append("[REDACTED PRIVATE KEY]")
            count += 1
            inside = 0 if _PEM_END.search(line) else PEM_MAX_LINES
            continue
        out.append(line)
    return "\n".join(out), count


_PREFIX_RULES = [
    re.compile(p)
    for p in (
        r"\bgl(?:pat|ptt|dt|rt|cbt|soat|ft|imt|oas)-[A-Za-z0-9_-]{10,}",
        r"\bsk-(?:or-v1|ant-[a-z0-9]+)-[A-Za-z0-9_-]{10,}",
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
        r"\bxox[abprs]-[A-Za-z0-9-]{6,}",
        r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
        r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    )
]
_VALUE_RULES = [
    re.compile(r"(?im)^(\s*(?:proxy-)?authorization\s*:\s*)([^\n]+)$"),
    re.compile(r"(?im)^(\s*(?:set-)?cookie\s*:\s*)([^\n]+)$"),
    re.compile(r"(?i)\b((?:bearer|basic)\s+)([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,20}://)([^/\s:@]{1,256}:[^/\s@]{1,256})(@)"),
    re.compile(rf"(?i)([?&](?:{_SECRET_PARAM})=)([^&\s#\"']+)"),
    re.compile(
        rf"(?i)(\b[A-Za-z0-9_.-]{{0,40}}(?:{_KEYWORD})[A-Za-z0-9_.-]{{0,40}}\"?\s*[:=]\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}}\])]+)"
    ),
]
_EMAIL = re.compile(
    r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}\b"
)
_PSEUDONYM_DOMAIN = "@pseudonym.invalid"
_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")


_ESCAPE_SEQUENCE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]{0,2048}(?:\x07|\x1b\\)|[@-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def strip_control(text: str) -> str:
    """Remove terminal escape sequences and control characters (keep newline and tab)."""
    return _CONTROL.sub("", _ESCAPE_SEQUENCE.sub("", text))


class PolicyError(Exception):
    pass


@dataclass(frozen=True)
class Cleaned:
    text: str | None
    redactions: int
    withheld_reason: str | None = None
    withheld_lines: int = 0
    cut: bool = False


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _looks_like_card(text: str) -> bool:
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if len(digits) in (15, 16) and digits[0] in "3456" and _luhn_ok(digits):
            return True
    return False


def _redact_value(m: re.Match[str]) -> str | None:
    value = m.group(2)
    if value.strip("\"'") == REDACTED:
        return None
    quote = value[0] if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0] else ""
    return m.group(1) + quote + REDACTED + quote + (m.group(3) if m.lastindex == 3 else "")


class Sanitizer:
    def __init__(
        self,
        key: bytes,
        pseudonymize_patterns: Mapping[str, str] | None = None,
        forbidden_patterns: Mapping[str, str] | None = None,
    ) -> None:
        self._key = key
        self._pseudonymize = {n: re.compile(p) for n, p in (pseudonymize_patterns or {}).items()}
        self._forbidden = {n: re.compile(p) for n, p in (forbidden_patterns or {}).items()}

    def clean(self, text: str) -> Cleaned:
        """Redact secrets and pseudonymize ids. Lines with forbidden data are withheld, not the whole text.

        Over MAX_INPUT_CHARS only the start and the end are kept, which also bounds the regex work.
        """
        try:
            cut = len(text) > MAX_INPUT_CHARS
            if cut:
                half = MAX_INPUT_CHARS // 2
                text = text[:half] + "\n[... middle cut before sanitizing ...]\n" + text[-half:]
            text = strip_control(text)
            lines = text.split("\n")
            withheld = 0
            for i, line in enumerate(lines):
                reason = self._forbidden_reason(line)
                if reason:
                    lines[i] = f"[line withheld: {reason}]"
                    withheld += 1
            cleaned = self._redact("\n".join(lines))
            return Cleaned(cleaned.text, cleaned.redactions, None, withheld, cut)
        except Exception:
            return Cleaned(None, 0, "sanitizer_error")

    def _forbidden_reason(self, text: str) -> str | None:
        if _looks_like_card(text):
            return "forbidden:payment_card"
        return next((f"forbidden:{n}" for n, rx in self._forbidden.items() if rx.search(text)), None)

    def _pseudonym(self, value: str) -> str:
        return hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest()[:10]

    def _redact(self, text: str) -> Cleaned:
        count = 0

        def sub(rx: re.Pattern[str], repl: Callable[[re.Match[str]], str | None], s: str) -> str:
            def apply(m: re.Match[str]) -> str:
                nonlocal count
                out = repl(m)
                if out is None:
                    return m.group()
                count += 1
                return out

            return rx.sub(apply, s)

        text, pem_count = _redact_pem(text)
        count += pem_count
        for rx in _PREFIX_RULES:
            text = sub(rx, lambda m: REDACTED, text)
        for rx in _VALUE_RULES:
            text = sub(rx, _redact_value, text)
        text = sub(
            _EMAIL,
            lambda m: (
                None
                if m.group().endswith(_PSEUDONYM_DOMAIN)
                else f"user-{self._pseudonym(m.group().lower())}{_PSEUDONYM_DOMAIN}"
            ),
            text,
        )
        for name, rx in self._pseudonymize.items():

            def label(m: re.Match[str], name: str = name) -> str:
                return f"{name}-{self._pseudonym(m.group())}"

            text = sub(rx, label, text)
        return Cleaned(text, count)


def safe_reference_url(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if not host:
            return None
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return None


def _origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise PolicyError(f"only https is allowed, got {parts.scheme!r}")
    if parts.username or parts.password:
        raise PolicyError("credentials in URL are not allowed")
    if not parts.hostname:
        raise PolicyError("URL has no host")
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    return f"https://{parts.hostname.lower()}{port}"


def check_origin(url: str, allowed: Collection[str]) -> None:
    try:
        origin = _origin(url)
    except ValueError as exc:
        raise PolicyError(f"invalid URL: {exc}") from None
    if origin not in {a.lower().rstrip("/") for a in allowed}:
        raise PolicyError(f"origin {origin} is not allowed")


def check_redirect(src: str, dst: str, allowed: Collection[str]) -> None:
    check_origin(dst, allowed)
    if _origin(src) != _origin(dst):
        raise PolicyError("cross-origin redirect is not allowed")
