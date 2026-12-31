"""Tokenize trusted SQL once, then bind each call without interpolating data."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum

from .errors import BindError, CatalogError

IDENTIFIER = r"[a-z][a-z0-9_]*"


def _lexer(dialect: str):
    comment = r"--[^\n]*"
    quoted = r"""'(?:''|[^'])*' | "(?:""|[^"])*" """
    extra = ""
    invalid = r"""['"`\[\]{}:;?@$]"""
    if dialect == "mysql":
        comment = r"(?:--(?=\s|$)|\#)[^\n]*"
        quoted = r"""'(?:\\.|''|[^'\\])*' | "(?:\\.|""|[^"\\])*" | `(?:``|[^`])*` """
    elif dialect == "postgres":
        quoted += r""" | [Ee]'(?:\\.|''|[^'\\])*' | (?P<tag>\$(?:[a-zA-Z_]\w*)?\$).*?(?P=tag) """
        extra = r""" (?P<operator> :: | \? | \[ | \] | @> | <@ | @@ | @\? ) | """
    else:
        quoted += r""" | `(?:``|[^`])*` | \[[^\]]*\] """
    return re.compile(
        rf"""
    (?P<comment> {comment} | /\*(?![!+]).*?\*/ )
  | (?P<quoted> {quoted} )
  | {extra}
    (?P<slot> ^[ \t]*\{{\{{(?:filters|order|page)\}}\}}[ \t]*$ )
  | (?P<use> \{{\{{use:(?P<rule>{IDENTIFIER})\((?P<table>{IDENTIFIER})\)\}}\}} )
  | (?P<alias> \{{alias\}} )
  | (?P<bind> :(?P<key>{IDENTIFIER})(?![\w.])(?P<many>\[\])? )
  | (?P<invalid> /\* | {invalid} )
  | (?P<word> \w+ )
  | (?P<other> [ \t]+ | . )
    """,
        re.VERBOSE | re.DOTALL | re.MULTILINE,
    )


DIALECTS = ("sqlite", "postgres", "mysql")
_TOKENS = {d: _lexer(d) for d in DIALECTS}
_CLAUSES = {
    "JOIN",
    "FROM",
    "SELECT",
    "WHERE",
    "GROUP",
    "HAVING",
    "ORDER",
    "LIMIT",
    "UNION",
    "WITH",
    "OFFSET",
}


@dataclass(frozen=True)
class Array:
    """Explicit PostgreSQL array parameter, e.g. WHERE id = ANY(:ids)."""

    values: tuple[object, ...] = field(repr=False)

    def __init__(self, values: Sequence[object]) -> None:
        if not isinstance(values, (list, tuple)):
            raise BindError("Array requires a list or tuple of scalars")
        if any(isinstance(item, (list, tuple, set, dict, Array)) for item in values):
            raise BindError("Array requires scalar values")
        object.__setattr__(self, "values", tuple(values))


@dataclass(frozen=True)
class Query:
    sql: str
    params: tuple[object, ...] = field(repr=False)
    result: str | None = "rows"
    count: "Query | None" = None
    operation: str = "select"


class Slot(Enum):
    FILTERS = "{{filters}}"
    ORDER = "{{order}}"
    PAGE = "{{page}}"


@dataclass(frozen=True)
class Bind:
    key: str
    many: bool

    def render(
        self, name: str, values: dict[str, object], marker: str, dialect: str = "sqlite"
    ):
        if self.key not in values:
            raise BindError(f"{name}: missing parameter {self.key!r}")
        value = values[self.key]
        if self.many:
            if not isinstance(value, (list, tuple)) or not value:
                raise BindError(
                    f"{name}: {self.key!r} requires a nonempty list or tuple"
                )
            items = value
        elif isinstance(value, Array):
            if dialect != "postgres":
                raise BindError(
                    f"{name}: {self.key!r} Array parameters require the postgres dialect"
                )
            return marker, (list(value.values),)
        else:
            items = (value,)
        if any(isinstance(item, (list, tuple, set, dict, Array)) for item in items):
            raise BindError(f"{name}: {self.key!r} requires scalar values")
        return ", ".join([marker] * len(items)), items


# None marks a visible {alias} token, never text inside a comment or literal.
type Predicate = tuple[str | Bind | None, ...]


