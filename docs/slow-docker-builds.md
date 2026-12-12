# Find source builds in a slow Docker install

A pip or uv install can succeed and still spend minutes compiling dependencies.
This can be especially slow when building an arm64 image under emulation.
Capture the plain build output so that the installer's package names and versions are visible:

```bash
docker buildx build --platform linux/arm64 --progress=plain . 2>&1 | tee build.log
wheelgap --from-log build.log -t linux-aarch64 --fix
```

Use the target of the **image** for `-t`. For example, a glibc-based arm64 Linux image
uses `linux-aarch64` even when Docker runs on an Intel Mac. If the build uses
a different Python from the one running wheelgap, pass its minor version with `-p`.

Here is part of a uv install log from a Docker build (timestamps omitted):

```text
#35 97.22       Built python-pkcs11==0.9.4
#35 433.3       Built oracledb==4.0.2
#35 433.5 Prepared 286 packages in 7m 07s
#35 441.0 Installed 286 packages in 7.52s
```

The `Built` lines identify packages to investigate. Docker's timestamps are elapsed
time in the step, so the second timestamp alone is not the duration of that package's build.

For example, the scan of this log includes the following note:

```text
wheelgap: note: crcmod 1.7 publishes no wheel for any Python or platform, only its sdist, so every install builds it
```

Read the suggestions for each pinned release:

- **Upgrade with a wheel.** Try the suggested newer version in your constraints or lockfile and rebuild for the same target.
- **Gap wheel.** An unofficial build from wheelgap's [gap wheel index](recipes.md#installing-from-the-gap-wheel-index) fills the gap for the pinned release. Review its provenance before using it.
- **No fix found.** Wheelgap did not find a replacement wheel for the requested target. Budget for the source build or investigate another supported target.
- **Source-only release.** The pinned release publishes no wheels at all. Changing the image's Python or architecture cannot produce a wheel for that release.

For a failed install, see [Failed building wheel](failed-building-wheel.md). The
[CLI reference](cli.md#from-log) lists the pip and uv log formats that wheelgap recognizes.
