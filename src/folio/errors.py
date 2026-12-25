class FolioError(Exception):
    """Base exception for Folio errors."""


class CatalogError(FolioError):
    """A catalog file, query definition or statement name is invalid."""


class BindError(FolioError):
    """The supplied parameters do not match the statement."""
