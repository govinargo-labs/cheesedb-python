"""Python client for the cheesedb server: memory for AI agents that
remembers where each memory came from and forgets what a recalled source
taught it."""

from .client import (
    Admin,
    Client,
    Hit,
    Hits,
    IndexInfo,
    Item,
    Page,
    RecallResult,
    Rewrite,
    Scope,
    Typical,
)
from .errors import (
    BadRequest,
    Busy,
    CheesedbError,
    Conflict,
    Forbidden,
    NeedRoot,
    NotFound,
    ServerError,
    TooLarge,
    Unauthorized,
    Unavailable,
)

__version__ = "0.1.0"

__all__ = [
    "Admin", "Client", "Hit", "Hits", "IndexInfo", "Item", "Page", "RecallResult", "Rewrite", "Scope", "Typical",
    "BadRequest", "Busy", "CheesedbError", "Conflict", "Forbidden", "NeedRoot", "NotFound",
    "ServerError", "TooLarge", "Unauthorized", "Unavailable",
]