def _validate_slot(name, kind, slot, depth, outer, slots):
    if kind not in ("SELECT", "count") or depth or slot in slots:
        raise CatalogError(f"{name}: unexpected {slot.value}")
    if slot == Slot.FILTERS:
        if (
            "WHERE" not in outer
            or outer & {"GROUP", "HAVING", "ORDER", "LIMIT"}
            or slots
        ):
            raise CatalogError(f"{name}: filters must follow the WHERE condition")
    elif kind == "count" or Slot.PAGE in slots or outer & {"LIMIT", "OFFSET"}:
        raise CatalogError(f"{name}: unexpected {slot.value}")
    elif slot == Slot.ORDER and "ORDER" in outer:
        raise CatalogError(f"{name}: duplicate ordering")
    elif slot == Slot.PAGE and "ORDER" not in outer and Slot.ORDER not in slots:
        raise CatalogError(f"{name}: paging requires ordering")


def _parse(
    name: str,
    sql: str,
    kind: str,
    predicates: dict[str, Predicate],
    outer: set[str],
    dialect: str,
    *,
    allow_writes: bool = False,
):
    if not isinstance(sql, str) or not sql.strip():
        raise CatalogError(f"{name}: expected nonempty SQL for {kind}")

    expected = {"count": "SELECT", "filter": "AND"}.get(kind, kind)
    writing = kind in ("INSERT", "UPDATE", "DELETE", "MERGE")
    slots = set()
    first = True
    depth = 0
    recent: list[str] = []
    for token in _TOKENS[dialect].finditer(sql.strip()):
        text = token[0]
        if kind == "sort" and token.lastgroup == "comment":
            raise CatalogError(f"{name}: unexpected comment in sort expression")
        if token.lastgroup == "comment" or text.isspace():
            yield text
            continue
        keyword = text.upper()
        if first and kind not in ("predicate", "sort") and keyword != expected:
            raise CatalogError(f"{name}: expected {expected}")
        first = False
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
            if depth < 0:
                raise CatalogError(f"{name}: unexpected closing parenthesis")
        if not writing and keyword in {"INSERT", "UPDATE", "DELETE", "INTO", "MERGE"}:
            # Allow data-modifying CTEs (WITH x AS (INSERT/UPDATE/DELETE ...)) on write statements;
            # dialect support (PostgreSQL only) is checked in Statement.check_dialect().
            if kind == "WITH" and allow_writes and depth > 0 and keyword != "MERGE":
                outer.add("WRITING_CTE")
            # Allow SELECT ... FOR [NO KEY] UPDATE row locking at top level.
            elif kind == "SELECT" and depth == 0 and keyword == "UPDATE":
                if recent[-1:] == ["FOR"]:
                    outer.add("FOR_UPDATE")
                elif recent[-3:] == ["FOR", "NO", "KEY"]:
                    outer.add("FOR_NO_KEY_UPDATE")
                else:
                    raise CatalogError(f"{name}: expected a read")
            else:
                raise CatalogError(f"{name}: expected a read")
        elif kind == "SELECT" and depth == 0 and keyword == "SHARE":
            if recent[-1:] == ["FOR"]:
                outer.add("FOR_SHARE")
            elif recent[-2:] == ["FOR", "KEY"]:
                outer.add("FOR_KEY_SHARE")
        recent.append(keyword)
        if len(recent) > 3:
            del recent[0]
        if token.lastgroup == "slot":
            slot = Slot(text.strip())
            _validate_slot(name, kind, slot, depth, outer, slots)
            slots.add(slot)
            yield slot
            continue
        if Slot.ORDER in slots or Slot.PAGE in slots:
            raise CatalogError(f"{name}: order and page must be last")
        if not depth:
            if writing and keyword in ("RETURNING", "UPDATE"):
                outer.add(keyword)
            if keyword in _CLAUSES:
                outer.add(keyword)
                if kind in ("filter", "predicate", "sort"):
                    raise CatalogError(f"{name}: unexpected {keyword} in {kind}")
                if kind == "count" and keyword in ("LIMIT", "OFFSET", "ORDER"):
                    raise CatalogError(
                        f"{name}: count cannot include ordering or paging"
                    )
            if kind == "filter" and keyword in ("OR", "XOR"):
                raise CatalogError(f"{name}: parenthesize filter alternatives")
            if kind == "sort" and keyword in (",", "ASC", "DESC"):
                raise CatalogError(f"{name}: expected one sort expression")
        if kind == "sort" and token.lastgroup in ("bind", "use"):
            raise CatalogError(f"{name}: sort expressions must be static")

        match token.lastgroup:
            case "invalid":
                raise CatalogError(f"{name}: unsupported SQL token {text!r}")
            case "bind":
                yield Bind(token["key"], bool(token["many"]))
            case "alias":
                if kind != "predicate":
                    raise CatalogError(f"{name}: alias outside predicate")
                yield None
            case "use":
                if kind == "predicate":
                    raise CatalogError(f"{name}: nested predicate")
                rule = token["rule"]
                if rule not in predicates:
                    raise CatalogError(f"{name}: unknown predicate {rule!r}")
                yield "("
                for part in predicates[rule]:
                    yield token["table"] if part is None else part
                # A trailing line comment must not swallow the closing parenthesis.
                yield "\n)"
            case _:
                yield text
    if depth:
        raise CatalogError(f"{name}: unbalanced parentheses")
    if first:
        raise CatalogError(f"{name}: empty {kind}")


