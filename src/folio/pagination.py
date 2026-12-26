"""Listing controls. Callers choose keys, the catalog supplies SQL expressions."""

from dataclasses import dataclass
from typing import Literal

from .errors import BindError

type NullsOrder = Literal["first", "last"]
VALID_DIRECTIONS = frozenset(
    {
        "ASC",
        "DESC",
        "ASC NULLS FIRST",
        "ASC NULLS LAST",
        "DESC NULLS FIRST",
        "DESC NULLS LAST",
    }
)


def parse_sort_term(term: str) -> tuple[str, str]:
    """Parse one catalog default_sort term such as 'date DESC' or 'date DESC NULLS LAST'."""
    parts = term.split()
    if len(parts) == 2:
        key, direction = parts
    elif len(parts) == 4 and parts[2] == "NULLS" and parts[3] in ("FIRST", "LAST"):
        key, direction = parts[0], f"{parts[1]} NULLS {parts[3]}"
    else:
        raise ValueError(f"invalid sort term: {term!r}")
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"invalid sort direction: {direction!r}")
    return key, direction


@dataclass(frozen=True)
class Page:
    number: int
    size: int
    with_total: bool = False
    base: int = 1
    max_size: int = 100

    def __post_init__(self) -> None:
        if type(self.base) is not int or self.base not in (0, 1):
            raise BindError("page base must be 0 or 1")
        if type(self.max_size) is not int or self.max_size < 1:
            raise BindError("page max_size must be a positive integer")
        if type(self.number) is not int or self.number < self.base:
            raise BindError("invalid page number")
        if type(self.size) is not int or not 1 <= self.size <= self.max_size:
            raise BindError(f"page size must be between 1 and {self.max_size}")
        if type(self.with_total) is not bool:
            raise BindError("with_total must be a boolean")
        if self.offset > 2**63 - 1:
            raise BindError("page offset exceeds the signed 64-bit range")

    @property
    def offset(self) -> int:
        return (self.number - self.base) * self.size


@dataclass(frozen=True)
class Sort:
    terms: tuple[tuple[str, str], ...]

    @classmethod
    def asc(cls, *keys: str, nulls: NullsOrder | None = None) -> "Sort":
        direction = _direction("ASC", nulls)
        return cls(tuple((key, direction) for key in keys))

    @classmethod
    def desc(cls, *keys: str, nulls: NullsOrder | None = None) -> "Sort":
        direction = _direction("DESC", nulls)
        return cls(tuple((key, direction) for key in keys))

    @classmethod
    def by(cls, **directions: str) -> "Sort":
        return cls(tuple(directions.items()))

    @property
    def uses_nulls_order(self) -> bool:
        return any("NULLS" in direction for _, direction in self.terms)

    def order_by(
        self, expressions: dict[str, str], defaults: "Sort | None" = None
    ) -> str:
        if not self.terms:
            raise BindError("empty sort")
        selected: dict[str, str] = {}
        for key, direction in self.terms:
            if not isinstance(key, str) or key not in expressions:
                raise BindError("unknown sort key")
            if key in selected or direction not in VALID_DIRECTIONS:
                raise BindError("repeated sort key or invalid direction")
            selected[key] = direction
        if defaults:
            for key, direction in defaults.terms:
                selected.setdefault(key, direction)
        return "ORDER BY " + ", ".join(
            f"{expressions[key]} {direction}" for key, direction in selected.items()
        )


def _direction(base: str, nulls: NullsOrder | None) -> str:
    if nulls is None:
        return base
    if nulls not in ("first", "last"):
        raise BindError("nulls must be 'first' or 'last'")
    return f"{base} NULLS {nulls.upper()}"
