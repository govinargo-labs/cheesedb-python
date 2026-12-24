"""Exceptions for errors the cheesedb server answers.

Every refusal from the server is JSON: {"error": "<code>", "message": "..."}.
The code is stable and meant for programs; the message is for people. One
base class carries both, and a few subclasses let callers catch the cases
they usually handle differently (missing ids, conflicts, a busy server).
"""

from typing import Optional


class CheesedbError(Exception):
    """An error answered by the server.

    code is the server's stable error code (such as "unknown_id"), status
    the HTTP status, message the server's text.
    """

    def __init__(self, code: str, status: int, message: str = ""):
        super().__init__("%s (%d): %s" % (code, status, message))
        self.code = code
        self.status = status
        self.message = message


class BadRequest(CheesedbError):
    """400: the request itself was wrong (bad_request, bad_legs, bad_vector, bad_name)."""


class Unauthorized(CheesedbError):
    """401: missing or wrong token. The server says nothing more, on purpose."""


class NeedRoot(CheesedbError):
    """403 need_root: the call changes the whole agent, but the client is scoped."""


class Forbidden(CheesedbError):
    """403 for other reasons (origin_refused, bad_host)."""


class NotFound(CheesedbError):
    """404: unknown_id, no_index, unknown_agent, no_admin or no such route.

    A scoped client also gets unknown_id for items outside its view: to the
    caller they do not exist.
    """


class Conflict(CheesedbError):
    """409: dead_parent, recalled, scope_exists, scope_link, index_exists,
    agent_exists, agent_in_use, clock, changed or not_replaced.

    not_replaced: another call replaced the older memory first. The new
    memory is saved (the message names its id), so do not send it again."""


class TooLarge(CheesedbError):
    """413 too_large: a record body is at most 1 MiB."""


class Busy(CheesedbError):
    """429 agent_busy or 503 busy: retry after retry_after seconds.

    The client does not retry by itself: whether a write may be repeated is
    the caller's decision, and a hidden retry loop would hide overload.
    """

    def __init__(self, code: str, status: int, message: str = "", retry_after: Optional[float] = None):
        super().__init__(code, status, message)
        self.retry_after = retry_after


class Unavailable(CheesedbError):
    """503 broken, shutting_down or guard_unavailable: the agent's log refuses
    writes until the server reopens it, the server is stopping, or the
    poisoning check (serve --guard) cannot answer, so it stored nothing."""


class ServerError(CheesedbError):
    """500 internal or corrupt: a failure on the server's side (see its log)."""


# Codes whose meaning is more specific than their HTTP status.
_BY_CODE = {
    "need_root": NeedRoot,
    "agent_busy": Busy,
    "busy": Busy,
    "broken": Unavailable,
    "shutting_down": Unavailable,
    "guard_unavailable": Unavailable,
}

_BY_STATUS = {
    400: BadRequest,
    401: Unauthorized,
    403: Forbidden,
    404: NotFound,
    409: Conflict,
    413: TooLarge,
    429: Busy,
}


def error_for(code: str, status: int, message: str, retry_after: Optional[float] = None) -> CheesedbError:
    """Build the exception for one error answer."""
    cls = _BY_CODE.get(code) or _BY_STATUS.get(status)
    if cls is None:
        cls = ServerError if status >= 500 else CheesedbError
    if cls is Busy:
        return Busy(code, status, message, retry_after)
    return cls(code, status, message)
