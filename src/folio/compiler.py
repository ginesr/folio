"""Tokenize trusted SQL once, then bind each call without interpolating data."""

import re
from dataclasses import dataclass, field

from .errors import BindError, CatalogError

IDENTIFIER = r"[a-z][a-z0-9_]*"
_TOKEN = re.compile(
    rf"""
    (?P<comment> --[^\n]* | /\*(?![!+]).*?\*/ )
  | (?P<quoted> '(?:''|[^'])*' | "(?:""|[^"])*" | `(?:``|[^`])*` | \[[^\]]*\] )
  | (?P<use> \{{\{{use:(?P<rule>{IDENTIFIER})\((?P<table>{IDENTIFIER})\)\}}\}} )
  | (?P<alias> \{{alias\}} )
  | (?P<bind> :(?P<key>{IDENTIFIER})(?![\w.])(?P<many>\[\])? )
  | (?P<invalid> /\* | ['"`\[\]{{}}:;?@$] )
  | (?P<word> \w+ )
  | (?P<other> \s+ | . )
    """,
    re.VERBOSE | re.DOTALL,
)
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
class Query:
    sql: str
    params: tuple[object, ...] = field(repr=False)


@dataclass(frozen=True)
class _Bind:
    key: str
    many: bool


# None marks a visible {alias} token, never text inside a comment or literal.
Predicate = tuple[str | _Bind | None, ...]


def _parse(name: str, sql: str, kind: str, predicates: dict[str, Predicate]):
    if not isinstance(sql, str) or not sql.strip():
        raise CatalogError(f"{name}: expected nonempty SQL for {kind}")

    first = True
    depth = 0
    for token in _TOKEN.finditer(sql.strip()):
        text = token[0]
        if token.lastgroup == "comment" or text.isspace():
            yield text
            continue
        keyword = text.upper()
        if first and kind != "predicate" and keyword != kind:
            raise CatalogError(f"{name}: expected {kind}")
        first = False
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
            if depth < 0:
                raise CatalogError(f"{name}: unexpected closing parenthesis")
        if keyword in {"INSERT", "UPDATE", "DELETE", "INTO"}:
            raise CatalogError(f"{name}: expected a read")
        if kind == "predicate" and not depth and keyword in _CLAUSES:
            raise CatalogError(f"{name}: unexpected {keyword} in predicate")

        match token.lastgroup:
            case "invalid":
                raise CatalogError(f"{name}: unsupported SQL token {text!r}")
            case "bind":
                yield _Bind(token["key"], bool(token["many"]))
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


def predicate(name: str, sql: str) -> Predicate:
    parts = tuple(_parse(name, sql, "predicate", {}))
    if None not in parts:
        raise CatalogError(f"{name}: predicate requires {{alias}}")
    return parts


@dataclass(frozen=True)
class Statement:
    name: str
    chunks: tuple[str, ...]
    binds: tuple[_Bind, ...]

    def bind(self, values: dict[str, object]) -> Query:
        sql = [self.chunks[0]]
        params = []
        unused = set(values)
        for bind, chunk in zip(self.binds, self.chunks[1:], strict=True):
            key = bind.key
            if key not in values:
                raise BindError(f"{self.name}: missing parameter {key!r}")
            unused.discard(key)
            value = values[key]
            if bind.many:
                if not isinstance(value, (list, tuple)) or not value:
                    raise BindError(
                        f"{self.name}: {key!r} requires a nonempty list or tuple"
                    )
                if any(isinstance(item, (list, tuple, set, dict)) for item in value):
                    raise BindError(f"{self.name}: {key!r} requires scalar items")
                sql.append(", ".join(["?"] * len(value)))
                params.extend(value)
            else:
                if isinstance(value, (list, tuple, set, dict)):
                    raise BindError(f"{self.name}: {key!r} requires a scalar")
                sql.append("?")
                params.append(value)
            sql.append(chunk)
        if unused:
            raise BindError(f"{self.name}: unknown parameter {min(unused)!r}")
        return Query("".join(sql), tuple(params))


def statement(name: str, entry: dict, predicates: dict[str, Predicate]) -> Statement:
    if not isinstance(entry, dict) or "sql" not in entry:
        raise CatalogError(f"{name}: expected a mapping with sql")
    unknown = entry.keys() - {"sql", "with"}
    if unknown:
        raise CatalogError(f"{name}: unknown field {min(unknown)!r}")

    parts = []
    if "with" in entry:
        parts.extend(_parse(name, entry["with"], "WITH", predicates))
        parts.append("\n")
    parts.extend(_parse(name, entry["sql"], "SELECT", predicates))

    chunks, binds, text = [], [], []
    shapes = {}
    for part in parts:
        if isinstance(part, _Bind):
            if shapes.setdefault(part.key, part.many) != part.many:
                raise CatalogError(f"{name}: conflicting uses of {part.key!r}")
            chunks.append("".join(text))
            text.clear()
            binds.append(part)
        else:
            text.append(part)
    chunks.append("".join(text))
    return Statement(name, tuple(chunks), tuple(binds))
