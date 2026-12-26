"""
SyncPad convergence suite: 8 tests.

Tests 1, 2, 3, 4 and 6 check the hand-built RGA CRDT engine directly.
Tests 5, 7 and 8 start the real server and talk to it over WebSockets,
the same way the browser does.

Run: python test_crdt.py
(or: python -m pytest test_crdt.py -v)
"""

import json
import random
import threading
import time
import uuid
from contextlib import contextmanager

import uvicorn
from websockets.sync.client import connect

from crdt import RGADocument
from main import app


# ---------- helpers: engine ----------

def type_text(doc: RGADocument, site_id: str, text: str, after_id=None):
    """Type `text` one character at a time, like a real user would."""
    nodes = []
    for ch in text:
        node = doc.local_insert(site_id, after_id=after_id, value=ch)
        nodes.append(node)
        after_id = node.id
    return nodes


def deliver(doc: RGADocument, nodes):
    for n in nodes:
        doc.apply_remote_insert(n.id, n.origin, n.value)


def two_replicas(text: str):
    """Two clients that both already have `text`."""
    a, b = RGADocument(), RGADocument()
    base = type_text(a, "siteA", text)
    deliver(b, base)
    assert a.get_text() == b.get_text() == text
    return a, b, base


# ---------- helpers: real server ----------

@contextmanager
def running_server():
    """Run the app on a free port in a background thread; yields a room URL."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "server did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}/ws/{uuid.uuid4().hex}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class FakeBrowser:
    """A minimal client: one socket plus its own copy of the document."""

    def __init__(self, url: str, name: str):
        self.ws = connect(url).__enter__()  # closed explicitly in close()
        self.send({"type": "join", "name": name})
        sync = self.wait_for("sync")
        self.site_id = sync["site_id"]
        self.doc = RGADocument()
        for n in sync["snapshot"]:
            self._apply_insert(n)
            if n["deleted"]:
                self.doc.apply_delete(tuple(n["id"]))

    def _apply_insert(self, msg: dict):
        origin = tuple(msg["origin"]) if msg["origin"] else None
        self.doc.apply_remote_insert(tuple(msg["id"]), origin, msg["value"])

    def send(self, msg: dict):
        self.ws.send(json.dumps(msg))

    def wait_for(self, msg_type: str) -> dict:
        while True:
            msg = json.loads(self.ws.recv(timeout=5))
            if msg["type"] == msg_type:
                return msg

    def type_text(self, text: str, after_id=None):
        nodes = type_text(self.doc, self.site_id, text, after_id)
        for n in nodes:
            self.send({"type": "insert", "id": n.id, "origin": n.origin, "value": n.value})
        return nodes

    def delete(self, node_id):
        self.doc.apply_delete(node_id)
        self.send({"type": "delete", "id": node_id})

    def receive_inserts(self, count: int):
        for _ in range(count):
            self._apply_insert(self.wait_for("insert"))

    def flush(self):
        """Wait until the server has handled everything we sent so far."""
        self.send({"type": "ping"})
        self.wait_for("pong")

    def close(self):
        self.ws.close()


# ---------- the 8 tests ----------

def test_1_same_position_insert():
    """Two clients type at exactly the same spot at the same time."""
    # Whole words at the start of an empty document.
    a, b = RGADocument(), RGADocument()
    word_a = type_text(a, "siteA", "AAAA")
    word_b = type_text(b, "siteB", "BBBB")
    deliver(a, word_b)
    deliver(b, reversed(word_a))  # different delivery order on purpose
    # Equal counters, so the higher site id goes first. Words stay in one piece.
    assert a.get_text() == b.get_text() == "BBBBAAAA"

    # Single characters between two existing ones.
    a, b, base = two_replicas("ac")
    char_a = type_text(a, "siteA", "B", after_id=base[0].id)
    char_b = type_text(b, "siteB", "Z", after_id=base[0].id)
    deliver(a, char_b)
    deliver(b, char_a)
    assert a.get_text() == b.get_text() == "aZBc"


def test_2_different_position_insert():
    """Edits at different places land where they were typed."""
    a, b, base = two_replicas("code")
    prefix = type_text(a, "siteA", "[PREFIX]")
    suffix = type_text(b, "siteB", "[SUFFIX]", after_id=base[-1].id)
    deliver(a, suffix)
    deliver(b, prefix)
    assert a.get_text() == b.get_text() == "[PREFIX]code[SUFFIX]"

    # Regression test for the Lamport clock: a second user typing in the middle
    # of existing text. With per-site counters this produced "helloX".
    a, b, base = two_replicas("hello")
    x = type_text(b, "siteB", "X", after_id=base[0].id)
    deliver(a, x)
    assert a.get_text() == b.get_text() == "hXello"


def test_3_concurrent_delete_and_insert():
    """A deletes a character while B, who hasn't seen the delete yet, inserts
    right after it. The tombstone keeps B's `origin` valid."""
    a, b, base = two_replicas("abc")
    deleted = base[1].id  # 'b'
    a.apply_delete(deleted)
    x = type_text(b, "siteB", "X", after_id=deleted)
    assert a.get_text() == "ac" and b.get_text() == "abXc"

    deliver(a, x)
    b.apply_delete(deleted)
    assert a.get_text() == b.get_text() == "aXc"


