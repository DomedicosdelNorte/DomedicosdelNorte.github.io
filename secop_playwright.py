#!/usr/bin/env python3
"""
SECOP II Playwright scraper - Layer 1 for the secop-monitor agent.

Fetches fresh open tenders directly from the SECOP II public portal
(community.secop.gov.co) with human-like pacing, scoped to the Colombian
Caribbean region, a configurable lookback window, and medical UNSPSC
segment 42. Returns tender dicts in the same shape used by secop_agent.py
so the existing filter/sheet pipeline is preserved.

On any failure (HTTP 403, CAPTCHA/WAF, selector timeout, zero parsed rows)
it saves debug artifacts under artifacts/ and raises PlaywrightScraperError
so the caller can fall back to the datos.gov.co Open Data API.
"""

import os
import re
import time
import random
import unicodedata
from datetime import datetime, timedelta, timezone

COLOMBIA_TZ = timezone(timedelta(hours=-5))
SECOP_URL = "https://community.secop.gov.co/Public/Tendering/ContractNoticeManagement/Index"
ARTIFACTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "artifacts")
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "14"))
MAX_PAGES = int(os.getenv("SECOP_MAX_PAGES", "5"))

# Caribbean departments as they appear in SECOP II UI filters
CARIBBEAN_DEPARTMENTS_UI = [
    "Atlántico", "Bolívar", "Magdalena", "Cesar",
    "Córdoba", "Sucre", "La Guajira",
]

# UNSPSC segment-42 families the task targets (passed as keyword hints;
# SECOP UI exposes UNSPSC family filters)
UNSPSC_FAMILIES = ["4217", "4218", "4219", "4214", "4229", "4231"]

# Secondary medical keywords checked against extracted text
MEDICAL_KEYWORDS = [
    "desfibrilador", "dea", "monitor signos vitales", "electrocardiografo",
    "succionador", "mobiliario clinico", "camilla", "insumos medicos",
    "silla de ruedas", "cama hospitalaria", "tensiometro", "oximetro",
    "pulsoximetro", "glucometro", "fonendoscopio", "ambulancia",
]

# Reused negative filters (service contracts, not supplies)
EXCLUDED_TERMS = [
    "prestacion de servicio", "prestación de servicio", "servicio de",
    "educativ", "oficina", "vigilancia", "aseo", "cafeteria", "transporte",
    "alimentos", "eventos", "publicidad", "software", "licencia",
]

