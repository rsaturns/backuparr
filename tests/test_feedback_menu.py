import re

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
        ("https://backuparr.com/report/security/", "Report a security problem"),
    ]


def test_links_open_safely_in_a_new_tab(index_html):
    menu = re.search(r'id="feedback-menu".*?</div>', index_html, re.S).group(0)
    assert menu.count('target="_blank"') == 4
    assert menu.count('rel="noopener noreferrer"') == 4
