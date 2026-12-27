# browser/ — real-browser bots for F5 XC Bot Defense

The bots in [`../attacks`](../attacks) and [`../xc`](../xc) send raw HTTP with
`httpx`. These drive a real **Chromium** browser through the actual NimbusBank
React UI with [Playwright](https://playwright.dev).

## Why a real browser

A WAF signature or a User-Agent rule catches `python-httpx` on the first
request — which makes an unconvincing Bot Defense demo, because "you blocked a
Python script" is not what a customer is worried about. The question Bot Defense
answers is the harder one: **can you tell a real browser being driven by
automation apart from a real person?**

F5 XC Bot Defense works by injecting JavaScript that collects client-side
signals — how the page renders, input timing, automation markers like
`navigator.webdriver`, headless giveaways — and scoring them. A Playwright-driven
Chromium *executes that JS*, so it is exactly the client Bot Defense profiles.
That is what these bots give you that the httpx ones cannot.

## The three profiles

Every script takes `--profile`:

| profile | what it is | expected XC verdict |
|---|---|---|
| `honest` (default) | Chromium as Playwright ships it: automation flags on, `navigator.webdriver = true`, a HeadlessChrome UA | **automation** |
| `stealth` | naive evasion — real Chrome UA, `webdriver` masked, headless tell softened | **still automation** (the lesson: shallow evasion loses, because XC scores many signals) |
| `human` | slowed down, key-by-key typing, one session at a time | **human / good** — your false-positive baseline |

`stealth` is deliberately shallow. It is here to show evasion *failing*, not to
be an evasion toolkit.

## The scripts

- **`browser_session_bot.py`** — runs full customer sessions: real login, then a
  click-through of dashboard / account / cards / transfer / KYC. Run several in
  sequence or in parallel for a steady stream of browser sessions.

  ```bash
  python3 browser/browser_session_bot.py                      # 3 honest headless sessions
  python3 browser/browser_session_bot.py --sessions 10 --parallel 3
  python3 browser/browser_session_bot.py --profile human      # the good-traffic baseline
  python3 browser/browser_session_bot.py --profile stealth    # naive evasion, still catchable
  ```

- **`credential_stuffing_browser.py`** — credential stuffing *through the login
  form in a real browser*. Each guess is a full page load + submit in its own
  fresh context, so the traffic looks like a browser — the attack a UA rule
  waves through and Bot Defense is meant to stop on the automation score.

  ```bash
  python3 browser/credential_stuffing_browser.py                     # alice vs the built-in list
  python3 browser/credential_stuffing_browser.py --email victim@nimbusbank.io
  python3 browser/credential_stuffing_browser.py --passwords list.txt --profile stealth
  ```

## Install

The browser bots need Playwright and a browser; the httpx bots do not, so these
deps are kept separate from the main toolkit.

```bash
pip install -r browser/requirements-browser.txt
```

```bash
playwright install chromium
```

Point them at the lab the same way as every other bot, with `NIMBUS_URL`:

```bash
NIMBUS_URL=http://localhost python3 browser/browser_session_bot.py
```

In a sandbox or CI image that already ships Chromium, skip `playwright install`
and point Playwright at the existing binary:

```bash
export PLAYWRIGHT_CHROMIUM_PATH=/path/to/chrome
```

`--headed` shows the browser window — useful for a live demo on a desktop, but
it needs a display, so leave it off in headless/CI runs.

## The before/after to demo

1. **Baseline.** `--profile human` while your Bot Defense policy is in monitor.
   It should score as human and stay allowed — that is your false-positive floor.
2. **Attack, undefended.** `credential_stuffing_browser.py` against the
   built-in list. The seeded accounts all use `password123`, which is in the
   list, so against an undefended lab the bot gets a hit.
3. **Attack, defended.** Turn Bot Defense to blocking on the login route and run
   it again. The attempts should now score as automation and be
   challenged/blocked *before* a hit. That is the slide.
4. **Evasion fails.** Re-run with `--profile stealth` to show that masking the UA
   and `navigator.webdriver` does not change the verdict.

Lab-only. Point these at nothing you do not own.
