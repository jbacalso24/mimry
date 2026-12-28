from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from importlib import metadata
from pathlib import Path


def install_channel() -> str | None:
    """How MIMRY was installed: "uv tool", "pipx", "brew", "scoop"."""
    parts = Path(sys.prefix).parts
    if ("Cellar", "mimry") in zip(parts, parts[1:], strict=False):
        return "brew"
    # The Scoop package holds a uv tool folder, so this check is first.
    if any(
        (folder / "install.json").is_file() and (folder / "manifest.json").is_file()
        for folder in Path(sys.prefix).parents[:2]
    ):
        return "scoop"
    if (Path(sys.prefix) / "uv-receipt.toml").is_file():
        return "uv tool"
    if "pipx" in Path(sys.prefix).parts:
        return "pipx"
    return None


def upgrade_argv(channel: str | None) -> list[str]:
    """The installer command that upgrades MIMRY through its channel."""
    if channel == "uv tool":
        return ["uv", "tool", "upgrade", "mimry"]
    if channel == "pipx":
        return ["pipx", "upgrade", "mimry"]
    if channel == "brew":
        return ["brew", "upgrade", "mimry"]
    if channel == "scoop":
        return ["scoop", "update", "mimry"]
    return [sys.executable, "-m", "pip", "install", "--upgrade", "mimry"]


def embed_command() -> str:
    """The command that adds the embeddings extra."""
    channel = install_channel()
    # Homebrew and Scoop packages have no extras.
    if channel in ("uv tool", "brew", "scoop"):
        return 'uv tool install "mimry[embed]"'
    # pipx inject with the extra on the main package keeps its recorded
    # source, so the install is not swapped for the index copy.
    if channel == "pipx":
        return 'pipx inject mimry "mimry[embed]"'
    return 'pip install "mimry[embed]"'


def command_text(argv: list[str]) -> str:
    """An argument list as a command line people can read and run."""
    return " ".join(f'"{part}"' if " " in part else part for part in argv)


def upgrade_command() -> str:
    """The upgrade command as text, for people to read and run."""
    return command_text(upgrade_argv(install_channel()))


def repair_command() -> str:
    """The command that reinstalls MIMRY with all its dependencies."""
    if install_channel() == "pipx":
        # `pipx upgrade` does nothing when MIMRY is already the latest
        # version, so a broken pipx install needs a reinstall.
        return "pipx reinstall mimry"
    # `uv tool upgrade` syncs the tool environment in place, editable
    # installs included. `uv tool install --force` deletes it first
    # instead, and on Windows that fails halfway while a MIMRY server
    # runs.
    return upgrade_command()


def direct_url(dist: metadata.Distribution) -> dict | None:
    """PEP 610 direct_url.json: None when absent, {} when unreadable."""
    raw = dist.read_text("direct_url.json")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def local_folder(url: str) -> str:
    return urllib.request.url2pathname(urllib.parse.urlsplit(url).path)


def editable_folder(direct: dict | None) -> str | None:
    """The source folder of an editable install, or None."""
    dir_info = direct.get("dir_info") if direct else None
    url = direct.get("url") if direct else None
    editable = isinstance(dir_info, dict) and dir_info.get("editable") is True
    if editable and isinstance(url, str) and url:
        return local_folder(url)
    return None
