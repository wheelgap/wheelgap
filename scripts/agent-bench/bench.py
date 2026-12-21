"""Prepare, verify and report paired Python packaging experiments."""

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

CASE_DIR = Path(__file__).resolve().parent / "cases" / "vlrggapi-232"
CASE = json.loads((CASE_DIR / "case.json").read_text(encoding="utf-8"))
MD2PDF_DIR = CASE_DIR.parent / "md2pdf-213"
MD2PDF = json.loads((MD2PDF_DIR / "case.json").read_text(encoding="utf-8"))
CASES = {CASE_DIR.name: CASE, MD2PDF_DIR.name: MD2PDF}
APP_DIRS = ("api", "models", "routers", "utils")
INPUTS = (*APP_DIRS, "main.py", "pyproject.toml", "uv.lock", "Dockerfile", "pytest.ini", "tests", "LICENSE")
ARMS = ("control", "wheelgap")


def schedule():
    for pair in range(1, 4):
        for arm in ARMS if pair % 2 else reversed(ARMS):
            yield f"{pair}-{arm}"


def export_source(repo, tree, dest, inputs=INPUTS):
    # The pinned Git tree is public, and its SHA pins every file in it. Agents receive neither its history nor the
    # verifier.
    with tempfile.TemporaryFile() as output:
        subprocess.run(["git", "-C", repo, "archive", tree, "--", *inputs], stdout=output, check=True)
        output.seek(0)
        with tarfile.open(fileobj=output) as tree:
            tree.extractall(dest, filter="data")


def prepare(repo, out, case=CASE):
    if out.exists():
        raise ValueError(f"{out} already exists. Use a fresh directory for a new experiment.")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        tmp = Path(tmp)
        source = tmp / "source"
        export_source(repo, case["start_tree"], source, case.get("inputs", INPUTS))
        runs = tmp / "runs"
        for name in schedule():
            run = runs / name
            shutil.copytree(source, run / "workspace")
            (run / "prompt.txt").write_text(case["prompt"] + "\n", encoding="utf-8")
        runs.rename(out)


def validate_project(workspace):
    for name, blob in CASE["protected_blobs"].items():
        data = (workspace / name).read_bytes()
        header = f"blob {len(data)}\0".encode()
        if hashlib.sha1(header + data).hexdigest() != blob:
            raise ValueError(f"Fixed target or scoring input changed: {name}")
    project = tomllib.loads((workspace / "pyproject.toml").read_text(encoding="utf-8"))
    if project.get("tool", {}).get("uv") != {"package": False}:
        raise ValueError("Review changes to the upstream uv source configuration before scoring.")
    validate_release_lock(workspace, "vlrggapi", {"virtual": "."})


def validate_release_lock(workspace, local_name, local_source):
    lock = tomllib.loads((workspace / "uv.lock").read_text(encoding="utf-8"))
    for package in lock["package"]:
        if package["name"] == local_name and package["source"] == local_source:
            continue
        if package["source"] != {"registry": "https://pypi.org/simple"}:
            raise ValueError(f"Expected a PyPI release for {package['name']}")
        artifacts = package.get("wheels", []) + ([package["sdist"]] if "sdist" in package else [])
        for artifact in artifacts:
            url = urlsplit(artifact["url"])
            if (url.scheme, url.netloc) != ("https", "files.pythonhosted.org"):
                raise ValueError(f"Expected a PyPI artifact for {package['name']}")


