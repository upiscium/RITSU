"""``.env`` parsing, masking and key-level diffs.

Secret values never appear in error messages, diffs, audit records or reprs:
errors carry line numbers only, diffs carry key names only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

MASK = "••••"
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASS|KEY|CREDENTIAL|PRIVATE", re.IGNORECASE
)
_NEEDS_QUOTES = re.compile(r"[\s#\"'\\]")


class EnvError(ValueError):
    """Invalid .env content. The message never includes values."""


@dataclass(frozen=True)
class Line:
    key: str | None  # None for blank lines and comments
    value: str | None = None
    raw: str = ""

    def __repr__(self) -> str:  # never expose values
        return f"Line(key={self.key!r})"


@dataclass(frozen=True)
class ChangeSet:
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(sorted({*self.added, *self.removed, *self.changed}))

    @property
    def empty(self) -> bool:
        return not self.keys


def is_secret_key(key: str) -> bool:
    return bool(_SECRET_RE.search(key))


def _unquote(raw: str, lineno: int) -> str:
    if raw[:1] == '"':
        if len(raw) < 2 or raw[-1] != '"':
            raise EnvError(f"line {lineno}: unterminated double quote")
        inner = raw[1:-1]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    if raw[:1] == "'":
        if len(raw) < 2 or raw[-1] != "'":
            raise EnvError(f"line {lineno}: unterminated single quote")
        return raw[1:-1]
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def _quote(value: str) -> str:
    if value == "" or _NEEDS_QUOTES.search(value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return value


def parse_env(text: str) -> list[Line]:
    lines: list[Line] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            lines.append(Line(None, None, raw))
            continue
        if s.startswith("export "):
            s = s[7:].lstrip()
        key, sep, rest = s.partition("=")
        if not sep:
            raise EnvError(f"line {lineno}: expected KEY=VALUE")
        key = key.strip()
        if not _KEY_RE.fullmatch(key):
            raise EnvError(f"line {lineno}: invalid key name")
        if key in seen:
            raise EnvError(f"line {lineno}: duplicate key {key}")
        seen.add(key)
        lines.append(Line(key, _unquote(rest.strip(), lineno), raw))
    return lines


def render(lines: list[Line]) -> str:
    return "".join(ln.raw + "\n" for ln in lines)


def values(lines: list[Line]) -> dict[str, str]:
    return {ln.key: ln.value or "" for ln in lines if ln.key is not None}


def masked_view(lines: list[Line]) -> list[tuple[str, str]]:
    return [
        (ln.key, MASK if is_secret_key(ln.key) else (ln.value or ""))
        for ln in lines
        if ln.key is not None
    ]


def secret_values(lines: list[Line]) -> set[str]:
    return {
        ln.value
        for ln in lines
        if ln.key is not None
        and is_secret_key(ln.key)
        and ln.value
        and len(ln.value) >= 4
    }


def scrub(text: str, secrets: set[str], limit: int = 500) -> str:
    """Remove known secret values from free text (e.g. tool error output)."""
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(s, MASK)
    return text[:limit]


def apply_edits(lines: list[Line], edits: Mapping[str, str | None]) -> list[Line]:
    """``None`` deletes a key, ``MASK`` leaves it unchanged, anything else sets it."""
    existing = {ln.key for ln in lines if ln.key is not None}
    out: list[Line] = []
    for ln in lines:
        if ln.key is None or ln.key not in edits:
            out.append(ln)
            continue
        new = edits[ln.key]
        if new is None:
            continue
        if new == MASK:
            out.append(ln)
            continue
        out.append(Line(ln.key, new, f"{ln.key}={_quote(new)}"))
    for key, new in edits.items():
        if key in existing:
            continue
        if not _KEY_RE.fullmatch(key):
            raise EnvError("invalid key name in edit")
        if new is None or new == MASK:
            raise EnvError(f"cannot add {key} without a value")
        out.append(Line(key, new, f"{key}={_quote(new)}"))
    return out


def diff(old: list[Line], new: list[Line]) -> ChangeSet:
    a, b = values(old), values(new)
    return ChangeSet(
        added=tuple(sorted(b.keys() - a.keys())),
        removed=tuple(sorted(a.keys() - b.keys())),
        changed=tuple(sorted(k for k in a.keys() & b.keys() if a[k] != b[k])),
    )
