"""Offline experiment with a scheduled index and one host-bound reader."""

import datetime
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from nontainer import PythonConfig, Store
from nontainer.apps import AppRuntime, request
from nontainer.wsgit import register_wsgit

from nontainer_studio.app_schedules import DiscoveryDb, JobDb

SKILL = """---
name: search
description: Find document IDs by a single keyword.
---
Use the shared index with `from host import search` and
`search.lookup("orchid")`. Cite the version and revision with each match.
If the host hasn't granted search, report that search is unavailable.
"""
CRON = """def get():
    return [dict(id="daily", cron="0 2 * * *", tz="UTC", route="_refresh")]
"""
REFRESH = """import json
from host import db

def post(req):
    terms = {}
    for doc, title in db.query("SELECT id, title FROM docs WHERE shared ORDER BY id"):
        for word in sorted(set(title.lower().split())):
            terms.setdefault(word, []).append(doc)
    db.execute("INSERT INTO snapshots(due, terms) VALUES (?, ?) "
               "ON CONFLICT(due) DO NOTHING", (req.cron.due, json.dumps(terms)))
    return {"ok": True}
"""
SEARCH = """import json
from host import index

def post(req):
    word = req.require("word")
    revision, terms = index.latest()
    return {"revision": revision, "ids": json.loads(terms).get(word, [])}
"""
LOOKUP = """from host import search
answer = search.lookup(word)
"""


def binding(host, worker):
    """The only operation installed in a worker. No caller-selected target."""

    class Index:
        def latest(self):
            rows = DiscoveryDb(host.path).query(
                "SELECT revision, terms FROM snapshots ORDER BY due DESC LIMIT 1"
            )
            return rows[0] if rows else (None, "{}")

    class Search:
        def lookup(self, word):
            if worker not in host.allowed:
                raise PermissionError("search revoked")
            if (
                not isinstance(word, str)
                or not 1 <= len(word) <= 40
                or not word.isalpha()
            ):
                raise ValueError("expected one keyword")
            pub = host.resolve()
            version = pub.current_version
            python = PythonConfig(isolation="process", host_objects={"index": Index()})
            with closing(pub.open(version.version, python=python)) as ws:
                body = json.dumps({"word": word}).encode()
                response = AppRuntime(ws, frozen=True).dispatch(
                    request("POST", "/api/search", body=body)
                )
            if response.status != 200:
                raise RuntimeError("search failed")
            result = json.loads(response.content)
            receipt = dict(
                worker=worker,
                version=version.version,
                ref=str(version.ref),
                revision=result["revision"],
            )
            host.calls.append(receipt)
            return dict(**receipt, ids=result["ids"])

    return Search()


