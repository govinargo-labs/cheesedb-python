"""A thin client for the cheesedb HTTP server (`cheesedb serve`).

One method is one HTTP request, which the server turns into one call on
the agent. The token picks the agent; no method takes an agent name, so,
as in the Go library, code built on top cannot be tricked into reaching
another agent's data through a parameter.

Standard library only, so installing it pulls in nothing else.
"""

import base64
import copy
import datetime
import ipaddress
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .errors import error_for

ID = int
Leg = Sequence[ID]
When = Union[str, datetime.datetime]  # "7d", "2025-06-01", RFC 3339, or a datetime
TTL = Union[str, datetime.timedelta]  # "30d", "12h", "90m", or a timedelta

MODES = ("fair", "strict")
ACTIONS = ("retract", "retract_and_erase")
KINDS = ("memory", "summary", "update", "duplicate")


# ----- results ---------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """A lot or memory read back with get()."""

    id: ID
    kind: str  # "lot" or "memory"
    alive: bool
    redacted: bool  # its text was erased from disk
    scope: str  # "" for the agent's root
    written: int  # unix milliseconds
    data: Optional[bytes] = None  # None when recalled, expired or redacted
    role: Optional[str] = None  # memories: "memory" or "summary"
    legs: List[List[ID]] = field(default_factory=list)  # memories
    source_type: Optional[str] = None  # lots
    expires: Optional[int] = None  # unix seconds
    expired: bool = False
    hidden_parents: int = 0  # parents a scoped client cannot see
    recalled_because: Optional[ID] = None  # the lot or memory named as the reason for a recall
    withheld: bool = False  # recalled: its text may still be on disk, but the server does not hand it out
    outdated_record: Optional[ID] = None  # the record that hides this memory as outdated; recall it to undo
    outdated_by: Optional[ID] = None  # the newer memory that replaced it (None if retired)

    @property
    def text(self) -> Optional[str]:
        """The data as text, or None when there is none."""
        return None if self.data is None else self.data.decode("utf-8", "replace")


@dataclass(frozen=True)
class Page:
    """One page of live memory ids, newest first. Pass next_before as
    before= to get the next page; it is None on the last page."""

    ids: List[ID]
    next_before: Optional[ID] = None


@dataclass(frozen=True)
class Rewrite:
    """A summary that died because one of its sources was recalled, and
    the sources still alive, so the caller can write a new one."""

    summary: ID
    sources: List[ID]


@dataclass(frozen=True)
class RecallResult:
    """What a recall removed (or a preview would remove).

    elsewhere counts memories removed outside a scoped client's view, so a
    preview from a scope never reads "nothing" when it is not.
    """

    removed: List[ID]
    elsewhere: int = 0
    rewrite: List[Rewrite] = field(default_factory=list)


@dataclass(frozen=True)
class Scope:
    path: str
    kind: str  # "plain", "tenant" or "shared"
    live: int  # live items in it


@dataclass(frozen=True)
class IndexInfo:
    name: str
    dims: int
    label: str
    vectors: int
    error: Optional[str] = None  # set when the index cannot be used


@dataclass(frozen=True)
class Hit:
    id: ID
    score: float


@dataclass(frozen=True)
class Typical:
    """What a typical row scores against the query: the median score over
    `rows` rows. A hit far above `median` stands out; the closest of many
    unrelated rows does not."""

    median: float
    rows: int


class Hits(List[Hit]):
    """The result of search(): a list of Hit, best first, that also carries
    `typical` (None when talking to a server too old to send it). Nothing is
    cut: the caller decides what is close enough."""

    typical: Optional[Typical] = None


