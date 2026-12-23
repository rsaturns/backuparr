import re
from pathlib import Path

import pytest


@pytest.fixture
def index_html(isolated_webui, authed_client):
    return authed_client.get("/").get_data(as_text=True)


def feedback_links(html):
    menu = re.search(r'id="feedback-menu".*?</div>', html, re.S).group(0)
    return re.findall(r'<a [^>]*href="([^"]+)"[^>]*>([^<]+)</a>', menu, re.S)


def test_menu_offers_the_docs_then_the_websites_report_forms(index_html):
    assert feedback_links(index_html) == [
        ("https://docs.backuparr.com/", "Documentation"),  # #199
        ("https://backuparr.com/report/bug/", "Report a bug"),
        ("https://backuparr.com/report/feature/", "Request a feature"),
        ("https://backuparr.com/report/security/", "Report security issue"),
    ]


def test_links_open_safely_in_a_new_tab(index_html):
    menu = re.search(r'id="feedback-menu".*?</div>', index_html, re.S).group(0)
    assert menu.count('target="_blank"') == 4
    assert menu.count('rel="noopener noreferrer"') == 4


def test_the_button_never_lies_over_the_pages_own():
    """It floats only where there's room beside the page (.content), and is
    under the footer in a narrower window."""
    css = (Path(__file__).resolve().parent.parent / "webui" / "static" / "style.css").read_text()
    limit = int(re.search(r"@media \(max-width: (\d+)px\) \{\s*\.feedback \{ position: relative;", css).group(1))
    widest = int(re.search(r"\.content \{[^}]*max-width: (\d+)px", css).group(1))
    cards_right_edge = (limit + 1) / 2 + (widest - 2 * 24) / 2
    assert cards_right_edge <= limit + 1 - 20 - 48


def test_the_button_gives_way_to_historys_selection_bar():
    """Both are at the bottom centre of a narrower window."""
    css = (Path(__file__).resolve().parent.parent / "webui" / "static" / "style.css").read_text()
    assert "body:has(#tab-history.active .bulk-bar:not(.hidden)) .feedback { visibility: hidden; }" in css
