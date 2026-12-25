"""RC5 workspace shell: the status strip and the page switcher must exist on every page."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
PAGES = ['Control Room', 'Showcase', 'Command Center', 'Reactor', 'Floor', 'Crew Pool', 'Tickets & Trace', 'Markets',
         'Research', 'India D5', 'Risk Console', 'Connectors', 'Approvals', 'Reports', 'Backtests', 'Memory', 'Skills',
         'LLM Routing', 'JEV']


def test_index_has_the_workspace_strip_and_the_page_switcher():
    html = (WEB / "index.html").read_text()
    for needle in ('id="wsbar"', 'id="cmdk"', 'id="cmdk-input"', 'id="cmdk-list"', 'id="cmdk-btn"',
                   'role="dialog"', 'aria-modal="true"', 'aria-label="Workspace status"'):
        assert needle in html, needle
    # the strip sits between the nav and the page header, so every page renders it
    assert html.index('id="wsbar"') < html.index('<header id="hdr">') < html.index('<main id="page" tabindex="-1">')
    assert html.index('id="cmdk"') < html.index('<script src="/static/app.js">')


def test_app_js_renders_the_strip_and_the_switcher_for_all_nineteen_pages():
    js = (WEB / "app.js").read_text()
    assert "hdr();wsbar();" in js                                   # refreshed on every render()
    for needle in ("function wsbar(", "function palOpen(", "function palClose(", "function palGo(",
                   "function palItems(", "'#cmdk-input'", "ArrowDown", "Escape", "'Enter'", "'k'"):
        assert needle in js, needle
    listed = re.search(r"const PAGES=\[(.*?)\];", js, re.S).group(1)
    pages = [p.strip().strip("'") for p in listed.split(",")]
    assert pages == PAGES and len(pages) == 19
    assert "PAGES.filter(p=>p.toLowerCase().includes(s))" in js      # the switcher searches the same 19 pages


def test_strip_chips_distinguish_data_class_and_kill_state():
    js = (WEB / "app.js").read_text()
    for needle in ("DATA · LIVE PUBLIC · READ-ONLY", "DATA · NO LIVE FEED · REPLAY SAMPLE",
                   "STRATEGY EVIDENCE · ", "KILL · ", "'ENGAGED'", "'ARMED'"):
        assert needle in js, needle
    # MODE and EXECUTION stay in the nav badges only: the strip must not repeat them
    body = js[js.index("function wsbar("):js.index("let palIdx")]
    assert "MODE · " not in body and "EXECUTION · " not in body


def test_strip_and_switcher_styles_exist_and_stay_inside_the_viewport():
    css = (WEB / "app.css").read_text()
    for needle in (".wsbar{", ".wschip", ".cmdk{", ".cmdk-box input", ".cmdkbtn", "@media (max-width:900px)"):
        assert needle in css, needle
    assert "position:fixed" in css and "inset:0" in css              # the overlay cannot widen the page
