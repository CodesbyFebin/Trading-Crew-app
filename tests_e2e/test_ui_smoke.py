"""Playwright smoke test: every page loads with no console/page errors. Run with a Python that has playwright:
   /workspace/.pwvenv/bin/python -m pytest tests_e2e   (CREW_PY = interpreter with the app deps, default .venv/bin/python)"""
import os, socket, subprocess, sys, time, urllib.request
from pathlib import Path
import pytest
import playwright.sync_api as pw
BROWSER = os.environ.get("CREW_BROWSER", "chromium")
ROOT = Path(__file__).resolve().parent.parent
PAGES = ['Control Room','Showcase','Command Center','Reactor','Floor','Crew Pool','Tickets & Trace','Markets','Research','India D5','Risk Console',
         'Connectors','Approvals','Reports','Backtests','Memory','Skills','LLM Routing','JEV']
TOK = "e2e-viewer-token"

@pytest.fixture(scope="module")
def server():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    env = {**os.environ, "LIVE_ENABLED": "false", "CREW_LIVE_MARKET_DATA": "false", "CREW_VIEWER_TOKEN": TOK, "CREW_OWNER_TOKEN": "e2e-owner", "CREW_OPERATOR_TOKEN": "e2e-op",
           "CREW_APPROVAL_HMAC_KEY": "e2e-only", "CREW_MEMORY_PATH": ":memory:", "CREW_LEDGER_PATH": ":memory:"}
    for k in ("OPENROUTER_API_KEY","KILOCODE_API_KEY","GROQ_API_KEY","CLINE_API_KEY","DATABASE_URL"): env.pop(k, None)
    py = os.environ.get("CREW_PY", sys.executable)
    p = subprocess.Popen([py, "-m", "uvicorn", "crew.api:app", "--host", "127.0.0.1", "--port", str(port)], cwd=ROOT, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}/"
    for _ in range(120):
        try: urllib.request.urlopen(base, timeout=1); break
        except Exception: time.sleep(0.5)
    yield base
    p.terminate(); p.wait(10)

def test_login_required_and_url_token_ignored(server):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(locale="en-US"); pg.goto(server + f"?token={TOK}"); pg.wait_for_selector("#tk")
        assert "token=" not in pg.url; b.close()

@pytest.mark.parametrize("width", [390, 1400])
@pytest.mark.parametrize("name", PAGES)
def test_page_loads_without_errors(server, name, width):
    errs = []
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": width, "height": 900}, locale="en-US")
        pg.add_init_script(f"sessionStorage.tok={TOK!r}")
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        pg.goto(server + "#" + name); pg.wait_for_function("document.querySelector('#page section')", timeout=15000)
        pg.wait_for_timeout(500)
        assert pg.locator("#tk").count() == 0 and not errs, errs
        assert pg.locator("#wsbar").is_visible()
        assert pg.evaluate("document.documentElement.scrollWidth") <= width
        b.close()

def test_sphere_skin_renders_real_numbers(server):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": 1680, "height": 1050}, locale="en-US"); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(server + "#Control%20Room"); pg.wait_for_selector("#tk"); pg.fill("#tk", TOK); pg.click("#tb")
        pg.wait_for_selector(".skb[data-skin=sphere]"); pg.click(".skb[data-skin=sphere]"); pg.wait_for_selector(".sph .sphbig")
        assert pg.inner_text(".sphbig") == "24" and "34 STATES" in pg.inner_text(".sphlbl")
        assert "EXECUTION NOT CONFIGURED" in pg.inner_text(".sph") and "-3.6518" in pg.inner_text(".sphflows")
        txt1 = pg.eval_on_selector(".sph", "e=>{const k=e.cloneNode(true);k.querySelector('#crclock').remove();return k.textContent}")
        pg.wait_for_timeout(2000)
        txt2 = pg.eval_on_selector(".sph", "e=>{const k=e.cloneNode(true);k.querySelector('#crclock').remove();return k.textContent}")
        import difflib; assert txt1 == txt2, list(difflib.unified_diff(txt1.splitlines(), txt2.splitlines(), lineterm=""))[:12]
        pg.reload(); pg.wait_for_selector(".sph .sphbig")   # skin persisted in localStorage
        pg.click(".skb[data-skin=classic]"); pg.wait_for_selector(".crticker")
        assert not errs, errs; b.close()

