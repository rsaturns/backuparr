"""The docs' screenshots come in light and dark pairs (docs/_includes/
screenshot.html): each has its dark version at the same size, is on a page
through that include, and has its size there when it isn't the include's
default."""
import os
import re

from test_architecture_diagram import DOCS, png_size

SHOTS = os.path.join(DOCS, "screenshots")
DEFAULT_SIZE = (1280, 800)
INCLUDE = re.compile(r"\{% include screenshot\.html (.*?) %\}")
PARAM = re.compile(r"""(\w+)=("[^"]*"|'[^']*')""")


def _pages():
    for folder, _, names in os.walk(DOCS):
        for name in names:
            if name.endswith(".md"):
                path = os.path.join(folder, name)
                with open(path, encoding="utf-8") as f:
                    yield os.path.relpath(path, DOCS), f.read()


def _includes():
    """(page, the include's parameters) for every screenshot on a page."""
    return [(page, {k: v[1:-1] for k, v in PARAM.findall(params)})
            for page, text in _pages() for params in INCLUDE.findall(text)]


def _light_names():
    return {f[:-len(".png")] for f in os.listdir(SHOTS) if f.endswith(".png") and not f.endswith("-dark.png")}


def test_every_screenshot_has_a_dark_version_of_the_same_size():
    files = {f for f in os.listdir(SHOTS) if f.endswith(".png")}
    names = _light_names()
    assert names
    assert files == {f"{n}.png" for n in names} | {f"{n}-dark.png" for n in names}
    for name in names:
        light, dark = (png_size(os.path.join(SHOTS, f"{name}{suffix}.png")) for suffix in ("", "-dark"))
        assert light == dark, f"{name}: light is {light}, dark is {dark}"


def test_every_screenshot_is_on_a_page_with_its_size_and_a_description():
    includes = _includes()
    assert {params.get("name") for _, params in includes} == _light_names()
    for page, params in includes:
        assert params.get("alt", "").strip(), f"{page}: {params.get('name')} has no alt"
        size = (int(params.get("width", DEFAULT_SIZE[0])), int(params.get("height", DEFAULT_SIZE[1])))
        actual = png_size(os.path.join(SHOTS, f"{params['name']}.png"))
        assert size == actual, f"{page}: {params['name']} is {actual}, not {size}"


def test_a_preloaded_screenshot_is_the_first_on_its_page():
    """head_custom.html preloads it for the device's theme."""
    preloaded = {}
    for page, text in _pages():
        front_matter = text.split("\n---\n", 1)[0]
        for name in re.findall(r"^preload_screenshot: *(\S+) *$", front_matter, flags=re.M):
            preloaded[page] = name
    first = {}
    for page, params in _includes():
        first.setdefault(page, params["name"])
    assert preloaded
    assert preloaded == {page: first.get(page) for page in preloaded}
    with open(os.path.join(DOCS, "_includes", "head_custom.html"), encoding="utf-8") as f:
        assert f.read().count('<link rel="preload" as="image" fetchpriority="high"') == 2


def test_pages_show_screenshots_only_through_the_include():
    """A plain image would show the light version in the dark theme."""
    for page, text in _pages():
        assert "screenshots/" not in text, f"{page}: use the screenshot.html include"
        # Counted loosely, so one the parser above can't read isn't missed.
        assert len(re.findall(r"include\s+screenshot\.html", text)) == len(INCLUDE.findall(text)), page


def test_the_include_hides_one_version_and_loads_both_lazily():
    with open(os.path.join(DOCS, "_includes", "screenshot.html"), encoding="utf-8") as f:
        html = f.read()
    images = re.findall(r"<img [^\n]*?loading=\"lazy\">", html)
    assert len(images) == html.count("<img ") == 2
    assert 'class="light-only"' in images[0] and 'class="dark-only"' in images[1]
    with open(os.path.join(DOCS, "_sass", "custom", "custom.scss"), encoding="utf-8") as f:
        scss = f.read()
    assert "img.light-only {" in scss and "img.dark-only {" in scss
