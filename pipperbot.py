#!/usr/bin/env python3
"""PipperBot — auction bidder for Neokyo (Yahoo! Auctions Japan proxy).

Watches one auction and either:
  * Snipe  — places ONE bid at your absolute maximum shortly before the end
             (recommended: Yahoo's own proxy bidding then defends it), or
  * Defend — re-bids one increment above the current price whenever you are
             outbid, from now until the end, never above your maximum.

Monitoring reads the public Yahoo Auctions page (no login). Bidding drives a
real Edge browser window on neokyo.com using your saved Neokyo login.

Dev usage:  python pipperbot.py             -> GUI
            python pipperbot.py selfcheck   -> logic checks
            python pipperbot.py fetchtest <auction_id>   -> live parse test
            python pipperbot.py browsertest [<auction_id>] -> live browser test

Build the single exe (needs: pip install playwright pyinstaller):
    python -m PyInstaller --onefile --noconsole --name PipperBot --collect-all playwright pipperbot.py
"""

import ctypes
import gzip
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_NAME = "PipperBot"
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
SETTINGS_FILE = APP_DIR / "pipperbot_settings.json"
STATE_FILE = APP_DIR / "pipperbot_state.json"   # remembers bids across restarts
PROFILE_DIR = APP_DIR / "browser_profile"
LOG_DIR = APP_DIR / "logs"
JST = timezone(timedelta(hours=9))
YAHOO_ITEM_URL = "https://auctions.yahoo.co.jp/jp/auction/{}"
NEOKYO_PRODUCT_URL = "https://neokyo.com/en/product/yahoo/{}"
NEOKYO_LOGIN_URL = "https://neokyo.com/en/login"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
# Runaway backstop only — generous enough that a genuine bid duel from a low
# start price (2 increments of headway per attempt) can still reach the ceiling.
MAX_BID_ATTEMPTS = 300
MAX_SNIPE_ATTEMPTS = 5

# --- frozen (--noconsole) guards -------------------------------------------
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")
if getattr(sys, "frozen", False) and os.name == "nt":
    # keep Playwright's node driver from flashing console windows
    _orig_popen_init = subprocess.Popen.__init__

    def _no_window_popen(self, *args, **kwargs):
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        _orig_popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _no_window_popen


# ===========================================================================
# Pure logic (covered by selfcheck)
# ===========================================================================

# Yahoo Auctions bid increments (入札単位) by current-price tier — official
# help H000008793, verified 2026-07-25.
INCREMENT_TIERS = [
    (1_000, 10),
    (5_000, 100),
    (10_000, 250),
    (50_000, 500),
    (float("inf"), 1_000),
]


def increment(price: int) -> int:
    for upper, inc in INCREMENT_TIERS:
        if price < upper:
            return inc
    raise AssertionError("unreachable")


def min_allowed_bid(price: int, bids) -> int:
    # official rule: no bidders -> current price exactly; else price + increment.
    # Unknown bid count is treated as "has bidders" (the conservative side).
    return price if bids == 0 else price + increment(price)


def next_bid(current_price: int, my_last_bid, ceiling: int, bids=1):
    """Amount to bid now in Defend mode, or None to hold. Never exceeds ceiling."""
    if my_last_bid is not None and current_price < my_last_bid:
        return None  # our proxy bid on Yahoo is still winning
    if my_last_bid is None:
        target = min_allowed_bid(current_price, bids)
    else:
        # current == my_last_bid is ambiguous (winning at exactly our max, or a
        # lost tie — Yahoo gives ties to the earlier bidder). One increment
        # higher is safe either way: it only raises our own proxy max.
        target = max(current_price + increment(current_price),
                     my_last_bid + increment(my_last_bid))
    return target if target <= ceiling else None


def parse_ceiling(text: str):
    """Yen amount from user input. Returns int or None if not a clean whole
    number — never guesses: '15000.00' is rejected, not read as 1,500,000."""
    raw = text.strip().replace(",", "").replace("¥", "").replace(" ", "")
    if not re.fullmatch(r"\d+", raw):
        return None
    value = int(raw)
    return value if value > 0 else None


def extract_auction_id(text: str):
    """Auction ID from a Yahoo URL, Neokyo URL, or bare ID."""
    text = text.strip()
    m = re.search(r"(?:auctions\.yahoo\.co\.jp/jp/auction/|neokyo\.com/[a-zA-Z]+/product/yahoo/)([a-z]?\d{9,11})", text)
    if m:
        return m.group(1)
    m = re.fullmatch(r"[a-z]?\d{9,11}", text)
    return m.group(0) if m else None


