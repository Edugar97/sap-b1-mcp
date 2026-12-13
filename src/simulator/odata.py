"""A small OData v3 query interpreter for the simulator.

Supports what the client sends: ``$filter`` with eq / ne / gt / ge / lt / le,
``and`` / ``or`` / ``not``, parentheses, ``substringof('text', Field)``,
string / number / null / true / false literals; ``$select``, ``$orderby``
(several keys, asc / desc), ``$top`` and ``$skip``.

Dates are compared on their first ten characters (YYYY-MM-DD), so a filter
literal '2030-01-31' matches a stored '2030-01-31T00:00:00Z'.
"""
from __future__ import annotations

import re
from typing import Any, Callable

Predicate = Callable[[dict[str, Any]], bool]

_TOKEN = re.compile(r"""
    \s*(?:
      (?P<str>'(?:[^']|'')*')
    | (?P<num>-?\d+(?:\.\d+)?)
    | (?P<lp>\() | (?P<rp>\)) | (?P<comma>,)
    | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
    )""", re.VERBOSE)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COMPARE = {"eq", "ne", "gt", "ge", "lt", "le"}


class ODataError(ValueError):
    """Unsupported or malformed query option."""


def _tokens(text: str) -> list[tuple[str, Any]]:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ODataError(f"Cannot parse $filter near {text[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        value = m.group(kind)
        if kind == "str":
            out.append(("lit", value[1:-1].replace("''", "'")))
        elif kind == "num":
            out.append(("lit", float(value) if "." in value else int(value)))
        elif kind == "word":
            low = value.lower()
            if low in ("null", "true", "false"):
                out.append(("lit", {"null": None, "true": True, "false": False}[low]))
            elif low in ("and", "or", "not") or low in _COMPARE:
                out.append(("op", low))
            else:
                out.append(("name", value))
        else:
            out.append((kind, value))
    return out


def _comparable(a: Any, b: Any) -> tuple[Any, Any]:
    if isinstance(a, str) and isinstance(b, str) and _DATE.match(a) and _DATE.match(b):
        return a[:10], b[:10]
    return a, b


def _compare(op: str, a: Any, b: Any) -> bool:
    if op in ("eq", "ne"):
        a, b = _comparable(a, b)
        return (a == b) if op == "eq" else (a != b)
    if a is None or b is None:
        return False
    a, b = _comparable(a, b)
    try:
        return {"gt": a > b, "ge": a >= b, "lt": a < b, "le": a <= b}[op]
    except TypeError:
        return False


class _Parser:
    def __init__(self, text: str) -> None:
        self.toks = _tokens(text)
        self.i = 0

    def peek(self) -> tuple[str, Any] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, kind: str, value: Any = None) -> Any:
        tok = self.peek()
        if tok is None or tok[0] != kind or (value is not None and tok[1] != value):
            raise ODataError(f"Unexpected token in $filter: {tok!r}")
        self.i += 1
        return tok[1]

    def parse(self) -> Predicate:
        pred = self.or_expr()
        if self.peek() is not None:
            raise ODataError(f"Unexpected token in $filter: {self.peek()!r}")
        return pred

    def or_expr(self) -> Predicate:
        left = self.and_expr()
        while self.peek() == ("op", "or"):
            self.i += 1
            right = self.and_expr()
            left = (lambda l, r: lambda row: l(row) or r(row))(left, right)
        return left

    def and_expr(self) -> Predicate:
        left = self.unary()
        while self.peek() == ("op", "and"):
            self.i += 1
            right = self.unary()
            left = (lambda l, r: lambda row: l(row) and r(row))(left, right)
        return left

    def unary(self) -> Predicate:
        if self.peek() == ("op", "not"):
            self.i += 1
            inner = self.unary()
            return lambda row: not inner(row)
        if self.peek() and self.peek()[0] == "lp":
            self.i += 1
            inner = self.or_expr()
            self.take("rp")
            return inner
        return self.comparison()

    def operand(self) -> Callable[[dict[str, Any]], Any]:
        kind, value = self.peek() or (None, None)
        if kind == "lit":
            self.i += 1
            return lambda row: value
        if kind == "name":
            self.i += 1
            if value.lower() == "substringof" and self.peek() and self.peek()[0] == "lp":
                self.take("lp")
                needle = self.operand()
                self.take("comma")
                hay = self.operand()
                self.take("rp")
                return lambda row: (isinstance(hay(row), str)
                                    and str(needle(row)) in hay(row))
            return lambda row: row.get(value)
        raise ODataError(f"Unexpected token in $filter: {self.peek()!r}")

    def comparison(self) -> Predicate:
        left = self.operand()
        tok = self.peek()
        if tok and tok[0] == "op" and tok[1] in _COMPARE:
            self.i += 1
            right = self.operand()
            return lambda row: _compare(tok[1], left(row), right(row))
        return lambda row: bool(left(row))     # e.g. a bare substringof(...)


def parse_filter(text: str | None) -> Predicate:
    if not text:
        return lambda row: True
    return _Parser(text).parse()


def apply_orderby(rows: list[dict[str, Any]], text: str | None) -> list[dict[str, Any]]:
    if not text:
        return rows
    keys = []
    for part in text.split(","):
        bits = part.split()
        if not bits or len(bits) > 2 or (len(bits) == 2 and bits[1].lower() not in ("asc", "desc")):
            raise ODataError(f"Bad $orderby {text!r}")
        keys.append((bits[0], len(bits) == 2 and bits[1].lower() == "desc"))
    out = list(rows)
    # Stable sort, last key first. NULL sorts as the smallest value, like HANA:
    # first in ascending order, last in descending order.
    for field, desc in reversed(keys):
        out.sort(key=lambda r: (r.get(field) is not None, r.get(field)), reverse=desc)
    return out


def apply_select(row: dict[str, Any], text: str | None) -> dict[str, Any]:
    if not text:
        return dict(row)
    fields = [f.strip() for f in text.split(",") if f.strip()]
    return {f: row.get(f) for f in fields}
