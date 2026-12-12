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
assert "building-apps/references/api-handler.py" in files
assert not any(name.endswith(".pyc") for name in files)
