#!/usr/bin/env python3
"""Minimal Phase 1 smoke test for SECOP II Playwright browser access.

Verifies ONLY browser access - no secop_agent.py, no Google Sheets,
no keyword searches, no scraping logic.

Flow:
  1. Visible (headed) Chromium launch with SECOP_INTERACTIVE_CAPTCHA=true
  2. Navigate to the SECOP II ContractNoticeManagement page
     (navigation_timeout vs navigation_error vs http_{status} reported
     separately)
  3. Block classification via secop_playwright._block_reason()
     (captcha vs waf - never grouped)
  4. If CAPTCHA: manual solve + ENTER on the SAME page/context/session
  5. Browser stays OPEN - user inspects the page and presses ENTER
     to confirm it is usable (whether or not a CAPTCHA appeared)
  6. After confirmation, verify the same page/context are still active

The browser is NEVER closed by an uncaught exception: on any error the
window stays open and the user decides when to close it via ENTER.

Usage:
    .venv/bin/python secop_smoke_test.py

Requires:  playwright + chromium (already installed in .venv)
"""

import os
import sys

# Force interactive mode BEFORE importing secop_playwright, which reads
# the env var at module load time.
os.environ["SECOP_INTERACTIVE_CAPTCHA"] = "true"

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("RESULT: FAIL - playwright not installed. Run: pip install playwright && playwright install chromium")
    sys.exit(2)

import secop_playwright as sp


def _wait_enter(prompt):
    """Block until the user presses ENTER in the terminal."""
    print(prompt)
    try:
        sys.stdin.readline()
    except Exception as e:
        print(f"DEBUG WARNING: stdin read failed ({e}) - waiting 120s fallback")
        import time
        time.sleep(120)


def _verify_page_alive(page, ctx):
    """Return (alive, detail) - same page object usable, still in ctx.pages."""
    try:
        ready = page.evaluate("() => document.readyState")
    except Exception as e:
        return False, f"page.evaluate failed: {type(e).__name__}: {e}"
    in_ctx = any(p is page for p in ctx.pages)
    url_ok = page.url.startswith("http")
    alive = ready in ("interactive", "complete") and in_ctx and url_ok
    detail = f"readyState={ready} url={page.url} in_ctx.pages={in_ctx}"
    return alive, detail