def parse_auction_html(html: str) -> dict:
    """Extract state from the public Yahoo auction page HTML.

    Three layered strategies (pageData JSON -> pageData-style regex ->
    __NEXT_DATA__ regex) because only the embedded data is stable — visible
    DOM class names are hashed and change on redeploys.
    """
    out = {"price": None, "end_jst": None, "bids": None, "closed": None,
           "extension": None, "title": None}

    def _set(key, val):
        if out[key] is None and val is not None:
            out[key] = val

    def _int(v):
        return int(str(v).replace(",", ""))

    m = re.search(r"var pageData\s*=\s*(\{.*?\});", html, re.S)
    if m:
        try:
            d = json.loads(m.group(1))
            flat = dict(d)
            for v in d.values():          # one level of nesting is enough
                if isinstance(v, dict):
                    for k2, v2 in v.items():
                        flat.setdefault(k2, v2)
            if flat.get("price") not in (None, ""):
                _set("price", _int(flat["price"]))
            if flat.get("bids") not in (None, ""):
                _set("bids", _int(flat["bids"]))
            if flat.get("isClosed") not in (None, ""):
                _set("closed", str(flat["isClosed"]) == "1")
            if flat.get("endtime"):
                _set("end_jst", datetime.strptime(flat["endtime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST))
        except (ValueError, KeyError, TypeError):
            pass

    # pageData-style string-typed fields, straight off the raw HTML
    for key, pat, conv in (
        ("price", r'"price"\s*:\s*"([\d,]+)"', _int),
        ("bids", r'"bids"\s*:\s*"([\d,]+)"', _int),
        ("closed", r'"isClosed"\s*:\s*"(\d)"', lambda s: s == "1"),
    ):
        m = re.search(pat, html)
        if m:
            try:
                _set(key, conv(m.group(1)))
            except ValueError:
                pass
    m = re.search(r'"endtime"\s*:\s*"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"', html)
    if m:
        _set("end_jst", datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST))

    # __NEXT_DATA__ fallbacks / extras
    m = re.search(r'"endTime"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\+09:00"', html)
    if m:
        _set("end_jst", datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=JST))
    m = re.search(r'"isAutomaticExtension"\s*:\s*(true|false)', html)
    if m:
        _set("extension", m.group(1) == "true")
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    if m:
        _set("title", re.sub(r"\s+", " ", m.group(1)).strip())

    return out


def poll_seconds(seconds_left) -> int:
    if seconds_left is None or seconds_left > 600:
        return 60
    if seconds_left > 120:
        return 15
    return 5


def fmt_yen(n) -> str:
    return f"¥{n:,}" if n is not None else "?"


def fmt_remaining(secs) -> str:
    if secs is None:
        return "?"
    if secs <= 0:
        return "ended"
    d, rest = divmod(int(secs), 86400)
    h, rest = divmod(rest, 3600)
    mnt, s = divmod(rest, 60)
    if d:
        return f"{d}d {h}h {mnt}m"
    if h:
        return f"{h}h {mnt}m"
    if mnt:
        return f"{mnt}m {s}s"
    return f"{s}s"


# ---- bid-state persistence (survives app restarts) -------------------------

def load_last_bid(auction_id: str):
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        v = d.get(auction_id, {}).get("last_bid")
        return int(v) if v else None
    except Exception:
        return None


def save_last_bid(auction_id: str, amount):
    try:
        try:
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        if amount is None:
            d.pop(auction_id, None)
        else:
            d[auction_id] = {"last_bid": int(amount), "at": datetime.now().isoformat(timespec="seconds")}
        STATE_FILE.write_text(json.dumps(d), encoding="utf-8")
    except Exception:
        pass


# ===========================================================================
# Yahoo monitoring (stdlib HTTP — the public page is server-rendered)
# ===========================================================================

class AuctionGone(Exception):
    """The auction page no longer exists (removed/cancelled)."""


def fetch_auction_state(auction_id: str) -> dict:
    req = urllib.request.Request(YAHOO_ITEM_URL.format(auction_id),
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise AuctionGone(f"HTTP {e.code}") from e
        raise
    state = parse_auction_html(raw.decode("utf-8", errors="replace"))
    if state["price"] is None or state["end_jst"] is None:
        raise ValueError("could not parse price/end time from Yahoo page")
    return state


# ===========================================================================
# Neokyo browser automation (Playwright driving system Edge, headed)
# ===========================================================================

BROWSER_LOCK = threading.Lock()  # one browser on the profile dir at a time
                                 # (per process; a named mutex guards the app)

# text/attr patterns for the login-gated bid form we cannot inspect up front
BID_ATTR_RE = re.compile(r"bid|amount|price|offer|yen|propos", re.I)
BID_ATTR_EXCLUDE_RE = re.compile(r"search|keyword|token|currency|coupon|email|pass", re.I)
BID_BUTTON_RE = re.compile(r"place\s+(a\s+)?bid|bid\s+now|^\s*bid\s*$|ench[eè]r", re.I)
CONFIRM_RE = re.compile(r"\bconfirm\b", re.I)  # deliberately does NOT overlap BID_BUTTON_RE
NOT_LOGGED_IN_RE = re.compile(r"need to be logged in|log\s?in to (purchase|bid)", re.I)
SUCCESS_RE = re.compile(r"bid (has been|was|is) (placed|registered|sent)|bid successfully|successfully placed|highest bidder|your current bid", re.I)
DEPOSIT_RE = re.compile(r"insufficient (deposit|funds|balance)|deposit is (too low|insufficient)|top up your|charge your|fund your", re.I)
REJECT_RE = re.compile(r"must be (higher|at least)|too low|minimum bid|higher than your|invalid amount", re.I)


class NeokyoBrowser:
    """Short-lived headed Edge session on Neokyo with the saved profile."""

    def __init__(self, log):
        self.log = log
        self._pw = None
        self.ctx = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        last_err = None
        for channel in ("msedge", "chrome", None):
            try:
                kwargs = dict(
                    headless=False,
                    viewport={"width": 1280, "height": 900},
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled"],
                )
                if channel:
                    kwargs["channel"] = channel
                self.ctx = self._pw.chromium.launch_persistent_context(str(PROFILE_DIR), **kwargs)
                if channel is None:
                    self.log("Warning: using bundled Chromium — Edge/Chrome not found; "
                             "Cloudflare may be stricter with it.")
                break
            except Exception as e:  # channel not installed etc.
                last_err = e
        if self.ctx is None:
            raise RuntimeError(f"could not launch any browser: {last_err}")
        return self

    def __exit__(self, *exc):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    # -- helpers ------------------------------------------------------------

    def _page(self):
        return self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()

    def goto_product(self, auction_id: str):
        """Navigate to the Neokyo product page, waiting out Cloudflare.

        Returns (page, 'ok') or (page, 'challenge_stuck').
        """
        page = self._page()
        page.goto(NEOKYO_PRODUCT_URL.format(auction_id), timeout=60_000)
        for _ in range(45):  # up to 90 s
            try:
                probe = page.evaluate(
                    "() => document.title + ' | ' + (document.body ? document.body.innerText.slice(0, 300) : '')"
                ).lower()
                if "just a moment" not in probe and "security verification" not in probe:
                    return page, "ok"
            except Exception:
                pass  # challenge page is mid-navigation; try again shortly
            page.wait_for_timeout(2000)
        return page, "challenge_stuck"

    def _visible(self, el):
        try:
            box = el.bounding_box()
            return box is not None and box["width"] > 0 and box["height"] > 0
        except Exception:
            return False

    def _find_bid_input(self, page):
        candidates = []
        for el in page.query_selector_all("input"):
            typ = (el.get_attribute("type") or "text").lower()
            if typ in ("hidden", "checkbox", "radio", "submit", "search"):
                continue
            ident = " ".join(filter(None, (
                el.get_attribute("name"), el.get_attribute("id"),
                el.get_attribute("placeholder"), el.get_attribute("class"))))
            if BID_ATTR_EXCLUDE_RE.search(ident):
                continue
            if not self._visible(el):
                continue
            if BID_ATTR_RE.search(ident):
                candidates.insert(0, (el, ident))     # attribute match: prefer
            elif typ == "number":
                candidates.append((el, ident + " [type=number]"))
        return candidates[0] if candidates else (None, None)

    def _find_button(self, page, pattern, opener=False):
        """opener=True: looking for a button that merely OPENS the bid dialog —
        never pick a submit button that would post a form."""
        for el in page.query_selector_all("button, input[type=submit], a"):
            text = " ".join(filter(None, (
                el.inner_text() if el.evaluate("e => e.tagName") != "INPUT" else "",
                el.get_attribute("value"), el.get_attribute("id"), el.get_attribute("class"))))
            if not pattern.search(text or "") or not self._visible(el):
                continue
            if opener and el.evaluate(
                    "e => !!e.closest('form') && (e.type || '').toLowerCase() === 'submit'"):
                continue
            return el, text.strip()[:60]
        return None, None

    def _shot(self, page, tag):
        LOG_DIR.mkdir(exist_ok=True)
        path = LOG_DIR / f"{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        try:
            page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception:
            return "(screenshot failed)"

    # -- public operations ----------------------------------------------------

    def check_login(self, auction_id: str):
        """'ok' | 'not_logged_in' | 'challenge_stuck'"""
        page, status = self.goto_product(auction_id)
        if status != "ok":
            return status
        body = page.inner_text("body")
        return "not_logged_in" if NOT_LOGGED_IN_RE.search(body) else "ok"

    def open_login_page(self):
        page = self._page()
        page.goto(NEOKYO_LOGIN_URL, timeout=60_000)
        return page

    def place_bid(self, auction_id: str, amount: int, ceiling: int, dry_run: bool):
        """Returns (status, detail, committed).

        committed=True means the submit button was clicked — from that moment
        the bid MAY exist on Neokyo regardless of what the page said afterwards,
        so callers must never blind-retry a committed attempt.
        status: placed | dry_run_ok | not_logged_in | challenge_stuck |
                form_not_found | deposit_problem | rejected | unknown
        """
        if amount > ceiling:  # belt and braces — the money-path invariant
            return "rejected", f"internal guard: {amount} exceeds ceiling {ceiling}", False
        page, status = self.goto_product(auction_id)
        if status != "ok":
            return "challenge_stuck", "Cloudflare check did not clear — " + self._shot(page, "challenge"), False
        body = page.inner_text("body")
        if NOT_LOGGED_IN_RE.search(body):
            return "not_logged_in", "Neokyo shows 'you need to be logged in'", False

        inp, ident = self._find_bid_input(page)
        if inp is None:
            btn, btxt = self._find_button(page, BID_BUTTON_RE, opener=True)
            if btn is not None:
                btn.click()          # opens the bid dialog; nothing is committed yet
                page.wait_for_timeout(1500)
                inp, ident = self._find_bid_input(page)
        if inp is None:
            return "form_not_found", "no bid amount field found — " + self._shot(page, "noform"), False

        inp.fill(str(amount))
        self.log(f"Filled bid field ({ident}) with {amount}")
        if dry_run:
            return "dry_run_ok", f"TEST MODE: stopped before submitting. Screenshot: {self._shot(page, 'test_preview')}", False

        btn, btxt = self._find_button(page, BID_BUTTON_RE)
        if btn is None:
            btn, btxt = self._find_button(page, CONFIRM_RE)
        if btn is None:
            return "form_not_found", "no submit button found — " + self._shot(page, "nobutton"), False
        btn.click()
        committed = True
        page.wait_for_timeout(3000)

        # A second confirmation step, if Neokyo shows one. Strictly 'confirm'
        # wording only — this must never re-match the bid button itself.
        cbtn, _ = self._find_button(page, CONFIRM_RE)
        if cbtn is not None:
            cbtn.click()
            page.wait_for_timeout(3000)

        try:
            text = page.inner_text("body")
        except Exception:
            text = ""
        shot = self._shot(page, "after_bid")
        if SUCCESS_RE.search(text):
            return "placed", f"Neokyo confirms the bid — screenshot: {shot}", committed
        if REJECT_RE.search(text):
            return "rejected", f"Neokyo rejected the bid — screenshot: {shot}", committed
        if DEPOSIT_RE.search(text):
            return "deposit_problem", f"Neokyo mentions insufficient deposit — screenshot: {shot}", committed
        return "unknown", f"could not confirm the result — screenshot: {shot}", committed


# ===========================================================================
# Watcher thread
# ===========================================================================

ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def _keep_awake(enable: bool):
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if enable else 0))
    except Exception:
        pass


