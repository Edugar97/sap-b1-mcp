"""Catalog of approved SQL queries and the validation shared by the MCP server
and ``scripts/register_queries.py``.

The catalog lives in ``queries/catalog.toml``; each entry points to one ``.sql``
file in the same folder. Only codes with the ``MCP_`` prefix are accepted, so
queries created in SAP by other means can never be run or modified from here.

Nothing in this module talks to SAP.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

CODE_PREFIX = "MCP_"
CODE_PATTERN = re.compile(r"MCP_[A-Z0-9_]{1,26}")  # 30 characters at most
PARAM_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,29}")
PARAM_TYPES = ("date", "int", "decimal", "text", "pattern")
# "pattern" is text used with LIKE: '%' matches anything, so '%' means "all".
# It must not be empty (an empty pattern would silently match nothing).
_TEXT_TYPES = ("text", "pattern")
TEXT_DEFAULT_MAX_LENGTH = 50
TEXT_HARD_MAX_LENGTH = 254
NAME_MAX_LENGTH = 100

# Characters that would break out of a ParamList value or its key=value&... syntax.
_TEXT_FORBIDDEN = set("'&=\\")
_INT_PATTERN = re.compile(r"-?\d{1,18}")
_DECIMAL_PATTERN = re.compile(r"-?\d{1,15}(\.\d{1,6})?")
_DATE_PATTERN = re.compile(r"\d{8}")

# Keywords that never belong in a read-only query. The first-token check
# already blocks other statement types; these catch SELECT ... INTO,
# SELECT ... FOR UPDATE and anything smuggled inside a SELECT.
_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|UPSERT|CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|"
    r"EXEC|EXECUTE|CALL|INTO|LOCK|COMMIT|ROLLBACK)\b", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")


class QueryCatalogError(Exception):
    """Invalid catalog, SQL text or parameter value."""


# --------------------------------------------------------------------------- #
# SQL validation
# --------------------------------------------------------------------------- #
def _scan(sql: str) -> tuple[str, str]:
    """Return ``(without_comments, code_only)`` for ``sql``.

    ``without_comments`` is the SQL with ``--`` and ``/* */`` comments removed
    (string literals and quoted identifiers untouched). ``code_only`` is the
    same text with the *contents* of literals and quoted identifiers blanked,
    so keyword and ``;`` checks only see real SQL.
    """
    out: list[str] = []
    code: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            i = n if end == -1 else end  # keep the newline itself
            continue
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                raise QueryCatalogError("Unterminated /* comment */ in SQL")
            out.append(" ")
            code.append(" ")
            i = end + 2
            continue
        if ch in ("'", '"'):
            j = i + 1
            while True:
                if j >= n:
                    raise QueryCatalogError("Unterminated quoted text in SQL")
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:  # doubled quote = escaped
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            code.append(ch + " " * (j - i - 1) + ch)
            i = j + 1
            continue
        out.append(ch)
        code.append(ch)
        i += 1
    return "".join(out), "".join(code)


def validate_select_sql(sql: str) -> str:
    """Check that ``sql`` is exactly one SELECT statement and return it cleaned.

    Comments are removed (and ignored by every check), blank lines dropped and
    a single trailing ``;`` removed. Raises QueryCatalogError otherwise.
    """
    clean, code = _scan(sql)
    stripped = code.strip()
    if not stripped:
        raise QueryCatalogError("SQL is empty")
    body = stripped[:-1] if stripped.endswith(";") else stripped
    if ";" in body:
        raise QueryCatalogError("Only one SQL statement is allowed (found ';')")
    first = re.match(r"\w+", body)
    if not first or first.group(0).upper() != "SELECT":
        raise QueryCatalogError("Only SELECT statements are allowed")
    bad = _FORBIDDEN_KEYWORDS.search(body)
    if bad:
        raise QueryCatalogError(f"Keyword {bad.group(1).upper()!r} is not allowed in a query")

    text = clean.strip()
    if text.endswith(";"):
        text = text[:-1]
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line.strip())


def sql_placeholders(sql: str) -> list[str]:
    """Distinct ``:Name`` placeholders outside literals and comments, in order."""
    _, code = _scan(sql)
    seen: list[str] = []
    for name in _PLACEHOLDER.findall(code):
        if name not in seen:
            seen.append(name)
    return seen


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QueryParam:
    name: str
    type: str
    description: str = ""
    max_length: int = TEXT_DEFAULT_MAX_LENGTH


@dataclass(frozen=True)
class MonthRollup:
    """Adds per-day rows up per year and month in Python (the Service Layer
    refuses functions such as YEAR() in GROUP BY)."""
    date_column: str
    year_column: str
    month_column: str
    sum_columns: tuple[str, ...]

    def apply(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        groups: dict[tuple[int, int], dict[str, Any]] = {}
        for row in rows:
            text = re.sub(r"\D", "", str(row.get(self.date_column) or ""))[:8]
            if len(text) < 6:
                continue
            key = (int(text[:4]), int(text[4:6]))
            group = groups.setdefault(key, {self.year_column: key[0], self.month_column: key[1],
                                            **{c: 0 for c in self.sum_columns}})
            for column in self.sum_columns:
                group[column] += row.get(column) or 0
        for group in groups.values():
            for column in self.sum_columns:
                if isinstance(group[column], float):
                    group[column] = round(group[column], 6)
        return [groups[k] for k in sorted(groups)]


@dataclass(frozen=True)
class ApprovedQuery:
    code: str
    name: str
    description: str
    sql: str
    params: tuple[QueryParam, ...] = field(default_factory=tuple)
    month_rollup: MonthRollup | None = None

    @property
    def param_names(self) -> str:
        """Value for the SAP ``ParamList`` field when registering the query."""
        return ",".join(p.name for p in self.params)

    def describe(self) -> dict[str, Any]:
        return {
            "code": self.code, "name": self.name, "description": self.description,
            "params": {p.name: {"type": p.type, "description": p.description,
                                **({"max_length": p.max_length} if p.type in _TEXT_TYPES
                                   else {})}
                       for p in self.params},
            "sql": self.sql,
        }


def check_code(code: str) -> str:
    if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
        raise QueryCatalogError(
            f"Invalid query code {code!r}: must start with {CODE_PREFIX} and use only "
            "A-Z, 0-9 and _ (30 characters at most)")
    return code


def _parse_param(code: str, name: str, spec: Any) -> QueryParam:
    if not PARAM_NAME_PATTERN.fullmatch(name):
        raise QueryCatalogError(f"{code}: invalid parameter name {name!r}")
    if not isinstance(spec, dict):
        raise QueryCatalogError(f"{code}: parameter {name} must be a table")
    ptype = spec.get("type")
    if ptype not in PARAM_TYPES:
        raise QueryCatalogError(
            f"{code}: parameter {name} has type {ptype!r}; expected one of {PARAM_TYPES}")
    max_length = spec.get("max_length", TEXT_DEFAULT_MAX_LENGTH)
    if (not isinstance(max_length, int) or isinstance(max_length, bool)
            or not 1 <= max_length <= TEXT_HARD_MAX_LENGTH):
        raise QueryCatalogError(
            f"{code}: parameter {name} max_length must be 1..{TEXT_HARD_MAX_LENGTH}")
    return QueryParam(name, ptype, str(spec.get("description", "")), max_length)


def load_catalog(catalog_path: Path) -> dict[str, ApprovedQuery]:
    """Load and fully validate ``catalog.toml``; keys are query codes."""
    catalog_path = Path(catalog_path)
    try:
        data = tomllib.loads(catalog_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise QueryCatalogError(f"Query catalog not found: {catalog_path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise QueryCatalogError(f"Invalid query catalog {catalog_path.name}: {exc}") from None

    queries: dict[str, ApprovedQuery] = {}
    for entry in data.get("query", []):
        code = check_code(entry.get("code"))
        if code in queries:
            raise QueryCatalogError(f"Duplicate query code {code}")
        name = str(entry.get("name", "")).strip()
        if not name or len(name) > NAME_MAX_LENGTH:
            raise QueryCatalogError(f"{code}: name is required (max {NAME_MAX_LENGTH} chars)")
        file_name = str(entry.get("file", ""))
        sql_path = (catalog_path.parent / file_name).resolve()
        if (sql_path.parent != catalog_path.parent.resolve()
                or sql_path.suffix.lower() != ".sql"):
            raise QueryCatalogError(f"{code}: file must be a .sql file next to the catalog")
        try:
            raw_sql = sql_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise QueryCatalogError(f"{code}: SQL file not found: {file_name}") from None
        try:
            sql = validate_select_sql(raw_sql)
        except QueryCatalogError as exc:
            raise QueryCatalogError(f"{code}: {exc}") from None

        params = tuple(_parse_param(code, pname, spec)
                       for pname, spec in (entry.get("params") or {}).items())
        declared = {p.name for p in params}
        used = set(sql_placeholders(sql))
        if declared != used:
            raise QueryCatalogError(
                f"{code}: parameters in catalog {sorted(declared)} do not match "
                f"placeholders in SQL {sorted(used)}")
        queries[code] = ApprovedQuery(code, name, str(entry.get("description", "")).strip(),
                                      sql, params, _parse_rollup(code, entry.get("month_rollup")))
    return queries


def _parse_rollup(code: str, spec: Any) -> MonthRollup | None:
    if spec is None:
        return None
    if not isinstance(spec, dict):
        raise QueryCatalogError(f"{code}: month_rollup must be a table")
    names = [spec.get(k) for k in ("date_column", "year_column", "month_column")]
    sums = spec.get("sum_columns") or []
    if not all(isinstance(n, str) and PARAM_NAME_PATTERN.fullmatch(n) for n in names + list(sums)):
        raise QueryCatalogError(f"{code}: month_rollup needs date_column, year_column, "
                                "month_column and sum_columns (plain column names)")
    return MonthRollup(names[0], names[1], names[2], tuple(sums))


# --------------------------------------------------------------------------- #
# Parameter values -> ParamList
# --------------------------------------------------------------------------- #
def _format_value(param: QueryParam, value: Any) -> str:
    """Validate one value against its declared type and return its ParamList form."""
    label = f"Parameter {param.name} ({param.type})"
    if isinstance(value, bool) or value is None:
        raise QueryCatalogError(f"{label}: a value is required")

    if param.type == "date":
        text = str(value).strip() if isinstance(value, str) else ""
        if not _DATE_PATTERN.fullmatch(text):
            raise QueryCatalogError(f"{label}: expected YYYYMMDD, got {value!r}")
        try:
            datetime.strptime(text, "%Y%m%d")
        except ValueError:
            raise QueryCatalogError(f"{label}: {text} is not a real date") from None
        return f"'{text}'"

    if param.type == "int":
        text = str(value).strip() if isinstance(value, (int, str)) else ""
        if not _INT_PATTERN.fullmatch(text):
            raise QueryCatalogError(f"{label}: expected a whole number, got {value!r}")
        return str(int(text))

    if param.type == "decimal":
        if isinstance(value, (int, float, Decimal)):
            try:
                dec = Decimal(str(value))
            except InvalidOperation:
                dec = None
            text = format(dec, "f") if dec is not None and dec.is_finite() else ""
        elif isinstance(value, str):
            text = value.strip()
        else:
            text = ""
        if not _DECIMAL_PATTERN.fullmatch(text):
            raise QueryCatalogError(
                f"{label}: expected a number like 123.45 (max 6 decimals), got {value!r}")
        return text

    # text / pattern
    if not isinstance(value, str):
        raise QueryCatalogError(f"{label}: expected text, got {type(value).__name__}")
    if param.type == "pattern" and not value:
        raise QueryCatalogError(f"{label}: use '%' for all, not an empty value")
    if len(value) > param.max_length:
        raise QueryCatalogError(f"{label}: longer than {param.max_length} characters")
    bad = sorted({c for c in value if c in _TEXT_FORBIDDEN or ord(c) < 32 or ord(c) == 127})
    if bad:
        raise QueryCatalogError(
            f"{label}: characters {bad!r} are not allowed (' & = \\ and control characters)")
    # The Service Layer URL-decodes ParamList: a bare '%' (the LIKE wildcard)
    # is refused with "Parameter error", so it travels as %25.
    return "'" + value.replace("%", "%25") + "'"


def build_param_list(query: ApprovedQuery, values: dict[str, Any] | None) -> str:
    """Validate ``values`` against the query's parameters and build ``ParamList``.

    Every declared parameter is required and unknown names are rejected. The
    string is assembled only from validated values, in catalog order.
    """
    values = dict(values or {})
    unknown = sorted(set(values) - {p.name for p in query.params})
    if unknown:
        raise QueryCatalogError(f"Unknown parameter(s) for {query.code}: {unknown}")
    missing = [p.name for p in query.params if p.name not in values]
    if missing:
        raise QueryCatalogError(f"Missing parameter(s) for {query.code}: {missing}")
    return "&".join(f"{p.name}={_format_value(p, values[p.name])}" for p in query.params)