def insert_target(sql: str) -> tuple[str | None, str]:
    """Read the optional schema and table after INTO using the same SQL lexer."""
    tokens = (
        t[0]
        for t in _TOKENS["sqlite"].finditer(sql)
        if t.lastgroup != "comment" and not t[0].isspace()
    )

    def identifier():
        text = next(tokens, None)
        if not text:
            raise CatalogError("missing INSERT target")
        if text[0] in "'\"`[":
            return text[1:-1].replace(text[-1] * 2, text[-1])
        return text

    for token in tokens:
        if token.upper() == "INTO":
            first = identifier()
            if next(tokens, None) == ".":
                return first, identifier()
            return None, first
    raise CatalogError("expected INSERT INTO")


def predicate(name: str, sql: str, dialect: str) -> Predicate:
    parts = tuple(_parse(name, sql, "predicate", {}, set(), dialect))
    if None not in parts:
        raise CatalogError(f"{name}: predicate requires {{alias}}")
    return parts


@dataclass(frozen=True)
class Fragment:
    parts: tuple[str | Bind | Slot, ...]
    binds: dict[str, bool]
    outer: frozenset[str]
    marker: str
    dialect: str = "sqlite"

    def render(self, name, values, *, filters=(), order="", page=None):
        sql, params = [], []
        for part in self.parts:
            if isinstance(part, str):
                sql.append(part if self.marker == "?" else part.replace("%", "%%"))
            elif part == Slot.FILTERS:
                for block in filters:
                    text, args = block.render(name, values)
                    sql.append(text + "\n")
                    params.extend(args)
            elif part == Slot.ORDER:
                sql.append(order if self.marker == "?" else order.replace("%", "%%"))
            elif part == Slot.PAGE:
                assert page is not None  # Checked before rendering either query.
                sql.append(f"LIMIT {self.marker} OFFSET {self.marker}")
                params.extend((page.size, page.offset))
            else:
                text, args = part.render(name, values, self.marker, self.dialect)
                sql.append(text)
                params.extend(args)
        return "".join(sql), tuple(params)


def fragment(
    name, sql, kind, predicates, dialect, *, prefix=None, allow_writes: bool = False
) -> Fragment:
    parts = list(prefix.parts) + ["\n"] if prefix else []
    binds = dict(prefix.binds) if prefix else {}
    text = []
    # Keep CTE and subquery clauses out of the outer write guard, while retaining
    # the dialect marker for data-modifying CTEs.
    outer = {"WRITING_CTE"} if prefix and "WRITING_CTE" in prefix.outer else set()
    for part in _parse(
        name, sql, kind, predicates, outer, dialect, allow_writes=allow_writes
    ):
        if isinstance(part, str):
            text.append(part)
            continue
        if (
            isinstance(part, Bind)
            and binds.setdefault(part.key, part.many) != part.many
        ):
            raise CatalogError(f"{name}: conflicting uses of {part.key!r}")
        parts.extend(("".join(text), part))
        text.clear()
    parts.append("".join(text))
    return Fragment(
        tuple(parts),
        binds,
        frozenset(outer),
        "?" if dialect == "sqlite" else "%s",
        dialect,
    )
