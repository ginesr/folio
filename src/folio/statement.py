"""Validate a catalog entry once and resolve its controls for each call."""

from dataclasses import dataclass, field

from .compiler import Fragment, Predicate, Query, Slot, fragment, insert_target
from .errors import BindError, CatalogError
from .pagination import Page, Sort, parse_sort_term


@dataclass(frozen=True)
class Filter:
    name: str
    fragment: Fragment


@dataclass(frozen=True)
class StatementInfo:
    """Machine-readable summary of a single catalog statement."""

    name: str
    path: str
    operation: str
    result: str | None
    description: str | None = None
    params: dict[str, str] = field(default_factory=dict)
    filters: dict[str, dict[str, str]] = field(default_factory=dict)
    sort: tuple[str, ...] = ()
    default_sort: tuple[str, ...] = ()
    paged: bool = False
    max_page_size: int | None = None
    has_count: bool = False
    allow_all: bool = False

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "path": self.path,
            "operation": self.operation,
            "result": self.result,
            "description": self.description,
            "params": dict(self.params),
            "filters": {key: dict(binds) for key, binds in self.filters.items()},
            "sort": list(self.sort),
            "default_sort": list(self.default_sort),
            "paged": self.paged,
            "max_page_size": self.max_page_size,
            "has_count": self.has_count,
        }
        if self.operation in ("update", "delete"):
            data["allow_all"] = self.allow_all
        return data


def _bind_kinds(binds: dict[str, bool]) -> dict[str, str]:
    return {key: ("list" if many else "scalar") for key, many in sorted(binds.items())}


@dataclass(frozen=True)
class Statement:
    name: str
    sql: Fragment
    result: str | None
    filters: tuple[Filter, ...] = ()
    sort: dict[str, str] = field(default_factory=dict)
    defaults: Sort | None = None
    count: Fragment | None = None
    operation: str = "select"
    target: tuple[str | None, str] | None = None
    description: str | None = None
    source: str = ""
    dialect: str = "sqlite"
    max_page_size: int = 100
    allow_all: bool = False

    def check_dialect(self, dialect: str) -> None:
        if dialect == "mysql" and self.operation != "select" and self.result:
            raise BindError(f"{self.name}: MySQL does not support RETURNING")
        if self.operation == "merge" and dialect != "postgres":
            raise BindError(f"{self.name}: {dialect} does not support MERGE")
        if dialect != "postgres" and "WRITING_CTE" in self.sql.outer:
            raise BindError(
                f"{self.name}: {dialect} does not support data-modifying CTEs"
            )
        if dialect == "mysql" and self.defaults and self.defaults.uses_nulls_order:
            raise BindError(
                f"{self.name}: MySQL does not support NULLS FIRST or NULLS LAST"
            )
        locking = self.sql.outer & {
            "FOR_UPDATE",
            "FOR_NO_KEY_UPDATE",
            "FOR_SHARE",
            "FOR_KEY_SHARE",
        }
        if dialect == "sqlite" and locking:
            raise BindError(f"{self.name}: sqlite does not support row locking")
        if dialect == "mysql" and self.sql.outer & {
            "FOR_NO_KEY_UPDATE",
            "FOR_KEY_SHARE",
        }:
            raise BindError(
                f"{self.name}: MySQL does not support FOR NO KEY UPDATE or FOR KEY SHARE"
            )

    def describe(self) -> StatementInfo:
        paged = Slot.PAGE in self.sql.parts
        return StatementInfo(
            name=self.name,
            path=self.source,
            operation=self.operation,
            result=self.result,
            description=self.description,
            params=_bind_kinds(self.sql.binds),
            filters={
                item.name: _bind_kinds(item.fragment.binds) for item in self.filters
            },
            sort=tuple(sorted(self.sort)),
            default_sort=(
                tuple(f"{key} {direction}" for key, direction in self.defaults.terms)
                if self.defaults
                else ()
            ),
            paged=paged,
            max_page_size=self.max_page_size if paged else None,
            has_count=self.count is not None,
            allow_all=self.allow_all,
        )

    def bind(self, params: dict[str, object], *, count_only: bool = False) -> Query:
        self.check_dialect(self.dialect)
        params = dict(params)
        # Plain :page and :sort binds remain valid on queries without controls.
        page = params.get("page")
        sort = params.get("sort")
        if isinstance(page, Page):
            del params["page"]
        else:
            page = None
        if isinstance(sort, Sort):
            del params["sort"]
        else:
            sort = None
        if count_only:
            if page or sort:
                raise BindError(f"{self.name}: count takes no page or sort")
        elif Slot.PAGE in self.sql.parts and page is None:
            raise BindError(f"{self.name}: expected a Page")
        elif page and Slot.PAGE not in self.sql.parts:
            raise BindError(f"{self.name}: paging is not supported")
        elif page and page.size > self.max_page_size:
            raise BindError(
                f"{self.name}: page size must be at most {self.max_page_size}"
            )
        if sort and not self.defaults:
            raise BindError(f"{self.name}: sorting is not supported")
        if sort and self.dialect == "mysql" and sort.uses_nulls_order:
            raise BindError(
                f"{self.name}: MySQL does not support NULLS FIRST or NULLS LAST"
            )

        active = [
            item.fragment
            for item in self.filters
            if not params.keys().isdisjoint(item.fragment.binds)
        ]
        unused = params.keys() - self.sql.binds
        for block in active:
            unused.difference_update(block.binds)
        if unused:
            raise BindError(f"{self.name}: unknown parameter {min(unused)!r}")

        total = None
        if count_only or (page and page.with_total):
            if not self.count:
                raise BindError(f"{self.name}: no count defined")
            total = Query(
                *self.count.render(self.name, params, filters=active), result="value"
            )
            if count_only:
                return total

        order = ""
        if self.defaults:
            order = (sort or self.defaults).order_by(
                self.sort, self.defaults if sort else None
            )
        sql, args = self.sql.render(
            self.name, params, filters=active, order=order, page=page
        )
        return Query(sql, args, self.result, total, self.operation)