class TestSharedIndex(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "documents.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE docs(id INTEGER PRIMARY KEY, title TEXT, shared INTEGER);
                INSERT INTO docs VALUES (1, 'Blue Orchid', 1), (2, 'Secret Orchid', 0);
                CREATE TABLE snapshots(revision INTEGER PRIMARY KEY, due TEXT UNIQUE, terms TEXT);
            """)
        self.store = self.enterContext(closing(Store(root / "store")))
        with closing(self.store.open("author")) as ws:
            ws.files.write("skills/search/SKILL.md", SKILL)
            ws.files.write("app/api/_cron.py", CRON)
            ws.files.write("app/api/_refresh.py", REFRESH)
            ws.files.write("app/api/search.py", SEARCH)
            ws.commit()
            self.store.publish(ws, "search-skill", paths=["skills/search"])
            self.store.publish(ws, "documents", version="v1")
            ws.files.write(
                "app/api/search.py", SEARCH.replace("get(word,", "get(word.lower(),")
            )
            ws.commit()
            pub = self.store.publish(ws, "documents", version="v2", current=False)
        self.reviewed = {version.ref for version in pub.versions}
        self.store.delete("author", min_age=0)
        self.allowed = {"reader"}
        self.calls = []
        self.reader = self.worker("reader")
        self.other = self.worker("other")

    def worker(self, name):
        grants = {"search": binding(self, name)} if name in self.allowed else {}
        python = PythonConfig(isolation="process", host_objects=grants)
        ws = self.enterContext(closing(self.store.open(name, python=python)))
        self.assertTrue(register_wsgit(ws))
        ws.take("search-skill/v1", paths=["skills/search"])
        return ws

    def resolve(self):
        pub = self.store.publication("documents")
        if not pub or pub.current_version.ref not in self.reviewed:
            raise PermissionError("search unavailable")
        return pub

    def refresh(self, day):
        pub = self.resolve()
        with closing(pub.open(execute=True)) as ws:
            self.assertFalse(ws.files.exists("app/index.html"))
            app = AppRuntime(ws, frozen=True)
            (entry,) = app.discover_schedules()
            self.assertEqual(
                (entry["route"], entry["cron"], entry["tz"]),
                ("_refresh", "0 2 * * *", "UTC"),
            )
            app.validate_scheduled_route(entry["route"])
            self.assertEqual(app.dispatch(request("POST", "/api/_refresh")).status, 404)
        python = PythonConfig(
            isolation="process", host_objects={"db": JobDb(self.path)}
        )
        with closing(pub.open(execute=True, python=python)) as ws:
            due = datetime.datetime(2026, 1, day, 2, tzinfo=datetime.UTC)
            response = AppRuntime(ws, frozen=True).dispatch_scheduled(
                entry["route"], id=entry["id"], due=due, fire=f"daily-{day}"
            )
            self.assertEqual(response.status, 200, response.text)

    def lookup(self, word, version, revision, ids):
        result = self.reader.run_python(LOOKUP, inputs={"word": word}, keep=["answer"])
        self.assertIsNone(result.error, result.error)
        ref = self.store.publication("documents").version(version).ref
        receipt = dict(
            worker="reader", version=version, ref=str(ref), revision=revision
        )
        self.assertEqual(result.namespace["answer"], dict(**receipt, ids=ids))
        self.assertEqual(self.calls[-1], receipt)

    def test_no_snapshot_is_distinct_from_no_match(self):
        self.lookup("orchid", "v1", None, [])
        self.refresh(1)
        self.lookup("missing", "v1", 1, [])

    def test_skill_and_discovery_do_not_grant_access(self):
        self.refresh(1)
        for worker in (self.reader, self.other):
            skill = worker.terminal("cat skills/search/SKILL.md")
            self.assertEqual(skill.stdout, SKILL)
            code = worker.terminal("ws-git show documents/v1:app/api/search.py")
            self.assertEqual(code.stdout, SEARCH, code)
            for grant in ("db", "index"):
                denied = worker.run_python(f"from host import {grant}")
                self.assertIn("ImportError", denied.error)
        self.lookup("orchid", "v1", 1, [1])
        self.lookup("secret", "v1", 1, [])
        denied = self.other.run_python(LOOKUP, inputs={"word": "orchid"})
        self.assertIn("ImportError", denied.error)
        self.assertNotIn("answer", denied.namespace)
        invalid = self.reader.run_python(LOOKUP, inputs={"word": "/api/_refresh"})
        self.assertIn("expected one keyword", invalid.error)
        self.assertEqual(len(self.calls), 2)

    def test_refresh_and_code_change_are_distinguishable(self):
        self.refresh(1)
        self.lookup("orchid", "v1", 1, [1])
        JobDb(self.path).execute("INSERT INTO docs VALUES (3, 'White Orchid', 1)")
        self.refresh(1)  # replay cannot replace an existing snapshot
        self.lookup("orchid", "v1", 1, [1])
        self.refresh(2)
        self.lookup("orchid", "v1", 2, [1, 3])
        self.lookup("Orchid", "v1", 2, [])
        self.store.set_current("documents", "v2")
        self.lookup("Orchid", "v2", 2, [1, 3])
        self.assertEqual(len(self.calls), 5)

    def test_revocation_and_unpublish_reach_existing_binding(self):
        self.refresh(1)
        self.lookup("orchid", "v1", 1, [1])
        self.allowed.clear()
        denied = self.reader.run_python(LOOKUP, inputs={"word": "orchid"})
        self.assertIn("search revoked", denied.error)
        self.allowed.add("reader")
        self.store.unpublish("documents", "v2")
        self.store.unpublish("documents", "v1")
        missing = self.reader.run_python(LOOKUP, inputs={"word": "orchid"})
        self.assertIn("search unavailable", missing.error)
        with closing(self.store.open("replacement")) as ws:
            ws.files.write("app/api/search.py", SEARCH + "\n# unreviewed\n")
            ws.commit()
            self.store.publish(ws, "documents", version="v1")
        replaced = self.reader.run_python(LOOKUP, inputs={"word": "orchid"})
        self.assertIn("search unavailable", replaced.error)
        with self.assertRaises(PermissionError):
            self.refresh(2)
        self.assertEqual(len(self.calls), 1)
