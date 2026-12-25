"""Listing controls. Callers choose keys, the catalog supplies SQL expressions."""

from dataclasses import dataclass

from .errors import BindError


@dataclass(frozen=True)
class Page:
    number: int
    size: int
    with_total: bool = False
    base: int = 1

    def __post_init__(self):
        if type(self.base) is not int or self.base not in (0, 1):
            raise BindError("page base must be 0 or 1")
        if type(self.number) is not int or self.number < self.base:
            raise BindError("invalid page number")
        if type(self.size) is not int or not 1 <= self.size <= 100:
            raise BindError("page size must be between 1 and 100")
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
    def asc(cls, *keys: str) -> "Sort":
        return cls(tuple((key, "ASC") for key in keys))

    @classmethod
    def desc(cls, *keys: str) -> "Sort":
        return cls(tuple((key, "DESC") for key in keys))

    @classmethod
    def by(cls, **directions: str) -> "Sort":
        return cls(tuple(directions.items()))

    def order_by(
        self, expressions: dict[str, str], defaults: "Sort | None" = None
    ) -> str:
        if not self.terms:
            raise BindError("empty sort")
        selected = {}
        for key, direction in self.terms:
            if not isinstance(key, str) or key not in expressions:
                raise BindError("unknown sort key")
            if key in selected or direction not in ("ASC", "DESC"):
                raise BindError("repeated sort key or invalid direction")
            selected[key] = direction
        if defaults:
            for key, direction in defaults.terms:
                selected.setdefault(key, direction)
        return "ORDER BY " + ", ".join(
            f"{expressions[key]} {direction}" for key, direction in selected.items()
        )
