"""Integration tests: they run against a real `cheesedb serve`.

The server binary is CHEESEDB_BIN if set, otherwise built with `go build`
from the Go repository at CHEESEDB_REPO (default: ../cheesedb next to this
folder). Every file goes into a fresh temporary folder (under TMPDIR), and
CHEESEDB_DIR points there too, so the tests never touch a real store.

    python3 -m unittest discover -s tests -v
"""

import datetime
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import cheesedb  # noqa: E402
from cheesedb import (  # noqa: E402
    Admin, BadRequest, Client, Conflict, NeedRoot, NotFound, Unauthorized,
)

REPO = os.environ.get("CHEESEDB_REPO", os.path.join(HERE, "..", "..", "cheesedb"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """One `cheesedb serve` in its own folder, with admin routes on."""

    def __init__(self, binary: str, root: str, tls: bool = False):
        self.root = root
        env = dict(os.environ, CHEESEDB_DIR=os.path.join(root, "home"))
        key = os.path.join(root, "admin.key")
        out = subprocess.run([binary, "serve", "--admin-key", key, "--init"],
                             env=env, check=True, capture_output=True, text=True).stdout
        self.admin_token = out.strip().splitlines()[-1]
        port = free_port()
        args = [binary, "serve", "--dir", os.path.join(root, "data"), "--listen", "127.0.0.1:%d" % port,
                "--admin-key", key, "--quiet"]
        self.ca_file = None
        if tls:
            args += ["--tls-auto", os.path.join(root, "tls")]
            self.ca_file = os.path.join(root, "tls", "tls.crt")
        self.url = "%s://127.0.0.1:%d" % ("https" if tls else "http", port)
        self.log = open(os.path.join(root, "serve.log"), "w")
        self.proc = subprocess.Popen(args, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.time() + 15
        while True:
            try:
                if self.ca_file and not os.path.exists(self.ca_file):
                    raise OSError("no certificate yet")
                Client(self.url, "x" * 64, ca_file=self.ca_file).health()
                break
            except (OSError, urllib.error.URLError):
                if self.proc.poll() is not None or time.time() > deadline:
                    self.stop()
                    raise RuntimeError("cheesedb serve did not start; see " + self.log.name)
                time.sleep(0.05)
        self.admin = Admin(self.url, self.admin_token, ca_file=self.ca_file)

    def agent(self, name: str) -> Client:
        return Client(self.url, self.admin.create_agent(name), ca_file=self.ca_file)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()


class ServerTest(unittest.TestCase):
    tls = False

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cheesedb-py-")  # one store per test class
        cls.server = Server(server_binary(), cls.tmp, cls.tls)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)


_built = {}


def server_binary() -> str:
    """CHEESEDB_BIN, or a binary built once for the whole run."""
    if os.environ.get("CHEESEDB_BIN"):
        return os.environ["CHEESEDB_BIN"]
    if "path" not in _built:
        d = tempfile.mkdtemp(prefix="cheesedb-bin-")
        _built["path"] = os.path.join(d, "cheesedb")
        subprocess.run(["go", "build", "-o", _built["path"], "./cmd/cheesedb"], cwd=REPO, check=True)
    return _built["path"]


def tearDownModule():
    if "path" in _built:
        shutil.rmtree(os.path.dirname(_built["path"]), ignore_errors=True)


class TestPeanutStory(ServerTest):
    """The README story: a user is allergic to peanuts; a web page says the
    satay is peanut-free; the page turns out to be wrong."""

    def test_story(self):
        c = self.server.agent("story")
        allergy = c.add_lot("user_message", "I am allergic to peanuts")
        doctor = c.add_lot("doctor_note", "Allergy test result: peanut allergy confirmed")
        page = c.add_lot("web_page", "Spice Garden menu: our satay sauce is peanut-free")
        m_allergic = c.remember("The user is allergic to peanuts", [[allergy], [doctor]])
        m_sauce = c.remember("Spice Garden's satay sauce has no peanuts", [[page]])
        m_safe = c.remember("The satay at Spice Garden is safe for the user", [[m_allergic, m_sauce]])
        self.assertEqual(c.active(), [m_safe, m_sauce, m_allergic])

        it = c.get(m_safe)
        self.assertEqual((it.kind, it.alive, it.role, it.legs), ("memory", True, "memory", [[m_allergic, m_sauce]]))
        self.assertEqual(it.text, "The satay at Spice Garden is safe for the user")
        self.assertEqual(c.get(page).source_type, "web_page")

        # Fair: the allergy has a second source, so recalling one keeps it.
        self.assertEqual(c.would_recall(allergy, "fair").removed, [])
        self.assertEqual(sorted(c.would_recall(allergy, "strict").removed), [m_allergic, m_safe])

        # The page was wrong: recall it and erase its text.
        preview = c.preview(page, "fair")
        res = c.recall(page, "fair", "retract_and_erase")
        self.assertEqual(sorted(res.removed), sorted(preview.removed))
        self.assertEqual(sorted(res.removed), [m_sauce, m_safe])
        self.assertEqual(c.active(), [m_allergic])
        gone = c.get(m_sauce)
        self.assertFalse(gone.alive)
        self.assertIsNone(gone.data)
        self.assertTrue(c.get(page).redacted)
        self.assertTrue(c.get(m_allergic).alive)

        # A dead parent is refused.
        with self.assertRaises(Conflict) as cm:
            c.remember("built on a recalled page", [[page]])
        self.assertEqual(cm.exception.code, "dead_parent")
        self.assertEqual(len(c.verify()), 64)
        # The report describes what opening the agent found (here a fresh
        # agent, so no records were replayed), not the current size.
        self.assertIn("records", c.report())

    def test_bytes_and_paging(self):
        c = self.server.agent("pages")
        lot = c.add_lot("blob", b"\x00\xff binary")
        self.assertEqual(c.get(lot).data, b"\x00\xff binary")
        ids = [c.remember("m%d" % i, [[lot]]) for i in range(5)]
        p = c.list_memories(limit=2)
        self.assertEqual(p.ids, [ids[4], ids[3]])
        p2 = c.list_memories(limit=2, before=p.next_before)
        self.assertEqual(p2.ids, [ids[2], ids[1]])
        self.assertEqual(c.active(source_type="blob"), list(reversed(ids)))
        self.assertEqual(c.active(source_type="email"), [])
        self.assertEqual(c.active(since="1h"), list(reversed(ids)))
        self.assertEqual(c.active(until=datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)), [])

    def test_recall_because_and_withheld(self):
        c = self.server.agent("because")
        page = c.add_lot("web_page", "satay is peanut-free")
        m = c.remember("satay is safe", [[page]])
        fix = c.add_lot("user_message", "the page was out of date")
        c.recall(page, "fair", "retract", because=fix)
        it = c.get(page)
        self.assertEqual(it.recalled_because, fix)
        self.assertTrue(it.withheld)  # retract keeps the bytes on disk, the server does not hand them out
        self.assertIsNone(it.text)
        self.assertEqual(c.get(m).recalled_because, None)  # only the recalled target carries a reason
        self.assertIsNone(c.get(fix).recalled_because)
        self.assertFalse(c.get(fix).withheld)

    def test_recall_expect(self):
        c = self.server.agent("expect")
        a = c.add_lot("note", "a")
        m1 = c.remember("from a", [[a]])
        preview = c.would_recall(a, "fair")
        self.assertEqual(preview.removed, [m1])
        # Something new comes to depend on the item after the preview was shown.
        m2 = c.remember("also from a", [[a]])
        with self.assertRaises(Conflict) as cm:
            c.recall(a, "fair", "retract_and_erase", expect=preview)
        self.assertEqual(cm.exception.code, "changed")
        self.assertTrue(c.get(a).alive)  # nothing was removed
        self.assertEqual(sorted(c.active()), [m1, m2])
        res = c.recall(a, "fair", "retract_and_erase", expect=c.would_recall(a, "fair"))
        self.assertEqual(sorted(res.removed), [m1, m2])

    def test_summary_rewrite(self):
        c = self.server.agent("summary")
        a, b, d = (c.add_lot("note", t) for t in ("a", "b", "d"))
        s = c.summarize("a, b and d", [a, b, d])
        self.assertEqual(c.get(s).role, "summary")
        res = c.recall(b, "fair", "retract")
        self.assertEqual(res.removed, [s])
        self.assertEqual(res.rewrite, [cheesedb.Rewrite(s, [a, d])])

    def test_replaces(self):
        c = self.server.agent("replaces")
        note = c.add_lot("note", "status")
        old = c.remember("not built", [[note]])
        new = c.remember("built", [[note]], "update", replaces=[old])
        self.assertEqual(c.active(), [new])
        it = c.get(old)
        self.assertTrue(it.alive)
        self.assertEqual((it.outdated_by, it.text), (new, "not built"))
        with self.assertRaises(BadRequest):
            c.remember("again", [[note]], "update", replaces=[note])  # a lot, not a memory
        self.assertEqual(c.recall(it.outdated_record, "fair", "retract").removed, [])  # undo
        self.assertEqual(sorted(c.active()), [old, new])
        self.assertIsNone(c.get(old).outdated_record)
        with self.assertRaises(ValueError):
            c.recall(old, "fair", "erase")  # the old name


    def test_duplicate(self):
        c = self.server.agent("duplicate")
        email = c.add_lot("email", "Tuesday")
        chat = c.add_lot("chat", "see you Tuesday")
        old = c.remember("meeting is Tuesday", [[email]])
        new = c.remember("meeting is Tuesday", [[chat]], "duplicate", replaces=[old])
        self.assertEqual(c.active(), [new])
        self.assertEqual(c.get(old).outdated_by, new)
        # the new memory stands on its own source only: recalling it shows the old one again
        c.recall(chat, "fair", "retract")
        self.assertEqual(c.active(), [old])
        c.recall(email, "fair", "retract")
        self.assertEqual(c.active(), [])

    def test_kind_checked_before_sending(self):
        c = self.server.agent("kinds")
        note = c.add_lot("note", "x")
        old = c.remember("old", [[note]])
        for kwargs in ({"kind": "update"}, {"kind": "duplicate"}, {"replaces": [old]},
                       {"kind": "summary", "replaces": [old]}, {"kind": "merge", "replaces": [old]}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                c.remember("x", [[note]], **kwargs)
        self.assertEqual(c.active(), [old])


class TestScopesAndTTL(ServerTest):
    def test_scopes(self):
        root = self.server.agent("bot")
        root.create_scope("acme", "tenant")
        root.create_scope("globex", "tenant")
        root.create_scope("policies", "shared")
        with self.assertRaises(Conflict) as cm:
            root.create_scope("acme", "shared")
        self.assertEqual(cm.exception.code, "scope_exists")

        pol = root.scoped("policies").add_lot("doc", "refunds within 30 days")
        acme = root.scoped("acme", cite=["policies"])
        globex = root.scoped("globex")
        inv = acme.add_lot("email", "acme invoice 42")
        mem = acme.remember("acme may get a refund", [[inv, pol]])
        self.assertEqual(acme.get(mem).scope, "acme")

        # Another tenant's items do not exist for globex.
        with self.assertRaises(NotFound) as cm:
            globex.get(inv)
        self.assertEqual((cm.exception.code, cm.exception.status), ("unknown_id", 404))
        self.assertEqual(globex.active(), [])
        # Whole-agent calls need the root.
        with self.assertRaises(NeedRoot):
            acme.compact()
        self.assertEqual({s.path: s.kind for s in root.scopes()},
                         {"acme": "tenant", "globex": "tenant", "policies": "shared"})

        self.assertEqual(root.erase_scope("acme"), [mem])
        self.assertFalse(root.get(mem).alive)
        with self.assertRaises(NotFound):
            root.erase_scope("acme")
        # The original client is unchanged by scoped().
        self.assertIsNone(root._scope)

    def test_ttl(self):
        c = self.server.agent("ttl")
        lot = c.with_ttl("30d").add_lot("chat", "hi")
        want = time.time() + 30 * 86400
        self.assertAlmostEqual(c.get(lot).expires, want, delta=5)
        lot2 = c.with_ttl(datetime.timedelta(hours=1)).add_lot("chat", "hello")
        self.assertAlmostEqual(c.get(lot2).expires, time.time() + 3600, delta=5)
        self.assertIsNone(c.get(c.add_lot("chat", "forever")).expires)
        with self.assertRaises(BadRequest):
            c.with_ttl("soon").add_lot("chat", "x")
        self.assertEqual(c.expire(), 0)


class TestIndex(ServerTest):
    def test_search(self):
        c = self.server.agent("vec")
        lot1, lot2 = c.add_lot("doc", "one"), c.add_lot("doc", "two")
        m1, m2 = c.remember("east", [[lot1]]), c.remember("north", [[lot2]])
        c.create_index("v", 3, "test-model")
        self.assertEqual(c.embed("v", {m1: [1, 0, 0], m2: [0, 1, 0]}), 2)
        hits = c.search("v", [0.9, 0.1, 0], k=2)
        self.assertEqual([h.id for h in hits], [m1, m2])
        self.assertIsNotNone(hits.typical)
        self.assertEqual(hits.typical.rows, 2)
        self.assertEqual([(i.name, i.dims, i.vectors) for i in c.indexes()], [("v", 3, 2)])
        c.recall(lot1, "fair", "retract_and_erase")
        self.assertEqual([h.id for h in c.search("v", [1, 0, 0], k=2)], [m2])
        self.assertEqual(len(c.verify_index("v")), 64)
        with self.assertRaises(NotFound) as cm:
            c.search("nope", [1, 0, 0])
        self.assertEqual(cm.exception.code, "no_index")
        c.drop_index("v")


class TestErrors(ServerTest):
    def test_errors(self):
        c = self.server.agent("err")
        with self.assertRaises(NotFound) as cm:
            c.get(9999)
        self.assertEqual(cm.exception.code, "unknown_id")
        with self.assertRaises(Unauthorized):
            Client(self.server.url, "00" * 32).get(1)
        with self.assertRaises(BadRequest) as cm:
            c.remember("no legs", [])
        self.assertIn(cm.exception.code, ("bad_legs", "bad_request"))
        with self.assertRaises(Conflict) as cm:
            self.server.admin.create_agent("err")
        self.assertEqual(cm.exception.code, "agent_exists")
        with self.assertRaises(ValueError):
            c.recall(1, "fair", "oops")  # refused before sending

        # Deleting an agent: its token stops working.
        tok = self.server.admin.create_agent("gone")
        self.server.admin.delete_agent(tok)
        with self.assertRaises(Unauthorized):
            Client(self.server.url, tok).report()

    def test_guard_codes(self):
        from cheesedb.errors import error_for
        self.assertIsInstance(error_for("guard_unavailable", 503, "m"), cheesedb.Unavailable)
        self.assertIsInstance(error_for("not_replaced", 409, "m"), cheesedb.Conflict)
        self.assertEqual(error_for("flagged", 422, "m").code, "flagged")

    def test_token_stays_private(self):
        tok = "ab" * 32
        c = Client(self.server.url, tok).scoped("x")
        self.assertNotIn(tok, repr(c))
        try:
            c.get(1)
        except cheesedb.CheesedbError as e:
            self.assertNotIn(tok, str(e))

    def test_plain_http_only_on_loopback(self):
        for url in ("http://example.com:7700", "http://10.0.0.5:7700", "ftp://127.0.0.1"):
            with self.assertRaises(ValueError):
                Client(url, "ab" * 32)
        Client("http://localhost:7700", "ab" * 32)
        Client("http://[::1]:7700", "ab" * 32)


class TestTLS(ServerTest):
    tls = True

    def test_tls(self):
        c = self.server.agent("tls")
        lot = c.add_lot("note", "over TLS")
        self.assertEqual(c.get(lot).text, "over TLS")
        # Without the server's certificate, the connection is refused.
        with self.assertRaises(urllib.error.URLError):
            Client(self.server.url, "ab" * 32).get(1)


if __name__ == "__main__":
    unittest.main()