def _login(pg, server):
    # the skin switcher and the three desk skins live on the Control Room page; sign in there
    pg.goto(server + "#Control%20Room"); pg.wait_for_selector("#tk"); pg.fill("#tk", TOK); pg.click("#tb")

def test_grok_desk_default_real_numbers_and_theme(server):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": 1680, "height": 1050}, locale="en-US"); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e))); _login(pg, server); pg.wait_for_selector(".gd .gdbig")   # default skin
        t = pg.inner_text(".gd")
        assert "9996.3482" in t and "-3.6518" in t and "2/12" in t and "EXECUTION NOT CONFIGURED" in t
        assert pg.locator(".gdcrew").count() == 6 and "NO DATA" in pg.inner_text(".gdbot")
        snap = "e=>{const k=e.cloneNode(true);k.querySelector('#crclock').remove();return k.textContent}"
        a = pg.eval_on_selector(".gd", snap); pg.wait_for_timeout(2000); assert a == pg.eval_on_selector(".gd", snap)
        pg.click("#gdth"); pg.wait_for_selector(".gd.dark"); pg.reload(); pg.wait_for_selector(".gd.dark")      # theme persisted
        pg.click(".gdcrew >> nth=0"); pg.wait_for_function("location.hash.includes('Crew')")
        assert not errs, errs; b.close()

@pytest.mark.parametrize("skin", ["grokdesk", "sphere", "classic"])
def test_mobile_no_horizontal_scroll(server, skin):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        pg.goto(server); pg.evaluate(f"localStorage.crSkin='{skin}'"); _login(pg, server)
        pg.wait_for_selector({"grokdesk": ".gdbig", "sphere": ".sphbig", "classic": ".crticker"}[skin]); pg.wait_for_timeout(800)
        sw = pg.evaluate("document.documentElement.scrollWidth"); assert sw <= 390, sw

def test_showcase_is_api_wired_and_labels_replay_data(server):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": 1440, "height": 1000}, locale="en-US")
        pg.add_init_script(f"sessionStorage.tok={TOK!r}")
        pg.goto(server + "#Showcase")
        pg.wait_for_selector(".tc-kpi", timeout=15000)
        pg.wait_for_function("document.querySelector('#tc-symbol')?.options.length > 0", timeout=15000)
        assert pg.locator(".tc-showcase").count() == 1
        assert pg.locator(".tc-no-live").inner_text() == "EXECUTION PAPER · NOT CONFIGURED"
        assert pg.locator(".tc-disclaimer").inner_text().find("synthetic replay data") >= 0
        assert pg.locator("#tc-agent-count").inner_text().endswith("registered workers")
        assert pg.locator("#tc-candle-chart").count() == 1
        assert pg.request.get(server + "static/showcase.css").status == 200

        b.close()

def test_keyboard_page_switcher_focus_and_navigation(server):
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch()
        pg = b.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        pg.add_init_script(f"sessionStorage.tok={TOK!r}")
        pg.goto(server)
        pg.wait_for_selector("#page section")
        pg.locator("#cmdk-btn").focus()
        pg.keyboard.press("Control+k")
        assert pg.locator("#cmdk-input").get_attribute("aria-expanded") == "true"
        pg.keyboard.press("Tab")
        assert pg.locator("#cmdk-input").evaluate("e => e === document.activeElement")
        pg.keyboard.press("Escape")
        assert pg.locator("#cmdk-btn").evaluate("e => e === document.activeElement")
        pg.keyboard.press("Control+k")
        pg.locator("#cmdk-input").fill("risk")
        pg.keyboard.press("Enter")
        pg.wait_for_function("decodeURIComponent(location.hash) === '#Risk Console'")
        assert not pg.locator("#cmdk").is_visible()
        b.close()