SESSION_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secop_session.json")
INTERACTIVE_CAPTCHA = os.getenv("SECOP_INTERACTIVE_CAPTCHA", "false").lower() in ("1", "true", "yes")
CAPTCHA_TIMEOUT = int(os.getenv("SECOP_CAPTCHA_TIMEOUT", "180"))
CAPTCHA_CLEAR_TIMEOUT = int(os.getenv("SECOP_CAPTCHA_CLEAR_TIMEOUT", "60"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class PlaywrightScraperError(Exception):
    """Raised when the Playwright scrape fails and fallback is required."""


def _norm(text):
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", str(text))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t).strip().lower()


def _human_delay(lo=1.5, hi=3.5):
    time.sleep(random.uniform(lo, hi))


def _save_debug(page, prefix="debug_secop"):
    os.makedirs(ARTIFACTS_DIR, exist_ok=True)
    try:
        page.screenshot(path=os.path.join(ARTIFACTS_DIR, f"{prefix}.png"), full_page=True)
        html = page.content()
        with open(os.path.join(ARTIFACTS_DIR, f"{prefix}.html"), "w", encoding="utf-8") as fh:
            fh.write(html)
        print(f"DEBUG: Saved failure artifacts to {ARTIFACTS_DIR}/")
    except Exception as e:
        print(f"DEBUG WARNING: Could not save debug artifacts: {e}")


def _looks_blocked(page):
    """Detect WAF/CAPTCHA blocks, including image-selection challenges.
    Checked once per navigation step; on True the scraper aborts immediately
    (no retries) so the caller can fall back to the Socrata API."""
    try:
        url = page.url.lower()
        if "captcha" in url or "challenge" in url or "cloudflare" in url:
            return True
        # Image-selection / reCAPTCHA widgets or iframes.
        # IMPORTANT: only VISIBLE elements count - SECOP II pages carry an
        # invisible reCAPTCHA badge iframe on every page, which previously
        # made _looks_blocked() return True forever after the challenge was
        # already solved.
        try:
            frames = page.locator(
                "iframe[src*='captcha'], iframe[src*='recaptcha'], "
                "iframe[src*='hcaptcha'], iframe[src*='challenge']"
            )
            visible_frames = 0
            for i in range(min(frames.count(), 15)):
                try:
                    if frames.nth(i).is_visible():
                        visible_frames += 1
                except Exception:
                    continue
            if visible_frames:
                return True
            if page.locator(
                "[class*='captcha']:visible, [id*='captcha']:visible, "
                ".g-recaptcha:visible, img[src*='captcha']:visible"
            ).count() > 0:
                return True
        except Exception:
            pass
        body = _norm(page.locator("body").inner_text(timeout=3000)[:3000])
        return any(k in body for k in (
            "verify you are human", "captcha", "access denied", "403",
            "no soy un robot", "seleccione las imagenes", "seleccione las imágenes",
            "comprobar que usted es", "unusual traffic",
        ))
    except Exception:
        return False


def _extract_rows(page):
    """Best-effort extraction of tender rows/cards from the results grid."""
    rows = []
    # SECOP II renders result cards/rows; try common containers first
    selectors = [
        "table tbody tr",
        ".table tbody tr",
        "[class*='result'] [class*='item']",
        "[class*='card']",
        "a[href*='ContractNoticeManagement/Detail'], a[href*='NoticeDetail']",
    ]
    for sel in selectors:
        try:
            els = page.locator(sel)
            count = els.count()
            print(f"DEBUG: row selector {sel!r}: {count} candidate(s)")
            if count:
                for i in range(min(count, 100)):
                    el = els.nth(i)
                    text = _norm(el.inner_text(timeout=2000))
                    href = ""
                    try:
                        link = el.locator("a[href]").first
                        href = link.get_attribute("href", timeout=1000) or ""
                    except Exception:
                        pass
                    if text and len(text) > 30:
                        rows.append({"text": text, "url": href})
                if rows:
                    return rows
        except Exception:
            continue
    return rows


def _row_to_tender(row, index):
    text = row["text"]
    url = row.get("url") or ""
    # Extract process id (SECOP IDs look like CO1.NNNNNNNN or similar digits)
    pid = ""
    m = re.search(r"\b([A-Z]{2}\d?\.\d{6,}|\d{10,})\b", text)
    if m:
        pid = m.group(1)
    if not pid:
        pid = f"SECOP-PW-{index}"

    # Department detection
    dept = ""
    for d in CARIBBEAN_DEPARTMENTS_UI:
        if _norm(d) in text:
            dept = d
            break

    # Deadline: look for date patterns dd/mm/yyyy or yyyy-mm-dd
    deadline = ""
    mdate = re.findall(r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2})", text)
    if mdate:
        deadline = mdate[-1]

    # Budget: look for currency amounts
    budget = ""
    mval = re.search(r"\$\s?[\d.,]+", text)
    if mval:
        budget = mval.group(0)

    objeto = text[:500]
    relevant = any(k in _norm(text) for k in MEDICAL_KEYWORDS) and not any(
        t in _norm(text) for t in EXCLUDED_TERMS
    )

    return {
        "id_contrato": pid,
        "fecha_de_inicio_del_contrato": datetime.now(COLOMBIA_TZ).strftime("%Y-%m-%d"),
        "fecha_publicacion": "",
        "fecha_de_firma": "",
        "fecha_de_recepcion_de": deadline,
        "fecha_de_cierre": "",
        "fecha_limite": deadline,
        "fecha_de_apertura_de_respuesta": "",
        "fecha_de_apertura_efectiva": "",
        "departamento": dept,
        "nombre_entidad": "",
        "nit_entidad": "",
        "ciudad": "",
        "objeto_del_contrato": objeto,
        "codigo_de_categoria_principal": "",
        "categorias_adicionales": "",
        "modalidad_de_contratacion": "SECOP II Portal",
        "tipo_de_contrato": "",
        "subtipo_de_contrato": "",
        "estado_contrato": "Publicado - Portal SECOP II",
        "estado_del_procedimiento": "Publicado",
        "fase": "",
        "estado_de_apertura_del_proceso": "Abierto",
        "adjudicado": "",
        "valor_del_contrato": budget,
        "urlproceso": {"url": url} if url else {},
        "proveedor_adjudicado": "",
        "documento_proveedor": "",
        "_source": "playwright_portal",
        "_medical_relevant": relevant,
    }


def _load_storage_state():
    try:
        if os.path.exists(SESSION_PATH):
            import json as _json
            with open(SESSION_PATH, "r", encoding="utf-8") as fh:
                return _json.load(fh)
    except Exception as e:
        print(f"DEBUG WARNING: Could not load session state: {e}")
    return None


def _save_storage_state(context):
    try:
        context.storage_state(path=SESSION_PATH)
        print(f"DEBUG: Session state saved to {SESSION_PATH}")
    except Exception as e:
        print(f"DEBUG WARNING: Could not save session state: {e}")


def _secop_ui_ready(page):
    """True when the SECOP II search UI or results table is present - meaning
    navigation succeeded and scraping can proceed even if a residual
    (invisible) challenge widget remains in the DOM."""
    try:
        return page.locator(
            "select, button[type='submit'], input[type='submit'], "
            "table tbody tr, [class*='result'], [class*='grid']"
        ).count() > 0
    except Exception:
        return False


def _wait_captcha_cleared(page, timeout=CAPTCHA_CLEAR_TIMEOUT):
    """Poll until the challenge widget is gone (or timeout).

    Does NOT hard-abort on timeout: if the SECOP II search UI / results
    table is already loaded, the page is considered usable - the residual
    widget is typically the invisible reCAPTCHA badge, not an active block.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:
            pass
        if not _looks_blocked(page):
            return True
        time.sleep(2)
    # Timeout reached - give the UI one last chance before giving up
    if _secop_ui_ready(page):
        print("DEBUG: CAPTCHA clear timeout reached but SECOP UI is loaded - proceeding anyway")
        return True
    return not _looks_blocked(page)


def _wait_captcha_solved(page, context):
    """Interactive CAPTCHA assist: pause for manual solve, then persist session."""
    if not _looks_blocked(page):
        # No active challenge (e.g. session already cleared it) - nothing to solve
        _save_storage_state(context)
        return True
    print("[CAPTCHA DETECTED] Please solve the CAPTCHA in the browser window, then press ENTER in terminal to continue...")
    try:
        import sys, threading
        done = threading.Event()
        def _reader():
            try:
                sys.stdin.readline()
            except Exception:
                pass
            done.set()
        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        if not done.wait(timeout=CAPTCHA_TIMEOUT):
            print("DEBUG WARNING: CAPTCHA assist timed out - aborting to API fallback")
            return False
    except Exception as e:
        print(f"DEBUG WARNING: CAPTCHA prompt failed: {e}")
        return False
    print("DEBUG: ENTER received - waiting for the challenge to clear...")
    if not _wait_captcha_cleared(page):
        print("DEBUG WARNING: CAPTCHA still present after manual solve - aborting to API fallback")
        return False
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    _save_storage_state(context)
    return True


def fetch_tenders_playwright(days_offset=LOOKBACK_DAYS, exclude_ids=None, relevance_fn=None):
    """Public entry point. Runs the sync Playwright scraper in a dedicated
    worker thread so it never collides with a running asyncio event loop in
    the caller (google-auth/gspread/Jupyter can leave one active, which makes
    sync_playwright raise 'Sync API inside the asyncio loop')."""
    try:
        import asyncio
        loop = asyncio.get_event_loop()
        if loop is not None and loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(
                    _fetch_tenders_playwright_impl, days_offset, exclude_ids, relevance_fn
                ).result()
    except RuntimeError:
        pass
    except Exception as e:
        print(f"DEBUG WARNING: event-loop check failed ({e}); running inline")
    return _fetch_tenders_playwright_impl(days_offset, exclude_ids, relevance_fn)


# ---------------------------------------------------------------------------
# Stage 1: niche keyword searches inside the SECOP II UI (bounded + rotated
# daily so requests stay light and the portal does not flag the scraper).
# ---------------------------------------------------------------------------
NICHE_KEYWORDS = [
    "insumos medicos", "equipos biomedicos", "medicamentos",
    "dispositivos medicos", "oxigeno", "reactivos",
    "desfibrilador", "monitor signos vitales", "material quirurgico",
    "dotacion hospitalaria",
]
KEYWORD_MAX_PAGES = int(os.getenv("SECOP_KEYWORD_MAX_PAGES", "2"))
MAX_DETAIL_VISITS = int(os.getenv("MAX_PLAYWRIGHT_DETAILS", "15"))
SECOP_BASE = "https://community.secop.gov.co"
SEARCH_INPUT_SELECTOR = (
    "input[type='search'], input[name*='buscar'], input[id*='buscar'], "
    "input[placeholder*='buscar'], input[placeholder*='palabra'], "
    "input[placeholder*='Buscar'], form input[type='text']"
)


def _keyword_rotation():
    """Rotate the keyword list daily so each run starts at a different term."""
    kws = list(NICHE_KEYWORDS)
    start = datetime.now(COLOMBIA_TZ).timetuple().tm_yday % len(kws)
    return kws[start:] + kws[:start]


def _parse_detail_fields(page):
    """Best-effort field extraction from an OpportunityDetail page."""
    out = {}
    try:
        text = page.locator("body").inner_text(timeout=5000)
    except Exception:
        return out
    if len(text) > 12000:
        text = text[:12000]
    low = _norm(text)

    # Department (authoritative on detail pages)
    for d in CARIBBEAN_DEPARTMENTS_UI:
        if _norm(d) in low:
            out["departamento"] = d
            break

    # NIT
    m = re.search(r"\bnit\b\s*[:\-]?\s*([0-9][0-9.\-]{4,})", low)
    if m:
        out["nit_entidad"] = m.group(1).strip()

    # UNSPSC code (8-digit, often shown as V1.xxxxxxxx or bare)
    m = re.search(r"\b(?:v1\.)?(4[0-9]{7})\b", low)
    if m:
        out["codigo_de_categoria_principal"] = m.group(1)

    # Budget / valor estimado
    m = re.search(r"(?:presupuesto|valor\s+(?:estimado|total|del\s+proceso))[^$]{0,40}\$\s?([\d.,]+)", low)
    if m:
        out["valor_del_contrato"] = m.group(1)
    elif not out.get("valor_del_contrato"):
        m2 = re.search(r"\$\s?([\d]{1,3}(?:[.,]\d{3})+|[\d]{5,})", text)
        if m2:
            out["valor_del_contrato"] = m2.group(1)

    # Entity name: look for label lines
    for line in text.splitlines():
        l = _norm(line)
        if not l or len(l) > 200:
            continue
        if l.startswith(("nombre de la entidad", "entidad", "dependencia", "entidad contratante")):
            val = re.sub(r"^(nombre de la entidad|entidad contratante|entidad|dependencia)\s*[:\-]?\s*", "", l)
            if len(val) > 3:
                out["nombre_entidad"] = val.strip()[:200]
                break

    # Key dates (publication / offer reception / deadline)
    dates = re.findall(r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2})", text)
    if dates:
        out["_detail_dates"] = dates[:6]
    return out


def _fetch_tenders_playwright_impl(days_offset=LOOKBACK_DAYS, exclude_ids=None, relevance_fn=None):
    """100% SECOP II portal scraper - no datos.gov.co fallback.

    Stage 1: niche keyword searches inside the SECOP II UI (Caribbean
    departments + open states + 60-day window applied natively).
    Stage 2: bounded detail-page visits (MAX_PLAYWRIGHT_DETAILS) for
    shortlisted NEW tenders only.

    Returns (tenders, error_msg). On block/zero-rows saves debug artifacts
    and returns an error string; the caller does NOT fall back to Socrata.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [], "playwright_not_installed"

    exclude_ids = exclude_ids or set()
    tenders = []
    try:
        storage_state = _load_storage_state()
        headless = True
        if INTERACTIVE_CAPTCHA and not storage_state:
            headless = False
            print("DEBUG: SECOP_INTERACTIVE_CAPTCHA=true and no session - launching headed browser")
        captcha_assisted = False
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            ctx_kwargs = dict(
                user_agent=USER_AGENT,
                viewport={"width": 1366, "height": 900},
                locale="es-CO",
            )
            if storage_state:
                ctx_kwargs["storage_state"] = storage_state
            ctx = browser.new_context(**ctx_kwargs)
            page = ctx.new_page()
            print(f"DEBUG: Playwright navigating to {SECOP_URL}")
            resp = page.goto(SECOP_URL, wait_until="domcontentloaded", timeout=45000)
            _human_delay()

            print(f"DEBUG: Post-navigation URL: {page.url}")
            try:
                print(f"DEBUG: Post-navigation title: {page.title()}")
            except Exception:
                pass
            print(f"DEBUG: Post-navigation HTTP status: {resp.status if resp else 'none'}")
            print(f"DEBUG: Post-navigation blocked/captcha: {_looks_blocked(page)}")

            if resp and resp.status >= 400:
                _save_debug(page)
                return [], f"http_{resp.status}"
            if _looks_blocked(page):
                if INTERACTIVE_CAPTCHA and not captcha_assisted:
                    captcha_assisted = True
                    try:
                        browser.close()
                    except Exception:
                        pass
                    ctx_kwargs2 = dict(
                        user_agent=USER_AGENT,
                        viewport={"width": 1366, "height": 900},
                        locale="es-CO",
                    )
                    if storage_state:
                        ctx_kwargs2["storage_state"] = storage_state
                    browser2 = p.chromium.launch(headless=False)
                    ctx2 = browser2.new_context(**ctx_kwargs2)
                    page2 = ctx2.new_page()
                    try:
                        page2.goto(SECOP_URL, wait_until="domcontentloaded", timeout=45000)
                    except Exception as nav_err:
                        print(f"DEBUG WARNING: CAPTCHA relaunch navigation failed: {nav_err}")
                    if _wait_captcha_solved(page2, ctx2):
                        browser, ctx, page = browser2, ctx2, page2
                        _human_delay()
                    else:
                        try:
                            browser2.close()
                        except Exception:
                            pass
                        return [], "captcha_unsolved"
                else:
                    _save_debug(page)
                    return [], "blocked_or_captcha"

            # --- Native filters: Caribbean departments + open state + window
            dept_filter_applied = False
            try:
                dept_select = page.locator(
                    "select[name*='departamento'], select[id*='departamento'], "
                    "[class*='departamento'] select"
                ).first
                print(f"DEBUG: Department filter candidates: {dept_select.count()}")
                if dept_select.count():
                    for dept in CARIBBEAN_DEPARTMENTS_UI:
                        try:
                            dept_select.select_option(label=dept, timeout=1500)
                            dept_filter_applied = True
                            print(f"DEBUG: Selected department filter: {dept}")
                            _human_delay(0.8, 1.5)
                        except Exception as dept_err:
                            print(f"DEBUG: Could not select department {dept}: {dept_err}")
                            continue
            except Exception as filt_err:
                print(f"DEBUG: Department filter step failed: {filt_err}")

            # Open-state filter if the UI exposes it
            try:
                state_select = page.locator(
                    "select[name*='estado'], select[id*='estado'], "
                    "select[name*='situacion'], [class*='estado'] select"
                ).first
                if state_select.count():
                    for label in ("Publicado - Presentación de oferta", "Publicado", "Abierto"):
                        try:
                            state_select.select_option(label=label, timeout=1200)
                            print(f"DEBUG: Selected state filter: {label}")
                            break
                        except Exception:
                            continue
            except Exception as state_err:
                print(f"DEBUG: State filter step failed: {state_err}")

            def _harvest_rows(max_pages):
                """Extract rows from current page + paginate (bounded)."""
                collected = []
                for page_num in range(1, max_pages + 1):
                    rows = _extract_rows(page)
                    print(f"DEBUG: harvest page {page_num}: {len(rows)} raw rows")
                    collected.extend(rows)
                    if page_num >= max_pages:
                        break
                    try:
                        nxt = page.locator(
                            "a:has-text('Siguiente'), a:has-text('Next'), "
                            "li.next a, .pagination a:last-child"
                        ).first
                        if nxt.count() and "disabled" not in (nxt.get_attribute("class") or ""):
                            nxt.click()
                            _human_delay(2.0, 3.5)
                            page.wait_for_load_state("networkidle", timeout=20000)
                        else:
                            break
                    except Exception:
                        break
                return collected

            # --- Stage 1: niche keyword searches (rotated daily)
            raw_rows = {}
            search_input = page.locator(SEARCH_INPUT_SELECTOR).first
            keywords = _keyword_rotation()
            print(f"DEBUG: Niche keyword rotation: {keywords}")

            def _collect():
                for row in _extract_rows(page):
                    key = row.get("url") or row["text"][:120]
                    raw_rows.setdefault(key, row)

            searches_run = 0
            if search_input.count():
                for kw in keywords:
                    try:
                        search_input.fill(kw, timeout=3000)
                        _human_delay(0.5, 1.2)
                        try:
                            search_input.press("Enter")
                        except Exception:
                            btn = page.locator(
                                "button[type='submit'], input[type='submit'], "
                                "button:has-text('Buscar')"
                            ).first
                            if btn.count():
                                btn.click()
                        _human_delay(2.0, 3.5)
                        page.wait_for_load_state("domcontentloaded", timeout=20000)
                        searches_run += 1
                        print(f"DEBUG: keyword search #{searches_run}: '{kw}' -> {page.url}")
                        if _looks_blocked(page):
                            print(f"DEBUG WARNING: blocked during keyword '{kw}'")
                            break
                        _collect()
                        _harvest_rows(KEYWORD_MAX_PAGES)
                        _collect()
                        _human_delay(1.5, 3.0)
                    except Exception as kw_err:
                        print(f"DEBUG WARNING: keyword '{kw}' search failed: {kw_err}")
                        continue
            else:
                print("DEBUG: No search input found - single unfiltered harvest")
                btn = page.locator(
                    "button[type='submit'], input[type='submit'], "
                    "button:has-text('Buscar'), button:has-text('Consultar')"
                ).first
                if btn.count():
                    btn.click()
                    _human_delay(2.0, 3.5)
                    page.wait_for_load_state("networkidle", timeout=20000)
                _collect()
                _harvest_rows(MAX_PAGES)
                _collect()

            print(f"DEBUG: Stage 1 collected {len(raw_rows)} unique raw rows from {searches_run} keyword searches")

            if not raw_rows:
                _save_debug(page, "debug_secop_empty")
                return [], "zero_rows_parsed"

            # --- Convert + pre-filter (dedup vs sheet IDs + medical/exclusions)
            candidates = []
            seen_ids = set()
            for row in raw_rows.values():
                t = _row_to_tender(row, len(candidates))
                t["_ui_dept_filtered"] = dept_filter_applied
                if not t["_medical_relevant"]:
                    continue
                if relevance_fn is not None:
                    try:
                        rel = relevance_fn(t)
                        if isinstance(rel, tuple):
                            rel = rel[0]
                        if not rel:
                            continue
                    except Exception as rel_err:
                        print(f"DEBUG WARNING: relevance_fn error: {rel_err}")
                tid = t.get("id_contrato", "")
                if tid in exclude_ids or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                candidates.append(t)

            print(f"DEBUG: Stage 2 shortlist: {len(candidates)} new relevant tenders")

            # --- Stage 2: bounded detail-page visits for enrichment
            detail_budget = MAX_DETAIL_VISITS
            for t in candidates:
                if detail_budget <= 0:
                    break
                url = ""
                up = t.get("urlproceso")
                if isinstance(up, dict):
                    url = up.get("url") or ""
                if not url:
                    continue
                abs_url = url if url.startswith("http") else SECOP_BASE + url
                try:
                    page.goto(abs_url, wait_until="domcontentloaded", timeout=45000)
                    _human_delay(2.0, 5.0)
                    detail_budget -= 1
                    if _looks_blocked(page):
                        print("DEBUG WARNING: blocked on detail page - stopping detail visits")
                        break
                    fields = _parse_detail_fields(page)
                    for k in ("departamento", "nit_entidad", "nombre_entidad",
                              "codigo_de_categoria_principal", "valor_del_contrato"):
                        if fields.get(k) and (not t.get(k) or t.get(k) in ("", "N/A")):
                            t[k] = fields[k]
                    dates = fields.get("_detail_dates") or []
                    if dates and not t.get("fecha_de_recepcion_de"):
                        t["fecha_de_recepcion_de"] = dates[-1]
                        t["fecha_limite"] = dates[-1]
                    t["_source"] = "playwright_portal_detail"
                    print(f"DEBUG: detail visit {MAX_DETAIL_VISITS - detail_budget}/{MAX_DETAIL_VISITS}: {t.get('id_contrato')}")
                except Exception as det_err:
                    print(f"DEBUG WARNING: detail visit failed for {t.get('id_contrato')}: {det_err}")
                    continue

            tenders = candidates
            _save_storage_state(ctx)
            browser.close()

        if not tenders:
            return [], "no_medical_tenders_found"
        print(f"DEBUG: Playwright scraper returned {len(tenders)} tenders")
        return tenders, None
    except Exception as e:
        print(f"DEBUG ERROR: Playwright scraper failed: {type(e).__name__}: {e}")
        try:
            _save_debug(page)
        except Exception:
            pass
        return [], f"exception:{type(e).__name__}"
