# Why not a short script?

A short script that reads a lockfile, parses a Dockerfile's `FROM` line, and checks wheel filenames against PyPI can
catch the obvious missing wheels in an evening. The trouble starts with the cases where filename matching alone gives
the wrong verdict (a false gap or a missed source fallback) or an upgrade command that does nothing.

Each case below shows what a naive filename check says, what `pip` (26.3) and/or `uv` (0.13.9) actually do (as named in
each case), and what wheelgap reports. All 11 cases use synthetic wheels and sdists and are part of the offline test
suite in
[`tests/test_short_script_cases.py`](https://github.com/wheelgap/wheelgap/blob/main/tests/test_short_script_cases.py),
which serves those fixtures on a local loopback PEP 503/691 index so this page stays in step with the code. Where a
probe uses `--only-binary=:all:` or `--dry-run --report`, it verifies wheel rejection or sdist selection (attempting a
source build), not whether a native extension compiles on a given host (see [Source builds](differences.md#source-builds)).
Because `uv pip compile` takes its GIL vs free-threaded ABI from its interpreter rather than `--python-version`, pass
`--python <gil-python>` (or `--python 3+gil`) if you run the `uv pip compile` commands from a free-threaded Python
environment.

`$INDEX` in the commands below is the local index the test module starts, and the `uv.lock`, `requirements.txt`
and `Dockerfile` files are written by the tests. To replay every case, run
`uv run --group dev pytest tests/test_short_script_cases.py -v`.

Two wheelgap features below (`--fix` in Cases 1 and 9, and `uv.lock --online` in Case 2) deliberately contact PyPI only
for packages with PyPI provenance (`https://pypi.org/simple`), never for a local or private `--index-url` (see
[Which package names leave the run](how-it-works.md#pypi-origin)). For those checks, the test suite verifies both the
PyPI-provenance result (against stubbed PyPI responses) and that a lockfile pointing at a local `$INDEX` is kept
private.

For the remaining edge cases where wheelgap's model is intentionally simpler than a full resolver, see
[Where wheelgap differs from pip and uv](differences.md).

## Summary

| Case | Naive filename check | Actual (`pip` / `uv`) | wheelgap |
| --- | --- | --- | --- |
| [Coupled pins (`==` in a parent)](#coupled-pins) | Upgrade the child package alone | Child-only `uv lock --upgrade-package` stays pinned; `pip` fails with `ResolutionImpossible` | `--fix` upgrades parent and child together, or reports `held_back` when the parent is pinned |
| [`Requires-Python` upper bounds](#requires-python-upper-bounds) | `wheel` for both (or rejects both) | `pip` rejects the wheel (`missing`); `uv` ignores `<3.14` and resolves it (`wheel`) | `missing` for `requirements.txt`; `wheel` with `pip_refuses` for a PyPI-origin `uv.lock --online` |
| [`manylinux` wheel needing newer glibc](#manylinux-glibc-floor) | `wheel` (sees `manylinux` and `x86_64`) | Rejected on Debian 12 (glibc 2.36); falls back to sdist | `source` (`manylinux_2_39_x86_64 needs glibc 2.39, newer than 2.36 (--glibc)`) |
| [`abi3` wheel on a newer GIL Python](#abi3-newer-python) | `source` (looks for `cp313`, misses `cp311-abi3`) | Accepted on CPython 3.13 by both `pip` and `uv` | `wheel` |
| [`abi3` wheel on free-threaded Python](#abi3-free-threaded) | `wheel` (treats `abi3` as valid on `3.14t`) | `pip` rejects `cp311-abi3` on `cp314t`; falls back to sdist | `source` (`abi3 wheels can't be used on free-threaded Python (only abi3t ones can)`) |
| [`musllinux` vs `manylinux`](#musllinux-vs-manylinux) | `wheel` (matches `linux` and `x86_64`) | Both `pip` and `uv` reject `manylinux` on Alpine (`musllinux_1_2`); falls back to sdist | `source` (`manylinux_2_17_x86_64 is a glibc wheel; musl (Alpine) needs musllinux`) |
| [Platform-tagged `py3-none-musllinux` wheel](#py3-none-musllinux) | `wheel` on glibc (sees `py3-none-`) or `source` on Alpine (no `cp313`) | Both `pip` and `uv` accept on Alpine (`musl-x86_64`) and reject on glibc Linux (`linux-x86_64`) | `wheel` on `musl-x86_64`; `source` on `linux-x86_64` |
| [Dev-only tools in a lockfile (`--no-dev`)](#dev-only-wheels) | `source` gap in production (reads every `[[package]]`) | `uv export --no-dev` omits the dev group | Excluded with `--no-dev`; the exit code is `0` |
| [Pre-releases](#pre-releases) | `wheel` (picks newest version `2.0rc1`) | Both `pip` and `uv` skip `2.0rc1` and select final `1.0` (sdist) | `source` at `1.0`; `--fix` skips `2.0rc1` (`sdist_only`) |
| [Yanked wheels and yanked releases](#yanked-releases) | `wheel` (ignores PEP 592 `yanked` metadata) | `pip` selects the live sdist for `halfyanked==1.0`; `pip` and `uv` skip yanked `2.0` for `yankednew>=1.0` | `source` (`yanked` in `--explain` for the pin; selects `1.0` for the range) |
| [Environment markers](#environment-markers) | `missing` on Linux (ignores `; sys_platform == 'win32'`) | `uv` omits it on Linux and includes it on Windows; `pip` evaluates the marker against the host OS | `n/a` (`–`) on `linux-x86_64`, `wheel` on `win-amd64`; exit code `0` |

## 1. Coupled pins (`==` in a parent package) {#coupled-pins}

A common pattern (for example, `pydantic` pinning `pydantic-core` with `==`) locks a compiled child package to one
exact version required by its pure-Python parent. In the synthetic fixture, `uv.lock` has `parentpkg 1.0` (declaring
`Requires-Dist: childpkg==1.0`) and `childpkg 1.0` (no `win-arm64` wheel, only an sdist). On the index, `childpkg 2.0`
adds `childpkg-2.0-cp313-cp313-win_arm64.whl` and `parentpkg 2.0` pins `childpkg==2.0`.

- **Naive check:** Sees `childpkg 2.0` has a `win-arm64` wheel and suggests `uv lock --upgrade-package childpkg` (or
  changing the pin to `childpkg==2.0`).
- **Actual (`uv` and `pip`):** Upgrading `childpkg` alone leaves it at `1.0`, because `parentpkg 1.0` requires
  `childpkg==1.0`. Asking `pip` for `parentpkg==1.0` and `childpkg==2.0` fails with `ResolutionImpossible`. Both
  packages must move together (`uv lock --upgrade-package childpkg --upgrade-package parentpkg`), and if the project
  itself pins `parentpkg==1.0`, neither can upgrade until that pin is relaxed.
- **wheelgap:** For a PyPI-origin `uv.lock` (`source = { registry = "https://pypi.org/simple" }`), `--fix` reads the
  locked parent wheel's `METADATA`. When `parentpkg` is free to move (`parentpkg>=1.0`), it prints
  `uv lock --upgrade-package childpkg --upgrade-package parentpkg`. When the project pins `parentpkg==1.0`, it refuses
  to suggest a child-only upgrade and reports `held_back` (`parentpkg requires childpkg==1.0: upgrade or relax
  parentpkg first`). For a lockfile pointing at a private or local `$INDEX`, `--fix` intentionally skips PyPI lookups
  and reports `not_looked_up`.

Reproduce:

```bash
# Against the synthetic local index ($INDEX), child-only upgrade leaves childpkg at 1.0:
uv lock --no-config --no-cache --no-python-downloads --default-index "$INDEX" --upgrade-package childpkg

# Upgrading both moves parentpkg and childpkg to 2.0 together:
uv lock --no-config --no-cache --no-python-downloads --default-index "$INDEX" \
  --upgrade-package childpkg --upgrade-package parentpkg

# pip confirms the pin conflict directly:
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform win_arm64 parentpkg==1.0 childpkg==2.0

# On a PyPI-origin uv.lock, wheelgap reads the parent's requirement and plans the coupled upgrade (or held_back):
wheelgap uv.lock -p 3.13 -t win-arm64 --fix
```

## 2. `Requires-Python` upper bounds {#requires-python-upper-bounds}

Synthetic package `uppercap 1.0` publishes `uppercap-1.0-py3-none-any.whl` and `uppercap-1.0.tar.gz`, both with
`Requires-Python: >=3.10,<3.14`. The target is Python 3.14 on `linux-x86_64`.

- **Naive check:** Matches `py3-none-any.whl` and reports `wheel` for every installer (or applies `Requires-Python`
  uniformly and gets either `pip` or `uv` wrong).
- **Actual (`pip` vs `uv`):** `pip` enforces the `<3.14` upper bound and refuses `uppercap==1.0` (`Ignored the
  following versions that require a different python version: 1.0 Requires-Python >=3.10,<3.14`). `uv` checks only the
  lower bound (`>=3.10`) and resolves the wheel on Python 3.14.
- **wheelgap:** On `requirements.txt` or a direct pin (`uppercap==1.0`), reports `missing` with `--explain` reason
  `requires Python >=3.10,<3.14`. On a PyPI-origin `uv.lock` (`source = { registry = "https://pypi.org/simple" }`)
  checked with `--online`, reports `wheel` (matching `uv sync`) and populates `pip_refuses` to note that `pip` would
  refuse those files. A lockfile pointing at another index is not sent to PyPI, so `pip_refuses` is omitted there.

Reproduce:

```bash
# pip enforces the upper bound and fails (exit 1):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.14 --implementation cp --abi cp314 \
  --platform manylinux_2_36_x86_64 uppercap==1.0

# uv ignores the upper bound and resolves the wheel (exit 0):
printf 'uppercap==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.14 --python-platform x86_64-manylinux_2_36 -

# wheelgap matches pip for requirements/pins (exit 1):
wheelgap uppercap==1.0 -p 3.14 -t linux-x86_64 --index-url "$INDEX" --explain

# On a PyPI-origin uv.lock, --online matches uv and records pip_refuses (exit 0):
wheelgap uv.lock -p 3.14 -t linux-x86_64 --online --explain
```

## 3. `manylinux` wheel needing a newer glibc {#manylinux-glibc-floor}

Synthetic package `newglibc 1.0` ships `newglibc-1.0-cp313-cp313-manylinux_2_39_x86_64.whl` and `newglibc-1.0.tar.gz`.
The target image is `FROM python:3.13-slim-bookworm` (Debian 12, glibc 2.36).

- **Naive check:** Sees `cp313`, `manylinux`, and `x86_64` in the wheel filename and reports `wheel`.
- **Actual (`pip` and `uv`):** Debian 12 only accepts manylinux tags up to `manylinux_2_36_x86_64`. Both `pip` and `uv`
  reject `manylinux_2_39_x86_64` under `--only-binary`, so an unrestricted install falls back to `newglibc-1.0.tar.gz`.
  On a glibc 2.39 target (such as Ubuntu 24.04), `uv` accepts the wheel.
- **wheelgap:** With `--dockerfile Dockerfile` (or `--distro debian-12` / `--glibc 2.36`), reports `source` and explains
  `manylinux_2_39_x86_64 needs glibc 2.39, newer than 2.36 (--glibc)`.

Reproduce:

```bash
# pip on glibc 2.36 rejects the manylinux_2_39 wheel (exit 1):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform manylinux_2_36_x86_64 --platform manylinux_2_17_x86_64 newglibc==1.0

# uv on glibc 2.36 also rejects it (exit 1), while glibc 2.39 accepts it (exit 0):
printf 'newglibc==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-manylinux_2_36 -
printf 'newglibc==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-manylinux_2_39 -

# wheelgap reads glibc 2.36 from the bookworm Dockerfile (or --distro debian-12):
wheelgap newglibc==1.0 --dockerfile Dockerfile --index-url "$INDEX" --explain
```

## 4. Stable-ABI (`abi3`) wheel on a newer GIL Python {#abi3-newer-python}

Synthetic package `stableext 1.0` ships `stableext-1.0-cp311-abi3-manylinux_2_17_x86_64.whl` and
`stableext-1.0.tar.gz`. The target is standard (GIL) Python 3.13 on `linux-x86_64`.

- **Naive check:** Looks for `cp313` or `py3` in the filename, sees only `cp311`, and falsely reports `source`.
- **Actual (`pip` and `uv`):** Standard CPython 3.13 accepts `cp3X-abi3` wheels for `2 <= X <= 13` (Python 3.2 through
  3.13, PEP 384), so both `pip` and `uv` accept `stableext-1.0-cp311-abi3-manylinux_2_17_x86_64.whl`.
- **wheelgap:** Reports `wheel` (exit code `0`).

Reproduce:

```bash
# pip accepts cp311-abi3 on CPython 3.13 (exit 0):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform manylinux_2_17_x86_64 stableext==1.0

# uv agrees (exit 0):
printf 'stableext==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-manylinux_2_36 -

# wheelgap agrees (exit 0):
wheelgap stableext==1.0 -p 3.13 -t linux-x86_64 --index-url "$INDEX"
```

## 5. Stable-ABI (`abi3`) wheel on free-threaded Python {#abi3-free-threaded}

The same synthetic package `stableext 1.0` (`stableext-1.0-cp311-abi3-manylinux_2_17_x86_64.whl` plus sdist), now
checked on free-threaded Python `3.14t` on `linux-x86_64`.

- **Naive check:** Treats `abi3` as compatible with all Python 3.11+ interpreters (or strips `t` from `3.14t`) and
  falsely reports `wheel`.
- **Actual (`pip`):** Free-threaded CPython (`cp314t`) cannot load `abi3` wheels (only `cp314t`, or `abi3t` under
  PEP 803). `pip` with `--abi cp314t` rejects the `cp311-abi3` wheel under `--only-binary=:all:`, so an unrestricted
  install falls back to the sdist. (`uv pip compile --python-version` does not accept `3.14t` without a free-threaded
  interpreter on disk, so `pip` backs this probe.)
- **wheelgap:** Reports `source` on `-p 3.14t -t linux-x86_64`, and `--explain` says
  `abi3 wheels can't be used on free-threaded Python (only abi3t ones can)`.

Reproduce:

```bash
# pip rejects cp311-abi3 on free-threaded cp314t (exit 1):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.14 --implementation cp --abi cp314t \
  --platform manylinux_2_17_x86_64 stableext==1.0

# wheelgap reports source and explains the abi3 rejection:
wheelgap stableext==1.0 -p 3.14t -t linux-x86_64 --index-url "$INDEX" --explain
```

## 6. `musllinux` vs `manylinux` (Alpine vs glibc Linux) {#musllinux-vs-manylinux}

Synthetic package `glibconly 1.0` ships `glibconly-1.0-cp313-cp313-manylinux_2_17_x86_64.whl` and
`glibconly-1.0.tar.gz`. The target image is `FROM python:3.13-alpine` (`musl-x86_64`).

- **Naive check:** Matches `linux` and `x86_64` in the wheel tag (or overlooks `-alpine` in the `FROM` line) and
  reports `wheel`.
- **Actual (`pip` and `uv`):** Alpine uses musl libc (`musllinux_1_2_x86_64`), not glibc (`manylinux_*`). Both `pip`
  and `uv` reject the `manylinux` wheel under `--only-binary`, so an unrestricted Alpine install falls back to the
  sdist.
- **wheelgap:** With `--dockerfile Dockerfile` (or `-t musl-x86_64`), reports `source` and explains
  `manylinux_2_17_x86_64 is a glibc wheel; musl (Alpine) needs musllinux`.

Reproduce:

```bash
# pip on musllinux_1_2 rejects the manylinux wheel (exit 1):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform musllinux_1_2_x86_64 glibconly==1.0

# uv on musl rejects it too (exit 1):
printf 'glibconly==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-unknown-linux-musl -

# wheelgap reads musl-x86_64 from the Alpine Dockerfile:
wheelgap glibconly==1.0 --dockerfile Dockerfile --index-url "$INDEX" --explain
```

## 7. Platform-tagged `py3-none-musllinux` wheel {#py3-none-musllinux}

Compiled CLI tools bundled as Python packages (linters, formatters, and Rust binaries) often carry no Python C-API
dependency, so their wheels are tagged `py3-none-<platform>` instead of `cp313-cp313-<platform>`. In the synthetic
fixture, `musltool 1.0` ships `musltool-1.0-py3-none-musllinux_1_2_x86_64.whl` and `musltool-1.0.tar.gz`.

- **Naive check:** Fails in either direction: a check that treats `py3-none-` as pure Python falsely reports `wheel` on
  glibc Linux (`linux-x86_64`), while a check that only matches `cp313` or `py3-none-any` falsely reports `source` on
  Alpine (`musl-x86_64`).
- **Actual (`pip` and `uv`):** Both accept `py3-none-musllinux_1_2_x86_64.whl` on Alpine (`musl-x86_64`) and reject it
  under `--only-binary` on glibc Linux (`linux-x86_64`), where an unrestricted install falls back to the sdist.
- **wheelgap:** Reports `wheel` on `musl-x86_64` and `source` on `linux-x86_64` (`--explain`:
  `musllinux_1_2_x86_64 is a musl wheel; glibc Linux needs manylinux`).

Reproduce:

```bash
# Accepted on Alpine (pip and uv exit 0):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform musllinux_1_2_x86_64 musltool==1.0
printf 'musltool==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-unknown-linux-musl -

# Rejected on glibc Linux (pip and uv exit 1):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 \
  --platform manylinux_2_36_x86_64 musltool==1.0
printf 'musltool==1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-manylinux_2_36 -

# wheelgap matches both targets:
wheelgap musltool==1.0 -p 3.13 -t musl-x86_64,linux-x86_64 --index-url "$INDEX" --explain
```

## 8. Dev-only tools in a lockfile (`--no-dev`) {#dev-only-wheels}

In the synthetic project fixture, a compiled dev tool (`musltool 1.0`, with only a `py3-none-musllinux_1_2_x86_64`
wheel and an sdist) lives under `[dependency-groups] dev`, while `[project] dependencies` only needs `appdep 1.0`
(`py3-none-any.whl`). The production container runs `uv sync --locked --no-dev` on glibc Linux (`linux-x86_64`).

- **Naive check:** Parses every `[[package]]` table in `uv.lock` without walking the root project's dependency graph,
  flagging `musltool` as a production `source` gap on `linux-x86_64`.
- **Actual (`uv`):** `uv export --frozen --no-hashes --no-emit-project --no-dev` omits `musltool` completely; only
  `appdep==1.0` is included. (`uv.lock` `[dependency-groups]` selection is a `uv` workflow; `pip` does not read
  `uv.lock`.)
- **wheelgap:** `wheelgap uv.lock --no-dev -p 3.13 -t linux-x86_64` walks only the runtime graph: `musltool` is excluded,
  `appdep` is `wheel`, and the exit code is `0`.

Reproduce:

```bash
# uv omits dev-group packages under --no-dev:
uv export --no-config --no-cache --no-python-downloads --frozen --no-hashes --no-emit-project --no-dev

# wheelgap walks the same runtime graph (exit 0):
wheelgap uv.lock --no-dev -p 3.13 -t linux-x86_64
```

## 9. Pre-releases {#pre-releases}

Synthetic package `prepkg` has a final release `1.0` (sdist only) and a pre-release `2.0rc1` (which ships
`prepkg-2.0rc1-py3-none-any.whl` and an sdist). The requirement is `prepkg>=1.0` (or a pin `prepkg==1.0` checked with
`--fix`).

- **Naive check:** Sorts releases by version, picks `2.0rc1`, sees a wheel, and reports `wheel` (or suggests upgrading
  `1.0` to `2.0rc1`).
- **Actual (`pip` and `uv`):** Without `--pre` (for `pip`) or `--prerelease=allow` (for `uv`), both skip `2.0rc1` when
  a final release matches, selecting `prepkg==1.0` (`pip install --dry-run --report` downloads `prepkg-1.0.tar.gz`).
- **wheelgap:** For `prepkg>=1.0`, selects `1.0` and reports `source`. For the stubbed PyPI-origin `prepkg==1.0` pin
  checked with `--fix --json`, skips `2.0rc1` and reports `reason: "sdist_only"` (since `1.0` publishes only an sdist
  and no newer final release has a wheel).

Reproduce:

```bash
# pip selects 1.0 (downloads prepkg-1.0.tar.gz), not 2.0rc1:
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --no-build-isolation \
  --index-url "$INDEX" --report report.json "prepkg>=1.0"

# uv selects prepkg==1.0, not 2.0rc1:
printf 'prepkg>=1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --python-version 3.13 --python-platform x86_64-manylinux_2_36 -

# wheelgap selects 1.0 and reports source:
wheelgap "prepkg>=1.0" -p 3.13 -t linux-x86_64 --index-url "$INDEX"

# prepkg is a synthetic fixture; reproduce the stubbed PyPI-origin `--fix --json` check (`sdist_only`) via pytest:
uv run --group dev pytest tests/test_short_script_cases.py -k test_case_pre_releases
```

## 10. Yanked wheels and yanked releases {#yanked-releases}

Under PEP 592, index files can be marked `yanked`. Two synthetic cases trip up filename-only checks:

1. **Yanked wheel next to a live sdist (`halfyanked==1.0`):** `1.0` has a yanked wheel
   (`halfyanked-1.0-py3-none-any.whl`, `yanked: "broken ABI"`) and a live sdist
   (`halfyanked-1.0.tar.gz`).
2. **Yanked newer release (`yankednew>=1.0`):** `2.0` has a yanked wheel (`yankednew-2.0-py3-none-any.whl`,
   `yanked: "broken build"`) and `1.0` has a live sdist (`yankednew-1.0.tar.gz`).

- **Naive check:** Ignores the `yanked` flag in the index metadata and reports `wheel` in both cases.
- **Actual (`pip` and `uv`):** For `halfyanked==1.0`, because a live sdist exists, `pip` skips the yanked wheel and
  selects `halfyanked-1.0.tar.gz` (a yanked file is only used for an exact pin when every usable file is yanked). For
  `yankednew>=1.0`, both `pip` and `uv` skip yanked `2.0` and select `yankednew==1.0` (`yankednew-1.0.tar.gz`).
- **wheelgap:** Reports `source` for `halfyanked==1.0` with `--explain` listing the wheel as `yanked`, and selects
  `1.0` (`source`) for `yankednew>=1.0`.

Reproduce:

```bash
# pip skips the yanked wheel and selects halfyanked-1.0.tar.gz (and skips yanked 2.0 for yankednew>=1.0):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --no-build-isolation \
  --index-url "$INDEX" --report report.json halfyanked==1.0
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --no-build-isolation \
  --index-url "$INDEX" --report report.json "yankednew>=1.0"

# uv skips the yanked 2.0 release and resolves yankednew==1.0:
printf 'yankednew>=1.0\n' | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --python-version 3.13 --python-platform x86_64-manylinux_2_36 -

# wheelgap reports source in both cases, with "yanked" in --explain:
wheelgap halfyanked==1.0 -p 3.13 -t linux-x86_64 --index-url "$INDEX" --explain
wheelgap "yankednew>=1.0" -p 3.13 -t linux-x86_64 --index-url "$INDEX"
```

## 11. Environment markers {#environment-markers}

A synthetic requirements file includes `winonly==1.0 ; sys_platform == 'win32'`, where `winonly 1.0` only publishes
`winonly-1.0-cp313-cp313-win_amd64.whl` (no Linux wheel and no sdist). The targets are `linux-x86_64` and `win-amd64`.

- **Naive check:** Strips or ignores the `; sys_platform == 'win32'` marker, looks up `winonly 1.0`, finds no Linux
  wheel or sdist, and falsely reports `missing` on `linux-x86_64`.
- **Actual (`uv` and `pip`):** `uv pip compile` evaluates the marker per `--python-platform`: it omits `winonly` on
  `x86_64-manylinux_2_36` (empty output, exit `0`) and includes `winonly==1.0` on `x86_64-pc-windows-msvc`. `pip`
  evaluates markers against the host OS (omitting `winonly` on Linux/macOS and selecting the `win_amd64` wheel on
  Windows).
- **wheelgap:** Evaluates the marker per target: reports `–` (`n/a` in `--json`) on `linux-x86_64` and `✓` (`wheel`) on
  `win-amd64`, with exit code `0`.

Reproduce:

```bash
# uv drops the Windows-only requirement on Linux (empty output, exit 0):
printf "winonly==1.0 ; sys_platform == 'win32'\n" | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-manylinux_2_36 -

# On Windows, uv includes winonly==1.0 (exit 0):
printf "winonly==1.0 ; sys_platform == 'win32'\n" | uv pip compile --no-config --no-cache --no-python-downloads \
  --index-url "$INDEX" --only-binary :all: --python-version 3.13 --python-platform x86_64-pc-windows-msvc -

# pip evaluates the marker on the host OS (matching the tested Python 3.13 target tags):
# On Windows, selects winonly-1.0-cp313-cp313-win_amd64.whl:
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 --platform win_amd64 \
  --report report.json "winonly==1.0 ; sys_platform == 'win32'"

# On Linux/macOS, drops winonly (empty install list in report.json):
python -m pip --isolated --no-cache-dir install --dry-run --ignore-installed --no-deps --only-binary=:all: \
  --index-url "$INDEX" --python-version 3.13 --implementation cp --abi cp313 --platform manylinux_2_36_x86_64 \
  --report report.json "winonly==1.0 ; sys_platform == 'win32'"

# wheelgap marks Linux as n/a and Windows as wheel (exit 0):
wheelgap requirements.txt -p 3.13 -t linux-x86_64,win-amd64 --index-url "$INDEX"
```
