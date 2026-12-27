"""
Shared Playwright plumbing for the browser-driven bots.

Why a real browser at all?
--------------------------
The httpx bots in ../attacks and ../xc send raw HTTP. A WAF or a bot signature
catches those on the User-Agent and the absence of a browser fingerprint alone —
which makes for an unconvincing Bot Defense demo, because "you blocked
python-httpx" is not the question a customer is asking. The question is: can you
tell a *real browser being driven by a script* apart from a real person?

These bots drive the actual NimbusBank React UI in Chromium. F5 XC Bot Defense
works by injecting JavaScript that collects client-side signals (how the page is
rendered, input timing, automation markers like `navigator.webdriver`, headless
giveaways) and scoring them. A real browser executes that JS — so it is exactly
the client Bot Defense is built to profile, and the right thing to point at a
protected endpoint.

Three launch profiles, selectable with --profile, let you tell the story:

  honest   (default) Chromium as Playwright ships it: automation flags on,
                     navigator.webdriver = true, a HeadlessChrome UA. The
                     "obvious automation" baseline.
  stealth            A naive evasion attempt: a real Chrome UA, webdriver
                     masked, the headless tell softened. The point is NOT to
                     actually beat XC — it is to show that shallow evasion does
                     not, because XC scores many signals, not just one.
  human              Slowed down with think-time and realistic typing, one
                     session at a time. Use it to calibrate your policy's
                     false-positive rate: this should stay allowed.

This is lab tooling. Point it at nothing you do not own, and do not read
--profile stealth as an evasion toolkit: it is deliberately shallow.
"""

from __future__ import annotations

import os
import random
import sys

# Reuse the toolkit's shared config (seeded creds, BASE_URL) that the httpx bots
# use, so one NIMBUS_URL drives both families.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import BASE_URL, SEEDED_USERS  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - guidance path
    sys.stderr.write(
        "Playwright is not installed. The browser bots need it (the httpx bots do not):\n"
        "    pip install -r browser/requirements-browser.txt\n"
        "    playwright install chromium\n"
        "See browser/README.md.\n"
    )
    raise SystemExit(2)


# A current, real desktop Chrome UA for the stealth profile. Kept in step with
# the installed Chromium major where possible; a mismatch is itself a signal.
REAL_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROFILES = ("honest", "stealth", "human")


def _executable_path() -> str | None:
    """Honour an explicit browser path, else let Playwright find its own.

    In the Claude/CI sandbox the browser is pre-installed outside Playwright's
    default location; set PLAYWRIGHT_CHROMIUM_PATH there. In a normal lab,
    `playwright install chromium` puts it where Playwright looks, so this
    returns None and Playwright resolves it.
    """
    return os.environ.get("PLAYWRIGHT_CHROMIUM_PATH") or None


def launch(playwright, profile: str, headed: bool = False):
    """Launch a browser configured for the chosen profile."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; choose from {PROFILES}")

    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    if profile == "stealth":
        # A naive "look less like automation" set. Shallow on purpose.
        args += ["--disable-blink-features=AutomationControlled"]

    return playwright.chromium.launch(
        headless=not headed,
        executable_path=_executable_path(),
        args=args,
    )


def new_context(browser, profile: str):
    """A browser context tuned per profile."""
    kwargs: dict = {"viewport": {"width": 1366, "height": 850}, "locale": "en-US"}
    if profile == "stealth":
        kwargs["user_agent"] = os.environ.get("NIMBUS_STEALTH_UA", REAL_CHROME_UA)

    context = browser.new_context(**kwargs)

    if profile == "stealth":
        # Mask the two cheapest automation tells before any page script runs.
        # Deliberately minimal — real fingerprinting inspects far more, which is
        # the lesson this profile is meant to teach.
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            "window.chrome = window.chrome || { runtime: {} };"
        )
    return context


def human_pause(profile: str, lo: float = 0.4, hi: float = 1.3) -> None:
    """Think-time between actions — only in the human profile; bots move fast."""
    if profile == "human":
        import time

        time.sleep(random.uniform(lo, hi))


def type_like(page, selector: str, text: str, profile: str) -> None:
    """Fill a field. The human profile types key-by-key (input timing is one of
    the signals Bot Defense scores); the bot profiles set the value in one shot."""
    if profile == "human":
        page.click(selector)
        page.type(selector, text, delay=random.uniform(60, 140))
    else:
        page.fill(selector, text)


def login_via_ui(page, email: str, password: str, profile: str, timeout_ms: int = 15000) -> bool:
    """Drive the real NimbusBank login form to completion.

    Mirrors frontend/src/pages/Login.jsx: email + password -> submit -> the
    weak-OTP step (the lab prefills the 4-digit code into #otp, so we read
    whatever value the app put there) -> submit -> redirect to /dashboard.

    Returns True once the access token lands in localStorage. Returns False on a
    visible credential error (used by the credential-stuffing bot to tell a bad
    guess from a good one). Raises on anything unexpected.
    """
    page.goto(f"{BASE_URL}/login", wait_until="domcontentloaded", timeout=timeout_ms)
    page.wait_for_selector("#email", timeout=timeout_ms)

    type_like(page, "#email", email, profile)
    type_like(page, "#password", password, profile)
    human_pause(profile)
    page.click("button.primary[type=submit]")

    # Either the OTP step appears (good credentials) or an error banner does.
    try:
        page.wait_for_selector("#otp, .error", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return False

    if page.query_selector(".error") and not page.query_selector("#otp"):
        return False

    # Weak-OTP path: the app prefilled the code; submit whatever is in the box.
    otp_value = page.input_value("#otp")
    if not otp_value:
        otp_value = os.environ.get("NIMBUS_OTP", "")
        if otp_value:
            type_like(page, "#otp", otp_value, profile)
    human_pause(profile)
    page.click("button.primary[type=submit]")

    try:
        page.wait_for_url("**/dashboard", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return False

    token = page.evaluate("() => window.localStorage.getItem('nimbus_access_token')")
    return bool(token)


def resolve_user(name_or_email: str) -> tuple[str, str]:
    """Accept a seeded username ('alice') or a raw email; return (email, password)."""
    if name_or_email in SEEDED_USERS:
        u = SEEDED_USERS[name_or_email]
        return u["email"], u["password"]
    # A raw email: caller supplies the password separately (stuffing bot).
    return name_or_email, ""
