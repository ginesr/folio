class FolioError(Exception):
    """Base exception for Folio errors."""


class CatalogError(FolioError):
    """A catalog file, query definition or statement name is invalid."""


class BindError(FolioError):
    """The supplied parameters do not match the statement."""


class ExecutionError(FolioError):
    """The database could not execute or fetch a statement."""

    def __init__(
        self,
        message: str,
        *,
        statement: str | None = None,
        code: str | int | None = None,
    ):
        super().__init__(message)
        self.statement = statement
        self.code = code


class ResultError(FolioError):
    """The database result does not match the declared shape."""