def main():
    results = {}

    # --- 1. Interactive flag --------------------------------------------------
    if not sp.INTERACTIVE_CAPTCHA:
        print("RESULT: FAIL - SECOP_INTERACTIVE_CAPTCHA did not resolve to True")
        sys.exit(2)
    print("CHECK interactive_flag: PASS (SECOP_INTERACTIVE_CAPTCHA=true)")
    results["interactive_flag"] = "PASS"

    playwright = None
    browser = None
    try:
        playwright = sync_playwright().start()
    except Exception as e:
        print(f"RESULT: FAIL - playwright start error: {type(e).__name__}: {e}")
        sys.exit(2)

    try:
        # headless=False mirrors production: headed whenever
        # INTERACTIVE_CAPTCHA is true, even if a saved session exists.
        storage_state = sp._load_storage_state()
        headless = not sp.INTERACTIVE_CAPTCHA
        print(f"CHECK launch_mode: {'headed (visible)' if not headless else 'HEADLESS'}"
              f" | saved_session={'yes' if storage_state else 'no'}")

        browser = playwright.chromium.launch(headless=headless)
        ctx_kwargs = dict(
            user_agent=sp.USER_AGENT,
            viewport={"width": 1366, "height": 900},
            locale="es-CO",
        )
        if storage_state:
            ctx_kwargs["storage_state"] = storage_state
        ctx = browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        print("CHECK browser_launch: PASS")
        results["browser_launch"] = "PASS"

        # --- 2. Navigation ------------------------------------------------------
        try:
            resp = page.goto(sp.SECOP_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as nav_err:
            nav_kind = ("navigation_timeout"
                        if "Timeout" in type(nav_err).__name__ else "navigation_error")
            print(f"CHECK navigation: FAIL - {nav_kind}: {type(nav_err).__name__}: {nav_err}")
            sp._save_debug(page, "smoke_nav_error")
            results["navigation"] = nav_kind
            results["http"] = "n/a"
            results["captcha"] = "n/a"
            results["context_verify"] = "n/a"
            results["overall"] = "FAIL"
            _wait_enter("\nBrowser left OPEN for inspection. Press ENTER to close...")
            return

        http_status = resp.status if resp else None
        print(f"CHECK navigation: PASS - url={page.url} http={http_status}")
        results["navigation"] = f"ok http={http_status}"
        results["http"] = http_status

        if http_status is not None and http_status >= 400:
            print(f"CHECK http_access: FAIL - http_{http_status}")
            sp._save_debug(page, "smoke_http_error")
            results["captcha"] = "skipped"
            results["context_verify"] = "n/a"
            results["overall"] = "FAIL"
            _wait_enter("\nBrowser left OPEN for inspection. Press ENTER to close...")
            return
        print("CHECK http_access: PASS")

        # --- 3. Block classification (captcha vs waf, separate) -----------------
        reason = sp._block_reason(page)
        print(f"CHECK block_classification: {reason or 'none (page usable)'}")
        results["block_reason"] = reason or "none"

        # --- 4. CAPTCHA assist on the SAME page/context -------------------------
        if reason == "captcha":
            if not sp._wait_captcha_solved(page, ctx):
                print("CHECK captcha: FAIL - captcha_unsolved")
                sp._save_debug(page, "smoke_captcha_unsolved")
                results["captcha"] = "unsolved"
                results["context_verify"] = "n/a"
                results["overall"] = "FAIL"
                _wait_enter("\nBrowser left OPEN for inspection. Press ENTER to close...")
                return
            print("CHECK captcha: PASS - solved manually on same page")
            results["captcha"] = "solved"
        elif reason == "waf":
            print("CHECK captcha: SKIP - waf block (not a solvable captcha)")
            sp._save_debug(page, "smoke_waf_block")
            results["captcha"] = "skipped_waf"
            results["context_verify"] = "n/a"
            results["overall"] = "FAIL"
            _wait_enter("\nBrowser left OPEN for inspection. Press ENTER to close...")
            return
        else:
            print("CHECK captcha: SKIP - no challenge present")
            results["captcha"] = "not_present"

        # --- 5. Keep browser OPEN - user inspects and confirms ------------------
        _wait_enter(
            "\n>>> Inspect the SECOP II page in the browser window.\n"
            ">>> Confirm it is usable, then press ENTER here to verify & close..."
        )

        # --- 6. Post-confirmation: same page/context still active ---------------
        alive, detail = _verify_page_alive(page, ctx)
        try:
            title = page.title()
        except Exception:
            title = "<unreadable>"
        print(f"CHECK context_verify: {'PASS' if alive else 'FAIL'} | {detail} | title={title[:60]!r}")
        results["context_verify"] = "PASS" if alive else f"FAIL ({detail})"
        results["overall"] = "PASS" if alive else "FAIL"

    except Exception as e:
        # Never let an uncaught exception kill the browser silently - leave
        # the window open so the user can inspect what went wrong.
        print(f"CHECK unexpected_error: FAIL - {type(e).__name__}: {e}")
        results["unexpected_error"] = f"{type(e).__name__}: {e}"
        results["overall"] = "FAIL"
        _wait_enter("\nBrowser left OPEN for inspection. Press ENTER to close...")

    finally:
        # Only reached after the user pressed ENTER (or an early return did).
        if browser:
            try:
                browser.close()
            except Exception:
                pass
        if playwright:
            try:
                playwright.stop()
            except Exception:
                pass

    print("\n===== SMOKE TEST SUMMARY =====")
    for k, v in results.items():
        print(f"  {k}: {v}")
    print(f"RESULT: {results.get('overall', 'FAIL')}")
    sys.exit(0 if results.get("overall") == "PASS" else 1)


if __name__ == "__main__":
    main()
