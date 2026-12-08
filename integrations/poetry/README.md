# poetry-plugin-wheelgap

A [Poetry](https://python-poetry.org/) plugin that adds `poetry wheelgap`: it runs
[wheelgap](https://github.com/wheelgap/wheelgap) on your project's `poetry.lock`, to find the packages that have no
wheel for the Pythons and platforms you deploy to, so would build from source at install, or fail.

```console
$ poetry wheelgap -p 3.15 -t linux-x86_64,win-arm64
```

It needs Poetry 2.

> This plugin isn't on PyPI yet. Until it is, install it from this repository:
>
> ```bash
> poetry self add "poetry-plugin-wheelgap @ git+https://github.com/wheelgap/wheelgap.git#subdirectory=integrations/poetry"
> ```

## What it checks

`poetry.lock` is the source of truth: `poetry wheelgap` checks what `poetry install` would install from the lock,
not what's in the project's environment right now. If the lock is out of date with `pyproject.toml`, it says so on
stderr and checks the lock as it is; if there's no lock, it stops and asks you to run `poetry lock`.

## Settings and arguments

`poetry wheelgap ARGS` runs `wheelgap poetry.lock ARGS`, so everything works as on wheelgap's own command line:

- `[tool.wheelgap]` in `pyproject.toml` applies, and arguments win over it: with `python = ["3.13"]` there,
  `poetry wheelgap -p 3.15` checks 3.15. See [configuration](https://wheelgap.github.io/wheelgap/configuration/).
- The exit code is wheelgap's, unchanged, so a CI step running `poetry wheelgap --fail-on missing` fails for the
  same reasons `wheelgap poetry.lock --fail-on missing` would.
- With no `-p`, `[tool.wheelgap] python` or `.python-version`, wheelgap checks the Python it runs on, which here is
  the one Poetry itself runs on. Say which Python you deploy with `-p` or in `[tool.wheelgap]`.

Poetry keeps its own global options (`-q`, `-V`, `-h`, `-v`, `-n`, `--no-cache`, ...) for itself. To pass one of
them to wheelgap, put it after `--`:

```bash
poetry wheelgap -p 3.15 -- -q --no-cache
poetry wheelgap -- --help   # wheelgap's options
```

Poetry's `-C DIR` and `-P DIR` pick the project as usual.

## Developing

From this folder, the tests run against the wheelgap in this checkout:

```bash
uv run pytest
```
