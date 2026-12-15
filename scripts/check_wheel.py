"""Run with an isolated interpreter after installing the Studio wheel."""

from importlib.metadata import version

import nontainer_studio
from nontainer_studio.config import app_assets_dir
from nontainer_studio.server import STATIC
from nontainer_studio.skills import SkillsMixin

assert version("nontainer-studio") == nontainer_studio.__version__
assert (STATIC / "index.html").is_file()
assert (app_assets_dir() / "arrow.mjs").is_file()
files = SkillsMixin._starter_files(commands=True, wsgit=True)
assert "building-apps/SKILL.md" in files
assert "building-apps/references/handlers.md" in files
assert "building-apps/host/references/vendor.md" in files
assert "building-apps/starters/dashboard/app/api/summary.py" in files
assert "building-apps/starters/dashboard/tests/test_summary.py" in files
assert "building-apps/starters/catalog/app/api/_cron.py" in files
assert "building-apps/starters/counter/app/api/_tick.py" in files
assert b"testdb" in files["building-apps/SKILL.md"]
assert b"ws-env reset test" in files["building-apps/SKILL.md"]
assert b"agent-tasks" not in files["building-apps/SKILL.md"]
assert not any(name.endswith(".pyc") for name in files)
