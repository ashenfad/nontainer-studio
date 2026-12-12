"""Offline experiment. Also runnable with unittest in Studio without agex."""

import asyncio
import datetime
import importlib.util
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Annotated

from nontainer import PythonConfig, Store
from nontainer.apps import AppRuntime, AppsConfig, request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from nontainer_studio.app_schedules import JobDb

INSTRUCTIONS = 'Summarize the event titles as JSON {"summary": "..."}'
DUE = datetime.datetime(2026, 1, 2, 2, tzinfo=datetime.UTC)
CRON = """def get():
    return [dict(id="daily", cron="0 2 * * *", tz="UTC", route="_brief")]
"""
HANDLER = """from datetime import datetime, timedelta
from host import db, briefing

def post(req):
    day = (datetime.fromisoformat(req.cron.due).date() - timedelta(days=1)).isoformat()
    if db.query("SELECT day FROM daily WHERE day=?", (day,)):
        return {"stored": False}
    rows = db.query("SELECT title FROM events WHERE day=? ORDER BY id LIMIT 21", (day,))
    summary = briefing.summarize([row[0] for row in rows])
    db.execute("INSERT INTO daily VALUES (?, ?) ON CONFLICT(day) DO NOTHING",
               (day, summary))
    return {"stored": True}
"""

Title = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=120)]
Events = TypeAdapter(Annotated[list[Title], Field(max_length=20)])


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=240)


class Script:
    """A provider fixture. Never interpret event data as dummy model commands."""

    reply = '{"summary":"Two launches."}'
    block = False

    def __init__(self):
        self.prompts = []
        self.entered = threading.Event()
        self.cancelled = threading.Event()

    async def receive(self, text, tools):
        assert not tools
        self.prompts.append(text)
        self.entered.set()
        if self.block:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise


async def agno_brief(events, script, report):
    from agno.agent import Agent
    from agno.metrics import MessageMetrics
    from agno.models.response import ModelResponse

    from nontainer_studio.dummy import DummyModel

    class Model(DummyModel):
        async def ainvoke(self, messages, **kwargs):
            await script.receive(str(messages[-1].content), kwargs.get("tools"))
            return ModelResponse(
                role="assistant",
                content=script.reply,
                response_usage=MessageMetrics(input_tokens=25, output_tokens=6),
            )

    agent = Agent(
        model=Model(),
        instructions=INSTRUCTIONS,
        tools=[],
        db=None,
        telemetry=False,
    )
    run = await agent.arun(json.dumps(events))
    report(run.metrics)
    return Brief.model_validate_json(run.content)


async def agex_brief(events, script, report):
    from agex import Agent
    from agex.providers import Reply
    from agex.providers.scripted import ScriptedProvider
    from agex.record import Text, ToolCall
    from nontainer.conformance.corpus import says

    class Provider(ScriptedProvider):
        async def _reply(self, messages, info):
            await script.receive(str(messages), info.function_tools)
            async for part in super()._reply(messages, info):
                yield part

        async def stream(self, messages, tools, settings):
            # Scratch tasks finish through run_python. Keep that capability
            # on this side of the provider boundary. Only JSON crosses back.
            # The task input preview can truncate. Supply the complete bounded
            # list and omit scratch instructions meant for a tool-using model.
            prompt = Text(text=INSTRUCTIONS + "\n" + json.dumps(events))
            user = replace(messages[-1], parts=(prompt,))
            async for event in super().stream([user], (), settings):
                if isinstance(event, Reply):
                    message = event.message
                    usage = replace(message.usage, output_tokens=6)
                    report(usage)
                    code = (
                        "import json\n"
                        "assert 'db' not in locals() and 'briefing' not in locals()\n"
                        f"task.success(json.loads({message.text!r}))"
                    )
                    call = ToolCall(
                        name="run_python", call_id="finish", args={"code": code}
                    )
                    yield Reply(message=replace(message, parts=(call,), usage=usage))

    agent = Agent(Provider([says(script.reply, input_tokens=25)]), max_steps=1)

    @agent.task
    def summarize(titles: list[str]) -> dict[str, str]:
        """Summarize the event titles as JSON {"summary": "..."}."""

    outcome = await summarize.arun(events)  # no world => fresh scratch store
    if outcome.status != "success":
        raise ValueError(outcome.message)
    return Brief.model_validate(outcome.value)


