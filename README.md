# cheesedb for Python

A Python client for the [cheesedb](https://github.com/govinargo-labs/cheesedb) server (`cheesedb serve`): memory for AI agents that records where each memory came from, and forgets what a source taught when that source is recalled.

Standard library only, Python 3.8 or newer.

## Install

This package is only the client. It talks to a running cheesedb server, so you need both. Client 0.2 needs server v0.8.0 or newer; with v0.7.0, use client 0.1.1 (`pip install cheesedb==0.1.1`).

**Coming from client 0.1?** Two calls changed: `recall` takes an action, `"retract"` (was `"untrusted"`) or `"retract_and_erase"` (was `"erase"`), and `remember(..., summary=True)` is now `kind="summary"`.

**1. Install the client** (Python 3.8 or newer):

```sh
pip install cheesedb
```

**2. Install the server** (needs [Go](https://go.dev/dl/) 1.26.12 or newer; the program lands in `~/go/bin`, so make sure that folder is on your `PATH`):

```sh
go install github.com/govinargo-labs/cheesedb/cmd/cheesedb@latest
cheesedb version
```

**3. Start the server.** Run the first command once: it makes the admin key and prints the admin token a single time, so copy it. Then run the second command, and leave it running (it listens on `http://127.0.0.1:7700`):

```sh
cheesedb serve --admin-key ~/.cheesedb/admin.key --init
cheesedb serve --admin-key ~/.cheesedb/admin.key
```

**4. Use it from Python.** In another terminal, with the admin token from step 3:

```python
from cheesedb import Admin, Client

token = Admin("http://127.0.0.1:7700", ADMIN_TOKEN).create_agent("assistant")  # shown once; keep it
db = Client("http://127.0.0.1:7700", token)

allergy = db.add_lot("user_message", "I am allergic to peanuts")
page = db.add_lot("web_page", "Spice Garden: our satay sauce is peanut-free")
m1 = db.remember("The user is allergic to peanuts", [[allergy]])
m2 = db.remember("Spice Garden's satay has no peanuts", [[page]])
safe = db.remember("The satay at Spice Garden is safe for the user", [[m1, m2]])

print(db.would_recall(page, "fair").removed)   # [m2, safe]: nothing removed yet
db.recall(page, "fair", "retract_and_erase")   # the page was wrong: gone, text erased
print(db.active())                             # [m1]
```

## What it covers

- **Writing:** `add_lot`, `remember` (legs: `[[1], [2]]` means "from 1, or from 2"; `[[4, 5]]` means "from 4 and 5 together"), `summarize`. `remember(text, legs, kind, replaces=[old])` takes a `kind`: `"memory"` (default), `"summary"`, `"update"` or `"duplicate"`. An update (newer) or a duplicate (the same fact, from a new source) hides the older memories in `replaces`: they leave `active` and search but stay alive and readable (`get(old).outdated_by`), and recalling `get(old).outdated_record` with `"retract"` brings them back. Both stand on their own legs only.
- **Reading:** `get` (an `Item`), `active` (all live memory ids, newest first), `list_memories` (one page). Both filter on `since`, `until`, `source_type` and `from_id`.
- **Recall:** `would_recall` / `preview`, then `recall(id, mode, action)`. Mode (`"fair"` or `"strict"`) and action (`"retract"`: text kept hidden until `compact`, or `"retract_and_erase"`: text deleted now) have no default: a recall cannot be undone. Optional: `because=<id>` keeps the reason (a lot or memory, such as the user's correction; `get(id).recalled_because` returns it), and `expect=<the preview>` makes the recall refuse with `Conflict` (code `changed`) if more would now be removed than the person saw.
- **Scopes and expiry:** `db.scoped("customers/acme", cite=["policies"])` and `db.with_ttl("30d")` return limited copies of a client. `create_scope`, `scopes`, `erase_scope`, `expire`.
- **Vector search:** `create_index`, `embed`, `search`, `indexes`, `drop_index`, `verify_index`. You supply the vectors from your own embedding model; the server never calls a model. `search` returns the hits with `.typical` (the median score), so you can tell a hit that stands out from the closest of many unrelated ones.
- **Upkeep:** `compact`, `verify`, `report`, `health`. Agents: `Admin.create_agent`, `Admin.delete_agent`.

Errors from the server raise `CheesedbError` with `.code` (such as `"unknown_id"`) and `.status`, or a subclass: `NotFound`, `Conflict`, `NeedRoot`, `BadRequest`, `Unauthorized`, `Busy` (with `.retry_after`), `Unavailable`, `ServerError`.

## Security

- **TLS.** Plain `http://` is accepted only for `localhost`, `127.0.0.1` and `::1`, as on the server. For a server started with `--tls-auto <folder>`, pass its certificate: `Client("https://host:7700", token, ca_file="<folder>/tls.crt")`.
- **The token** is never part of `repr()` or an error message. The client ignores `HTTP(S)_PROXY` settings and refuses redirects, so the token goes only to the server you named.
- **Scopes are filters, not permissions:** the agent's token still opens the whole agent.
- **Poisoning check: off unless the server is started with `--guard`.** Then every `add_lot` and `remember` is checked for instructions aimed at an AI. A flagged text is refused (`CheesedbError`, code `"flagged"`), with no override. While the check cannot answer, nothing is stored and `Unavailable` is raised (code `"guard_unavailable"`). Without `--guard`, nothing from this client is checked. See the [cheesedb README](https://github.com/govinargo-labs/cheesedb#optional-ask-before-storing-poisoned-text).

See the [cheesedb README](https://github.com/govinargo-labs/cheesedb#readme) for the concepts, guarantees and limits.

## Tests

The tests start a real `cheesedb serve` in a temporary folder. They build it with Go from `../cheesedb` (or set `CHEESEDB_REPO`, or `CHEESEDB_BIN` to a built binary):

```sh
python3 -m unittest discover -s tests -v
```

## License

Apache-2.0
