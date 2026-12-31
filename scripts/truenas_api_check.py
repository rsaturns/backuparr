#!/usr/bin/env python3
"""Checks the newest TrueNAS releases still carry the API Backuparr's TrueNAS
driver uses (#293).

The driver pins one API version (API_VERSION in apps/truenas.py) and calls a
fixed list of methods (API_METHODS). TrueNAS serves each release's own API
version and the older ones it still carries, and marks a method it plans to
drop with removed_in on its api_method decorator. This lists the tags of
github.com/truenas/middleware with git ls-remote (no API token or rate
limit), takes the newest release (TS-X.Y.Z) and the newest pre-release
(BETA, RC) newer than it, fetches just the middleware's source at each, and
fails if src/middlewared/middlewared/api/<API_VERSION>/ is gone, or if any of
the methods carries removed_in or can't be found. The failure names the tag
and what changed.

  python3 -I scripts/truenas_api_check.py

Runs on the standard library and git. Used by tests/test_truenas_api.py and
the weekly freshness job in .github/workflows/security-scan.yml. Exits 0
when everything is there, 1 with a message per problem, 2 when the check
couldn't run (no git, no network).
"""
import ast
import os
import re
import subprocess
import sys
import tempfile

REPO = "https://github.com/truenas/middleware.git"
SOURCE = "src/middlewared/middlewared"
_DRIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "apps", "truenas.py")
# TS-25.10.9, TS-27.0.1, TS-25.10.0.1; TS-27.0.0-RC.1, TS-26.0.0-BETA.3.
_TAG = re.compile(r"TS-(\d+(?:\.\d+)+)(?:-(BETA|RC)\.(\d+))?")
_STAGE = {"BETA": 0, "RC": 1}
_GIT_S = 300


class CheckUnavailable(Exception):
    """The check couldn't run: no git, or no network."""


def driver_constants(path=_DRIVER):
    """(API_VERSION, API_METHODS) as apps/truenas.py sets them, read without
    importing it (the weekly job has none of Backuparr's dependencies)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in ("API_VERSION", "API_METHODS"):
                found[node.targets[0].id] = ast.literal_eval(node.value)
    return found["API_VERSION"], tuple(found["API_METHODS"])


def version_folder(api_version):
    """"v25.10.0" as its folder in the middleware's source, v25_10_0."""
    return api_version.replace(".", "_")


def tag_key(tag):
    """A sort key for a TS- tag (a release sorts after its pre-releases),
    or None for any other tag."""
    match = _TAG.fullmatch(tag)
    if not match:
        return None
    numbers = tuple(int(part) for part in match.group(1).split("."))
    numbers += (0,) * (4 - len(numbers))
    stage = (_STAGE[match.group(2)], int(match.group(3))) if match.group(2) else (2, 0)
    return numbers + stage


def is_release(tag):
    match = _TAG.fullmatch(tag)
    return bool(match) and not match.group(2)


def pick_tags(tags):
    """The newest release tag, and the newest pre-release if it's newer than
    that release (an RC of the next version), in that order."""
    known = sorted((t for t in tags if tag_key(t)), key=tag_key)
    releases = [t for t in known if is_release(t)]
    if not releases:
        return []
    newest = releases[-1]
    later = [t for t in known if not is_release(t) and tag_key(t) > tag_key(newest)]
    return [newest] + later[-1:]


def _git(*args, cwd=None):
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=_GIT_S,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except FileNotFoundError:
        raise CheckUnavailable("git isn't installed") from None
    except subprocess.TimeoutExpired:
        raise CheckUnavailable(f"git {args[0]} took over {_GIT_S} s") from None
    if done.returncode != 0:
        raise CheckUnavailable(f"git {args[0]} failed: {done.stderr.strip()[-300:]}")
    return done.stdout


def remote_tags():
    out = _git("ls-remote", "--tags", "--refs", REPO, "refs/tags/TS-*")
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def fetch_source(tag, into):
    """The middleware's Python source at tag, in into/: a shallow, blob-less,
    sparse clone of just the folders the methods live in."""
    _git("clone", "-q", "--depth", "1", "--branch", tag, "--filter=blob:none", "--sparse", REPO, into)
    _git("sparse-checkout", "set", f"{SOURCE}/plugins", f"{SOURCE}/service", cwd=into)
    folders = _git("ls-tree", "-d", "--name-only", f"HEAD:{SOURCE}/api", cwd=into)
    return set(folders.split())


def _namespace(cls):
    """A service class's namespace, as the middleware works it out: its
    Config's namespace, else its name without "Service", in lower case."""
    for item in cls.body:
        if isinstance(item, ast.ClassDef) and item.name == "Config":
            for stmt in item.body:
                if (isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "namespace"
                                                         for t in stmt.targets)
                        and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
                    return stmt.value.value
    name = cls.name[:-len("Service")] if cls.name.endswith("Service") else cls.name
    return name.lower()


def method_markers(source_root):
    """{"namespace.method": removed_in or None} for every method an
    api_method-style decorator exposes in the .py files under source_root."""
    found = {}
    for folder, _dirs, files in os.walk(source_root):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as f:
                    tree = ast.parse(f.read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for cls in ast.walk(tree):
                if not isinstance(cls, ast.ClassDef):
                    continue
                namespace = _namespace(cls)
                for item in cls.body:
                    if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    for decorator in item.decorator_list:
                        if not isinstance(decorator, ast.Call):
                            continue
                        func = decorator.func
                        called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                        if not called.endswith("api_method"):
                            continue
                        removed = next((k.value for k in decorator.keywords if k.arg == "removed_in"), None)
                        marker = removed.value if isinstance(removed, ast.Constant) else (
                            ast.unparse(removed) if removed is not None else None)
                        found[f"{namespace}.{item.name}"] = marker
    return found


def problems_at(tag, api_folders, markers, api_version, methods):
    """What's changed at tag for the driver, one message each."""
    found = []
    if version_folder(api_version) not in api_folders:
        found.append(f"{tag}: TrueNAS no longer carries API {api_version} (no {SOURCE}/api/"
                     f"{version_folder(api_version)}/) - the driver's pinned version is gone")
    for method in methods:
        if method not in markers:
            found.append(f"{tag}: {method} isn't defined any more (or moved somewhere this check doesn't look)")
        elif markers[method]:
            found.append(f"{tag}: {method} is marked removed_in={markers[method]} - TrueNAS plans to drop it")
    return found


def check(tags=None):
    """(the tags checked, problems)."""
    api_version, methods = driver_constants()
    picked = pick_tags(remote_tags() if tags is None else tags)
    if not picked:
        raise CheckUnavailable("no TrueNAS release tags found")
    problems = []
    with tempfile.TemporaryDirectory(prefix="truenas-api-") as work:
        for index, tag in enumerate(picked):
            into = os.path.join(work, str(index))
            api_folders = fetch_source(tag, into)
            markers = method_markers(os.path.join(into, SOURCE))
            problems += problems_at(tag, api_folders, markers, api_version, methods)
    return picked, problems


def main():
    try:
        picked, problems = check()
    except CheckUnavailable as exc:
        print(f"TrueNAS API check couldn't run: {exc}", file=sys.stderr)
        return 2
    for message in problems:
        print(f"::error::{message}")
    if not problems:
        print(f"TrueNAS {', '.join(picked)}: API {driver_constants()[0]} and every method the driver calls are there.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
