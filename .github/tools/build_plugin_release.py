"""Build a copy of the aixplain plugin that Anthropic's plugin directory accepts.

The plugin links to the folders in ``skills/``, and the directory refuses links. This
writes the same plugin with real files. ``plugin-release.yaml`` pushes the result to the
``plugin-release`` branch, which the directory follows.

Usage:
    python .github/tools/build_plugin_release.py <empty output folder>
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN = Path("plugins") / "aixplain"
# tooling/ holds maintainer scripts that users don't need.
IGNORED = shutil.ignore_patterns("tooling", "__pycache__", ".DS_Store")


def build(output: Path) -> Path:
    """Write the plugin under ``output`` with real files and return its folder."""
    target = output / PLUGIN
    shutil.copytree(REPO_ROOT / PLUGIN, target, symlinks=False, ignore=IGNORED)
    shutil.copy(REPO_ROOT / "LICENSE", target / "LICENSE")
    return target


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: build_plugin_release.py <empty output folder>")
    print(build(Path(sys.argv[1])))