class Watcher(threading.Thread):
    def __init__(self, cfg, log, set_status, alarm):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.log = log
        self.set_status = set_status
        self.alarm = alarm
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    # -------------------------------------------------------------------
    def run(self):
        try:
            _keep_awake(True)
            self._run()
        except Exception:
            self.log("Unexpected error:\n" + traceback.format_exc())
            self.set_status("Stopped after an error — see log", "err")
            self.alarm()
        finally:
            _keep_awake(False)

    def _bid(self, amount, ceiling, note):
        if self.stop_event.is_set():
            return "stopped", False
        self.log(f"{note}: opening the Neokyo browser window to bid {fmt_yen(amount)} ...")
        try:
            with BROWSER_LOCK, NeokyoBrowser(self.log) as nb:
                status, detail, committed = nb.place_bid(
                    self.cfg["auction_id"], amount, ceiling, self.cfg["dry_run"])
        except Exception:
            # A crash could in principle happen after the click; treating it as
            # not-committed can at worst raise our own proxy max later — always
            # bounded by the ceiling. Bounded-loss tradeoff, accepted.
            status, detail, committed = "error", "browser step crashed:\n" + traceback.format_exc(), False
        self.log(f"Bid step result: {status} — {detail}")
        return status, committed

    def _record_bid(self, amount):
        if not self.cfg["dry_run"]:
            save_last_bid(self.cfg["auction_id"], amount)

    def _run(self):
        cfg = self.cfg
        aid, ceiling = cfg["auction_id"], cfg["max_bid"]
        mode, lead = cfg["mode"], cfg["lead_s"]

        my_last_bid = None if cfg["dry_run"] else load_last_bid(aid)
        if my_last_bid is not None:
            if my_last_bid > ceiling:
                self.log(f"Note: a previous session already bid {fmt_yen(my_last_bid)}, which is "
                         f"ABOVE today's maximum {fmt_yen(ceiling)}. That bid still stands on "
                         "Yahoo — it cannot be lowered or cancelled.")
            else:
                self.log(f"Resuming: an earlier session already bid {fmt_yen(my_last_bid)} "
                         "on this auction.")
        sniped = prewarmed = outbid_alarmed = False
        bid_attempts = snipe_attempts = fetch_fails = gone_fails = 0
        last_rejected_amount = None
        verify_bids_from = None
        verify_polls = 0
        last_bid_verified = False

        while not self.stop_event.is_set():
            try:
                st = fetch_auction_state(aid)
                fetch_fails = gone_fails = 0
            except AuctionGone as e:
                gone_fails += 1
                self.log(f"The Yahoo auction page is gone ({e}).")
                if gone_fails >= 3:
                    self.set_status("The auction page no longer exists (removed or cancelled) — stopped.", "err")
                    self.alarm()
                    return
                self.stop_event.wait(30)
                continue
            except Exception as e:
                fetch_fails += 1
                self.log(f"Could not read the Yahoo auction page ({e}); retrying...")
                if fetch_fails % 10 == 0:
                    self.set_status("Trouble reading the auction — check internet", "err")
                    self.alarm()
                self.stop_event.wait(30)
                continue

            now = datetime.now(timezone.utc)
            rem = (st["end_jst"] - now).total_seconds()
            price = st["price"]
            bids = st["bids"] if st["bids"] is not None else 1  # unknown -> assume bidders exist

            if st["closed"] or rem <= 0:
                self._report_end(price, my_last_bid, ceiling, last_bid_verified)
                return

            winning = my_last_bid is not None and price < my_last_bid
            pos = ("you are winning" if winning
                   else "you were outbid" if my_last_bid is not None
                   else "no bid placed by PipperBot yet")
            self.set_status(
                f"{fmt_yen(price)} now • ends in {fmt_remaining(rem)} • {bids} bids • {pos}",
                "warn" if (my_last_bid is not None and not winning) else "ok")

            # cross-check a bid we placed: Yahoo's BID COUNT must rise shortly
            # after (works even when we are the first bidder or only raised our
            # own maximum — the displayed price doesn't move in those cases).
            if verify_bids_from is not None and st["bids"] is not None:
                if st["bids"] > verify_bids_from:
                    self.log("Confirmed on Yahoo: your bid is registered. ✓")
                    verify_bids_from = None
                    last_bid_verified = True
                else:
                    verify_polls += 1
                    if verify_polls >= 5:
                        self.log("WARNING: Yahoo's bid count never moved after the bid — it may "
                                 "not have gone through. Check Neokyo 'My bids' / the screenshots in logs\\.")
                        self.alarm()
                        verify_bids_from = None

            if mode == "defend":
                amount = next_bid(price, my_last_bid, ceiling, bids)
                if amount is not None and amount == last_rejected_amount:
                    pass  # Neokyo already refused this exact amount; wait for the price to move
                elif amount is not None:
                    if bid_attempts >= MAX_BID_ATTEMPTS:
                        self.set_status("Bid-attempt safety cap reached — stopped bidding", "err")
                        self.alarm()
                        self.stop_event.wait(poll_seconds(rem))
                        continue
                    bid_attempts += 1
                    status, committed = self._bid(amount, ceiling, "Defend")
                    if status == "stopped":
                        break
                    if status in ("placed", "dry_run_ok") or committed:
                        # anything after the submit click counts as spent —
                        # never blind-retry a committed attempt
                        my_last_bid = amount
                        self._record_bid(amount)
                        last_bid_verified = False
                        if not cfg["dry_run"]:
                            verify_bids_from, verify_polls = st["bids"], 0
                        if committed and status not in ("placed",):
                            self.log(f"The result was '{status}' AFTER submitting — treating the bid "
                                     "as placed to be safe. Check Neokyo 'My bids' when you can.")
                            self.alarm()
                        if status == "rejected" and committed:
                            last_rejected_amount = amount
                    elif status == "not_logged_in":
                        self.set_status("Not logged in to Neokyo — click 'Log in', then Start again", "err")
                        self.alarm()
                        return
                    else:  # pre-commit failure: challenge_stuck / form_not_found / error
                        self.set_status(f"Bid problem ({status}) — see log", "err")
                        self.alarm()
                        self.stop_event.wait(120)  # human time to fix, then retry
                elif (not outbid_alarmed
                      and ((my_last_bid is not None and price >= my_last_bid)
                           or (my_last_bid is None and min_allowed_bid(price, bids) > ceiling))):
                    # outbid (or priced out) with no headroom left under the ceiling
                    self.log(f"The price ({fmt_yen(price)}) leaves no room to bid under your "
                             f"maximum ({fmt_yen(ceiling)}). PipperBot will not go higher.")
                    self.set_status("Outbid — your maximum leaves no room to rebid", "err")
                    self.alarm()
                    outbid_alarmed = True

            else:  # snipe
                if not prewarmed and rem <= lead + 900:
                    prewarmed = True
                    self.log("Pre-flight check: making sure the Neokyo login still works...")
                    try:
                        with BROWSER_LOCK, NeokyoBrowser(self.log) as nb:
                            chk = nb.check_login(aid)
                    except Exception:
                        chk = "error"
                        self.log("Pre-flight browser step crashed:\n" + traceback.format_exc())
                    if chk != "ok":
                        self.log(f"Pre-flight problem: {chk}. You have ~{fmt_remaining(rem - lead)} to fix it "
                                 "(click 'Log in to Neokyo').")
                        self.set_status("Neokyo login problem before snipe — attention needed!", "err")
                        self.alarm()
                    else:
                        self.log("Pre-flight OK — logged in and ready to snipe.")
                if not sniped and rem <= lead:
                    if ceiling < min_allowed_bid(price, bids):
                        sniped = True
                        self.log(f"The price ({fmt_yen(price)}) is already at/above your maximum "
                                 f"({fmt_yen(ceiling)}) — no bid placed.")
                        self.set_status("Price exceeded your maximum before the snipe", "err")
                        self.alarm()
                    else:
                        snipe_attempts += 1
                        status, committed = self._bid(ceiling, ceiling, "Snipe")
                        if status == "stopped":
                            break
                        if status in ("placed", "dry_run_ok") or committed:
                            sniped = True
                            my_last_bid = ceiling
                            self._record_bid(ceiling)
                            last_bid_verified = False
                            if not cfg["dry_run"]:
                                verify_bids_from, verify_polls = st["bids"], 0
                            if committed and status != "placed":
                                self.log(f"The result was '{status}' AFTER submitting — treating the "
                                         "snipe as placed. Check Neokyo 'My bids'.")
                                self.alarm()
                        elif status == "not_logged_in" or snipe_attempts >= MAX_SNIPE_ATTEMPTS:
                            sniped = True
                            self.set_status(f"Snipe failed ({status}) — bid manually NOW", "err")
                            self.alarm()
                        else:
                            # transient, nothing committed, time still left: retry next poll
                            self.log(f"Snipe attempt {snipe_attempts} failed before submitting "
                                     f"({status}) — retrying, {fmt_remaining(rem)} left.")
                            self.alarm()
                if sniped and my_last_bid is not None and price >= my_last_bid and not outbid_alarmed:
                    self.log(f"Someone went above your maximum ({fmt_yen(ceiling)}).")
                    self.alarm()
                    outbid_alarmed = True

            self.stop_event.wait(poll_seconds(rem))

        self.set_status("Stopped", "idle")
        self.log("Watching stopped.")

    def _report_end(self, final_price, my_last_bid, ceiling, verified):
        self.log(f"Auction ended. Final price: {fmt_yen(final_price)}.")
        if not self.cfg["dry_run"]:
            save_last_bid(self.cfg["auction_id"], None)  # auction over; forget it
        if self.cfg["dry_run"]:
            self.set_status(f"Ended at {fmt_yen(final_price)} (test mode — no real bid was placed)", "idle")
        elif my_last_bid is not None and final_price <= my_last_bid:
            suffix = "" if verified else " (the last bid was never confirmed — definitely check)"
            self.set_status(f"Ended at {fmt_yen(final_price)} — it looks like YOU WON! "
                            f"Check your Neokyo email/My Page to confirm.{suffix}", "ok")
        elif my_last_bid is None:
            self.set_status(f"Ended at {fmt_yen(final_price)} — PipperBot never placed a bid.", "idle")
        else:
            self.set_status(f"Ended at {fmt_yen(final_price)} — above your maximum, someone else won.", "err")
        self.alarm()


