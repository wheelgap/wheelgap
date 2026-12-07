"""Prepare, verify and report the paired vlrggapi packaging experiment."""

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
APP_DIRS = ("api", "models", "routers", "utils")
INPUTS = (*APP_DIRS, "main.py", "pyproject.toml", "uv.lock", "Dockerfile", "pytest.ini", "tests", "LICENSE")
ARMS = ("control", "wheelgap")


def schedule():
    for pair in range(1, 4):
        for arm in ARMS if pair % 2 else reversed(ARMS):
            yield f"{pair}-{arm}"


def export_source(repo, tree, dest):
    # The pinned Git tree is public, and its SHA pins every file in it. Agents receive neither its history nor the
    # verifier.
    with tempfile.TemporaryFile() as output:
        subprocess.run(["git", "-C", repo, "archive", tree, "--", *INPUTS], stdout=output, check=True)
        output.seek(0)
        with tarfile.open(fileobj=output) as tree:
            tree.extractall(dest, filter="data")


def prepare(repo, out):
    if out.exists():
        raise ValueError(f"{out} already exists. Use a fresh directory for a new experiment.")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        tmp = Path(tmp)
        source = tmp / "source"
        export_source(repo, CASE["start_tree"], source)
        runs = tmp / "runs"
        for name in schedule():
            run = runs / name
            shutil.copytree(source, run / "workspace")
            (run / "prompt.txt").write_text(CASE["prompt"] + "\n", encoding="utf-8")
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
    lock = tomllib.loads((workspace / "uv.lock").read_text(encoding="utf-8"))
    for package in lock["package"]:
        if package["name"] == "vlrggapi" and package["source"] == {"virtual": "."}:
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
    show = commands.add_parser("report", help="show all six planned runs, including gaps")
    show.add_argument("runs", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.repo, args.runs)
    elif args.action == "verify":
        verify(args.workspace)
    else:
        report(args.runs)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