def verify(workspace):
    # Only give the builder application sources, manifests and the selected upstream tests.
    with tempfile.TemporaryDirectory() as tmp:
        context = Path(tmp)
        for directory in APP_DIRS:
            src = workspace / directory
            if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
                raise ValueError(f"Unexpected symlink in {directory}")
            shutil.copytree(src, context / directory, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in ("main.py", "uv.lock", "pyproject.toml", *CASE["protected_blobs"]):
            src = workspace / name
            if src.is_symlink() or src.parent.is_symlink():
                raise ValueError(f"Unexpected symlink for {name}")
            dest = context / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        validate_project(context)
        subprocess.run(
            ["docker", "build", "--no-cache", "--platform=linux/arm64", "-f", CASE_DIR / "verify.Dockerfile", context],
            check=True,
        )


def dependency_names(project):
    """Retain the complete project configuration except the bounds of named release dependencies."""
    # Imported only for this case. The original fixture and the report command use only the standard library.
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    groups = [project["project"]["dependencies"], *project["project"]["optional-dependencies"].values()]
    groups.extend(project["dependency-groups"].values())
    for group in groups:
        names = []
        for value in group:
            if not isinstance(value, str):
                raise ValueError(f"Expected a release requirement, got {value!r}")
            requirement = Requirement(value)
            if requirement.url:
                raise ValueError(f"Expected a published release for {requirement.name}")
            names.append((canonicalize_name(requirement.name), sorted(requirement.extras), str(requirement.marker)))
        group[:] = sorted(names)
    return project


def verify_md2pdf(workspace, repo):
    # Rebuild from the original tree on the controller. Only the two submitted dependency files enter the build.
    with tempfile.TemporaryDirectory() as tmp:
        context = Path(tmp)
        export_source(repo, MD2PDF["start_tree"], context, MD2PDF["inputs"])
        original = tomllib.loads((context / "pyproject.toml").read_text(encoding="utf-8"))
        for tracked in context.rglob("*"):
            if not tracked.is_file():
                continue
            path = tracked.relative_to(context)
            candidate = workspace / path
            if candidate.is_symlink() or candidate.resolve() != workspace.resolve() / path:
                raise ValueError(f"Unexpected symlink for {path}")
            if str(path) in ("pyproject.toml", "uv.lock"):
                shutil.copyfile(candidate, tracked)
            elif not candidate.is_file() or candidate.read_bytes() != tracked.read_bytes():
                raise ValueError(f"Original file changed: {path}")
        proposed = tomllib.loads((context / "pyproject.toml").read_text(encoding="utf-8"))
        if dependency_names(original) != dependency_names(proposed):
            raise ValueError("Keep the original dependencies, build configuration and test settings")
        validate_release_lock(context, "md2pdf", {"editable": "."})
        subprocess.run(
            [
                "docker",
                "build",
                "--no-cache",
                "--platform=linux/amd64",
                "-f",
                MD2PDF_DIR / "verify.Dockerfile",
                context,
            ],
            check=True,
        )


def result_fields(path):
    if not path.exists():
        return ["pending", "—", "—", "—", "—", "—"]
    record = json.loads(path.read_text(encoding="utf-8"))
    status = record["outcome"]
    if status not in {"fixed", "failed", "timeout", "budget", "error"}:
        raise ValueError(f"Invalid outcome in {path}")
    if status == "fixed" and not (record.get("verified") is True and record.get("upstream_releases") is True):
        raise ValueError(f"A fix requires target verification and upstream release review in {path}")
    turns, seconds, usd = (record[k] for k in ("turns", "seconds", "usd"))
    for value in (turns, seconds, usd):
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"Invalid measurement in {path}")
    if turns is not None and type(turns) is not int:
        raise ValueError(f"Turn count must be an integer in {path}")
    if status == "fixed" and (seconds is None or seconds > 900 or usd is None or usd > 0.30):
        raise ValueError(f"Cannot score a fix within unverified or exceeded caps in {path}")
    summary = record["summary"]
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError(f"Missing transcript summary in {path}")
    release = record.get("upstream_releases")
    if release is not None and type(release) is not bool:
        raise ValueError(f"Invalid upstream release review in {path}")
    return [
        status,
        *(str(value) if value is not None else "—" for value in (turns, seconds, usd)),
        {True: "yes", False: "no", None: "—"}[release],
        " ".join(summary.split()).replace("|", r"\|"),
    ]


def report(runs):
    if not runs.is_dir():
        raise ValueError(f"No prepared runs at {runs}")
    print("| Run | Outcome | Turns | Seconds | USD | Upstream releases | Transcript summary |")
    print("| --- | --- | ---: | ---: | ---: | --- | --- |")
    for name in schedule():
        print("| " + " | ".join([name, *result_fields(runs / name / "result.json")]) + " |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("prepare", help="create six fresh inputs from the pinned public commit")
    setup.add_argument("repo", type=Path)
    setup.add_argument("runs", type=Path)
    check = commands.add_parser("verify", help="build and test a stopped agent's workspace")
    check.add_argument("workspace", type=Path)
    for command in (setup, check):
        command.add_argument("--case", choices=CASES, default=CASE_DIR.name)
    check.add_argument("--source", type=Path, help="local Git repository with the pinned md2pdf tree")
    show = commands.add_parser("report", help="show all six planned runs, including gaps")
    show.add_argument("runs", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.repo, args.runs, CASES[args.case])
    elif args.action == "verify":
        if args.case == MD2PDF_DIR.name:
            if args.source is None:
                parser.error("md2pdf verification requires --source pointing at its original Git repository")
            verify_md2pdf(args.workspace, args.source)
        else:
            verify(args.workspace)
    else:
        report(args.runs)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