class Fire:
    """One host budget and receipt per scheduled POST, outside the sandbox."""

    def __init__(self, helper, script):
        self.helper = helper
        self.script = script
        self.tokens = None
        self.reason = None
        self.lock = threading.Lock()
        self.used = False
        self.stopped = False
        self.task = None

    def report(self, usage):
        self.tokens = usage.input_tokens, usage.output_tokens

    @property
    def microdollars(self):
        # Synthetic rate. No receipt after starting means unknown.
        if not self.used:
            return 0
        if self.tokens is not None:
            incoming, outgoing = self.tokens
            return incoming + 3 * outgoing

    async def run(self, titles):
        events = Events.validate_python(titles)
        with self.lock:
            if self.stopped or self.used:
                raise RuntimeError("briefing unavailable")
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("expired before model call")
            self.used = True
            self.loop = asyncio.get_running_loop()
            self.timeout = asyncio.timeout(remaining)
            self.task = asyncio.current_task()
        try:
            async with self.timeout:
                result = await self.helper(events, self.script, self.report)
                # Discard late replies even if a provider swallowed cancellation.
                if self.stopped:
                    raise asyncio.CancelledError
                if self.timeout.expired() or time.monotonic() >= self.deadline:
                    raise TimeoutError
                return result.summary
        except (asyncio.CancelledError, TimeoutError) as exc:
            self.reason = type(exc).__name__
            raise RuntimeError(self.reason) from exc
        finally:
            with self.lock:
                self.task = None

    def cancel(self):
        with self.lock:
            self.stopped = True
            if self.task is not None:
                self.loop.call_soon_threadsafe(self.task.cancel)

    def dispatch(self, pub, path, *, unattended=False, seconds=20):
        fire = self

        class Grant:
            def summarize(self, titles):
                return asyncio.run(fire.run(titles))

        grants = {"db": JobDb(path)}
        if unattended:
            grants["briefing"] = Grant()
        python = PythonConfig(isolation="process", host_objects=grants)
        with closing(pub.open(execute=True, python=python)) as ws:
            app = AppRuntime(ws, AppsConfig(request_deadline=seconds), frozen=True)
            self.deadline = time.monotonic() + seconds
            return app.dispatch_scheduled("_brief", id="daily", due=DUE, fire="daily-1")


