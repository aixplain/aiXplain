"""Tests for ``.github/tools/build_plugin_release.py``: the plugin copy the directory reads."""

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "build_plugin_release", REPO_ROOT / ".github" / "tools" / "build_plugin_release.py"
)
build_plugin_release = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_plugin_release)


@pytest.fixture
def plugin(tmp_path):
    return build_plugin_release.build(tmp_path / "release")


def test_the_release_has_no_symlinks(plugin):
    assert not [path for path in plugin.rglob("*") if path.is_symlink()]


def test_the_release_ships_every_skill_the_plugin_links_to(plugin):
    linked = {path.name for path in (REPO_ROOT / "plugins" / "aixplain" / "skills").iterdir()}
    assert linked
    for name in linked:
        source = REPO_ROOT / "skills" / name / "SKILL.md"
        assert (plugin / "skills" / name / "SKILL.md").read_bytes() == source.read_bytes()


def test_the_release_has_a_license_and_no_maintainer_tooling(plugin):
    assert (plugin / "LICENSE").is_file()
    assert not list(plugin.rglob("tooling"))


def test_the_manifest_files_and_key_option_resolve(plugin):
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert (plugin / manifest["icon"]).is_file()
    option = manifest["userConfig"]["aixplain_api_key"]
    assert option["sensitive"] is True
    # Installs that predate the prompt keep using the environment variable.
    assert option["default"] == "${AIXPLAIN_API_KEY}"
    mcp = json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))
    headers = mcp["mcpServers"]["aixplain-marketplace-search"]["headers"]
    assert headers["Authorization"] == "Bearer ${user_config.aixplain_api_key}"
