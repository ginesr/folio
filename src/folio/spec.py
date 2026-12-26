"""Optional dataclass contracts for named queries."""

from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any, ClassVar

from .errors import BindError
from .pagination import Page, Sort


class Unset(Enum):
    UNSET = "unset"


UNSET = Unset.UNSET


class QuerySpec[R]:
    """Subclass with @dataclass. Optional type parameter R types transform()."""

    statement: ClassVar[str]
    scope: ClassVar[tuple[str, ...]] = ()

    def validate(self) -> None:
        """Raise a domain error for invalid input before database access."""

    def prepare_binds(self, values: dict[str, object]) -> dict[str, object]:
        """Translate dataclass fields into SQL parameters."""
        return values

    def transform(self, result: Any, db: Any) -> R:
        """Shape a materialized result or compose it with additional reads."""
        return result

    def _scope_values(self) -> dict[str, object]:
        scope = {key: getattr(self, key, UNSET) for key in self.scope}
        for key, value in scope.items():
            if value is None or value is UNSET:
                raise BindError(f"{self.statement}: missing scope {key!r}")
        return scope

    def read(self, db: Any, name: str, /, **params: object) -> Any:
        """Run a related read with the same required scope."""
        scope = self._scope_values()
        if scope.keys() & params.keys():
            raise BindError(f"{name}: cannot override scope")
        return db.run(name, **scope, **params)


def resolve(
    name: str | QuerySpec[Any], params: dict[str, object]
) -> tuple[str, dict[str, object]]:
    if not isinstance(name, QuerySpec):
        return name, params
    if not is_dataclass(name):
        raise TypeError("QuerySpec subclasses must be dataclasses")
    if (
        params.keys() - {"page", "sort"}
        or ("page" in params and not isinstance(params["page"], Page))
        or ("sort" in params and not isinstance(params["sort"], Sort))
    ):
        raise BindError("supply query inputs on the spec")
    scope = name._scope_values()
    name.validate()
    # Preserve driver-native values and distinguish omission from explicit NULL.
    values = {f.name: getattr(name, f.name) for f in fields(name) if f.init}
    binds = name.prepare_binds({k: v for k, v in values.items() if v is not UNSET})
    if any(binds.get(key) != value for key, value in scope.items()):
        raise BindError(f"{name.statement}: cannot change scope")
    if params.keys() & binds.keys():
        raise BindError(f"{name.statement}: duplicate control")
    return name.statement, {**binds, **params}