A11Y_JS = r"""
() => {
  const parse = c => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(',').map(Number); return {r:p[0],g:p[1],b:p[2],a:p.length>3?p[3]:1}; };
  const lum = ({r,g,b}) => { const f = v => { v/=255; return v <= 0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); }; return 0.2126*f(r)+0.7152*f(g)+0.0722*f(b); };
  const bgOf = el => { let e = el, stack = []; while (e) { const c = parse(getComputedStyle(e).backgroundColor); if (c && c.a > 0) stack.push(c); if (c && c.a >= 0.999) break; e = e.parentElement; }
    let out = {r:0,g:0,b:0}; for (const c of stack.reverse()) out = {r: c.r*c.a + out.r*(1-c.a), g: c.g*c.a + out.g*(1-c.a), b: c.b*c.a + out.b*(1-c.a)}; return out; };
  const problems = [];
  if (!document.documentElement.lang) problems.push('html lang missing');
  if (!document.querySelector('h1')) problems.push('no h1');
  for (const im of document.querySelectorAll('img')) if (!im.hasAttribute('alt')) problems.push('img without alt');
  const name = el => (el.getAttribute('aria-label') || el.innerText || el.getAttribute('title') || '').trim();
  for (const el of document.querySelectorAll('button, a[href], [role=button]')) if (!name(el)) problems.push('control without a name: ' + el.outerHTML.slice(0, 60));
  for (const el of document.querySelectorAll('input, select, textarea')) {
    if (el.type === 'hidden') continue;
    if (!el.getAttribute('aria-label') && !el.getAttribute('placeholder') && !(el.id && document.querySelector(`label[for="${el.id}"]`)) && !el.closest('label')) problems.push('input without a label: ' + el.outerHTML.slice(0, 60));
  }
  for (const el of document.querySelectorAll('[tabindex]')) if (Number(el.getAttribute('tabindex')) > 0) problems.push('positive tabindex');
  for (const el of document.querySelectorAll('#page *, nav *, header *, footer *, #wsbar *')) {
    if (!el.childNodes.length) continue;
    const txt = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join('');
    if (!txt) continue;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none' || Number(cs.opacity) < 0.5) continue;
    const rect = el.getBoundingClientRect(); if (rect.width < 2 || rect.height < 2) continue;
    const fg = parse(cs.color); if (!fg) continue;
    const bg = bgOf(el); const L1 = lum(fg), L2 = lum(bg); const ratio = (Math.max(L1,L2)+0.05)/(Math.min(L1,L2)+0.05);
    const size = parseFloat(cs.fontSize), bold = Number(cs.fontWeight) >= 700;
    const need = (size >= 24 || (bold && size >= 18.66)) ? 3.0 : 4.5;
    if (ratio < need) problems.push(`contrast ${ratio.toFixed(2)} < ${need}: "${txt.slice(0, 30)}" ${cs.color} on rgb(${Math.round(bg.r)},${Math.round(bg.g)},${Math.round(bg.b)})`);
  }
  return [...new Set(problems)].slice(0, 5);
}
"""


def test_all_pages_pass_the_accessibility_audit(server):
    """WCAG 2.2 AA basics on every page: lang, one h1, image alt, control names, input labels,
    no positive tabindex, and text contrast 4.5:1 (3:1 for large text)."""
    with pw.sync_playwright() as p:
        b = getattr(p, BROWSER).launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}, locale="en-US")
        pg.add_init_script(f"sessionStorage.tok={TOK!r}")
        bad = {}
        for name in PAGES:
            pg.goto(server + "#" + name); pg.wait_for_selector("#page section", timeout=15000); pg.wait_for_timeout(500)
            problems = pg.evaluate(A11Y_JS)
            if problems: bad[name] = problems
        assert not bad, bad
        b.close()
