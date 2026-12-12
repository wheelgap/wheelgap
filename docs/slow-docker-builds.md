# Find source builds in a slow Docker install

A pip or uv install can succeed and still spend minutes compiling dependencies. It happens most on an arm64 image
built under emulation (`docker buildx build --platform linux/arm64` on an Intel machine) and on a new Python, where
fewer packages have wheels yet. `--from-log` reads the build's log and checks each package it built from source.

Save the build's plain output, so the installer's lines are in it, then pass the log to wheelgap:

```bash
docker buildx build --platform linux/arm64 --progress=plain . 2>&1 | tee build.log
wheelgap --from-log build.log -t linux-aarch64 --fix
```

`-t` names the platform the **image** is built for, not the machine running Docker: an arm64 glibc image is
`linux-aarch64` even when Docker runs on an Intel Mac. wheelgap takes the Python from the log when the log names
it (here uv's `Using Python 3.15.3 environment` line) and says so in a note; pass `-p` when it doesn't.

A uv log names each build like this. The numbers after `#35` count seconds since the Docker step began, so
oracledb's build ended 433 seconds in, and the install that followed took 7.5 seconds:

```text
#35 97.22       Built python-pkcs11==0.9.4
#35 433.3       Built oracledb==4.0.2
#35 433.5 Prepared 286 packages in 7m 07s
#35 441.0 Installed 286 packages in 7.52s
```

wheelgap's answer for that log (trimmed):

```text
wheelgap: note: the install log has no failed build, but it built these from source: oss2 2.18.4, ...
wheelgap: note: crcmod 1.7 publishes no wheel for any Python or platform, only its sdist, so every install builds it
wheelgap 0.19.0 · install log · 10 packages · Python 3.15

package                version  linux-aarch64
crcmod                 1.7      ● source
oracledb               4.0.2    ● source
python-pkcs11          0.9.4    ● source
...
```

With `--fix`, each gap gets one of three answers:

- **An upgrade with a wheel.** A newer release has a wheel for the target. Move the pin in your lockfile or
  constraints and rebuild.
- **A gap wheel.** A wheel built from the same release on wheelgap's [gap wheel index](recipes.md#installing-from-the-gap-wheel-index),
  unofficial, and shown as a fallback when an upgrade fixes the gap too. Check where it comes from before you use it.
- **No fix yet.** Nothing has a wheel for the target. The build stays in the image; caching that layer saves it on
  the next build.

A release that publishes no wheel at all gets a note of its own too (crcmod above): every install on every Python and
platform builds it, so changing the image's Python or architecture won't help. Ask the project for a wheel.

For an install that failed instead, see [Failed building wheel](failed-building-wheel.md). The
[CLI reference](cli.md#from-log) lists the pip and uv log lines `--from-log` reads.
