"""Browser management via Playwright — headless Chromium with viewport-only screenshots."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import random
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

from .devtools import DevToolsRecorder

# OPENEYES_WEB_FAST=1 forces the human-mimicking delays off everywhere. By default
# we skip them only on localhost / IP-literal hosts (assumed dev servers we own) and
# keep them for real websites, where instant robotic timing is a bot tell.
_FAST = os.environ.get("OPENEYES_WEB_FAST", "") == "1"


def _harden_chrome_command(command: list[str]) -> list[str]:
    """Use Playwright's standard crash-reporting policy for managed Chromium."""
    return [command[0], "--disable-breakpad", *command[1:]]


def _is_dev_host(url: str) -> bool:
    """True for localhost and IP-literal hosts — treated as local dev, safe to be fast."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _nav_error(e: Exception) -> str:
    """Condense a verbose Playwright navigation error to something actionable."""
    msg = str(e).split("\n", 1)[0]
    m = re.search(r"net::[A-Z_]+", msg)
    if m:
        return m.group(0)
    low = msg.lower()
    if "timeout" in low or "exceeded" in low:
        return "timed out"
    return msg[:120]


async def _settle(page: Page, timeout_ms: int = 2000) -> None:
    """Best-effort wait for the network to go quiet so screenshots don't capture
    half-rendered pages. Swallows the timeout — JS-heavy sites with polling
    never reach networkidle and that's fine."""
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass

