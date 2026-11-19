"""DLS Mein Essen Bridge - runs a real headless browser logged into the
DLS "Mein Essen" portal and exposes its authenticated WAMP session as a
small local HTTP API.

Why this exists: the portal's WAMP-CRA login (PBKDF2 + HMAC-SHA256 over a
server-issued challenge) couldn't be reproduced from a hand-written Python
client despite having a real, known-good challenge/signature pair to check
against - something in the exact byte-level derivation still doesn't
match. Rather than keep guessing against a real account, a real browser
does the login (it's provably correct - it's the actual app), and this
add-on just rides along on that already-authenticated WebSocket to make
its own additional WAMP calls (see wamp_hook.js) - no server-side attempt
counter to worry about, no more guessing.

This is deliberately a pure, read-only crawler, not a general-purpose
scraper or a controller: it only ever proxies one WAMP procedure
(get.caller.food.plan) - there's no write path here at all. An earlier
version also proxied add.caller.order.to.cart/remove.caller.cart.entry to
let the integration change the child's actual meal selection, but all that
was ever really needed was one yes/no answer per day ("is she registered
for lunch"), so the write path (and the real-world risk of a bug placing
a wrong order against a real child's account) was dropped entirely.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from playwright.async_api import async_playwright, Browser, BrowserContext, Page
import uvicorn

LOGIN_URL = "https://www.dls-gmbh.biz/mein-essen/#/login"
WAMP_HOOK_JS = (Path(__file__).parent / "wamp_hook.js").read_text()
DEBUG_SCREENSHOT_PATH = "/config/dls_login_debug.png"
OPTIONS_PATH = "/data/options.json"

# The login flow's coordinate fallback is calibrated against this size.
LOGIN_VIEWPORT = {"width": 1280, "height": 900}
# Once logged in, nobody looks at the page any more - only the WAMP
# WebSocket underneath matters. But the Flutter app keeps painting its
# (full-size) canvas through Chromium's software GPU, measured at ~90% of
# a CPU core around the clock (the login page alone idles at ~1%). A tiny
# viewport shrinks that paint work to almost nothing without touching the
# JS/WebSocket side. login() restores LOGIN_VIEWPORT before every attempt.
IDLE_VIEWPORT = {"width": 64, "height": 64}

# The tiny viewport alone is no longer enough: measured on 13.11.2026, the
# gpu-process sat at 80-100% of a core again, because the Flutter app keeps
# requesting a new frame via requestAnimationFrame around the clock. After
# login, rAF is replaced by a version that hands each callback to the real
# rAF only after ~5 s, i.e. ~0.2 frames per second. This cannot touch the
# WAMP traffic: the app's WAMP client runs on WebSocket message events and
# Dart futures (microtasks), and wamp_hook.js only uses a WebSocket
# listener, ws.send() and setInterval polling in __wampCall - none of that
# goes through rAF. The original is kept in window.__origRAF (saved only
# once) and put back before every login attempt (RESTORE_RAF_JS), because
# the login needs normal rendering for its clicks and form fields.
IDLE_FRAME_DELAY_MS = 5000
THROTTLE_RAF_JS = """(delay) => {
  if (!window.__origRAF) {
    window.__origRAF = window.requestAnimationFrame;
    window.__origCAF = window.cancelAnimationFrame;
  }
  const raf = window.__origRAF;
  const caf = window.__origCAF;
  const pending = new Map();
  let nextId = 1;
  window.requestAnimationFrame = function (cb) {
    const id = nextId++;
    const entry = {};
    entry.timer = setTimeout(function () {
      entry.timer = null;
      entry.raf = raf.call(window, function (ts) {
        pending.delete(id);
        cb(ts);
      });
    }, delay);
    pending.set(id, entry);
    return id;
  };
  window.cancelAnimationFrame = function (id) {
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    if (entry.timer !== null) clearTimeout(entry.timer);
    if (entry.raf !== undefined) caf.call(window, entry.raf);
  };
}"""
RESTORE_RAF_JS = """() => {
  if (window.__origRAF) {
    window.requestAnimationFrame = window.__origRAF;
    window.cancelAnimationFrame = window.__origCAF;
  }
}"""

# Wait 1, 2, 4, 8, 16, then 30 minutes between failed login attempts.
LOGIN_BACKOFF_BASE_S = 60
LOGIN_BACKOFF_MAX_S = 30 * 60

# Requests from these addresses only: HA Core (the integration) and the
# Supervisor. The API has no authentication of its own, so every other
# add-on on the hassio network could otherwise read the meal plan of the
# logged-in account.
ALLOWED_PEERS = {"172.30.32.1", "172.30.32.2", "127.0.0.1"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
_LOGGER = logging.getLogger("dls_bridge")


def load_options() -> dict[str, str]:
    with open(OPTIONS_PATH) as f:
        return json.load(f)


class Bridge:
    """Owns the single persistent browser/page and the login lifecycle."""

    def __init__(self, customer_number: str, password: str) -> None:
        self.customer_number = customer_number
        self.password = password
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.page: Page | None = None
        self._lock = asyncio.Lock()
        self.ready = False
        # Backoff after failed logins: retrying every minute with wrong or
        # temporarily rejected credentials risks locking the DLS account.
        self._failures = 0
        self._next_attempt = 0.0

    async def start(self) -> None:
        self._playwright = await async_playwright().start()
        await self._open_browser()
        asyncio.create_task(self._watchdog())

    async def _open_browser(self) -> None:
        self._browser = await self._playwright.chromium.launch(headless=True)
        self._context = await self._browser.new_context(
            viewport=LOGIN_VIEWPORT,
            locale="de-DE",
            extra_http_headers={"Accept-Language": "de-DE,de;q=0.9"},
        )
        self.page = await self._context.new_page()
        await self.page.add_init_script(WAMP_HOOK_JS)

    async def _restart_browser(self) -> None:
        """A crashed renderer or browser ("Target closed") leaves self.page
        unusable for good - every evaluate() and every login() on it throws
        again. Throw the whole browser away and start a fresh one."""
        async with self._lock:
            self.ready = False
            self.page = None
            try:
                if self._browser is not None:
                    await self._browser.close()
            except Exception:
                _LOGGER.debug("Closing the old browser failed", exc_info=True)
            self._browser = None
            self._context = None
            await self._open_browser()
        _LOGGER.warning("Browser restarted after the page stopped responding")

    async def _watchdog(self) -> None:
        """Keeps us logged in - checks the WS session periodically and
        re-logs-in if it ever drops (network hiccup, server-side session
        timeout, portal restart, ...)."""
        while True:
            try:
                if self.page is None:
                    await asyncio.sleep(10)
                    continue
                if self._lock.locked():
                    # A login (e.g. the initial one from on_startup) is in
                    # progress - don't queue a second full login behind it.
                    await asyncio.sleep(30)
                    continue
                try:
                    ready = await self.page.evaluate("() => window.__wampReady === true")
                except Exception:
                    # The page itself is dead, not just the session.
                    self.ready = False
                    _LOGGER.exception("Page does not respond, restarting the browser")
                    await self._restart_browser()
                    ready = False
                # Report the real state: a dropped session must turn
                # /health and call() to "not logged in" (503), not keep
                # claiming ready until the re-login finishes.
                self.ready = ready
                if not ready:
                    wait = self._next_attempt - time.monotonic()
                    if wait > 0:
                        _LOGGER.debug("Login backoff, next attempt in %.0f s", wait)
                    else:
                        _LOGGER.warning("WAMP session not ready, (re)logging in")
                        await self.login()
            except Exception:
                _LOGGER.exception("Watchdog iteration failed")
            await asyncio.sleep(30)

    def _note_login(self, ok: bool) -> None:
        if ok:
            if self._failures:
                _LOGGER.info("Login works again after %d failed attempt(s)", self._failures)
            self._failures = 0
            self._next_attempt = 0.0
            return
        self._failures += 1
        delay = min(LOGIN_BACKOFF_BASE_S * 2 ** (self._failures - 1), LOGIN_BACKOFF_MAX_S)
        self._next_attempt = time.monotonic() + delay
        _LOGGER.warning(
            "Login failed (%d in a row) - next attempt in %d min", self._failures, delay // 60
        )

    async def login(self) -> bool:
        try:
            ok = await self._login_once()
        except Exception:
            self._note_login(False)
            raise
        self._note_login(ok)
        return ok

    async def _login_once(self) -> bool:
        async with self._lock:
            page = self.page
            assert page is not None

            # Someone else may have logged in while we waited for the lock.
            try:
                if await page.evaluate("() => window.__wampReady === true"):
                    self.ready = True
                    return True
            except Exception:
                pass
            self.ready = False

            # Confirmed live: after one login attempt, the app remembers
            # the customer number as a "saved profile" (persisted in
            # localStorage) and the "Benutzer hinzufügen" flow starts
            # showing a DIFFERENT dialog on subsequent visits - which
            # silently broke this whole flow on retries (a fresh browser
            # context, e.g. after a container restart, always worked on
            # the first try; a reused one that had seen a saved profile
            # before did not, even with byte-verified-correct field
            # content). Clearing storage before every attempt keeps every
            # retry on the one flow this is actually built for.
            await page.set_viewport_size(LOGIN_VIEWPORT)
            try:
                await page.evaluate(RESTORE_RAF_JS)
            except Exception:
                _LOGGER.exception("Could not restore requestAnimationFrame before login")
            await self._context.clear_cookies()
            _LOGGER.info("Navigating to login page")
            await page.goto(LOGIN_URL, wait_until="networkidle")
            try:
                await page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
                await page.reload(wait_until="networkidle")
            except Exception:
                _LOGGER.exception("Could not clear local/session storage before login")
            # Flutter engine boot (CanvasKit/Skwasm download+init) takes a
            # few seconds even on a fast connection - no reliable DOM event
            # to wait on, so just give it a generous head start.
            await page.wait_for_timeout(4000)

            filled = await self._fill_login_form(page)
            if not filled:
                await self._save_debug_screenshot(page, "form-fill-failed")
                return False

            for _ in range(20):
                ready = await page.evaluate("() => window.__wampReady === true")
                if ready:
                    _LOGGER.info("Login successful (WAMP WELCOME received)")
                    self.ready = True
                    try:
                        await page.set_viewport_size(IDLE_VIEWPORT)
                    except Exception:
                        _LOGGER.exception("Could not shrink viewport after login")
                    try:
                        await page.evaluate(THROTTLE_RAF_JS, IDLE_FRAME_DELAY_MS)
                    except Exception:
                        _LOGGER.exception("Could not throttle requestAnimationFrame after login")
                    return True
                error = await page.evaluate("() => window.__wampLastError")
                if error:
                    _LOGGER.error("WAMP login aborted: %s", error)
                    await self._save_debug_screenshot(page, "wamp-abort")
                    return False
                await page.wait_for_timeout(1000)

            _LOGGER.error("Login timed out waiting for WAMP WELCOME")
            await self._save_debug_screenshot(page, "login-timeout")
            return False

    async def _fill_login_form(self, page: Page) -> bool:
        """Navigating straight to #/login lands on a "Profiles" screen
        with a sidebar, not a login form directly - there's a "Login" nav
        item (or an "Add user" tile, description: "Use your customer
        number and password") that actually gets to the two-field form.
        Bilingual matching throughout since the app renders in whatever
        the browser context's locale/Accept-Language implies (we set
        de-DE in start(), but matching both is cheap insurance against
        the app not honoring it for some reason - it clearly didn't
        before that was added, see the first debug screenshot).

        Two strategies, in order:

        1. Accessibility/semantic selectors - Flutter web exposes a
           semantics tree for screen readers that Playwright's role-based
           selectors can often find, and layout changes don't break it.
        2. Coordinate-based click+type fallback - Flutter's CanvasKit
           renderer draws to a <canvas>, so there usually isn't a normal
           DOM <input> to target; this WILL need tuning against the real
           page (see README's "first boot" note) since exact coordinates
           depend on the actual rendered layout.
        """
        # Sidebar "Login" nav item - just gets to a "Profiles" screen, not
        # a form (see below), but does need clicking first.
        await self._click_text_or_coords(page, r"^(Login|Anmelden)$", (100, 114), "Login nav item")
        await self._debug_screenshot(page, "step1_after_login_click")

        # A "Wichtige Service-Information" maintenance-notice modal can
        # cover the whole screen (confirmed via debug screenshot - the
        # 'Benutzer hinzufügen' click below was silently swallowed by it).
        # Harmless to attempt even when there's nothing to dismiss - the
        # coordinate fallback just taps empty background in that case.
        await self._click_text_or_coords(page, r"^OK$", (848, 583), "maintenance notice dismiss")
        await self._debug_screenshot(page, "step1b_after_dismiss")

        # The "Profiles" screen's "Benutzer hinzufügen"/"Add user" tile
        # ("Login mit Kundennummer und Passwort") is what actually gets to
        # the two-field form - confirmed via a debug screenshot, this
        # portal's login is a two-step navigation, not a direct form.
        await self._click_text_or_coords(
            page,
            r"Benutzer hinzuf.gen|Add user",
            (740, 756),
            "'Benutzer hinzufügen' tile",
        )
        await self._debug_screenshot(page, "step2_after_adduser_click")

        # Always capture what the form actually looks like right before
        # attempting to fill it in - purely for calibrating the
        # coordinate fallback below across iterations, regardless of
        # whether this attempt ultimately succeeds.
        await self._debug_screenshot(page, "form_debug")

        # Set once the semantic path has put anything into the form. From
        # then on the coordinate fallback must not run: it would type into
        # fields that are already filled (a click does not clear them) and
        # send a garbled login to the real account.
        form_touched = False
        try:
            # Confirmed via debug screenshots: this IS one combined
            # "Benutzer hinzufügen" dialog (Kundennummer + Passwort/Pin +
            # LOGIN button), not a two-step wizard - both fields showed
            # correctly filled, yet the real portal still aborted with
            # "Authentication Failed". Switched keystroke-by-keystroke
            # .type() to .fill() - sets the value directly instead of
            # simulating individual keystrokes, ruling out any per-
            # character timing/event race as the cause.
            #
            # Back to typing since 09.11.2026: the portal's Flutter app no
            # longer takes a value that .fill() writes straight into the
            # DOM input. input_value() still read back the full password,
            # but Flutter's own text state stayed empty, so LOGIN only
            # showed "Bitte geben Sie ein Passwort / Pin ... ein" and the
            # WAMP session never started. Real key events go through
            # Flutter's text-editing path (see _type_into).
            number_field = page.get_by_role(
                "textbox", name=re.compile("Kundennummer|Customer number", re.I)
            )
            await self._type_into(page, number_field, self.customer_number)
            form_touched = True
            await self._debug_screenshot(page, "step3_after_number_typed")
            entered_number = await number_field.input_value()
            _LOGGER.info(
                "Kundennummer field now reads %r (expected %r, match=%s)",
                entered_number,
                self.customer_number,
                entered_number == self.customer_number,
            )

            # get_by_role("textbox", name=~"Passwort") resolves to
            # *something* fillable without erroring but leaves the field
            # empty - almost certainly a decoy, e.g. the "Passwort merken
            # (bis Logout)" checkbox's label rather than the actual
            # input. Tabbing from the number field turned out flaky too
            # (focus sometimes lands on <flutter-view> itself, not an
            # input - a timing thing). Positional selection instead: the
            # second textbox-role element on the page, confirmed via the
            # debug screenshots this dialog's only two textboxes are
            # Kundennummer (first) and Passwort/Pin (second), in that
            # order - deterministic regardless of focus timing.
            # Since 19.11.2026 the second textbox in DOM order is no longer
            # the password input: the password ended up in the Kundennummer
            # field (Ctrl+A replaced the number), the real password field
            # stayed empty, and the read-back below still said "match"
            # because it read the same locator it had just typed into.
            # Prefer the real <input type=password>, never accept the
            # number field itself, and check the number afterwards.
            password_field = await self._find_password_field(page, number_field)
            await self._type_into(page, password_field, self.password)
            number_after = await number_field.input_value()
            if number_after != self.customer_number:
                # The password went into the Kundennummer field (or
                # overwrote it). Never send that login: it would put the
                # password on screen and into the account's failed logins.
                _LOGGER.error(
                    "Kundennummer field changed while typing the password "
                    "(length now %d, expected %d) - aborting this attempt",
                    len(number_after),
                    len(self.customer_number),
                )
                # Clear the field again so no screenshot shows the password.
                await self._type_into(page, number_field, self.customer_number)
                raise RuntimeError("Password landed in the Kundennummer field")
            entered_password = await password_field.input_value()
            if entered_password != self.password:
                _LOGGER.warning(
                    "Positional password fill left wrong content (len %d, expected %d) - "
                    "trying Tab-from-number-field instead",
                    len(entered_password),
                    len(self.password),
                )
                await page.keyboard.press("Tab")
                password_field = page.locator(":focus")
                await self._type_into(page, password_field, self.password)
                entered_password = await password_field.input_value()
            await self._debug_screenshot(page, "step4_after_password_typed")
            _LOGGER.info(
                "Passwort field now has length %d (expected %d, match=%s)",
                len(entered_password),
                len(self.password),
                entered_password == self.password,
            )
            if entered_password != self.password:
                # Don't click LOGIN with a known-wrong password - that's
                # a real failed attempt against the real account for
                # nothing. Let this whole block fail so the coordinate
                # fallback (or the next retry cycle) takes over instead.
                raise RuntimeError("Could not get the password into the Passwort field")

            login_button = page.get_by_role(
                "button", name=re.compile("Anmelden|Einloggen|Login|Log ?in|Sign ?in", re.I)
            )
            await login_button.click(timeout=5000)
            _LOGGER.info("Filled login form via semantic selectors")
            return True
        except Exception as err:
            if form_touched:
                _LOGGER.warning(
                    "Semantic selectors failed after filling the form (%s) - not "
                    "trying the coordinate fallback, the next cycle retries",
                    err,
                )
                return False
            _LOGGER.warning("Semantic selectors failed (%s), trying coordinate fallback", err)

        try:
            # Calibrated against the real "Benutzer hinzufügen" dialog on
            # a 1280x900 viewport (see debug screenshots) - Kundennummer,
            # then Passwort/Pin directly below it, then the LOGIN button.
            # Select-all before typing, so leftovers in a field are replaced
            # instead of appended to.
            await page.mouse.click(628, 401)
            await page.keyboard.press("Control+A")
            await page.keyboard.type(self.customer_number, delay=30)
            await page.mouse.click(628, 441)
            await page.keyboard.press("Control+A")
            await page.keyboard.type(self.password, delay=30)
            await page.mouse.click(828, 569)
            _LOGGER.info("Filled login form via coordinate fallback")
            return True
        except Exception:
            _LOGGER.exception("Coordinate fallback also failed")
            return False

    @staticmethod
    async def _find_password_field(page: Page, number_field):
        """Locate the Passwort/Pin input, never the Kundennummer input.

        Order: a visible <input type=password>, then any visible textbox
        that is not the number field. Raises if nothing distinct is found,
        so LOGIN is never clicked with the password in the wrong field."""
        number_handle = await number_field.element_handle()
        candidates = [page.locator("input[type=password]"), page.get_by_role("textbox")]
        for group in candidates:
            for i in range(await group.count()):
                field = group.nth(i)
                try:
                    if not await field.is_visible():
                        continue
                    handle = await field.element_handle()
                    same = await page.evaluate("([a, b]) => a === b", [handle, number_handle])
                except Exception:
                    continue
                if not same:
                    # Return the element itself, not group.nth(i): Flutter
                    # re-creates its hidden inputs while typing, so the
                    # positional locator no longer resolves afterwards
                    # (input_value() then timed out after 30 s, 19.11.2026).
                    return handle
        raise RuntimeError("No password field distinct from the Kundennummer field")

    @staticmethod
    async def _type_into(page: Page, field, text: str) -> None:
        """Click the field, give Flutter a moment to attach its editing
        state to it, select whatever is in it (so a retry replaces instead
        of appending) and type the text as real key events."""
        await field.click()
        await page.wait_for_timeout(800)
        await page.keyboard.press("Control+A")
        await page.keyboard.type(text, delay=40)
        await page.wait_for_timeout(500)

    async def _click_text_or_coords(
        self, page: Page, pattern: str, coords: tuple[int, int], description: str
    ) -> None:
        """Try to click something by its (semantic) text first, fall back
        to a raw coordinate click - Flutter's CanvasKit renderer draws to
        a <canvas>, so there's usually no real text node for
        get_by_text/get_by_role to find, but it's cheap insurance in case
        a given screen genuinely does expose one."""
        try:
            await page.get_by_text(re.compile(pattern, re.I)).first.click(timeout=5000)
            _LOGGER.info("Clicked %s via text selector", description)
        except Exception as err:
            _LOGGER.info("Text selector for %s failed (%s), using coordinates", description, err)
            try:
                await page.mouse.click(*coords)
                _LOGGER.info("Clicked %s via coordinates %s", description, coords)
            except Exception:
                _LOGGER.exception("Coordinate click for %s also failed", description)
        await page.wait_for_timeout(2500)

    async def _debug_screenshot(self, page: Page, tag: str) -> None:
        try:
            os.makedirs("/config", exist_ok=True)
            await page.screenshot(path=f"/config/dls_{tag}.png")
        except Exception:
            _LOGGER.exception("Could not save debug screenshot (%s)", tag)

    async def _save_debug_screenshot(self, page: Page, reason: str) -> None:
        try:
            os.makedirs("/config", exist_ok=True)
            await page.screenshot(path=DEBUG_SCREENSHOT_PATH)
            _LOGGER.error(
                "Saved debug screenshot to %s (reason: %s) - check it via the "
                "add-on's config folder (Samba/File editor) to see what the "
                "login page actually looked like",
                DEBUG_SCREENSHOT_PATH,
                reason,
            )
        except Exception:
            _LOGGER.exception("Could not save debug screenshot")

    async def call(self, procedure: str, args: list | None = None, kwargs: dict | None = None) -> Any:
        if not self.ready or self.page is None:
            raise HTTPException(status_code=503, detail="Not logged in yet")
        try:
            result = await self.page.evaluate(
                "([proc, args, kwargs]) => window.__wampCall(proc, args, kwargs)",
                [procedure, args or [], kwargs or {}],
            )
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"WAMP call failed: {err}") from err
        # result is the raw WAMP RESULT message: [50, reqId, details, args, kwargs]
        if len(result) >= 4 and result[3]:
            return result[3]
        if len(result) >= 5 and result[4]:
            return result[4]
        return None


bridge: Bridge | None = None
app = FastAPI(title="DLS Mein Essen Bridge")


@app.middleware("http")
async def peer_filter(request: Request, call_next):
    peer = request.client.host if request.client else ""
    if peer not in ALLOWED_PEERS:
        _LOGGER.warning("Rejected %s %s from %s", request.method, request.url.path, peer)
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    return await call_next(request)


@app.on_event("startup")
async def on_startup() -> None:
    global bridge
    options = load_options()
    level = str(options.get("log_level", "info")).upper()
    logging.getLogger().setLevel(getattr(logging, level, logging.INFO))
    bridge = Bridge(options["customer_number"], options["password"])
    await bridge.start()
    try:
        await bridge.login()
    except Exception:
        # A transient failure here (seen once: net::ERR_NETWORK_CHANGED
        # right after container start) must not crash FastAPI's startup
        # and take the whole add-on down - the watchdog (already running,
        # started inside bridge.start()) will retry on its own cycle.
        _LOGGER.exception("Initial login attempt failed - the watchdog will retry")


@app.get("/health")
async def health() -> dict:
    return {"ready": bool(bridge and bridge.ready)}


@app.get("/food_plan")
async def food_plan(monday: str) -> Any:
    """monday: ISO date (YYYY-MM-DD) of the Monday starting the week."""
    assert bridge is not None
    return await bridge.call("biz.dls.get.caller.food.plan", kwargs={"monday": monday})


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8099)