# ===========================================================================
# GUI
# ===========================================================================

def acquire_single_instance() -> bool:
    """Named mutex: two PipperBots would fight over the browser profile."""
    if os.name != "nt":
        return True
    try:
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\PipperBotSingleInstance")
        return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def run_gui():
    import tkinter as tk
    from tkinter import messagebox, scrolledtext, ttk

    root = tk.Tk()
    if not acquire_single_instance():
        root.withdraw()
        messagebox.showerror(APP_NAME, "PipperBot is already running.\n"
                             "Use the window that is already open.")
        root.destroy()
        return
    root.title(f"{APP_NAME} — Neokyo auction bidder")
    root.geometry("720x560")
    root.minsize(640, 480)

    log_q = queue.Queue()
    state = {"watcher": None, "login_busy": False, "login_done_event": None}

    # ---- callbacks usable from any thread --------------------------------
    def log(msg):
        log_q.put(("log", msg))

    def set_status(msg, kind="idle"):
        log_q.put(("status", (msg, kind)))

    def alarm():
        def beeper():
            try:
                import winsound
                for _ in range(6):
                    winsound.Beep(1200, 350)
                    time.sleep(0.15)
            except Exception:
                pass
        threading.Thread(target=beeper, daemon=True).start()

    # ---- form -------------------------------------------------------------
    frm = ttk.Frame(root, padding=12)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)

    ttk.Label(frm, text="Auction link (paste from Neokyo or Yahoo):").grid(row=0, column=0, sticky="w")
    url_var = tk.StringVar()
    ttk.Entry(frm, textvariable=url_var).grid(row=0, column=1, columnspan=2, sticky="ew", pady=2)

    ttk.Label(frm, text="Your absolute maximum (yen):").grid(row=1, column=0, sticky="w")
    max_var = tk.StringVar()
    ttk.Entry(frm, textvariable=max_var, width=14).grid(row=1, column=1, sticky="w", pady=2)
    ttk.Label(frm, text="(whole yen, e.g. 15000 — Neokyo's ¥350 fee + shipping come on top)").grid(row=1, column=2, sticky="w")

    mode_var = tk.StringVar(value="snipe")
    ttk.Radiobutton(frm, text="Snipe — place one bid at your maximum shortly before the end (recommended)",
                    variable=mode_var, value="snipe").grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
    ttk.Radiobutton(frm, text="Defend — bid again whenever you're outbid, starting now",
                    variable=mode_var, value="defend").grid(row=3, column=0, columnspan=3, sticky="w")

    ttk.Label(frm, text="Snipe timing: bid when this many minutes remain:").grid(row=4, column=0, sticky="w", pady=(8, 0))
    lead_var = tk.StringVar(value="10")
    ttk.Spinbox(frm, from_=6, to=120, textvariable=lead_var, width=6).grid(row=4, column=1, sticky="w", pady=(8, 0))

    dry_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(frm, text="Test mode — go through the motions but DON'T actually place the bid "
                              "(run one full test first!)", variable=dry_var).grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))

    btns = ttk.Frame(frm)
    btns.grid(row=6, column=0, columnspan=3, sticky="ew", pady=10)
    login_btn = ttk.Button(btns, text="1. Log in to Neokyo…")
    start_btn = ttk.Button(btns, text="2. Start watching")
    stop_btn = ttk.Button(btns, text="Stop", state="disabled")
    login_btn.pack(side="left")
    start_btn.pack(side="left", padx=8)
    stop_btn.pack(side="left")

    status_var = tk.StringVar(value="Idle — fill in the auction link and your maximum, then Start.")
    status_lbl = tk.Label(frm, textvariable=status_var, anchor="w", font=("Segoe UI", 11, "bold"),
                          bg="#e8e8e8", padx=8, pady=6, wraplength=660, justify="left")
    status_lbl.grid(row=7, column=0, columnspan=3, sticky="ew")

    log_box = scrolledtext.ScrolledText(frm, height=12, state="disabled", font=("Consolas", 9))
    log_box.grid(row=8, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    frm.rowconfigure(8, weight=1)

    STATUS_COLORS = {"idle": "#e8e8e8", "ok": "#d4f5d4", "warn": "#fff3c4", "err": "#ffd6d6"}

    def drain_queue():
        try:
            while True:
                kind, payload = log_q.get_nowait()
                if kind == "log":
                    log_box.configure(state="normal")
                    log_box.insert("end", f"[{datetime.now().strftime('%H:%M:%S')}] {payload}\n")
                    log_box.see("end")
                    log_box.configure(state="disabled")
                elif kind == "status":
                    msg, sk = payload
                    status_var.set(msg)
                    status_lbl.configure(bg=STATUS_COLORS.get(sk, "#e8e8e8"))
                elif kind == "ask_login_done":
                    messagebox.showinfo(APP_NAME, "Log in to Neokyo in the browser window.\n\n"
                                        "Click OK here AFTER you are logged in.")
                    state["login_done_event"].set()
                elif kind == "login_done_ui":
                    login_btn.configure(state="normal")
        except queue.Empty:
            pass
        root.after(200, drain_queue)

    # ---- settings persistence ---------------------------------------------
    def load_settings():
        try:
            d = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            url_var.set(d.get("url", ""))
            max_var.set(d.get("max", ""))
            mode_var.set(d.get("mode", "snipe"))
            lead_var.set(str(d.get("lead_min", 10)))
            dry_var.set(bool(d.get("dry_run", True)))
        except Exception:
            pass

    def save_settings():
        try:
            SETTINGS_FILE.write_text(json.dumps({
                "url": url_var.get(), "max": max_var.get(), "mode": mode_var.get(),
                "lead_min": lead_var.get(), "dry_run": dry_var.get()}), encoding="utf-8")
        except Exception:
            pass

    # ---- login flow ---------------------------------------------------------
    def do_login():
        # Allowed while watching: BROWSER_LOCK serializes browser use, and the
        # snipe pre-flight explicitly tells the user to log in mid-watch.
        if state["login_busy"]:
            log("The login window is already open.")
            return
        state["login_busy"] = True
        login_btn.configure(state="disabled")
        aid_snapshot = extract_auction_id(url_var.get()) or ""   # read tk var on GUI thread
        login_done = threading.Event()
        state["login_done_event"] = login_done

        def worker():
            try:
                with BROWSER_LOCK, NeokyoBrowser(log) as nb:
                    nb.open_login_page()
                    log("A browser window is open. Log in to Neokyo there "
                        "(tick 'Remember me' if offered).")
                    log_q.put(("ask_login_done", None))
                    while not login_done.wait(0.5):
                        pass
                    if aid_snapshot:
                        chk = nb.check_login(aid_snapshot)
                        log("Login check: " + ("logged in and the auction page loads — all good. ✓"
                                               if chk == "ok" else f"problem: {chk}"))
                    else:
                        log("Login window closed. (Paste an auction link to let me verify the login.)")
            except Exception:
                log("Login step failed:\n" + traceback.format_exc())
            finally:
                state["login_busy"] = False
                log_q.put(("login_done_ui", None))

        threading.Thread(target=worker, daemon=True).start()

    # ---- start/stop ---------------------------------------------------------
    def do_start():
        if state["watcher"]:
            return
        aid = extract_auction_id(url_var.get())
        if not aid:
            messagebox.showerror(APP_NAME, "That doesn't look like a Neokyo or Yahoo auction link.\n"
                                 "Paste the full address of the item page.")
            return
        ceiling = parse_ceiling(max_var.get())
        if ceiling is None:
            messagebox.showerror(APP_NAME, "Enter your maximum as a whole number of yen, e.g. 15000.\n"
                                 "(No decimals — yen has no cents.)")
            return
        max_var.set(str(ceiling))  # echo back exactly what will be enforced
        try:
            lead_min = max(1, int(lead_var.get()))
        except ValueError:
            lead_min = 10
        if not dry_var.get():
            if not messagebox.askyesno(APP_NAME, f"PipperBot may spend up to {fmt_yen(ceiling)} "
                                       "(plus Neokyo fees/shipping) on this auction.\n\nBids cannot be "
                                       "cancelled. Is that OK?"):
                return
        save_settings()
        cfg = {"auction_id": aid, "max_bid": ceiling, "mode": mode_var.get(),
               "lead_s": lead_min * 60, "dry_run": dry_var.get()}
        log(f"Watching auction {aid} • maximum {fmt_yen(ceiling)} • mode: {cfg['mode']}"
            + (f" ({lead_min} min before end)" if cfg["mode"] == "snipe" else "")
            + (" • TEST MODE (no real bids)" if cfg["dry_run"] else ""))
        w = Watcher(cfg, log, set_status, alarm)
        state["watcher"] = w
        w.start()
        start_btn.configure(state="disabled")
        stop_btn.configure(state="normal")

        def poll_alive():
            if state["watcher"] and not state["watcher"].is_alive():
                state["watcher"] = None
                start_btn.configure(state="normal")
                stop_btn.configure(state="disabled")
            if state["watcher"]:
                root.after(1000, poll_alive)
        root.after(1000, poll_alive)

    def do_stop():
        if state["watcher"]:
            state["watcher"].stop()
            log("Stopping... (a bid already being submitted can't be recalled)")

    def on_close():
        if state["watcher"] and not messagebox.askyesno(
                APP_NAME, "PipperBot is still watching the auction.\nClose anyway?"):
            return
        if state["watcher"]:
            state["watcher"].stop()
        root.destroy()

    login_btn.configure(command=do_login)
    start_btn.configure(command=do_start)
    stop_btn.configure(command=do_stop)
    root.protocol("WM_DELETE_WINDOW", on_close)

    load_settings()
    log("Welcome! Steps: 1) click 'Log in to Neokyo' once  2) paste the auction link, "
        "set your maximum  3) Start watching. Leave Test mode ON for your first run.")
    log("Make sure your Neokyo auction deposit covers your maximum, or bids will be refused.")
    drain_queue()
    root.mainloop()


# ===========================================================================
# Self-check & dev helpers
# ===========================================================================

_FIXTURE = """
<html><head><title>Test item - Yahoo!</title></head><body>
<script>var pageData = {"productID":"x123","price":"10,500","endtime":"2026-07-26 22:45:27",
"bids":"8","isClosed":"0","navigation":{"isForeign":1}};</script>
<script id="__NEXT_DATA__" type="application/json">{"props":{"x":{"endTime":"2026-07-26T22:45:27+09:00","isAutomaticExtension":true}}}</script>
</body></html>
"""


def selfcheck():
    assert increment(500) == 10 and increment(1_000) == 100 and increment(4_999) == 100
    assert increment(5_000) == 250 and increment(10_000) == 500 and increment(50_000) == 1_000

    assert min_allowed_bid(3_000, 0) == 3_000
    assert min_allowed_bid(3_000, 5) == 3_100

    assert next_bid(9_900, None, 10_000) is None           # would exceed ceiling
    assert next_bid(9_700, None, 10_000) == 9_950
    assert next_bid(5_000, 8_000, 10_000) is None          # winning: hold
    assert next_bid(8_500, 8_000, 10_000) == 8_750         # outbid
    assert next_bid(8_000, 8_000, 10_000) == 8_250         # ambiguous tie
    assert next_bid(3_000, None, 10_000) == 3_100          # first bid, has bidders
    assert next_bid(10_000, None, 10_000, bids=0) == 10_000  # 0-bid start at ceiling
    assert next_bid(10_000, None, 10_000, bids=3) is None    # with bidders: needs +500
    assert next_bid(10_000, None, 9_999, bids=0) is None     # ceiling below start price

    # ceiling parser: never launder decimals into 100x
    assert parse_ceiling("15000") == 15_000
    assert parse_ceiling(" ¥15,000 ") == 15_000
    assert parse_ceiling("15000.00") is None
    assert parse_ceiling("15,000.50") is None
    assert parse_ceiling("0") is None
    assert parse_ceiling("abc") is None

    assert extract_auction_id("https://auctions.yahoo.co.jp/jp/auction/l1238188060") == "l1238188060"
    assert extract_auction_id("https://neokyo.com/en/product/yahoo/b123456789?x=1") == "b123456789"
    assert extract_auction_id("https://neokyo.com/fr/product/yahoo/1234567890") == "1234567890"
    assert extract_auction_id("l1238188060") == "l1238188060"
    assert extract_auction_id("hello") is None

    st = parse_auction_html(_FIXTURE)
    assert st["price"] == 10_500 and st["bids"] == 8 and st["closed"] is False
    assert st["end_jst"] == datetime(2026, 7, 26, 22, 45, 27, tzinfo=JST)
    assert st["extension"] is True and "Test item" in st["title"]
    # degraded page: pageData missing entirely -> NEXT_DATA fallback still works
    st2 = parse_auction_html(_FIXTURE.replace("var pageData", "var nothing"))
    assert st2["end_jst"] == datetime(2026, 7, 26, 22, 45, 27, tzinfo=JST)

    # confirm-button pattern must never re-match a bid button (double-bid guard)
    assert not CONFIRM_RE.search("Place a bid")
    assert not CONFIRM_RE.search("Bid now")
    assert CONFIRM_RE.search("Confirm")
    # deposit pattern must not fire on routine page furniture
    assert not DEPOSIT_RE.search("Auction deposit — Top-up history — deposit page")

    assert poll_seconds(None) == 60 and poll_seconds(3_000) == 60
    assert poll_seconds(300) == 15 and poll_seconds(60) == 5
    assert fmt_remaining(90_061) == "1d 1h 1m" and fmt_remaining(-5) == "ended"
    return "selfcheck OK"


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "selfcheck":
        msg = selfcheck()
        print(msg)
        (APP_DIR / "selfcheck_result.txt").write_text(msg, encoding="utf-8")
    elif arg == "fetchtest":
        st = fetch_auction_state(sys.argv[2])
        print(json.dumps({**st, "end_jst": str(st["end_jst"])}, indent=2, ensure_ascii=False))
    elif arg == "browsertest":
        out = []
        try:
            with NeokyoBrowser(out.append) as nb:
                chk = nb.check_login(sys.argv[2] if len(sys.argv) > 2 else "l1238188060")
            out.append(f"browsertest result: {chk}")
        except Exception:
            out.append("browsertest FAILED:\n" + traceback.format_exc())
        (APP_DIR / "browsertest_result.txt").write_text("\n".join(out), encoding="utf-8")
        print("\n".join(out))
    else:
        run_gui()


if __name__ == "__main__":
    main()