_DESKTOP_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/120.0.0.0 Safari/537.36")
_IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
_ANDROID_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/120.0.0.0 Mobile Safari/537.36")
_IPAD_UA = ("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

# Emulated device profiles. Mobile emulation needs viewport + touch + User-Agent +
# the mobile flag changed together — many sites serve different HTML by UA. Applied
# at runtime via CDP Emulation.* (what Chrome's device toolbar uses), so it toggles
# on the existing tab without a new context (cookies/login preserved).
# dpr is kept at 1: in CDP-attached mode Playwright pins deviceScaleFactor to 1 and
# wins the override, and DPR only affects raster sharpness / srcset, not layout —
# which is what "how does this look on mobile" is actually about.
DEVICE_PROFILES: dict[str, dict] = {
    "desktop": {"w": 1280, "h": 900, "dpr": 1, "mobile": False, "touch": False, "ua": _DESKTOP_UA},
    "iphone":  {"w": 390,  "h": 844, "dpr": 1, "mobile": True,  "touch": True,  "ua": _IPHONE_UA},
    "android": {"w": 412,  "h": 915, "dpr": 1, "mobile": True,  "touch": True,  "ua": _ANDROID_UA},
    "ipad":    {"w": 820,  "h": 1180, "dpr": 1, "mobile": True, "touch": True,  "ua": _IPAD_UA},
}
_DEVICE_ALIASES = {
    "mobile": "iphone", "phone": "iphone", "ios": "iphone",
    "pixel": "android", "tablet": "ipad",
    "pc": "desktop", "computer": "desktop", "laptop": "desktop",
}


def resolve_device(name: str) -> str | None:
    """Map an agent-supplied device name to a known profile key, or None."""
    key = (name or "").strip().lower()
    key = _DEVICE_ALIASES.get(key, key)
    return key if key in DEVICE_PROFILES else None


# Click-time snap: find nearest interactive element at (x, y), piercing shadow DOM.
# Called with {x, y} in viewport coordinates. Returns element info + click point.
# On a direct hit the click point is the REQUESTED point (it's already inside the
# element — clicking the element's center instead can hit a different item when
# the matched element is a large card/container). Only nearby snaps move the
# point, and then to the nearest point on the element's rect (verified hittable,
# falling back to the center).
_CLICK_SNAP_JS = """
({x, y}) => {
    const INTERACTIVE_TAGS = new Set([
        'A', 'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'SUMMARY', 'DETAILS'
    ]);
    const INTERACTIVE_ROLES = new Set([
        'button', 'link', 'tab', 'menuitem', 'menuitemcheckbox',
        'menuitemradio', 'option', 'switch', 'textbox', 'combobox',
        'searchbox', 'checkbox', 'radio'
    ]);

    function deepElementFromPoint(px, py) {
        let el = document.elementFromPoint(px, py);
        while (el && el.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(px, py);
            if (!inner || inner === el) break;
            el = inner;
        }
        return el;
    }

    // SVG subtree elements — never return these as the "interactive" hit.
    // They often inherit cursor:pointer from a parent <button>/<a>, so we
    // must keep climbing to find the semantic wrapper.
    const SVG_SUBTREE_TAGS = new Set([
        'SVG', 'PATH', 'G', 'CIRCLE', 'RECT', 'LINE', 'POLYGON', 'POLYLINE',
        'ELLIPSE', 'USE', 'DEFS', 'SYMBOL', 'TEXT', 'TSPAN'
    ]);

    function isInteractive(el) {
        if (!el || el === document.body || el === document.documentElement) return false;
        // SVG children are never "the" interactive element — climb past them.
        if (SVG_SUBTREE_TAGS.has(el.tagName)) return false;
        if (INTERACTIVE_TAGS.has(el.tagName)) return true;
        const role = el.getAttribute('role');
        if (role && INTERACTIVE_ROLES.has(role)) return true;
        if (el.getAttribute('contenteditable') === 'true') return true;
        if (el.onclick || el.getAttribute('onclick')) return true;
        const ti = el.getAttribute('tabindex');
        if (ti && ti !== '-1') return true;
        try { if (window.getComputedStyle(el).cursor === 'pointer') return true; } catch(e) {}
        return false;
    }

    // "Strong" interactive = has semantic meaning (button/link/input), not
    // just a cursor:pointer div. We prefer these when climbing.
    function isStronglyInteractive(el) {
        if (!el) return false;
        if (SVG_SUBTREE_TAGS.has(el.tagName)) return false;
        if (INTERACTIVE_TAGS.has(el.tagName)) return true;
        const role = el.getAttribute('role');
        if (role && INTERACTIVE_ROLES.has(role)) return true;
        return false;
    }

    function findInteractive(startEl) {
        let el = startEl;
        let firstWeak = null;
        // Climb up to 10 parents looking for the semantic wrapper.
        for (let i = 0; i < 10 && el && el !== document.body; i++) {
            if (isStronglyInteractive(el)) return el;
            if (!firstWeak && isInteractive(el)) firstWeak = el;
            if (el.parentElement) { el = el.parentElement; }
            else { const r = el.getRootNode(); el = r && r.host ? r.host : null; }
        }
        // No semantic button/link found — fall back to the first weak hit
        // (cursor:pointer div, onclick handler, etc).
        return firstWeak;
    }

    function describe(el, cx, cy) {
        const tag = el.tagName.toLowerCase();
        let type = el.getAttribute('type') || '';
        if (!type && el.getAttribute('contenteditable') === 'true') type = 'contenteditable';
        if (!type && el.getAttribute('role') === 'textbox') type = 'textbox';
        let text = '';
        if (el.getAttribute('contenteditable') === 'true' || el.getAttribute('role') === 'textbox') {
            text = el.getAttribute('aria-placeholder') || el.getAttribute('data-placeholder') || el.getAttribute('aria-label') || '';
            if (!text && el.nextElementSibling) {
                text = el.nextElementSibling.getAttribute('data-placeholder') || '';
            }
        }
        if (!text) {
            text = (el.textContent || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim().slice(0, 60);
        }
        return {
            found: true, tag, type, text: text.trim().slice(0, 60),
            cx: Math.round(cx), cy: Math.round(cy),
        };
    }

    // Click point for a nearby snap: nearest point on the element's rect
    // (inset 2px), verified to actually hit the element; else its center.
    function snapPoint(el, px, py) {
        const rect = el.getBoundingClientRect();
        const nx = Math.min(Math.max(px, rect.left + 2), rect.right - 2);
        const ny = Math.min(Math.max(py, rect.top + 2), rect.bottom - 2);
        const test = deepElementFromPoint(nx, ny);
        if (test && (test === el || el.contains(test) || findInteractive(test) === el)) {
            return [nx, ny];
        }
        return [rect.x + rect.width / 2, rect.y + rect.height / 2];
    }

    // Collect the interactive elements nearest to (x, y) so a missed click can be
    // corrected in one step instead of blind re-guessing. Viewport-px centers.
    function collectNearby(px, py, max) {
        const sel = 'a,button,input,select,textarea,summary,[role],[onclick],[contenteditable="true"],[tabindex]';
        const seen = new Set();
        const out = [];
        for (const el of document.querySelectorAll(sel)) {
            if (SVG_SUBTREE_TAGS.has(el.tagName)) continue;
            const ti = el.getAttribute('tabindex');
            const role = el.getAttribute('role');
            const semantic = INTERACTIVE_TAGS.has(el.tagName) || (role && INTERACTIVE_ROLES.has(role))
                || el.getAttribute('onclick') || el.getAttribute('contenteditable') === 'true'
                || (ti && ti !== '-1');
            if (!semantic) continue;
            const r = el.getBoundingClientRect();
            if (r.width < 4 || r.height < 4) continue;
            if (r.bottom < 0 || r.top > window.innerHeight || r.right < 0 || r.left > window.innerWidth) continue;
            const cx = Math.round(r.x + r.width / 2), cy = Math.round(r.y + r.height / 2);
            const k = el.tagName + cx + ',' + cy;
            if (seen.has(k)) continue;
            seen.add(k);
            let label = (el.textContent || el.getAttribute('aria-label')
                || el.getAttribute('placeholder') || el.value || '').trim().slice(0, 40);
            out.push({tag: el.tagName.toLowerCase(), text: label, cx, cy,
                      d: Math.round(Math.hypot(cx - px, cy - py))});
        }
        out.sort((a, b) => a.d - b.d);
        return out.slice(0, max);
    }

    // 1. Direct hit — click exactly where asked; the point is inside the element.
    const hit = deepElementFromPoint(x, y);
    if (hit) {
        const el = findInteractive(hit);
        if (el) return {...describe(el, x, y), method: 'direct'};
    }

    // 2. Spiral search — 8 directions, expanding radius
    const dirs = [[0,-1],[1,-1],[1,0],[1,1],[0,1],[-1,1],[-1,0],[-1,-1]];
    for (let r = 10; r <= 50; r += 10) {
        for (const [dx, dy] of dirs) {
            const px = x + dx * r, py = y + dy * r;
            if (px < 0 || py < 0 || px >= window.innerWidth || py >= window.innerHeight) continue;
            const el2 = deepElementFromPoint(px, py);
            if (el2) {
                const interactive = findInteractive(el2);
                if (interactive) {
                    const [sx, sy] = snapPoint(interactive, x, y);
                    return {...describe(interactive, sx, sy), method: 'nearby', radius: r};
                }
            }
        }
    }

    // 3. No interactive element — raw click, but hand back the nearest clickables
    //    (viewport-px centers) so the agent can retry precisely.
    return {
        found: false, method: 'raw',
        tag: hit ? hit.tagName.toLowerCase() : 'unknown',
        type: '', text: hit ? (hit.textContent || '').trim().slice(0, 60) : '',
        cx: x, cy: y,
        nearby: collectNearby(x, y, 6),
    };
}
"""

# Elements-panel style inspection. {x, y} in viewport px OR {selector}. Reports
# the exact element hit, the interactive wrapper it belongs to (if different),
# attributes, box, key computed styles, ancestors, and whether another element
# covers it — the usual answer to "why does clicking do nothing".
_INSPECT_JS = """
({x, y, selector, htmlLimit}) => {
    function deepElementFromPoint(px, py) {
        let el = document.elementFromPoint(px, py);
        while (el && el.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(px, py);
            if (!inner || inner === el) break;
            el = inner;
        }
        return el;
    }
    const INTERACTIVE = new Set(['A','BUTTON','INPUT','SELECT','TEXTAREA','SUMMARY','LABEL']);
    function wrapper(el) {
        let e = el;
        for (let i = 0; i < 10 && e && e !== document.body; i++) {
            if (INTERACTIVE.has(e.tagName) || e.getAttribute('role') || e.onclick
                || e.getAttribute('onclick') || e.getAttribute('contenteditable') === 'true') return e;
            e = e.parentElement || (e.getRootNode().host || null);
        }
        return null;
    }
    function label(e) {
        if (!e || e.nodeType !== 1) return String(e);
        let s = e.tagName.toLowerCase();
        if (e.id) s += '#' + e.id;
        const cls = (typeof e.className === 'string' ? e.className : '').trim().split(/\\s+/).filter(Boolean).slice(0, 3);
        if (cls.length) s += '.' + cls.join('.');
        return s;
    }
    function describe(e) {
        const r = e.getBoundingClientRect();
        const cs = getComputedStyle(e);
        const attrs = {};
        for (const a of e.attributes) attrs[a.name] = a.value.length > 200 ? a.value.slice(0, 200) + '…' : a.value;
        const styles = {};
        for (const k of ['display','position','visibility','opacity','z-index','pointer-events','overflow',
                         'cursor','width','height','color','background-color','font-size','font-family']) {
            styles[k] = cs.getPropertyValue(k);
        }
        // What actually receives a click at this element's center?
        const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        let covered = null;
        if (r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= innerWidth && cy <= innerHeight) {
            const top = deepElementFromPoint(cx, cy);
            if (top && top !== e && !e.contains(top)) covered = label(top);
        }
        const ancestors = [];
        let a = e.parentElement || (e.getRootNode().host || null);
        for (let i = 0; i < 8 && a && a !== document.documentElement; i++) {
            ancestors.push(label(a));
            a = a.parentElement || (a.getRootNode().host || null);
        }
        const html = e.outerHTML || '';
        const out = {
            label: label(e), tag: e.tagName.toLowerCase(), attrs, styles,
            box: {x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)},
            inViewport: r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth,
            text: (e.innerText || e.textContent || '').trim().slice(0, 200),
            children: e.children.length, covered, ancestors,
            html: html.length > htmlLimit ? html.slice(0, htmlLimit) + '…[' + html.length + ' chars total]' : html,
            inShadow: e.getRootNode() !== document,
        };
        if ('value' in e && e.tagName !== 'LI') out.value = String(e.value).slice(0, 200);
        if ('disabled' in e) out.disabled = !!e.disabled;
        if ('checked' in e && (e.type === 'checkbox' || e.type === 'radio')) out.checked = !!e.checked;
        if (e.tagName === 'A') out.href = e.href;
        if (e.tagName === 'FORM') out.form = {action: e.action, method: e.method};
        const listeners = [];
        for (const k of ['onclick','onsubmit','onchange','oninput','onkeydown']) if (e[k]) listeners.push(k);
        if (listeners.length) out.inlineHandlers = listeners;
        return out;
    }
    let el = null;
    if (selector) {
        let all;
        try { all = document.querySelectorAll(selector); }
        catch (e) { return {error: 'Invalid CSS selector: ' + selector + ' (' + e.message + ')'}; }
        if (!all.length) return {error: 'No element matches selector: ' + selector};
        el = all[0];
        const res = describe(el);
        res.matches = all.length;
        return res;
    }
    el = deepElementFromPoint(x, y);
    if (!el) return {error: 'Nothing at that point'};
    const res = describe(el);
    const w = wrapper(el);
    if (w && w !== el) res.wrapper = describe(w);
    // Everything stacked under the point, top to bottom — shows what an overlay hides.
    try {
        res.stack = document.elementsFromPoint(x, y)
            .filter(e => e !== document.documentElement && e !== document.body)
            .slice(0, 6).map(label);
    } catch (e) {}
    return res;
}
"""

_BINARY_RESOURCE_TYPES = {"Image", "Font", "Media", "Wasm"}

# Application-panel style storage dump. Values are clipped per entry.
_STORAGE_JS = """
async ({kind, contains, valueLimit}) => {
    const needle = (contains || '').toLowerCase();
    const clip = v => (v == null ? '' : String(v)).length > valueLimit ? String(v).slice(0, valueLimit) + '…' : String(v);
    const dump = store => {
        const out = [];
        try {
            for (let i = 0; i < store.length; i++) {
                const k = store.key(i);
                if (needle && !k.toLowerCase().includes(needle)) continue;
                out.push([k, clip(store.getItem(k)), (store.getItem(k) || '').length]);
            }
        } catch (e) { return {error: String(e)}; }
        return out;
    };
    const res = {origin: location.origin};
    // The storage getters themselves throw on opaque/sandboxed origins.
    if (kind === 'all' || kind === 'local') { try { res.local = dump(localStorage); } catch (e) { res.local = {error: String(e)}; } }
    if (kind === 'all' || kind === 'session') { try { res.session = dump(sessionStorage); } catch (e) { res.session = {error: String(e)}; } }
    if (kind === 'all' || kind === 'indexeddb') {
        try {
            res.indexeddb = (indexedDB.databases ? await indexedDB.databases() : []).map(d => d.name + (d.version ? ' (v' + d.version + ')' : ''));
        } catch (e) { res.indexeddb = {error: String(e)}; }
    }
    if (kind === 'all' || kind === 'cache') {
        try { res.cache = self.caches ? await caches.keys() : {error: 'unavailable (insecure context)'}; } catch (e) { res.cache = {error: String(e)}; }
    }
    return res;
}
"""

_GET_TEXT_JS = """
() => {
    // Try to find the main article content
    const selectors = ['article', '[role="main"]', 'main', '.article-body',
                       '.article-content', '.story-body', '.post-content'];
    let root = null;
    for (const sel of selectors) {
        root = document.querySelector(sel);
        if (root) break;
    }
    if (!root) root = document.body;

    // Structured pass: headings become markdown, text-bearing blocks follow.
    const parts = [];
    const els = root.querySelectorAll('h1, h2, h3, h4, h5, h6, p, li, td, th, dt, dd, figcaption, blockquote');
    for (const el of els) {
        const text = el.textContent.trim();
        if (!text || text.length < 5) continue;
        const tag = el.tagName.toLowerCase();
        if (tag.startsWith('h')) {
            parts.push('\\n## ' + text);
        } else {
            parts.push(text);
        }
    }
    let out = parts.join('\\n');

    // Product grids and app-like pages render names/prices in divs/spans that
    // the structured pass misses entirely. If it came back thin, fall back to
    // the page's visible text (innerText respects CSS visibility).
    if (out.length < 200) {
        out = (root.innerText || document.body.innerText || '').trim();
    }

    const LIMIT = 8000;
    if (out.length > LIMIT) {
        return out.slice(0, LIMIT) + '\\n\\n[Truncated — showing ' + LIMIT + ' of ' + out.length + ' characters. Scroll or navigate to a more specific page for the rest.]';
    }
    return out;
}
"""


class BrowserManager:
    """Manages a Chromium instance with multiple tabs.

    Environment variables:
        HEADED=1                    — show the browser window on the desktop
        CDP_PORT=9222               — expose Chrome DevTools Protocol on this port;
                                      connect from any browser to see/interact live
        SLOW_MO=300                 — delay (ms) between Playwright actions
        OPENEYES_WEB_FAST=1          — skip human-mimicking delays
        OPENEYES_WEB_MAX_TABS        — maximum tabs kept per session (default 20,
                                      0 disables; pinned tabs may exceed the limit)
        OPENEYES_WEB_CHROME_PATH     — explicit Chrome/Chromium executable
        OPENEYES_WEB_USER_DATA_ROOT  — persistent browser profile root
        OPENEYES_WEB_HEADLESS=1      — force headless CDP Chrome
    """

    def __init__(self, viewport_width: int = 1280, viewport_height: int = 900,
                 cdp_port: int = 0, headed: bool = False, slow_mo: int = 0):
        self._pw = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._pages: list[Page] = []
        self._active: int = 0
        self._expect_new_page = False
        self._pins: dict[int, str] = {}  # page id -> pin name
        self._device = "desktop"
        self._cdp_sessions: dict[int, object] = {}  # id(page) -> persistent CDPSession
        self._vw = viewport_width
        self._vh = viewport_height
        self._cdp_port = cdp_port
        self._headed = headed
        self._slow_mo = slow_mo
        try:
            self._max_tabs = max(0, int(os.environ.get("OPENEYES_WEB_MAX_TABS", "20")))
        except ValueError:
            self._max_tabs = 20
            print("[openeyes-web] Invalid OPENEYES_WEB_MAX_TABS; using 20", file=sys.stderr)
        self._ensure_lock = asyncio.Lock()
        self._chrome_pid: int | None = None  # PID of Chrome we launched (None if we reused an existing one)
        # Opt-in console/network capture. Listeners are attached only while it's
        # on: Playwright subscribes the Node driver to console/request/response
        # events on the first listener, so an always-on listener would have every
        # request and console line serialized to Python even when nobody reads it.
        self.devtools = DevToolsRecorder()
        self._dt_listeners: dict[int, list[tuple[str, object]]] = {}  # id(page) -> [(event, fn)]

    def _chrome_executable(self) -> str:
        """Prefer a normal installed Chrome when available.

        Playwright's bundled Chromium is convenient, but several sites apply
        stricter bot checks to automation-looking browser builds. Using the
        user's regular Chrome binary plus a persistent OpenEyes profile gives
        a more normal, durable browser session without attempting to bypass
        site protections.
        """
        explicit = os.environ.get("OPENEYES_WEB_CHROME_PATH")
        if explicit and os.path.exists(os.path.expanduser(explicit)):
            return os.path.expanduser(explicit)

        candidates: list[str] = []
        if sys.platform == "darwin":
            candidates.extend([
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ])
        elif sys.platform.startswith("linux"):
            for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
                path = shutil.which(name)
                if path:
                    candidates.append(path)

        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate

        import glob
        bundled = sorted(
            glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome")),
            reverse=True,
        )
        return bundled[0] if bundled else self._pw.chromium.executable_path

    def _profile_dir(self, port: int) -> str:
        root = os.environ.get("OPENEYES_WEB_USER_DATA_ROOT") or os.path.expanduser("~/.openeyes/web/chrome-profiles")
        return os.path.join(os.path.expanduser(root), str(port))

    def _should_run_headless(self, use_xvfb: str | None) -> bool:
        forced = os.environ.get("OPENEYES_WEB_HEADLESS")
        if forced is not None:
            return forced.strip().lower() in {"1", "true", "yes", "on"}
        # On macOS a normal headed Chrome can run without Xvfb. On Linux,
        # prefer Xvfb when present; fall back to headless only if no display.
        if sys.platform == "darwin":
            return False
        return not bool(use_xvfb)

    async def _ensure_browser(self) -> Page:
        async with self._ensure_lock:
            return await self._ensure_browser_locked()

    async def _ensure_browser_locked(self) -> Page:
        if self._pages:
            return self._pages[self._active]

        # A browser with no pages is still initialized. Reuse its context instead
        # of starting another Playwright driver and orphaning the old one.
        if self._browser and self._browser.is_connected() and self._context:
            self._expect_new_page = True
            try:
                page = await self._context.new_page()
            finally:
                self._expect_new_page = False
            await page.set_viewport_size({"width": self._vw, "height": self._vh})
            self._pages = [page]
            self._active = 0
            self._watch_page(page)
            return page

        # Do not overwrite a stale Playwright driver after a browser disconnect.
        if self._pw:
            await self._pw.stop()
            self._pw = None
        self._browser = None
        self._context = None

        headed = self._headed
        slow_mo = self._slow_mo
        cdp_port = self._cdp_port

        self._pw = await async_playwright().start()

        if cdp_port:
            port = cdp_port
            import urllib.request

            # Check if Chrome is already running on this port (survives MCP reconnects)
            chrome_running = False
            try:
                urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=1)
                chrome_running = True
                print(f"[openeyes-web] Reusing existing Chrome on port {port}", file=sys.stderr)
            except Exception:
                pass

            if not chrome_running:
                # Launch new Chrome with CDP port
                chrome_path = self._chrome_executable()
                # Per-port user-data-dir keeps sessions' cookies/storage isolated
                # and lets multiple Chrome instances coexist. Keep it under
                # ~/.openeyes by default so user-solved verification cookies and
                # logged-in state survive server restarts/reboots.
                user_data_dir = self._profile_dir(port)
                os.makedirs(user_data_dir, exist_ok=True)
                chrome_args = [
                    chrome_path,
                    f"--remote-debugging-port={port}",
                    "--remote-debugging-address=0.0.0.0",
                    f"--user-data-dir={user_data_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    # Without this Chrome asks gnome-keyring over D-Bus at
                    # startup, and on WSL2 that call never returns — the
                    # browser half-starts: CDP answers /json and small
                    # commands, but no page ever renders a frame, so every
                    # screenshot is blank or times out and a second
                    # connect_over_cdp client hangs mid-init. Playwright's own
                    # launcher always passes it, which is why playwright-
                    # launched Chrome worked while ours froze (found by
                    # flag-bisection 2026-08-11).
                    "--password-store=basic",
                    f"--window-size={self._vw},{self._vh}",
                ]
                chrome_args.append("about:blank")

                env = os.environ.copy()
                use_xvfb = shutil.which("Xvfb")

                if use_xvfb and not self._should_run_headless(use_xvfb):
                    self._xvfb_display = ":99"
                    # Xvfb is shared across all sessions — only launch if not already running.
                    # (X lock file is the standard way to detect a running display.)
                    if not os.path.exists(f"/tmp/.X99-lock"):
                        subprocess.Popen(
                            ["Xvfb", self._xvfb_display, "-screen", "0",
                             f"{self._vw}x{self._vh}x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,  # survive MCP shutdown
                        )
                        time.sleep(0.5)
                        print(f"[openeyes-web] Started Xvfb on {self._xvfb_display}", file=sys.stderr)
                    else:
                        print(f"[openeyes-web] Reusing Xvfb on {self._xvfb_display}", file=sys.stderr)
                    env["DISPLAY"] = self._xvfb_display
                elif self._should_run_headless(use_xvfb):
                    chrome_args.insert(1, "--headless=new")
                    print("[openeyes-web] No Xvfb — using --headless=new for CDP", file=sys.stderr)

                # Chrome survives this process, but we track the PID so TTL
                # cleanup can terminate it when the session expires.
                proc = subprocess.Popen(
                    _harden_chrome_command(chrome_args),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,  # survive agent/MCP shutdown
                )
                self._chrome_pid = proc.pid
                for _ in range(30):
                    try:
                        urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=1)
                        break
                    except Exception:
                        time.sleep(0.2)

            self._browser = await self._pw.chromium.connect_over_cdp(
                f"http://localhost:{port}",
                slow_mo=slow_mo,
            )
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = await self._browser.new_context(
                    viewport={"width": self._vw, "height": self._vh},
                )
            # Reattach to all existing pages (preserves tabs across reconnects)
            pages = self._context.pages
            if pages:
                self._pages = list(pages)
                self._active = len(pages) - 1
                for page in self._pages:
                    await page.set_viewport_size({"width": self._vw, "height": self._vh})
                    self._watch_page(page)
            else:
                page = await self._context.new_page()
                await page.set_viewport_size({"width": self._vw, "height": self._vh})
                self._pages = [page]
                self._active = 0
                self._watch_page(page)

            self._context.on("page", self._on_new_page)
            await self._enforce_tab_limit()

            print(f"[openeyes-web] Live browser at http://localhost:{port} ({len(self._pages)} tab(s))", file=sys.stderr)
        else:
            # Standard Playwright launch (no remote viewing)
            self._browser = await self._pw.chromium.launch(
                headless=not headed,
                slow_mo=slow_mo,
            )
            self._context = await self._browser.new_context(
                viewport={"width": self._vw, "height": self._vh},
            )
            page = await self._context.new_page()
            self._pages = [page]
            self._active = 0
            self._watch_page(page)
            self._context.on("page", self._on_new_page)

        return self._pages[self._active]

    def _watch_page(self, page: Page) -> None:
        """Keep _pages in sync when a tab is closed externally (dashboard close
        button, window.close(), crash) — otherwise the next screenshot targets
        a dead page and throws a raw Playwright error at the agent.

        Also re-assert device emulation after any navigation: Playwright re-applies
        its own viewport (dpr 1, mobile flag off) on navigation, so a click/type that
        loads a new page would otherwise drop mobile emulation. This makes our
        override the last write."""
        page.on("close", lambda: self._forget_page(page))
        page.on("framenavigated", lambda frame, p=page: self._on_frame_nav(p, frame))
        page.on("dialog", lambda d: asyncio.ensure_future(self._handle_dialog(d)))
        self.devtools.on_navigated(id(page), page.url)
        if self.devtools.enabled:
            self._attach_devtools(page)

    # --- DevTools recording (opt-in) ---

    def set_devtools(self, enabled: bool) -> None:
        """Turn console/network recording on or off for every open tab."""
        if enabled:
            self.devtools.enable()
            for page in self._pages:
                self._attach_devtools(page)
        else:
            for page in list(self._pages):
                self._detach_devtools(page)
            self.devtools.disable()

    def _attach_devtools(self, page: Page) -> None:
        """Feed this page's console + network events to the recorder."""
        key = id(page)
        if key in self._dt_listeners:
            return
        dt = self.devtools

        def on_console(msg):
            loc = ""
            try:
                l = msg.location or {}
                if l.get("url"):
                    name = l["url"].rsplit("/", 1)[-1].split("?", 1)[0] or "(page)"
                    loc = f"{name[:60]}:{l.get('lineNumber', 0)}"
            except Exception:
                pass
            dt.on_console(key, msg.type, msg.text, loc)

        listeners = [
            ("console", on_console),
            ("pageerror", lambda err: dt.on_page_error(key, getattr(err, "message", str(err)))),
            ("request", lambda req: dt.on_request(key, req)),
            ("response", lambda resp: dt.on_response(key, resp)),
            ("requestfinished", lambda req: dt.on_request_finished(key, req)),
            ("requestfailed", lambda req: dt.on_request_failed(key, req)),
        ]
        for event, fn in listeners:
            page.on(event, fn)
        self._dt_listeners[key] = listeners

    def _detach_devtools(self, page: Page) -> None:
        """Remove the recorder's listeners — Playwright unsubscribes the driver
        once the last listener for an event is gone."""
        for event, fn in self._dt_listeners.pop(id(page), []):
            try:
                page.remove_listener(event, fn)
            except Exception:
                pass

    async def _handle_dialog(self, dialog) -> None:
        """Keep JS dialogs from blocking the page. Accept beforeunload (so navigation
        can proceed), dismiss alert/confirm/prompt (so the page doesn't wedge)."""
        try:
            if dialog.type == "beforeunload":
                await dialog.accept()
            else:
                await dialog.dismiss()
        except Exception:
            pass

    def _on_frame_nav(self, page: Page, frame) -> None:
        try:
            if frame is not page.main_frame:
                return
        except Exception:
            return
        self.devtools.on_navigated(id(page), page.url)
        if self._device == "desktop":
            return
        asyncio.ensure_future(self._apply_device(page))

    async def _after_nav(self, page: Page) -> None:
        """Deterministic re-assert after an explicit navigation (the framenavigated
        hook covers click/type-triggered ones; this awaits it where we control the flow)."""
        if self._device != "desktop":
            await self._apply_device(page)

    async def _safe_goto(self, page: Page, url: str, wait_until: str = "domcontentloaded") -> str | None:
        """Navigate without raising. Returns None on success or a short error string.
        Settle + device re-assert run regardless, so a partially-loaded page is still
        usable and the caller can screenshot whatever rendered."""
        err = None
        try:
            await page.goto(url, wait_until=wait_until, timeout=30000)
        except Exception as e:
            err = _nav_error(e)
        try:
            await _settle(page)
            await self._after_nav(page)
        except Exception:
            pass
        return err

    def _forget_page(self, page: Page) -> None:
        self._cdp_sessions.pop(id(page), None)
        self._dt_listeners.pop(id(page), None)
        self.devtools.forget_tab(id(page))
        if page not in self._pages:
            return  # already removed by close_tab()
        i = self._pages.index(page)
        self._pages.pop(i)
        self._pins.pop(id(page), None)
        if i < self._active:
            self._active -= 1
        if self._active >= len(self._pages):
            self._active = max(0, len(self._pages) - 1)

    async def _enforce_tab_limit(self, protected=None) -> None:
        """Close the oldest unpinned background tabs until the session is bounded."""
        if not self._max_tabs:
            return
        while len(self._pages) > self._max_tabs:
            victim = next((p for i, p in enumerate(self._pages)
                           if p is not protected and i != self._active
                           and id(p) not in self._pins), None)
            if victim is None:
                return  # Pinned/active tabs are never evicted.
            try:
                await victim.close()
            except Exception as e:
                print(f"[openeyes-web] Failed to evict tab {victim.url[:80]}: {e}", file=sys.stderr)
                return
            self._forget_page(victim)  # close event normally did this already

    def _on_new_page(self, page) -> None:
        """Handle a tab the site opened itself (target=_blank, window.open).

        Old behaviour closed all of these, which broke flows that open the real
        destination — a report, checkout, or OAuth window — in a new tab. Instead
        we adopt it and make it active so the agent sees it, then reap it only if
        it never loads real content (a blank ad shell that never navigated)."""
        if self._expect_new_page:
            return  # Intentional — new_tab() manages it
        self._pages.append(page)
        self._active = len(self._pages) - 1
        self._watch_page(page)

        async def _settle_or_reap():
            # Reclaim an old tab before waiting for this popup to load so a popup
            # burst cannot create unbounded renderers during the settle timeout.
            await self._enforce_tab_limit(protected=page)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=3000)
            except Exception:
                pass
            if self._device != "desktop":
                try:
                    await self._apply_device(page)
                except Exception:
                    pass
            url = page.url
            if not url or url == "about:blank":
                # Never navigated to real content — treat as a junk popup and reap it.
                print("[openeyes-web] Reaping blank popup tab", file=sys.stderr)
                self._forget_page(page)
                try:
                    await page.close()
                except Exception:
                    pass
            else:
                print(f"[openeyes-web] Adopted new tab: {url[:80]}", file=sys.stderr)
                await self._enforce_tab_limit(protected=page)
        asyncio.ensure_future(_settle_or_reap())

    @property
    def current_url(self) -> str:
        if not self._pages:
            return "about:blank"
        return self._pages[self._active].url

    async def _delay(self, min_ms: int, max_ms: int) -> None:
        """Human-like jitter — skipped on dev hosts (localhost/IP) or with FAST=1."""
        if _FAST or _is_dev_host(self.current_url):
            return
        await asyncio.sleep(random.randint(min_ms, max_ms) / 1000)

    @property
    def viewport_size(self) -> tuple[int, int]:
        return (self._vw, self._vh)

    @property
    def current_device(self) -> str:
        return self._device

    # --- Device emulation ---

    async def _cdp_for(self, page: Page):
        """A persistent CDP session per page. Kept alive (not detached) so the
        Emulation overrides stick for the lifetime of the tab."""
        key = id(page)
        sess = self._cdp_sessions.get(key)
        if sess is None:
            sess = await self._context.new_cdp_session(page)
            self._cdp_sessions[key] = sess
        return sess

    async def _apply_device(self, page: Page) -> None:
        """Push the current device profile onto a page via CDP Emulation.*"""
        prof = DEVICE_PROFILES[self._device]
        # Keep Playwright's own viewport in sync so screenshot clipping is right.
        try:
            await page.set_viewport_size({"width": prof["w"], "height": prof["h"]})
        except Exception:
            pass
        try:
            cdp = await self._cdp_for(page)
            await cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": prof["w"], "height": prof["h"],
                "deviceScaleFactor": prof["dpr"], "mobile": prof["mobile"],
                "screenWidth": prof["w"], "screenHeight": prof["h"],
            })
            await cdp.send("Emulation.setUserAgentOverride", {"userAgent": prof["ua"]})
            # maxTouchPoints must be 1-16; omit it when disabling or Chrome rejects
            # the whole call (leaving touch stuck on when reverting to desktop).
            touch_params: dict = {"enabled": prof["touch"]}
            if prof["touch"]:
                touch_params["maxTouchPoints"] = 5
            await cdp.send("Emulation.setTouchEmulationEnabled", touch_params)
        except Exception as e:
            print(f"[openeyes-web] device emulation failed: {e}", file=sys.stderr)

    async def set_device(self, device: str) -> dict:
        """Switch the emulated device for every open tab and reload the active tab
        so UA-gated sites serve the right HTML. Returns {ok, device, w, h, mobile}
        or {ok: False, error}."""
        key = resolve_device(device)
        if key is None:
            opts = ", ".join(sorted(DEVICE_PROFILES)) + " (aliases: mobile, pixel, tablet)"
            return {"ok": False, "error": f"Unknown device '{device}'. Options: {opts}"}
        await self._ensure_browser()
        self._device = key
        prof = DEVICE_PROFILES[key]
        self._vw, self._vh = prof["w"], prof["h"]
        for page in list(self._pages):
            await self._apply_device(page)
        # Reload the active tab so a site that varies by User-Agent (m.* redirects,
        # server-side device detection) actually re-renders for the new device.
        if self._pages:
            active = self._pages[self._active]
            try:
                await active.reload(wait_until="domcontentloaded", timeout=20000)
                await _settle(active)
                await self._apply_device(active)  # last write wins over Playwright's post-reload viewport
            except Exception:
                pass
        return {"ok": True, "device": key, "w": prof["w"], "h": prof["h"], "mobile": prof["mobile"]}

    @property
    def active_tab_key(self) -> int:
        """Opaque key for the active tab — used for per-tab vision/memory state."""
        if not self._pages:
            return 0
        return id(self._pages[self._active])

    @property
    def live_tab_keys(self) -> set[int]:
        return {id(p) for p in self._pages}

    # --- Tab management ---

    def _find_tab_by_keyword(self, keyword: str) -> int | None:
        """Find an open tab whose URL or pin name matches a keyword."""
        kw = keyword.lower()
        # Check pinned names first (exact match)
        for i, page in enumerate(self._pages):
            pin = self._pins.get(id(page), "")
            if pin and kw == pin.lower():
                return i
        # Then check URL domain/path contains keyword
        for i, page in enumerate(self._pages):
            if kw in page.url.lower():
                return i
        return None

    async def new_tab(self, url: str = "about:blank", pin: str = "", force_new: bool = False) -> int:
        """Open a new tab. Optional pin name makes it findable by keyword
        and protects it from close_tab. Returns the new tab's index.
        If a tab with the same domain is already open, switches to it instead
        — unless force_new=True, which always opens a fresh tab."""
        await self._ensure_browser()

        # Reuse existing tab with same domain unless caller explicitly forces new
        if not force_new and url and url != "about:blank":
            from urllib.parse import urlparse
            try:
                domain = urlparse(url if "://" in url else f"https://{url}").netloc.lower().replace("www.", "")
            except Exception:
                domain = ""
            if domain:
                for i, page in enumerate(self._pages):
                    try:
                        existing = urlparse(page.url).netloc.lower().replace("www.", "")
                    except Exception:
                        continue
                    if existing == domain:
                        self._active = i
                        await self._safe_goto(page, url)
                        await self._delay(300, 700)
                        return self._active

        self._expect_new_page = True
        page = await self._context.new_page()
        self._expect_new_page = False
        await page.set_viewport_size({"width": self._vw, "height": self._vh})
        self._pages.append(page)
        self._active = len(self._pages) - 1
        self._watch_page(page)
        if pin:
            self._pins[id(page)] = pin
        # New tabs inherit the current device — apply the UA before navigating so
        # a UA-gated site serves the right HTML on first load.
        if self._device != "desktop":
            await self._apply_device(page)
        if url and url != "about:blank":
            await self._safe_goto(page, url)
            await self._delay(300, 700)
        await self._enforce_tab_limit(protected=page)
        return self._active

    async def switch_tab(self, index: int) -> str | None:
        """Switch to tab by index. Returns error message if the index is invalid."""
        if not (0 <= index < len(self._pages)):
            return f"No tab at index {index} — valid indices: 0..{len(self._pages) - 1}"
        self._active = index
        await self._pages[index].bring_to_front()
        return None

    def list_tabs(self) -> list[dict]:
        """List all open tabs with index, url, pin name, and active status."""
        return [
            {
                "index": i,
                "url": p.url,
                "pin": self._pins.get(id(p), ""),
                "active": i == self._active,
            }
            for i, p in enumerate(self._pages)
        ]

    async def close_tab(self, index: int) -> str | None:
        """Close a tab. Pinned tabs are protected. Closing the last tab leaves
        no pages — the caller is expected to tear down the session.
        Returns error message if refused, None on success."""
        if not (0 <= index < len(self._pages)):
            return f"No tab at index {index} — valid indices: 0..{len(self._pages) - 1}"
        page = self._pages[index]
        pin = self._pins.get(id(page))
        if pin:
            return f"Tab '{pin}' is pinned — unpin it first or use navigate() to change its page"
        self._pages.pop(index)
        self._pins.pop(id(page), None)
        await page.close()
        if self._active >= len(self._pages):
            self._active = max(0, len(self._pages) - 1)
        return None

    # --- Navigation (tab-aware) ---

    async def navigate(self, url: str, wait_until: str = "domcontentloaded") -> str:
        """Navigate to a URL. If a tab with a matching domain is already open,
        switches to it instead of navigating away from the current tab.
        Full URLs (with path) always navigate in the current tab.
        Returns a status string describing what happened."""
        await self._ensure_browser()

        # Short keyword or domain-only? Try to find existing tab.
        is_full_url = "/" in url.split("//", 1)[-1]  # has a path beyond domain
        keyword = url.replace("https://", "").replace("http://", "").replace("www.", "").rstrip("/")

        if not is_full_url:
            existing = self._find_tab_by_keyword(keyword)
            if existing is not None:
                self._active = existing
                await self._pages[existing].bring_to_front()
                return f"Switched to existing tab {existing}"

        # Preserve any explicit scheme (http, https, file, about, …); only a bare
        # host/keyword gets upgraded to https (with an http retry on failure).
        upgraded = False
        if "://" not in url and not url.startswith("about:"):
            url = f"https://{url}"
            upgraded = True

        page = self._pages[self._active]
        err = await self._safe_goto(page, url, wait_until)
        if err and upgraded and url.startswith("https://"):
            # The https upgrade may be wrong for an http-only host — retry http once.
            err = await self._safe_goto(page, "http://" + url[len("https://"):], wait_until)
        await self._delay(300, 700)
        if err:
            return f"Navigation to {url} did not fully load ({err}) — showing current state."
        return "Navigated"

    async def screenshot_bytes(self) -> bytes:
        """Capture viewport-only screenshot as JPEG bytes.

        JPEG (not PNG) is smaller and faster to encode/decode; the pipeline
        downscales and re-encodes anyway, and q90 artifacts stay well under the
        diff's 30/255 change threshold so they don't inflate diff ratios."""
        page = await self._ensure_browser()
        try:
            return await page.screenshot(type="jpeg", quality=90, full_page=False, timeout=10000)
        except Exception:
            # Fallback: skip animations/fonts that may hang
            return await page.screenshot(
                type="jpeg", quality=90, full_page=False, timeout=10000,
                animations="disabled",
            )

    async def get_page_text(self) -> str:
        """Extract the visible text content of the page. Structured (headings as
        markdown) when the page has article-style markup; falls back to visible
        innerText for app-like pages (product grids, dashboards)."""
        page = await self._ensure_browser()
        return await page.evaluate(_GET_TEXT_JS)

    async def human_verification_info(self) -> dict:
        """Detect common human-verification interstitials.

        This does not solve or bypass a challenge. It lets the agent surface a
        clear handoff: the user can complete the site's verification in the
        live dashboard, and OpenEyes will keep the resulting cookies in its
        persistent profile.
        """
        page = await self._ensure_browser()
        try:
            title = await page.title()
            url = page.url
            text = await page.evaluate("document.body ? document.body.innerText.slice(0, 3000) : ''")
        except Exception:
            return {"detected": False}

        haystack = "\n".join([url, title, text]).lower()
        markers = [
            "verify you are human",
            "verifierar att du är en riktig person",
            "klicka i rutan nedan",
            "cloudflare",
            "turnstile",
            "/clearance",
        ]
        matched = [m for m in markers if m in haystack]
        return {
            "detected": bool(matched),
            "url": url,
            "title": title,
            "markers": matched,
        }

    async def click_at_point(self, x: int, y: int) -> dict:
        """Click near (x, y) with snap-to-interactive-element.

        Uses elementFromPoint (pierces shadow DOM) to find the nearest
        interactive element. Direct hits click the requested point; nearby
        snaps click the nearest point on the element. Returns info about
        what was clicked: {found, cx, cy, tag, type, text, method}.
        """
        page = await self._ensure_browser()
        result = await page.evaluate(_CLICK_SNAP_JS, {"x": x, "y": y})
        await page.mouse.click(result["cx"], result["cy"])
        await self._delay(150, 400)
        return result

    async def type_text(self, text: str, press_enter: bool = False,
                        clear_first: bool = False) -> None:
        page = await self._ensure_browser()
        if clear_first:
            await page.keyboard.press("Control+a")
            await self._delay(50, 150)
        await page.keyboard.type(text, delay=0 if _FAST else random.randint(20, 50))
        if press_enter:
            await self._delay(100, 300)
            await page.keyboard.press("Enter")
            await _settle(page, timeout_ms=1500)
            await self._delay(300, 600)

    async def scroll(self, direction: str = "down", amount: int = 3) -> None:
        page = await self._ensure_browser()
        delta = amount * 300 * (1 if direction == "down" else -1)
        await page.mouse.wheel(0, delta)
        await self._delay(200, 500)

    async def back(self) -> None:
        page = await self._ensure_browser()
        try:
            await page.go_back(timeout=10000)
        except Exception:
            pass  # no history / blocked — leave the page as-is, caller screenshots it
        await _settle(page)
        await self._after_nav(page)
        await self._delay(200, 500)

    async def get_page_title(self) -> str:
        page = await self._ensure_browser()
        return await page.title()

    # --- DevTools-style inspection (Elements / Sources / Application) ---

    async def inspect_element(self, x: int | None = None, y: int | None = None,
                              selector: str = "", html_limit: int = 2000) -> dict:
        """Describe the element at viewport (x, y) or the first match of a CSS selector."""
        page = await self._ensure_browser()
        return await page.evaluate(_INSPECT_JS, {"x": x, "y": y, "selector": selector or "",
                                                 "htmlLimit": html_limit})

    async def get_storage(self, kind: str = "all", contains: str = "", value_limit: int = 300) -> dict:
        """localStorage / sessionStorage / IndexedDB names / Cache names for the
        active tab's origin, plus cookies visible to its URL."""
        page = await self._ensure_browser()
        res = await page.evaluate(_STORAGE_JS, {"kind": kind, "contains": contains,
                                                "valueLimit": value_limit})
        if kind in ("all", "cookies"):
            try:
                cookies = await self._context.cookies(page.url)
            except Exception as e:
                cookies = []
                res["cookies_error"] = str(e).split("\n", 1)[0]
            needle = (contains or "").lower()
            res["cookies"] = [c for c in cookies if not needle or needle in c.get("name", "").lower()]
        return res

    async def page_html(self) -> str:
        page = await self._ensure_browser()
        return await page.content()

    async def list_resources(self) -> list[dict]:
        """Loaded resources of the active tab (what the Sources panel lists)."""
        page = await self._ensure_browser()
        cdp = await self._cdp_for(page)
        tree = await cdp.send("Page.getResourceTree")
        out = []

        def walk(frame_tree):
            frame = frame_tree["frame"]
            out.append({"url": frame["url"], "type": "Document", "mime": frame.get("mimeType", ""),
                        "frame": frame["id"], "size": None})
            for r in frame_tree.get("resources", []):
                out.append({"url": r["url"], "type": r["type"], "mime": r.get("mimeType", ""),
                            "frame": frame["id"], "size": r.get("contentSize")})
            for child in frame_tree.get("childFrames", []):
                walk(child)
        walk(tree["frameTree"])
        return out

    async def get_resource(self, url: str) -> tuple[dict | None, str | None, list[dict]]:
        """Content of one loaded resource by URL substring. Returns
        (match, content, candidates) — content None when no single match."""
        resources = await self.list_resources()
        needle = url.lower()
        hits = [r for r in resources if needle in r["url"].lower()]
        exact = [r for r in hits if r["url"].lower() == needle]
        if len(hits) != 1 and len(exact) != 1:
            return None, None, hits
        match = exact[0] if exact else hits[0]
        if match["type"] in _BINARY_RESOURCE_TYPES or (match.get("mime") or "").split("/")[0] in ("image", "font", "audio", "video"):
            size = f" ({match['size']:.0f} bytes)" if match.get("size") else ""
            return match, f"[binary {match['type']} resource{size} — not shown]", hits
        page = await self._ensure_browser()
        cdp = await self._cdp_for(page)
        # getResourceContent needs the Page agent; turn it off again so this
        # persistent per-tab session doesn't keep receiving Page.* events.
        await cdp.send("Page.enable")
        try:
            res = await cdp.send("Page.getResourceContent", {"frameId": match["frame"], "url": match["url"]})
        finally:
            try:
                await cdp.send("Page.disable")
            except Exception:
                pass
        content = res.get("content", "")
        if res.get("base64Encoded"):
            import base64
            content = base64.b64decode(content).decode("utf-8", errors="replace")
        return match, content, hits

    async def close(self, kill_chrome: bool = False) -> None:
        """Disconnect from browser. By default Chrome/Xvfb persist; pass
        kill_chrome=True to also terminate the Chrome process we launched
        (used by TTL cleanup for expired sessions)."""
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        if kill_chrome and self._chrome_pid:
            import signal
            try:
                os.kill(self._chrome_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception as e:
                print(f"[openeyes-web] Failed to kill Chrome pid={self._chrome_pid}: {e}", file=sys.stderr)
            self._chrome_pid = None
        self._pages = []
        self._active = 0
        self._pins = {}
        self._cdp_sessions = {}
        self._context = None
        self._browser = None
        self._pw = None
