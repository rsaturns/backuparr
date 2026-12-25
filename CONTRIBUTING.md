# Contributing to Backuparr

Thanks for helping out. Bug fixes, new apps, docs and test improvements are
all welcome. Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

- **Bugs:** open an issue with the [bug report form](https://github.com/rsaturns/backuparr/issues/new?template=bug_report.yml),
  or go straight to a pull request for a small, obvious fix.
- **Features and new apps:** open an issue (or comment on an existing one)
  first, so we can agree on the approach before you write the code.
- **Security problems:** don't open a public issue - see [SECURITY.md](SECURITY.md).

## Getting set up

You need Git, Python 3.15 (what CI and the image use) and Docker.

```sh
git clone https://github.com/<you>/backuparr.git
cd backuparr
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

To run the suite exactly as CI does - in the image's own Alpine Python, a
worker per CPU - you only need Docker:

```sh
scripts/test_in_image.sh -n auto
```

To try your change in the real app, build the image and run it as in the
[Quick start](README.md#quick-start):

```sh
docker build -t backuparr:dev .
scripts/smoke_test.sh backuparr:dev    # the same container check CI runs
```

## Making a change

- Branch off the open release branch if there is one: a
  [`release-X.Y.Z` branch](https://github.com/rsaturns/backuparr/branches/all?query=release-),
  with a draft "Release X.Y.Z" pull request. Open your pull request against
  it. Otherwise branch off `main`. Keep each pull request to one change:
  small PRs get reviewed and merged much faster.
- **Add or update tests** in `tests/`: new functionality and bug fixes come
  with tests that cover them. The suite must pass without the `rclone`
  binary (CI doesn't have it), so stub `rclone_util` calls in tests, and
  without a network: tests talk only to servers they start on localhost.
- Follow the [coding standard](#coding-standard) below; the suite checks the
  Python part, so a finding fails it like any other test.
- **Test against the real app** when you change how one is backed up or
  restored, and say which version you used in the PR.
- The web UI is plain JavaScript and CSS with no framework or build step -
  please keep it that way. API calls that change state must send JSON.
- Update the docs in `docs/` (published as the
  [documentation site](https://docs.backuparr.com/)) when behaviour
  or setup changes, following [Writing docs](#writing-docs), and add a line
  under `## [Unreleased]` in
  [CHANGELOG.md](CHANGELOG.md) for anything users will notice. Contributors
  are credited there.

### Coding standard

- **Python** follows [PEP 8](https://peps.python.org/pep-0008/), without a
  fixed line length: wrap a line where that makes it easier to read. The
  suite checks it with [ruff](https://docs.astral.sh/ruff/)
  (`tests/test_lint.py`, rules in `ruff.toml`): pycodestyle's E and W rules,
  and pyflakes' F rules for unused imports, undefined names and the like.
  Run it on its own with `.venv/bin/ruff check .`.
- **JavaScript and CSS** are plain, with no framework or build step. No
  inline scripts or event handlers - the Content Security Policy blocks
  them - and API calls that change state send JSON. Not checked by a tool
  yet.
- **Shell scripts** start with `set -euo pipefail` and quote their variables.
  Not checked by a tool yet.

### Writing docs

People read the docs while they set something up or fix a failed backup, so
write for a quick read:

- **One idea per paragraph,** at most about 60 words.
  `tests/test_docs_style.py` fails on a paragraph or list item over 80 words.
- **Steps** the reader follows are a numbered list, one action per step.
- **Fields, options, versions, limits and comparisons** are tables. On each
  app's page, what's in the backup and what isn't use the same layout.
- **Notes and limits** are short bullet lists with a bold lead-in, under
  "Good to know:" when a section needs one.
- **Callouts** go on the line above a paragraph, at most one per section:

  | Callout | For |
  |---|---|
  | `{: .warning }` | Something that can cost data or access |
  | `{: .important }` | A rule the reader has to follow, such as the exact app version |
  | `{: .note }` | A useful aside, such as a limit of a service |

- **Keep the headings other pages link to.** Their anchors are in links from
  the web UI (each app page's `## Setting it up`, the **?** on its card), the
  README, the CHANGELOG and other pages. Adding a heading is fine; renaming
  one breaks those links.
- **Plain words and short sentences.** No emojis in headings.

### Where things go

| Folder | What's in it |
|---|---|
| `apps/` | A driver for each app |
| `backups/` | Backups, restores and their records |
| `core/` | What the rest is built on: settings, secrets, logins, HTTPS and files |
| `destinations/` | Storage drivers: the destinations, their sign-ins, the S3 providers and rclone |
| `webui/` | The web UI and its API |
| `docs/`, `scripts/`, `templates/`, `tests/`, `vex/` | The documentation site, tools, the Unraid template, the tests and the [VEX document](vex/README.md) |

- **The root** is only for files that have to be there, because a tool, a
  link or a path in the image needs them. `tests/test_repo_layout.py` has the
  list, and fails for any other file.
- **Import a module from its folder**, as in
  `from destinations import rclone_util`, never `import destinations`:
  `webui/` has modules called `backups` and `destinations`.
- **`__init__.py` files stay empty.** One that imports its folder's modules
  can make an import loop.
- **A new folder of code** needs an empty `__init__.py`, a `COPY` line in the
  `Dockerfile`, and a place in the module list in `scripts/smoke_test.sh` and
  in `FOLDERS` in `tests/test_lint.py`. The layout test checks all four.

### Adding an app

Each app is a driver in `apps/<name>.py`, researched against the app's real
API or source code (the existing drivers' docstrings show the depth expected).
A new app also needs an entry in `core/config_store.py`'s `APP_META`, its
driver in `backups/backup.py`'s `DRIVERS` (built from the `APP_META` extra
fields), its restore in `backups/restore_actions.py`'s `RESTORES` (with a
`restore_warning` in `APP_META` when the user must know something first), an
icon in `webui/static/icons/`, its row in `docs/apps/index.md` (plus a page in
`docs/apps/` if it needs notes), the issue-form dropdown, and the generator in
`scripts/gen_architecture_diagram.py`. Ask in the issue if any of that is
unclear.

## AI-assisted contributions

Backuparr itself is built with a lot of help from AI (see the README), so
AI-assisted PRs are fine. You're still responsible for every line: understand
it, test it, and say in the PR that AI helped.

## Pull requests

Opening a PR fills in a short template - answer each section. CI runs the
tests and a container smoke test, and PRs are merged once they pass and have
been reviewed. A PR merged into a release branch ships with that release, and
we close its issue then: `Closes #N` only works for pull requests into `main`.
