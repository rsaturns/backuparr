"""The repository's layout (#308, "Where things go" in CONTRIBUTING.md): the
root holds only the files that have to be there, and the image, the smoke
test and the linter test cover each folder of the app's code. Any of those
three can miss a new folder without failing by itself."""
import ast
import glob
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

import test_lint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A new file belongs in a folder. Add one here only when a tool, a link or a
# path in the image needs it in the root.
ROOT_FILES = {
    # Run by their path in the image: /app/decrypt.py (docs/security.md) and
    # /app/healthcheck.py (the Dockerfile's HEALTHCHECK).
    "decrypt.py", "healthcheck.py",
    # Building the image.
    ".dockerignore", "Dockerfile", "docker-compose.yml", "entrypoint.sh",
    "requirements.in", "requirements.txt", "requirements-dev.in", "requirements-dev.txt", "VERSION",
    # Unraid's Community Apps reads it from the root.
    "ca_profile.xml",
    # Git's, and the settings of the tests and the linter.
    ".gitignore", "pytest.ini", "ruff.toml",
    # Trivy reads it from the root: findings the image scan accepts, with why.
    ".trivyignore",
    # Linked to on main, or read by the release workflow.
    "CHANGELOG.md", "CODE_OF_CONDUCT.md", "CONTRIBUTING.md", "LICENSE", "README.md", "SECURITY.md",
}

# What a checkout can hold that isn't in git (.gitignore, plus .git itself,
# which is a file in a git worktree).
LOCAL_FILES = {".git", ".env", "CLAUDE.md", "rclone.conf"}


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _root_files():
    """The root's files in git, so a contributor's own untracked ones (a
    .DS_Store, say) don't count. The image CI tests in has no git, so
    scripts/test_in_image.sh passes them in. With neither, it's every file
    but the ones .gitignore names."""
    if os.environ.get("REPO_ROOT_FILES"):
        return set(os.environ["REPO_ROOT_FILES"].split("\n"))
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        return {name for name in listed.split("\0") if name and "/" not in name}
    except (OSError, subprocess.CalledProcessError):
        names = {name for name in os.listdir(ROOT) if os.path.isfile(os.path.join(ROOT, name))}
        return {name for name in names - LOCAL_FILES if not name.endswith((".zip", ".pyc"))}


def _code_folders():
    """The top-level folders of the app's code: Python packages."""
    return sorted(os.path.basename(os.path.dirname(path)) for path in glob.glob(os.path.join(ROOT, "*", "__init__.py")))


def _python_files(folder):
    return glob.glob(os.path.join(ROOT, folder, "**", "*.py"), recursive=True)


def _modules(folder):
    return sorted(f"{folder}.{os.path.basename(path)[:-3]}" for path in glob.glob(os.path.join(ROOT, folder, "*.py"))
                  if os.path.basename(path) != "__init__.py")


def _imports(path):
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".")[0] for alias in node.names)


def test_the_root_holds_only_the_files_on_the_list():
    assert _root_files() == ROOT_FILES, "a new file goes in a folder (CONTRIBUTING.md, Where things go)"


def test_the_code_folders_are_found():
    assert {"apps", "backups", "core", "destinations", "webui"} <= set(_code_folders())


def test_a_folder_of_code_without_an_init_is_not_missed():
    """It wouldn't count as a code folder. Hidden folders, data/ (.gitignore)
    and virtual environments (pyvenv.cfg) aren't the repository's."""
    others = {name for name in os.listdir(ROOT) if os.path.isdir(os.path.join(ROOT, name)) and not name.startswith(".")
              and not os.path.exists(os.path.join(ROOT, name, "pyvenv.cfg"))}
    others -= {*_code_folders(), "data", "scripts", "tests"}
    assert [name for name in sorted(others) if _python_files(name)] == [], "give the folder an empty __init__.py"


@pytest.mark.parametrize("folder", _code_folders())
def test_a_code_folder_is_in_the_image_the_smoke_test_and_the_linter(folder):
    assert re.search(rf"^COPY {folder} /app/{folder}$", _read("Dockerfile"), re.M), "the Dockerfile doesn't copy it"
    modules = re.search(r"^MODULES=.*?; done\)\"$", _read("scripts", "smoke_test.sh"), re.M | re.S).group()
    assert f" {folder}/*.py" in modules, "the smoke test doesn't check it"
    assert folder in test_lint.FOLDERS, "the linter test doesn't check it"


def test_code_is_not_in_subfolders():
    """The smoke test and the test below only look at the folders themselves:
    teach both about subfolders before adding one."""
    nested = [os.path.relpath(path, ROOT) for folder in _code_folders() for path in _python_files(folder)
              if os.path.dirname(path) != os.path.join(ROOT, folder)]
    assert nested == []


def test_a_folder_of_code_has_an_empty_init():
    """core.config_store imports destinations.s3_storage, and
    destinations.destination_util imports core.config_store. An __init__.py
    that imported its folder's modules would make that a loop."""
    for folder in _code_folders():
        assert _read(folder, "__init__.py") == "", f"{folder}/__init__.py isn't empty"


def test_code_imports_modules_from_their_folder():
    """Never the folder alone: webui/ has modules called backups and
    destinations."""
    paths = glob.glob(os.path.join(ROOT, "*.py"))
    for folder in (*_code_folders(), "scripts", "tests"):
        paths += _python_files(folder)
    for path in paths:
        bad = {"backups", "core", "destinations"} & set(_imports(path))
        assert not bad, f"{os.path.relpath(path, ROOT)}: use 'from {min(bad)} import ...'"


def test_each_module_loads_on_its_own():
    """In a fresh Python, so a loop can't hide behind what loaded first."""
    modules = [m for folder in ("backups", "core", "destinations") for m in _modules(folder)] + ["decrypt", "healthcheck"]

    def load(module):
        result = subprocess.run([sys.executable, "-B", "-c", f"import {module}"], cwd=ROOT, capture_output=True, text=True)
        return module, result.stderr.strip().splitlines()[-1:] if result.returncode else None

    with ThreadPoolExecutor(4) as pool:
        failed = {module: error for module, error in pool.map(load, modules) if error is not None}
    assert not failed
