"""The docs stay easy to read (#317, CONTRIBUTING.md's "Writing docs"): no
paragraph or list item is over 80 words, and every callout is one the site
configures.

Tables, headings, code, images and includes aren't counted (an image's alt
text is for screen readers, like a screenshot include's), and each list item
is counted on its own. PENDING holds the pages #317 hasn't rewritten yet; it
shrinks to nothing as they're done, and a page on it that already passes has
to come off it. EXCEPTIONS is for a block that truly can't be shorter:
(page, its first words)."""
import os
import re

from test_architecture_diagram import DOCS

LIMIT = 80

PENDING = {
    "apps/emby.md",
    "apps/qnap.md",
    "apps/synology.md",
    "apps/unraid.md",
}
EXCEPTIONS = set()

CALLOUTS = ("highlight", "important", "new", "note", "warning")
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)
_FENCE = re.compile(r"^(```|~~~)")
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_SKIP = re.compile(r"^\s*(?:#|\||\{%|\{:|<|!\[)")
_IAL_CLASS = re.compile(r"^\{:\s*([^}]*)\}\s*$")


def _pages():
    for folder, dirs, names in os.walk(DOCS):
        dirs[:] = [d for d in dirs if not d.startswith(("_", "."))]
        for name in sorted(names):
            if name.endswith(".md"):
                path = os.path.join(folder, name)
                with open(path, encoding="utf-8") as f:
                    yield os.path.relpath(path, DOCS).replace(os.sep, "/"), f.read()


def _lines(text):
    """(line number, line) for the page's prose: no front matter or code."""
    front = _FRONT_MATTER.match(text)
    skipped = front.group(0).count("\n") if front else 0
    out, fenced = [], False
    for number, line in enumerate(text[front.end() if front else 0:].split("\n"), start=skipped + 1):
        if _FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            out.append((number, line))
    return out


def blocks(text):
    """(first line, words, text) for each paragraph and each list item."""
    found, current = [], []

    def close():
        if current:
            words = len(_LINK.sub(r"\1", " ".join(line for _, line in current)).split())
            found.append((current[0][0], words, " ".join(" ".join(line.split()) for _, line in current)))
            current.clear()

    for number, line in _lines(text):
        if not line.strip() or _SKIP.match(line):
            close()
            continue
        line = re.sub(r"^\s*>\s?", "", line)  # a quoted callout counts as prose
        if _ITEM.match(line):
            close()
            line = _ITEM.sub("", line)  # the marker isn't a word
        current.append((number, line))
    close()
    return found


def _too_long(page, text):
    return [(line, words, body[:60]) for line, words, body in blocks(text)
            if words > LIMIT and not any(page == p and body.startswith(start) for p, start in EXCEPTIONS)]


def test_blocks_measure_paragraphs_and_list_items_on_their_own():
    text = ("---\ntitle: x\n---\n\n# Heading\n\none two three\nfour\n\n- a [linked](x.md) item\n  goes on\n"
            "- b\n\n| a | b |\n|---|---|\n\n```\ncode code\n```\n\n{: .warning }\n> five six\n\n"
            "![a long alt text](x.png){: .light-only }\n![the same alt text](x-dark.png){: .dark-only }\n")
    assert [(line, words) for line, words, _ in blocks(text)] == [(7, 4), (10, 5), (12, 1), (22, 2)]


def test_no_paragraph_or_list_item_is_over_80_words():
    long = {page: _too_long(page, text) for page, text in _pages() if page not in PENDING}
    assert not {page: found for page, found in long.items() if found}, (
        f"Split these into shorter paragraphs, a list or a table (CONTRIBUTING.md, \"Writing docs\"): {long}")


def test_pages_still_to_rewrite_are_on_the_list_only_while_they_need_it():
    pages = dict(_pages())
    assert PENDING <= set(pages), f"not a docs page any more: {PENDING - set(pages)}"
    passing = sorted(page for page in PENDING if not _too_long(page, pages[page]))
    assert not passing, f"no block here is over {LIMIT} words now: take these off PENDING: {passing}"


def test_every_callout_is_one_the_site_configures():
    with open(os.path.join(DOCS, "_config.yml"), encoding="utf-8") as f:
        config = f.read()
    configured = set(re.findall(r"^  (\w+):\n    title:", config, re.M))
    assert configured, "docs/_config.yml has no callouts"
    used = set()
    for page, text in _pages():
        for _, line in _lines(text):
            match = _IAL_CLASS.match(line.strip())
            if match:
                used |= {(page, c[1:]) for c in match.group(1).split() if c[1:] in CALLOUTS}
    assert {kind for _, kind in used} <= configured, sorted(used)
