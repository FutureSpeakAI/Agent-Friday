"""The small type language /api/v1 declares its requests and responses in (NS-31.1-3).

Stdlib only, no new dependency. A type checks a JSON value and returns where it is wrong ("$.cards[0].id: expected
string, got int"), and describes itself as plain JSON for the contract served at GET /api/v1 and kept in
docs/api/v1.json. Objects are closed by default: a field the type does not declare is an error, so an answer can
never grow a field (a path, a secret) that the contract does not show.

Tests: tests/unit/test_api_types.py; the routes that use it: routes/api_v1.py.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    return type(v).__name__


class T:
    """A JSON type. check() lists what is wrong; describe() says what it is."""
    name = "json"
    nullable = False

    def check(self, value: Any, at: str = "$") -> List[str]:
        if value is None:
            return [] if self.nullable else ["%s: expected %s, got null" % (at, self.name)]
        return self._type_errors(value, at)

    def _type_errors(self, value: Any, at: str) -> List[str]:
        return []

    def describe(self) -> Dict[str, Any]:
        d = self._describe()
        if self.nullable:
            d["nullable"] = True
        return d

    def _describe(self) -> Dict[str, Any]:
        return {"type": self.name}


class Json(T):
    """Any JSON value (for the few places whose shape is the caller's own, never for new fields)."""
    name = "json"
    nullable = True

    def describe(self) -> Dict[str, Any]:
        return {"type": "json"}


class Str(T):
    name = "string"

    def _type_errors(self, value, at):
        return [] if isinstance(value, str) else ["%s: expected string, got %s" % (at, _kind(value))]


class Int(T):
    name = "integer"

    def _type_errors(self, value, at):
        ok = isinstance(value, int) and not isinstance(value, bool)
        return [] if ok else ["%s: expected integer, got %s" % (at, _kind(value))]


class Num(T):
    name = "number"

    def _type_errors(self, value, at):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return [] if ok else ["%s: expected number, got %s" % (at, _kind(value))]


class Bool(T):
    name = "boolean"

    def _type_errors(self, value, at):
        return [] if isinstance(value, bool) else ["%s: expected boolean, got %s" % (at, _kind(value))]


class Nullable(T):
    """The inner type, or null."""

    def __init__(self, inner: T):
        self.inner = inner
        self.name = inner.name
        self.nullable = True

    def _type_errors(self, value, at):
        return self.inner._type_errors(value, at)

    def _describe(self):
        return self.inner._describe()


class ListOf(T):
    name = "array"

    def __init__(self, items: T):
        self.items = items

    def _type_errors(self, value, at):
        if not isinstance(value, list):
            return ["%s: expected array, got %s" % (at, _kind(value))]
        out: List[str] = []
        for i, v in enumerate(value):
            out.extend(self.items.check(v, "%s[%d]" % (at, i)))
        return out

    def _describe(self):
        return {"type": "array", "items": self.items.describe()}


class Obj(T):
    name = "object"

    def __init__(self, fields: Dict[str, T], *, optional: Optional[Iterable[str]] = None, open: bool = False):
        self.fields = dict(fields)
        self.optional = set(optional or ())
        self.open = bool(open)

    def _type_errors(self, value, at):
        if not isinstance(value, dict):
            return ["%s: expected object, got %s" % (at, _kind(value))]
        out: List[str] = []
        for k, typ in self.fields.items():
            if k not in value:
                if k not in self.optional:
                    out.append("%s.%s: missing" % (at, k))
                continue
            out.extend(typ.check(value[k], "%s.%s" % (at, k)))
        if not self.open:
            out.extend("%s.%s: not in the declared type" % (at, k) for k in value if k not in self.fields)
        return out

    def _describe(self):
        return {"type": "object", "open": self.open,
                "fields": {k: v.describe() for k, v in self.fields.items()},
                "optional": sorted(self.optional)}
