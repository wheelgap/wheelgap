"""`poetry wheelgap [ARGS]`: run wheelgap on the project's poetry.lock.

The lock is the source of truth: what's checked is what `poetry install` would install from it, not what happens to
be in the project's environment. wheelgap itself reads `[tool.wheelgap]` from the pyproject.toml beside the lock,
with the command line winning, so ARGS go to it as they are, and its exit code comes back unchanged.
"""

from __future__ import annotations

import subprocess
import sys
from typing import ClassVar

from cleo.helpers import argument
from cleo.io.inputs.argument import Argument
from cleo.io.inputs.argv_input import ArgvInput
from poetry.console.commands.command import Command
from poetry.plugins.application_plugin import ApplicationPlugin

# wheelgap's exit code for an error, which this plugin uses for its own (no poetry.lock).
EXIT_ERROR = 2


def passthrough_args(tokens: list[str], takes_value: set[str]) -> list[str]:
    """The arguments after the command's name, with the first `--` after it dropped.

    `tokens` is Poetry's command line without the program name: its global options (which Poetry has moved to the
    front), the command's name, then the rest. `takes_value` holds the spellings of the global options that take a
    separate value (`-C`, `--directory`, ...), so that a value such as `-C wheelgap` isn't read as the command.

    Poetry keeps its own global options (`-q`, `-V`, `-h`, `--no-cache`, ...) for itself before a command sees the
    line; to give one of those to wheelgap instead, put it after `--`.
    """
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token == "--":
            return []
        if not token.startswith("-") or token == "-":
            break
        i += 2 if token in takes_value else 1
    args = tokens[i + 1 :]
    if "--" in args:
        j = args.index("--")
        args = args[:j] + args[j + 1 :]
    return args


def value_options(command: Command) -> set[str]:
    """The spellings of the application's global options that take a separate value."""
    application = command.application
    if application is None:
        return set()
    spellings = set()
    for option in application.definition.options:
        if option.accepts_value():
            spellings.add(f"--{option.name}")
            if option.shortcut:
                spellings.update(f"-{shortcut}" for shortcut in option.shortcut.split("|"))
    return spellings


class WheelgapCommand(Command):
    name = "wheelgap"
    description = "Checks poetry.lock for packages with no wheel for your Pythons and platforms (runs wheelgap)."
    help = (
        "Runs <c1>wheelgap poetry.lock [ARGS]</> for this project. <c1>[tool.wheelgap]</> in pyproject.toml applies,"
        " and ARGS win over it, as on wheelgap's own command line. The exit code is wheelgap's.\n\n"
        "Poetry keeps its global options (<c1>-q</>, <c1>-V</>, <c1>-h</>, <c1>--no-cache</>, ...) for itself: to pass"
        " one to wheelgap, put it after <c1>--</>, as in <c1>poetry wheelgap -- --no-cache</>.\n\n"
        "Run <c1>poetry wheelgap -- --help</> for wheelgap's options."
    )
    arguments: ClassVar[list[Argument]] = [
        argument("args", "Arguments for wheelgap, such as -p 3.15 -t win-arm64.", optional=True, multiple=True)
    ]

    def __init__(self) -> None:
        super().__init__()
        # wheelgap's options aren't declared here, so cleo must not reject them.
        self.ignore_validation_errors()

    def handle(self) -> int:
        lock = self.poetry.locker.lock
        if not lock.is_file():
            self.line_error(f"<error>poetry wheelgap: no poetry.lock in {lock.parent}: run poetry lock first</>")
            return EXIT_ERROR
        if not self.poetry.locker.is_fresh():
            self.line_error(
                "<warning>wheelgap: note: poetry.lock is out of date with pyproject.toml (run poetry lock);"
                " checking the lock as it is</>"
            )
        # cleo has no public way to get the raw command line; Poetry's own `run` command reads `_tokens` too.
        tokens = self.io.input._tokens if isinstance(self.io.input, ArgvInput) else []
        args = passthrough_args(tokens, value_options(self))
        sys.stdout.flush()
        sys.stderr.flush()
        return subprocess.call([sys.executable, "-m", "wheelgap", str(lock), *args])


class WheelgapPlugin(ApplicationPlugin):
    @property
    def commands(self) -> list[type[Command]]:
        return [WheelgapCommand]
