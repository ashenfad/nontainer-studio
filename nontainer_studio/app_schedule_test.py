"""Exercise a draft app once, with an in-memory publication and registry."""

import json
from contextlib import closing
from datetime import UTC, datetime

from nontainer import Store
from nontainer.apps import AppScheduleRegistry
from termish import CommandResult

from .app_schedules import scheduled_runtime
from .session import Db

_HELP = """\
usage: ws-app-cron list
       ws-app-cron run ID DUE

Read app/api/_cron.py against testdb and validate the whole list.
run also dispatches one matching POST against testdb. Supply the exact
nominal due time with an offset, e.g. 2030-01-02T02:00:00Z. Each run
starts fresh, even for the same ID and time. Only testdb writes persist.
"""


class _PostFailure(Exception):
    pass


class _TestHint:
    def changed(self):
        # Each command reads afresh. There is no clock to notify.
        pass


def _freeze(store, ws):
    # The terminal can see changes which have not been committed yet.
    root = f"{ws.root}/app"
    if not ws.files.fs.isfile(f"{root}/api/_cron.py"):
        raise ValueError("missing app/api/_cron.py")
    with closing(store.open("draft", root=ws.root, autocommit=False)) as draft:
        for path in ws.files.list(root, recursive=True):
            if ws.files.fs.isfile(path):
                draft.files.write(path, ws.files.read(path))
        draft.commit()
        return store.publish(draft, "simulation")


def _check(ws, python_config, store, stdout, log_sink, name, due):
    testdb = ws.runtime.python_config.host_objects.get("testdb")
    if not isinstance(testdb, Db) or testdb._path != ":memory:":
        raise ValueError("in-memory testdb required")
    publication = _freeze(store, ws)
    registry = AppScheduleRegistry(store)
    args = publication, publication.current, python_config, testdb, registry
    # Activate before the requested instant so even the first recurring
    # occurrence qualifies. Admission verifies the cadence or one-shot.
    start = due.timestamp() - 1 if due else 0
    view = registry.bind("simulation", publication.current, now=start)
    with scheduled_runtime(*args, log_sink=log_sink) as reader:
        entries = reader.discover_schedules(max_entries=registry.max_entries)
        view = registry.reconcile(
            view, entries, validate_route=reader.validate_scheduled_route, now=start
        )
    if view.discovery_error:
        raise ValueError(view.discovery_error)
    if name is None:
        stdout.write(json.dumps(entries, indent=2) + "\n")
    if (view.errors or view.ignored) and name not in view.schedules:
        errors = [f"{key}: {error}" for key, error in view.errors.items()]
        errors.extend(f"index {i}: {error}" for i, error in view.ignored.items())
        raise ValueError("\n".join(errors))
    if name is None:
        return
    if name not in view.schedules:
        raise ValueError(f"no schedule named {name!r}")
    run = registry.admit(view, name, due.timestamp(), now=due.timestamp())
    if run is None:
        raise ValueError(f"{name!r} is not due at {due.isoformat()}")
    try:
        with scheduled_runtime(*args, hint=_TestHint(), log_sink=log_sink) as worker:
            response = worker.dispatch_scheduled(
                run.route, id=name, due=due, fire=run.fire, body=run.body
            )
    except Exception as exc:
        raise _PostFailure(f"POST {run.route} (testdb) failed: {exc}") from exc
    report = f"POST {run.route} (testdb) {response.status} {response.text}\n"
    if not 200 <= response.status < 300:
        raise _PostFailure(report.rstrip())
    stdout.write(report)


def register_schedule_test(home, python_config):
    def register(ws):
        if not ws.runtime.supports_commands or ws.frozen:
            return

        def command(ctx):
            args = list(ctx.args)
            if args in (["-h"], ["--help"]):
                ctx.stdout.write(_HELP)
                return
            name = due = None
            if len(args) == 3 and args[0] == "run":
                name = args[1]
                try:
                    due = datetime.fromisoformat(args[2])
                    if due.utcoffset() is None:
                        raise ValueError
                    due = due.astimezone(UTC)
                except (OverflowError, ValueError):
                    return CommandResult(
                        exit_code=2, stderr="DUE needs an ISO timestamp with offset\n"
                    )
            elif args != ["list"]:
                return CommandResult(exit_code=2, stderr=_HELP)
            diagnostics = []
            try:
                with Store(memory=True) as store:
                    return _check(
                        ws,
                        python_config,
                        store,
                        ctx.stdout,
                        diagnostics.append,
                        name,
                        due,
                    )
            except _PostFailure as exc:
                failure = str(exc)
            except Exception as exc:
                failure = f"discovery (testdb): {exc}"
            # Frozen runtimes redact HTTP 500s. Give the author the actual
            # traceback from this simulation, never a live request log.
            return CommandResult(
                exit_code=1, stderr="\n".join([failure, *diagnostics]) + "\n"
            )

        command.__doc__ = _HELP
        ws.runtime.register_command("ws-app-cron", command, rebind=register)

    register(home)
