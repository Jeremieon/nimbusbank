"""
browser_session_bot.py — a real Chromium browser, script-driven, running
customer sessions through the actual NimbusBank UI.

Challenge / scenario:
    Automated browser traffic. Not raw HTTP (the httpx bots already cover that)
    but a genuine browser being driven by automation — the case a WAF signature
    on the User-Agent cannot catch, and the case F5 XC Bot Defense exists for.
XC signal produced:
    Bot Defense automation detection. Bot Defense injects client-side JS that
    scores rendering, input and environment signals; a Playwright-driven
    Chromium executes that JS and should be classified as automation (profile
    `honest`), while a slowed-down, human-typed session (profile `human`) is the
    known-good baseline your false-positive rate is measured against.

Each "session" opens its own browser context (its own cookie jar / storage),
logs in through the real form, then clicks through a few pages a customer would
visit — dashboard, an account, cards, transfers. Run several in sequence or in
parallel to produce a steady stream of browser sessions.

Usage:
    python3 browser/browser_session_bot.py                         # 3 honest headless sessions
    python3 browser/browser_session_bot.py --sessions 10 --parallel 3
    python3 browser/browser_session_bot.py --profile human         # the good-traffic baseline
    python3 browser/browser_session_bot.py --profile stealth       # naive evasion (still catchable)
    python3 browser/browser_session_bot.py --headed                # watch it (desktop, not headless CI)

Lab-only.
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from _browser import (BASE_URL, PROFILES, human_pause, launch, login_via_ui,
                      new_context, resolve_user)
from playwright.sync_api import sync_playwright


def run_session(idx: int, user: str, profile: str, headed: bool) -> dict:
    """Run one browser session. Opens its own Playwright context so this is safe
    to call from a worker thread — the sync Playwright API is bound to the
    thread that created it, so one shared instance cannot cross threads."""
    email, password = resolve_user(user)
    result = {"idx": idx, "logged_in": False, "pages": 0, "error": None}
    with sync_playwright() as playwright:
        browser = launch(playwright, profile, headed=headed)
        try:
            context = new_context(browser, profile)
            page = context.new_page()
            if not login_via_ui(page, email, password, profile):
                result["error"] = "login did not complete"
                return result
            result["logged_in"] = True

            # A short, ordinary click-through. These are SPA route changes; the
            # app re-renders and re-fetches, so Bot Defense's JS runs on each.
            for path in ("/dashboard", "/cards", "/transfer", "/kyc"):
                human_pause(profile)
                page.goto(f"{BASE_URL}{path}", wait_until="domcontentloaded")
                result["pages"] += 1

            # Open a specific account by id, like a customer reading a statement.
            human_pause(profile)
            page.goto(f"{BASE_URL}/accounts/3", wait_until="domcontentloaded")
            result["pages"] += 1
            return result
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {exc}"
            return result
        finally:
            browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Script-driven real-browser customer sessions.")
    ap.add_argument("--user", default="alice", help="seeded username or raw email (default: alice)")
    ap.add_argument("--sessions", type=int, default=3, help="how many browser sessions to run")
    ap.add_argument("--parallel", type=int, default=1, help="how many to run at once")
    ap.add_argument("--profile", default="honest", choices=PROFILES,
                    help="launch profile (default: honest)")
    ap.add_argument("--headed", action="store_true", help="show the browser (desktop only)")
    args = ap.parse_args()

    if args.profile == "human" and args.parallel > 1:
        print("note: forcing --parallel 1 for the human profile (sequential think-time)")
        args.parallel = 1

    print(f"Target: {BASE_URL}")
    print(f"Profile: {args.profile}   sessions: {args.sessions}   parallel: {args.parallel}")
    print("lab-only — generating script-driven real-browser traffic\n")

    results: list[dict] = []
    start = time.time()
    if args.parallel <= 1:
        for i in range(1, args.sessions + 1):
            r = run_session(i, args.user, args.profile, args.headed)
            results.append(r)
            print(f"  session {i}: {'ok' if r['logged_in'] else 'FAILED'}"
                  f"  pages={r['pages']}" + (f"  ({r['error']})" if r["error"] else ""))
    else:
        # Each worker opens its own Playwright context and its own browser
        # process, so threads are safe here (and the sync API cannot be shared
        # across threads anyway).
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            futs = {pool.submit(run_session, i, args.user, args.profile, args.headed): i
                    for i in range(1, args.sessions + 1)}
            for fut in as_completed(futs):
                r = fut.result()
                results.append(r)
                print(f"  session {r['idx']}: {'ok' if r['logged_in'] else 'FAILED'}"
                      f"  pages={r['pages']}" + (f"  ({r['error']})" if r["error"] else ""))

    elapsed = time.time() - start
    ok = sum(1 for r in results if r["logged_in"])
    pages = sum(r["pages"] for r in results)
    print("\n--- report ---")
    print(f"profile:            {args.profile}")
    print(f"sessions completed: {ok}/{args.sessions} logged in")
    print(f"pages visited:      {pages}")
    print(f"elapsed:            {elapsed:.1f}s")
    print("\nIn the XC Bot Defense dashboard these should surface as automated "
          f"browser sessions ({'expected AUTOMATION' if args.profile != 'human' else 'expected HUMAN/good'}).")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