def _sorting(name, entry, ordered, dialect):
    if not ordered:
        if "sort" in entry or "default_sort" in entry:
            raise CatalogError(f"{name}: missing order slot")
        return {}, None
    expressions = entry.get("sort")
    if not isinstance(expressions, dict) or not expressions:
        raise CatalogError(f"{name}: expected sort mapping")
    for key, expr in expressions.items():
        fragment(f"{name}.sort.{key}", expr, "sort", {}, dialect)
    terms = entry.get("default_sort")
    if not isinstance(terms, list) or not all(isinstance(term, str) for term in terms):
        raise CatalogError(f"{name}: expected default_sort list")
    try:
        pairs = [parse_sort_term(term) for term in terms]
        defaults = Sort(tuple(pairs))
        defaults.order_by(expressions)
    except (ValueError, BindError) as exc:
        raise CatalogError(f"{name}: invalid default_sort") from exc
    return expressions, defaults


def _description(name: str, entry: dict) -> str | None:
    if "description" not in entry:
        return None
    text = entry["description"]
    if not isinstance(text, str) or not text.strip():
        raise CatalogError(f"{name}: description must be a nonempty string")
    return text.strip()


def statement(
    name: str,
    entry: dict,
    predicates: dict[str, Predicate],
    dialect: str,
    *,
    source: str = "",
) -> Statement:
    if not isinstance(entry, dict) or "sql" not in entry:
        raise CatalogError(f"{name}: expected a mapping with sql")
    operation = entry.get("operation", "select")
    if operation not in ("select", "insert", "update", "delete", "merge"):
        raise CatalogError(f"{name}: invalid operation")
    allowed = {"operation", "sql", "with", "result", "description"}
    if operation == "select":
        allowed.update(("count", "filters", "sort", "default_sort", "max_page_size"))
    elif operation in ("update", "delete"):
        allowed.add("allow_all")
    unknown = entry.keys() - allowed
    if unknown:
        raise CatalogError(f"{name}: unknown field {min(unknown)!r} for {operation}")

    description = _description(name, entry)
    cte = (
        fragment(
            name,
            entry["with"],
            "WITH",
            predicates,
            dialect,
            allow_writes=operation != "select",
        )
        if "with" in entry
        else None
    )
    sql = fragment(
        name, entry["sql"], operation.upper(), predicates, dialect, prefix=cte
    )
    result = entry.get("result", "rows")
    if result not in ("rows", "row", "value"):
        raise CatalogError(f"{name}: invalid result for statement")

    if operation != "select":
        allow_all = entry.get("allow_all", False)
        if type(allow_all) is not bool:
            raise CatalogError(f"{name}: allow_all must be a boolean")
        if (
            operation in ("update", "delete")
            and "WHERE" not in sql.outer
            and not allow_all
        ):
            raise CatalogError(
                f"{name}: {operation} requires an outer WHERE or allow_all: true"
            )
        if "RETURNING" not in sql.outer:
            if "result" in entry:
                raise CatalogError(f"{name}: result requires RETURNING")
            result = None
        target = None
        if (
            dialect == "sqlite"
            and operation == "insert"
            and not result
            and "UPDATE" not in sql.outer
        ):
            target = insert_target(entry["sql"])
        return Statement(
            name,
            sql,
            result,
            operation=operation,
            target=target,
            description=description,
            source=source,
            dialect=dialect,
            allow_all=allow_all,
        )

    paged = Slot.PAGE in sql.parts
    ordered = Slot.ORDER in sql.parts
    if result != "rows" and (paged or ordered):
        raise CatalogError(f"{name}: invalid result for statement")
    max_page_size = entry.get("max_page_size", 100)
    if "max_page_size" in entry:
        if not paged:
            raise CatalogError(f"{name}: max_page_size requires pagination")
        if type(max_page_size) is not int or max_page_size < 1:
            raise CatalogError(f"{name}: max_page_size must be a positive integer")
    expressions, defaults = _sorting(name, entry, ordered, dialect)

    count = None
    if "count" in entry:
        if not paged:
            raise CatalogError(f"{name}: count requires pagination")
        count = fragment(
            f"{name}.count", entry["count"], "count", predicates, dialect, prefix=cte
        )
        if count.binds != sql.binds:
            raise CatalogError(f"{name}: count parameters differ from sql")

    blocks: list[Filter] = []
    used = set(sql.binds)
    definitions = entry.get("filters", {})
    if not isinstance(definitions, dict) or ("filters" in entry and not definitions):
        raise CatalogError(f"{name}: expected nonempty filters mapping")
    for query in (sql, count):
        if query and (Slot.FILTERS in query.parts) != bool(definitions):
            raise CatalogError(f"{name}: filters must match the slots in sql and count")
    for key, text in sorted(definitions.items()):
        block = fragment(f"{name}.filters.{key}", text, "filter", predicates, dialect)
        if not block.binds or used.intersection(block.binds):
            raise CatalogError(f"{name}: filter {key!r} needs its own parameters")
        used.update(block.binds)
        blocks.append(Filter(key, block))
    if (paged and "page" in used) or (ordered and "sort" in used):
        raise CatalogError(f"{name}: parameter shadows a listing control")
    return Statement(
        name,
        sql,
        result,
        tuple(blocks),
        expressions,
        defaults,
        count,
        description=description,
        source=source,
        dialect=dialect,
        max_page_size=max_page_size,
    )
