# pg_config executable not found

You see this while installing `psycopg2` from source:

```text
Error: pg_config executable not found.
pg_config is required to build psycopg2 from source.
```

`pg_config` comes with PostgreSQL's development files. The error means pip is
building `psycopg2` instead of installing a wheel, and the build cannot find
those files. That usually happens because no wheel matches both the pinned
release and your Python version and platform.

## Check the failed install

This reproduction used CPython 3.15.2 on Windows x86-64. `psycopg2==2.9.9`
has Windows wheels through CPython 3.12, but none for 3.15:

```console
$ python -m pip install --no-cache-dir --no-deps --verbose "psycopg2==2.9.9" 2>&1 | tee pip-log.txt
...
Error: pg_config executable not found.
...
ERROR: Failed to build 'psycopg2' when getting requirements to build wheel
```

Ask wheelgap what failed and why:

```console
$ uvx wheelgap --from-log pip-log.txt -p 3.15 -t win-amd64 --explain
wheelgap 0.19.0 · install log · 1 package · Python 3.15

package   version  win-amd64
psycopg2  2.9.9    ● source

psycopg2 2.9.9 on win-amd64: ● source
  psycopg2-2.9.9-cp312-cp312-win_amd64.whl  built for cp312-cp312, not CPython 3.15
  ...
```

To check the pin and see releases that have a wheel, run:

```console
$ uvx wheelgap "psycopg2==2.9.9" -p 3.15 -t win-amd64 --explain --suggest
...
psycopg2 2.9.9 -> 2.9.13 has wheels for win-amd64
```

## Fix it

Try a release with a compatible wheel first. For this example, `psycopg2==2.9.13`
has a `cp315-win_amd64` wheel. Update your project's dependency pin to that
release, then regenerate its lockfile if you use one.

If you must keep `psycopg2==2.9.9`, use a Python version it has a wheel for,
such as CPython 3.12 on Windows x86-64. To prevent pip from falling back to a
source build, require wheels explicitly:

```console
$ python -m pip install --only-binary=:all: "psycopg2==2.9.9"
```

If you need to build from source, install PostgreSQL's development files and
make sure `pg_config` is on `PATH`. On Windows, the build also needs a working
C compiler and the PostgreSQL headers and libraries.

## Next

- [Failed building wheel on Alpine or ARM](../failed-building-wheel.md) for other
  ways to find packages that build from source.
- [Inputs](../inputs.md) for the package formats wheelgap can check.
