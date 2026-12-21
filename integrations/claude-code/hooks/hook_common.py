"""Shared project, configuration, target and subprocess checks for the Claude Code hooks."""

from __future__ import annotations

import configparser
import json
import os
import re
import subprocess
import time
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10 or older (the stock macOS python3 is 3.9): say so on an install, else stay quiet
    tomllib = None  # type: ignore[assignment]

TIME_LIMIT = 20
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]*")
PYTHON = re.compile(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?t?|next(?:-t)?")
PLATFORM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
INDEX_KEYS = {"index", "sources", "index-url", "extra-index-url", "find-links", "no-index", "default-index", "source"}
INCOMPLETE = "wheelgap: dependency check did not finish; wheel compatibility is not confirmed."
TIMED_OUT = "wheelgap: dependency check did not finish within 20 seconds; wheel compatibility is not confirmed."
OLD_PYTHON = "wheelgap: dependency check skipped; the hook needs python3 3.11 or newer."


def table(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("not a table")
    return value


def read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def custom_index() -> bool:
    """Do not send names from an alternate or offline installer configuration to PyPI."""
    if any(value and key.startswith("UV_INDEX_") and key != "UV_INDEX_URL" for key, value in os.environ.items()):
        return True
    if any(value and key.startswith("PIP_") and key != key.upper() for key, value in os.environ.items()):
        return True
    if any(
        os.environ.get(key)
        for key in (
            "PIP_PYPI_URL",
            "PIP_EXTRA_INDEX_URL",
            "PIP_FIND_LINKS",
            "PIP_NO_INDEX",
            "PIP_CONFIG_FILE",
            "UV_INDEX",
            "UV_EXTRA_INDEX_URL",
            "UV_FIND_LINKS",
            "UV_NO_INDEX",
            "UV_OFFLINE",
            "UV_CONFIG_FILE",
            "WHEELGAP_INDEX_URL",
            "PDM_PYPI_URL",
            "PDM_PYPI_PASSWORD",
        )
    ):
        return True
    return any(
        os.environ.get(key, "").rstrip("/") not in ("", "https://pypi.org/simple")
        for key in ("PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX")
    )


def index_settings(config: dict) -> bool:
    """Look for index settings in installer config, including nested or dotted tables."""
    return any(
        key.split(".")[0] in INDEX_KEYS | {"pypi", "repositories"}
        or (isinstance(value, dict) and index_settings(value))
        for key, value in config.items()
    )


def configured_index(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        if path.suffix == ".toml":
            return index_settings(read_toml(path))
        parser = configparser.RawConfigParser()
        with path.open(encoding="utf-8-sig") as stream:
            parser.read_file(stream)
        return any(
            INDEX_KEYS.intersection(settings)
            for settings in [parser.defaults(), *(parser[section] for section in parser.sections())]
        )
    except (OSError, ValueError, configparser.Error):
        # Unreadable config cannot establish that a name is public.
        return True


def external_config(root: Path) -> bool:
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    paths = [
        Path("/etc/pip.conf"),
        Path("/etc/uv/uv.toml"),
        home / ".pip/pip.conf",
        home / "Library/Application Support/pip/pip.conf",
        home / "Library/Application Support/pypoetry/config.toml",
        xdg / "pip/pip.conf",
        xdg / "uv/uv.toml",
        xdg / "pdm/config.toml",
        xdg / "pypoetry/config.toml",
        root / "pdm.toml",
        root / "poetry.toml",
    ]
    for directory in os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(os.pathsep):
        if directory:
            paths.extend(Path(directory) / name for name in ("pip/pip.conf", "uv/uv.toml", "pdm/config.toml"))
    for key in ("APPDATA", "PROGRAMDATA", "VIRTUAL_ENV", "CONDA_PREFIX"):
        if directory := os.environ.get(key):
            paths.extend(
                Path(directory) / name
                for name in (
                    "pip/pip.ini",
                    "pip.ini",
                    "pip.conf",
                    "uv/uv.toml",
                    "pypoetry/config.toml",
                    "pdm/config.toml",
                )
            )
    return any(configured_index(path) for path in paths)


def safe_config(config: dict, uv: dict) -> bool:
    """Refuse alternate indexes and network add-ons, including on a historical side."""
    tools = table(config.get("tool", {}))
    if index_settings(uv):
        return False
    if any(index_settings(table(tools.get(name, {}))) for name in ("uv", "poetry", "pdm")):
        return False
    settings = table(tools.get("wheelgap", {}))
    return not any(
        settings.get(key)
        for key in (
            "index-url",
            "offline",
            "no-cache",
            "online",
            "pyodide-lock",
            "notes",
            "conda-forge",
            "piwheels",
            "fix",
            "build-info",
        )
    )


def project(cwd: Path) -> tuple[Path, dict] | None:
    """Nearest project, refusing known alternate indexes and unreadable configuration."""
    if custom_index():
        return None
    root = cwd
    config: dict | None = None
    # Check ancestors too: uv workspaces and inherited config can name a private index.
    for folder in (cwd, *cwd.parents):
        uv = read_toml(folder / "uv.toml")
        path = folder / "pyproject.toml"
        data = read_toml(path)
        if not safe_config(data, uv):
            return None
        if path.is_file():
            wheelgap = table(table(data.get("tool", {})).get("wheelgap", {}))
            if config is None:
                root, config = folder, wheelgap
        if config is None and (folder / ".git").exists():
            root, config = folder, {}
    # The installers can also take their indexes from machine/user configuration.
    if external_config(root):
        return None
    return root, config or {}


def strings(value: object, pattern: re.Pattern) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return []
    items = [part.strip() for item in value for part in item.split(",")]
    return list(dict.fromkeys(items)) if all(pattern.fullmatch(item) for item in items) else []


def target_args(config: dict) -> list[str]:
    pythons, platforms = strings(config.get("python"), PYTHON), strings(config.get("targets"), PLATFORM)
    if not pythons or not platforms:
        return []
    args = [item for python in pythons for item in ("-p", python)]
    args += ["-t", ",".join(platforms)]
    for key, pattern in (
        ("glibc", r"[0-9]+\.[0-9]+"),
        ("musl", r"[0-9]+\.[0-9]+"),
        ("macos", r"[0-9]+(?:\.[0-9]+)?"),
        ("ios", r"[0-9]+(?:\.[0-9]+)?"),
        ("android-api", r"[0-9]+"),
        ("distro", r"[A-Za-z0-9_.-]+"),
    ):
        if key in config:
            value = str(config[key])
            if not re.fullmatch(pattern, value) or value.startswith("-"):
                return []
            args.extend(("--" + key, value))
    return args


def query(args: list[str], cwd: Path, deadline: float) -> dict:
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("wheelgap", TIME_LIMIT)
    # Do not use a project's uv tool/index config to fetch and execute the checker itself.
    result = subprocess.run(
        ["uvx", "--no-config", "wheelgap@latest", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=left,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise ValueError("wheelgap failed")
    report = table(json.loads(result.stdout))
    if "error" in report:
        raise ValueError("wheelgap failed")
    return report
