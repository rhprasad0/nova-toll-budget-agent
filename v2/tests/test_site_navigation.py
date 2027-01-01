"""Every TollChat page carries the same project links."""

import re
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1] / "agent"
NAV = re.compile(r'<nav class="nav-links"[^>]*>(.*?)</nav>', re.DOTALL)


def test_every_page_has_the_same_project_links() -> None:
    navs: dict[str, str] = {}
    for page in sorted(AGENT.rglob("*.html")):
        found = NAV.search(page.read_text(encoding="utf-8"))
        assert found, f"{page.name} has no project links; copy the nav from faq.html"
        navs[page.name] = found[1].replace(' aria-current="page"', "")
    assert len(navs) >= 7
    for name, nav in navs.items():
        assert nav == navs["faq.html"], f"make the nav in {name} match faq.html"
    assert 'href="https://factory.tollchat.ai/"' in navs["faq.html"]
