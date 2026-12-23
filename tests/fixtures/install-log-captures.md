# Poetry and PDM failure logs

Captured on macOS ARM64 for wheelgap issue #463, with `pyaudio==0.2.14`.
Poetry 2.5.1 (Python 3.14) and PDM 2.29.7 (Python 3.12) both exited 1 because
`portaudio.h` was missing. Commands: `poetry install --no-interaction --no-ansi`,
the same with `-v`, `pdm install --no-self`, and the same with `-v`.

These are trimmed captures: internal traceback frames and compiler commands
containing local paths were removed, and from PDM's normal log the two lines that
name local paths. Everything else is as captured, including the backend's
BuildBackendWarning at column 0 and Poetry's verbose-only lines. Complete sanitized captures are in
https://github.com/wheelgap/wheelgap/issues/463#issuecomment-6964534807.
PDM's normal log intentionally has no provenance; it must be refused.

# Successful Poetry and PDM source builds

Captured on Linux x86_64 with CPython 3.12.16, Poetry 2.5.1 and PDM 2.29.7
for #1068. Each was a fresh project with `crcmod==1.7` and an isolated
installer cache. Each command exited 0:

- `poetry install --no-interaction --no-ansi`, and the same with `-v`.
- `pdm install --no-self`, and the same with `-v`.

Trimmed captures retain the install operations, explicit source-build line
(if present), and completion lines. Resolver, compiler and local-path lines
were omitted. Poetry in both modes and PDM in normal mode name the installed
version but do not identify a source build, so those logs cannot distinguish
a source build from a wheel install. Only PDM's verbose capture does.