def test_4_four_client_convergence():
    """Four clients type at once and receive each other's edits in any order."""
    phrases = {"s1": "alpha ", "s2": "bravo ", "s3": "charlie ", "s4": "delta "}
    for seed in range(50):
        rng = random.Random(seed)
        docs = {site: RGADocument() for site in phrases}
        ops = {site: type_text(docs[site], site, text) for site, text in phrases.items()}
        for site, doc in docs.items():
            incoming = [n for other in ops if other != site for n in ops[other]]
            rng.shuffle(incoming)
            deliver(doc, incoming)
            assert not doc.pending, "some edits were never placed"

        texts = {doc.get_text() for doc in docs.values()}
        assert len(texts) == 1, f"diverged with seed {seed}: {texts}"
        final = texts.pop()
        assert len(final) == sum(map(len, phrases.values()))
        assert all(p in final for p in phrases.values()), f"a phrase was split: {final!r}"

    # Worst case: a character arrives before the ones it depends on. It must
    # wait, not be dropped or misplaced.
    n1, n2, n3 = type_text(RGADocument(), "s1", "abc")
    late = RGADocument()
    deliver(late, [n3, n2])
    assert late.get_text() == ""
    deliver(late, [n1])
    assert late.get_text() == "abc"


def test_5_disconnect_and_reconnect():
    """A client that drops out gets everything it missed when it returns."""
    with running_server() as url:
        alice, bob = FakeBrowser(url, "Alice"), FakeBrowser(url, "Bob")
        typed = alice.type_text("hello")
        bob.receive_inserts(5)
        assert bob.doc.get_text() == "hello"

        bob.close()
        alice.type_text(" world", after_id=typed[-1].id)
        alice.flush()

        bob = FakeBrowser(url, "Bob")
        assert bob.doc.get_text() == alice.doc.get_text() == "hello world"
        alice.close()
        bob.close()


def test_6_rapid_fire_paste():
    """A 100-character paste merges with 11 characters typed at the same time."""
    a, b = RGADocument(), RGADocument()
    paste, typed = "0123456789" * 10, "hello world"
    ops_a = type_text(a, "siteA", paste)
    ops_b = type_text(b, "siteB", typed)
    deliver(a, ops_b)
    deliver(b, ops_a)
    assert a.get_text() == b.get_text()
    assert len(a.get_text()) == 111
    assert paste in a.get_text() and typed in a.get_text()


def test_7_late_join():
    """A client joining mid-session gets the text, including tombstones."""
    with running_server() as url:
        alice = FakeBrowser(url, "Alice")
        typed = alice.type_text("hello")
        alice.delete(typed[1].id)  # remove 'e'
        alice.flush()

        carol = FakeBrowser(url, "Carol")
        assert carol.doc.get_text() == alice.doc.get_text() == "hllo"
        assert len(carol.doc.nodes) == 5  # 4 visible + 1 tombstone
        alice.close()
        carol.close()


def test_8_live_cursor():
    """When one client moves its cursor, the other gets the exact position."""
    with running_server() as url:
        alice, bob = FakeBrowser(url, "Alice"), FakeBrowser(url, "Bob")
        bob.send({"type": "cursor", "index": 42})
        msg = alice.wait_for("cursor")
        assert msg["index"] == 42 and msg["site_id"] == bob.site_id
        alice.close()
        bob.close()


TESTS = [
    test_1_same_position_insert,
    test_2_different_position_insert,
    test_3_concurrent_delete_and_insert,
    test_4_four_client_convergence,
    test_5_disconnect_and_reconnect,
    test_6_rapid_fire_paste,
    test_7_late_join,
    test_8_live_cursor,
]

if __name__ == "__main__":
    for test in TESTS:
        test()
        print(f"PASSED  {test.__name__}")
    print(f"\n{len(TESTS)}/{len(TESTS)} tests passed.")