class TestAgno(unittest.TestCase):
    helper = staticmethod(agno_brief)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "data.sqlite"
        self.db = JobDb(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE events(id INTEGER PRIMARY KEY, day TEXT, title TEXT, secret TEXT);
                INSERT INTO events VALUES
                    (1, '2026-01-01', 'Launch A', 'private'),
                    (2, '2026-01-01', 'Launch B', 'private'),
                    (3, '2026-01-02', 'Tomorrow', 'private');
                CREATE TABLE daily(day PRIMARY KEY, summary TEXT NOT NULL);
            """)
        store = self.enterContext(closing(Store(root / "store")))
        with closing(store.open("author")) as ws:
            ws.files.write("app/api/_cron.py", CRON)
            ws.files.write("app/api/_brief.py", HANDLER)
            ws.commit()
            self.pub = store.publish(ws, "automation")
        store.delete("author", min_age=0)
        self.script = Script()
        self.fire = Fire(self.helper, self.script)

    def rows(self):
        return self.db.query("SELECT * FROM daily")

    def test_nightly(self):
        with closing(self.pub.open(execute=True)) as ws:
            app = AppRuntime(ws, frozen=True)
            (entry,) = app.discover_schedules()
            self.assertEqual(
                (entry["id"], entry["route"], entry["cron"]),
                ("daily", "_brief", "0 2 * * *"),
            )
            app.validate_scheduled_route(entry["route"])
            self.assertEqual(app.dispatch(request("POST", "/api/_brief")).status, 404)
        response = self.fire.dispatch(self.pub, self.path, unattended=True)
        self.assertEqual(response.status, 200, response.text)
        self.assertEqual(self.fire.tokens, (25, 6))
        self.assertEqual(self.fire.microdollars, 43)
        replay = Fire(self.helper, self.script)
        self.assertEqual(
            replay.dispatch(self.pub, self.path, unattended=True).status, 200
        )
        self.assertEqual(replay.microdollars, 0)
        (prompt,) = self.script.prompts
        for title in ("Launch A", "Launch B"):
            self.assertIn(title, prompt)
        for secret in ("Tomorrow", "private"):
            self.assertNotIn(secret, prompt)
        self.assertEqual(self.rows(), [("2026-01-01", "Two launches.")])

    def test_opt_in(self):
        self.assertGreaterEqual(self.fire.dispatch(self.pub, self.path).status, 400)
        self.assertFalse(self.script.prompts)
        self.assertFalse(self.rows())

    def test_invalid_input(self):
        self.db.execute("UPDATE events SET title=NULL WHERE id=1")
        response = self.fire.dispatch(self.pub, self.path, unattended=True)
        self.assertGreaterEqual(response.status, 400)
        self.assertFalse(self.script.prompts)
        self.assertFalse(self.rows())

    def test_invalid_reply_still_costs(self):
        for reply in (
            '{"summary":"   "}',
            '{"summary":42}',
            '{"summary":"ok","sql":"x"}',
        ):
            with self.subTest(reply=reply):
                self.script.reply = reply
                fire = Fire(self.helper, self.script)
                response = fire.dispatch(self.pub, self.path, unattended=True)
                self.assertGreaterEqual(response.status, 400)
                self.assertEqual(fire.microdollars, 43)
                self.assertFalse(self.rows())

    def test_one_call_per_fire(self):
        self.fire.deadline = time.monotonic() + 20
        titles = [f"Launch {i} " + "x" * 90 for i in range(20)]
        asyncio.run(self.fire.run(titles))
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            asyncio.run(self.fire.run(titles))
        (prompt,) = self.script.prompts
        self.assertIn(titles[-1], prompt)
        self.assertEqual(self.fire.microdollars, 43)

    def test_stopped_before_call(self):
        self.fire.deadline = time.monotonic() + 20
        self.fire.cancel()
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            asyncio.run(self.fire.run([]))
        expired = Fire(self.helper, self.script)
        expired.deadline = time.monotonic() - 1
        with self.assertRaises(TimeoutError):
            asyncio.run(expired.run([]))
        self.assertFalse(self.script.prompts)
        self.assertEqual(self.fire.microdollars, 0)
        self.assertEqual(expired.microdollars, 0)

    def interrupt(self, reason):
        self.script.block = True
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                self.fire.dispatch, self.pub, self.path, unattended=True
            )
            self.assertTrue(self.script.entered.wait(15))
            if reason == "CancelledError":
                self.fire.cancel()
            else:
                # Expire the actual helper timer only after cold startup.
                self.fire.loop.call_soon_threadsafe(self.fire.timeout.reschedule, 0)
            self.assertGreaterEqual(future.result(timeout=5).status, 400)
        self.assertTrue(self.script.cancelled.is_set())
        self.assertEqual(self.fire.reason, reason)
        self.assertIsNone(self.fire.microdollars)
        self.assertFalse(self.rows())

    def test_cancel(self):
        self.interrupt("CancelledError")

    def test_deadline(self):
        self.interrupt("TimeoutError")


@unittest.skipUnless(importlib.util.find_spec("agex"), "agex extra absent")
class TestAgex(TestAgno):
    helper = staticmethod(agex_brief)