# ----- transport ---------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # The server never redirects. Following one would send the
    # Authorization header to wherever the redirect points.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Transport:
    """Sends JSON requests to one server. Shared by copies of a Client, so
    scoped() and with_ttl() reuse the TLS settings."""

    def __init__(self, base_url: str, ca_file: Optional[str], ssl_context: Optional[ssl.SSLContext], timeout: float):
        u = urllib.parse.urlsplit(base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("base_url must be http(s)://host:port, got %r" % base_url)
        # Mirror the server's rule: a token in plain text may only travel
        # inside this machine. Anyone on a network path could read it.
        if u.scheme == "http" and not _is_loopback(u.hostname):
            raise ValueError("plain http is only for localhost; use https for %s" % u.hostname)
        if ca_file and ssl_context:
            raise ValueError("give ca_file or ssl_context, not both")
        if u.scheme == "https" and ssl_context is None:
            # ca_file is for `serve --tls-auto`, whose tls.crt is its own
            # authority; without it the system's trusted authorities apply.
            ssl_context = ssl.create_default_context(cafile=ca_file)
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        handlers: List[Any] = [
            # An empty ProxyHandler ignores HTTP(S)_PROXY from the
            # environment: a proxy would see every token and memory.
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        ]
        if ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        self.opener = urllib.request.build_opener(*handlers)

    def call(self, method: str, path: str, token: Optional[str], headers: Mapping[str, str],
             body: Any = None, query: Optional[Mapping[str, Any]] = None) -> Any:
        url = self.base + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = None
        h = dict(headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        if token is not None:
            h["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise _server_error(e) from None


def _server_error(e: "urllib.error.HTTPError") -> Exception:
    try:
        raw = e.read()
    finally:
        e.close()
    try:
        doc = json.loads(raw)
        code, message = str(doc["error"]), str(doc.get("message", ""))
    except (ValueError, KeyError, TypeError):
        # Not the server's JSON (a proxy or load balancer in between).
        code, message = "http_%d" % e.code, raw[:200].decode("utf-8", "replace")
    retry = None
    ra = e.headers.get("Retry-After") if e.headers else None
    if ra:
        try:
            retry = float(ra)
        except ValueError:
            pass
    return error_for(code, e.code, message, retry)


def _when(v: Optional[When]) -> Optional[str]:
    if isinstance(v, datetime.datetime):
        # A naive datetime is taken as local time, as Python does.
        return v.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return v


def _ttl(v: Optional[TTL]) -> Optional[str]:
    if isinstance(v, datetime.timedelta):
        secs = int(v.total_seconds())
        if secs <= 0:
            raise ValueError("ttl must be positive")
        return "%ds" % secs
    return v


def _content(data: Union[str, bytes]) -> Dict[str, str]:
    # The server takes UTF-8 as "text" and anything else as base64.
    if isinstance(data, str):
        return {"text": data}
    return {"data_base64": base64.b64encode(bytes(data)).decode("ascii")}


def _seg(name: str) -> str:
    # Index names and scope paths are chosen by callers: escape them so
    # "a/../b" or "x?y" cannot reach another route.
    return urllib.parse.quote(name, safe="")


def _ids(v: Any) -> List[ID]:
    return [int(x) for x in v]


# ----- the client ----------------------------------------------------------------


class Client:
    """One agent on a cheesedb server, chosen by its token.

    scope and cite limit every request to a scope, like Agent.Scope in Go
    (headers Cheesedb-Scope and Cheesedb-Cite); ttl makes what this client
    writes expire, like Agent.TTL (header Cheesedb-TTL). Use scoped() and
    with_ttl() to get a limited copy of a client.
    """

    def __init__(self, base_url: str, token: str, *, ca_file: Optional[str] = None,
                 ssl_context: Optional[ssl.SSLContext] = None, scope: Optional[str] = None,
                 cite: Iterable[str] = (), ttl: Optional[TTL] = None, timeout: float = 60.0):
        if not token:
            raise ValueError("token is required")
        self._t = _Transport(base_url, ca_file, ssl_context, timeout)
        self._token = token.strip()
        self._scope = scope or None
        self._cite: Tuple[str, ...] = tuple(cite)
        self._ttl = _ttl(ttl)

    def __repr__(self) -> str:
        # Never the token: reprs end up in logs and tracebacks.
        return "Client(%r, scope=%r, cite=%r, ttl=%r)" % (self._t.base, self._scope, self._cite, self._ttl)

    # -- copies

    def scoped(self, scope: str, cite: Iterable[str] = ()) -> "Client":
        """A copy limited to scope: it writes there and reads it, the scopes
        below it and the cited ones (read only). A scope is a filter, not a
        permission: the token still opens the whole agent."""
        c = copy.copy(self)
        c._scope, c._cite = scope, tuple(cite)
        return c

    def with_ttl(self, ttl: TTL) -> "Client":
        """A copy whose writes expire after ttl ("30d", "12h" or a timedelta)."""
        c = copy.copy(self)
        c._ttl = _ttl(ttl)
        return c

    def _call(self, method: str, path: str, body: Any = None, query: Optional[Mapping[str, Any]] = None) -> Any:
        h = {}
        if self._scope:
            h["Cheesedb-Scope"] = self._scope
        if self._cite:
            h["Cheesedb-Cite"] = ",".join(self._cite)
        if self._ttl:
            h["Cheesedb-TTL"] = self._ttl
        return self._t.call(method, path, self._token, h, body, query)

    # -- writing

    def add_lot(self, source_type: str, data: Union[str, bytes]) -> ID:
        """Register a source (a lot) and return its id."""
        body = {"source_type": source_type}
        body.update(_content(data))
        return int(self._call("POST", "/v1/lots", body)["id"])

    def remember(self, text: Union[str, bytes], legs: Sequence[Leg], kind: str = "memory",
                 replaces: Sequence[ID] = ()) -> ID:
        """Store a memory learned from legs and return its id.

        Each leg is one independent way it was learned and lists the ids it
        needs, all of them alive: [[1], [2]] means "from 1, or from 2";
        [[4, 5]] means "from 4 and 5 together".

        kind says what the memory is:
          "memory"     a plain new fact (the default).
          "summary"    stands on all its sources, given as one leg.
          "update"     newer than the memories in replaces.
          "duplicate"  the same fact as the memories in replaces, from a new
                       source.
        replaces goes only with "update" and "duplicate", and they need it:
        the older memories leave active() and search but are kept, nothing
        built on them dies, get() shows outdated_record and outdated_by, and
        they come back if this memory is recalled, or if outdated_record is
        recalled ("retract"). An update stands on its own legs only. A
        duplicate also stands on each older memory, so the fact stays while
        its new source or any older memory is alive.
        """
        _check(kind, KINDS, "kind")
        if kind in ("update", "duplicate") and not replaces:
            raise ValueError('kind "%s" needs replaces, the ids of the older memories, e.g. replaces=[56]' % kind)
        if kind in ("memory", "summary") and replaces:
            raise ValueError('replaces only goes with kind "update" or "duplicate", not "%s"' % kind)
        body: Dict[str, Any] = _content(text)
        body["legs"] = [[int(i) for i in leg] for leg in legs]
        if kind != "memory":
            body["kind"] = kind
        if replaces:
            body["replaces"] = [int(i) for i in replaces]
        return int(self._call("POST", "/v1/memories", body)["id"])

    def summarize(self, text: Union[str, bytes], sources: Sequence[ID]) -> ID:
        """Store a summary of sources (Agent.Summarize). Recalling any one of
        them removes it, and recall() then lists it under rewrite."""
        return self.remember(text, [list(sources)], kind="summary")

    # -- reading

    def get(self, id: ID) -> Item:
        """Read a lot or memory. Raises NotFound for an id this client cannot see."""
        d = self._call("GET", "/v1/items/%d" % int(id))
        data = None
        if "text" in d:
            data = d["text"].encode("utf-8")
        elif "data_base64" in d:
            data = base64.b64decode(d["data_base64"])
        return Item(
            id=int(d["id"]), kind=d["kind"], alive=bool(d["alive"]), redacted=bool(d["redacted"]),
            scope=d.get("scope", ""), written=int(d.get("written", 0)), data=data,
            role=d.get("role"), legs=[_ids(l) for l in d.get("legs", [])],
            source_type=d.get("source_type"), expires=d.get("expires"),
            expired=bool(d.get("expired", False)), hidden_parents=int(d.get("hidden_parents", 0)),
            recalled_because=(int(d["recalled_because"]) if d.get("recalled_because") else None),
            withheld=bool(d.get("withheld", False)),
            outdated_record=(int(d["outdated_record"]) if d.get("outdated_record") else None),
            outdated_by=(int(d["outdated_by"]) if d.get("outdated_by") else None),
        )

    def list_memories(self, *, limit: Optional[int] = None, before: Optional[ID] = None,
                      since: Optional[When] = None, until: Optional[When] = None,
                      source_type: Optional[str] = None, from_id: Optional[ID] = None) -> Page:
        """One page of live memory ids, newest first (server default 1000,
        at most 10000). from_id is the filter "from" (an item and what was
        learned from it); Python reserves the word from."""
        d = self._call("GET", "/v1/memories", query={
            "limit": limit, "before": before, "since": _when(since), "until": _when(until),
            "source_type": source_type, "from": from_id,
        })
        nb = d.get("next_before")
        return Page(_ids(d["ids"]), int(nb) if nb is not None else None)

    def active(self, *, since: Optional[When] = None, until: Optional[When] = None,
               source_type: Optional[str] = None, from_id: Optional[ID] = None) -> List[ID]:
        """Every live memory id that matches, newest first (all pages)."""
        out: List[ID] = []
        before = None
        while True:
            p = self.list_memories(limit=10000, before=before, since=since, until=until,
                                   source_type=source_type, from_id=from_id)
            out.extend(p.ids)
            if p.next_before is None:
                return out
            before = p.next_before

    # -- recall

    def would_recall(self, id: ID, mode: str) -> RecallResult:
        """What recall(id, mode, ...) would remove, without removing anything."""
        _check(mode, MODES, "mode")
        d = self._call("POST", "/v1/recall/preview", {"id": int(id), "mode": mode})
        return RecallResult(_ids(d["removed"]), int(d.get("elsewhere", 0)))

    preview = would_recall

    def recall(self, id: ID, mode: str, action: str, *, because: Optional[ID] = None,
               expect: Optional[RecallResult] = None) -> RecallResult:
        """Recall a lot or memory, for good: there is no undo.

        mode "fair" removes what has no other living way it was learned;
        "strict" removes everything with id anywhere in its ancestry.
        action "retract_and_erase" also erases the text from disk; "retract"
        keeps it hidden (Compact erases it later). Neither has a default, on
        purpose. Recalling an outdated record (Item.outdated_record) with
        "retract" undoes an update or duplicate and removes nothing.

        because: the id of a live lot or memory that shows why this was
        wrong (for example the user's correction, added with add_lot). It is
        kept with the recall for good; get(id).recalled_because returns it.

        expect: the result of would_recall(id, mode). The recall then happens
        only if it would still remove exactly that. If something new came to
        depend on the item since the preview, nothing is removed and Conflict
        is raised with code "changed". Use it when a person approved a preview.
        """
        _check(mode, MODES, "mode")
        _check(action, ACTIONS, "action")
        body: Dict[str, Any] = {"id": int(id), "mode": mode, "action": action}
        if because is not None:
            body["because"] = int(because)
        if expect is not None:
            body["expect"] = {"removed": [int(i) for i in expect.removed], "elsewhere": int(expect.elsewhere)}
        d = self._call("POST", "/v1/recall", body)
        rw = [Rewrite(int(x["summary"]), _ids(x["sources"])) for x in d.get("rewrite", [])]
        return RecallResult(_ids(d["removed"]), int(d.get("elsewhere", 0)), rw)

    # -- scopes

    def scopes(self) -> List[Scope]:
        """The scopes this client can see."""
        return [Scope(s["path"], s["kind"], int(s["live"])) for s in self._call("GET", "/v1/scopes")["scopes"]]

    def create_scope(self, path: str, kind: str = "plain") -> None:
        """Create a scope: "plain", "tenant" (nothing outside may depend on
        it) or "shared" (anyone may). Whole-agent clients only (NeedRoot)."""
        _check(kind, ("plain", "tenant", "shared"), "kind")
        self._call("POST", "/v1/scopes", {"path": path, "kind": kind})

    def erase_scope(self, path: str) -> List[ID]:
        """Erase a scope and everything in it, for good; returns the
        memories that died. Whole-agent clients only (NeedRoot)."""
        p = "/".join(_seg(part) for part in path.split("/"))
        return _ids(self._call("DELETE", "/v1/scopes/" + p)["removed"])

    # -- upkeep

    def expire(self) -> int:
        """Record every expiry that has passed now; returns how many."""
        return int(self._call("POST", "/v1/expire")["expired"])

    def compact(self) -> int:
        """Erase the text of everything dead; returns how many records."""
        return int(self._call("POST", "/v1/compact")["erased"])

    def verify(self) -> str:
        """Check the whole hash chain; returns the head fingerprint (hex)."""
        return self._call("POST", "/v1/verify")["head"]

    def report(self) -> Dict[str, Any]:
        """What opening the agent found (records, dropped bytes, unfinished erase, ...)."""
        return self._call("GET", "/v1/report")

    def health(self) -> Dict[str, Any]:
        """{"ok": true, "version": ...}. Sends no token."""
        return self._t.call("GET", "/v1/health", None, {})

    # -- vector indexes (vectors come from the caller; the server calls no model)

    def indexes(self) -> List[IndexInfo]:
        return [IndexInfo(i["name"], int(i["dims"]), i.get("label", ""), int(i.get("vectors", 0)), i.get("error"))
                for i in self._call("GET", "/v1/indexes")["indexes"]]

    def create_index(self, name: str, dims: int, label: str = "") -> None:
        """Create an index of vectors with dims numbers each. label says
        which model made them, so vectors of two models are not mixed."""
        self._call("PUT", "/v1/indexes/" + _seg(name), {"dims": int(dims), "label": label})

    def drop_index(self, name: str) -> None:
        self._call("DELETE", "/v1/indexes/" + _seg(name))

    def embed(self, name: str, items: Union[Mapping[ID, Sequence[float]], Iterable[Tuple[ID, Sequence[float]]]]) -> int:
        """Store vectors: {id: vector} or [(id, vector), ...]. Returns how many."""
        pairs = items.items() if isinstance(items, Mapping) else items
        body = {"items": [{"id": int(i), "vector": [float(x) for x in v]} for i, v in pairs]}
        return int(self._call("POST", "/v1/indexes/%s/vectors" % _seg(name), body)["stored"])

    def search(self, name: str, vector: Sequence[float], k: int = 10, *, since: Optional[When] = None,
               until: Optional[When] = None, source_type: Optional[str] = None,
               from_id: Optional[ID] = None) -> Hits:
        """The k live memories nearest to vector, best first (k at most 1000).

        The result is a list of Hit; its .typical says what a typical row
        scored, so you can tell a hit that stands out from the closest of
        many unrelated ones. Nothing is cut for you.
        """
        body: Dict[str, Any] = {"vector": [float(x) for x in vector], "k": int(k)}
        for key, v in (("since", _when(since)), ("until", _when(until)),
                       ("source_type", source_type), ("from", from_id)):
            if v is not None:
                body[key] = v
        d = self._call("POST", "/v1/indexes/%s/search" % _seg(name), body)
        hits = Hits(Hit(int(h["id"]), float(h["score"])) for h in d["hits"])
        t = d.get("typical")
        if t is not None:
            hits.typical = Typical(float(t["median"]), int(t["rows"]))
        return hits

    def verify_index(self, name: str) -> str:
        return self._call("POST", "/v1/indexes/%s/verify" % _seg(name))["head"]


def _check(v: str, allowed: Sequence[str], what: str) -> None:
    # Checked here too, so a typo fails before anything is sent.
    if v not in allowed:
        raise ValueError("%s must be one of %s, got %r" % (what, ", ".join(allowed), v))


class Admin:
    """The admin routes, which need the admin token (`cheesedb serve
    --admin-key <file> --init` prints it once)."""

    def __init__(self, base_url: str, admin_token: str, *, ca_file: Optional[str] = None,
                 ssl_context: Optional[ssl.SSLContext] = None, timeout: float = 60.0):
        if not admin_token:
            raise ValueError("admin_token is required")
        self._t = _Transport(base_url, ca_file, ssl_context, timeout)
        self._token = admin_token.strip()

    def __repr__(self) -> str:
        return "Admin(%r)" % self._t.base

    def create_agent(self, name: str) -> str:
        """Create an agent and return its token. It is sent only this once:
        the server keeps only its hash."""
        return self._t.call("POST", "/v1/admin/agents", self._token, {}, {"name": name})["token"]

    def delete_agent(self, token: str) -> None:
        """Delete the agent with this token and all its files. The token
        goes in the body, never the URL, where it would be logged."""
        self._t.call("POST", "/v1/admin/agents/delete", self._token, {}, {"token": token})

    def status(self) -> Dict[str, Any]:
        return self._t.call("GET", "/v1/admin/status", self._token, {})
