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
import hashlib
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

# Secondary medical keywords checked against extracted text.
# Phase-3: added procurement terms verified against live SECOP II rows
# ("SUMINISTRO MEDICAMENTOS", "INSUMOS HOSPITALARIOS", "MATERIAL
# MEDICO-QUIRURGICO", "REACTIVOS", "DOTACION HOSPITALARIA").
MEDICAL_KEYWORDS = [
    "desfibrilador", "dea", "monitor signos vitales", "electrocardiografo",
    "succionador", "mobiliario clinico", "camilla", "insumos medicos",
    "silla de ruedas", "cama hospitalaria", "tensiometro", "oximetro",
    "pulsoximetro", "glucometro", "fonendoscopio", "ambulancia",
    "medicamento", "medicamentos", "farmaceut", "quirurgic",
    "reactivo", "insumo hospitalario", "hospitalario", "dotacion",
]

# Reused negative filters (service contracts, not supplies)
EXCLUDED_TERMS = [
    "prestacion de servicio", "prestación de servicio", "servicio de",
    "educativ", "oficina", "vigilancia", "aseo", "cafeteria", "transporte",
    "alimentos", "eventos", "publicidad", "software", "licencia",
]

# Biomedical/equipment MAINTENANCE-ONLY services (preventivo/correctivo)
# are excluded from Stage 2 - Domédicos sells goods, not service contracts.
# Mixed tenders are preserved: if the text also carries goods markers
# (suministro, adquisicion, compra, dotacion...) it still qualifies.
_MAINTENANCE_RE = re.compile(r"\bmantenimiento\b")
_MAINTENANCE_CTX_RE = re.compile(
    r"\b(preventivo|correctivo)\b|\bservicios?\s+de\s+mantenimiento\b|\bmantenimiento\s+(de|del|de los)\s+equipos"
)
_GOODS_MARKERS_RE = re.compile(
    r"\b(suministro|suministrar|adquisicion|adquirir|compra|comprar|"
    r"dotacion|dotar|venta de|suministro e instalacion)\b"
)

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


def _block_reason(page):
    """Classify why the page is blocked.

    Returns 'captcha' for interactive challenges (image-selection /
    reCAPTCHA / 'no soy un robot'), 'waf' for HTTP/WAF access errors
    (403, access denied, Cloudflare, unusual traffic), or None when the
    page is usable. CAPTCHA and HTTP/WAF blocks are reported as SEPARATE
    statuses so callers can tell a solvable challenge from a hard block.

    IMPORTANT: only VISIBLE captcha elements count - SECOP II pages carry
    an invisible reCAPTCHA badge iframe on every page, which previously
    made the check return True forever after the challenge was solved.
    """
    try:
        url = page.url.lower()
        if "captcha" in url:
            return "captcha"
        if "cloudflare" in url or "challenge" in url:
            return "waf"
        captcha_hit = False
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
            captcha_hit = visible_frames > 0
            if not captcha_hit and page.locator(
                "[class*='captcha']:visible, [id*='captcha']:visible, "
                ".g-recaptcha:visible, img[src*='captcha']:visible"
            ).count() > 0:
                captcha_hit = True
        except Exception:
            pass
        body = _norm(page.locator("body").inner_text(timeout=3000)[:3000])
        if captcha_hit or any(k in body for k in (
            "verify you are human", "no soy un robot",
            "seleccione las imagenes", "seleccione las imágenes",
            "comprobar que usted es", "no somos robots",
        )) or "captcha" in body:
            return "captcha"
        if any(k in body for k in (
            "access denied", "403", "unusual traffic", "error 502",
            "service unavailable", "request blocked",
        )):
            return "waf"
        return None
    except Exception:
        return None


def _looks_blocked(page):
    """Backward-compatible boolean wrapper around _block_reason()."""
    return _block_reason(page) is not None


def _extract_rows(page):
    """Best-effort extraction of tender rows/cards from the results grid."""
    rows = []
    # SECOP II renders result cards/rows; try common containers first
    selectors = [
        f"{GRID_SELECTOR} tbody tr",
        "table.VortalGrid tr",
        "table[class*='Grid'] tbody tr",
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
                    try:
                        # Skip header rows and the "no results" empty-state row
                        if el.locator("th").count() > 0:
                            continue
                        text = _norm(el.inner_text(timeout=2000))
                    except Exception:
                        continue
                    if not text or len(text) <= 30 or "no existen resultados" in text:
                        continue
                    href = ""
                    notice_uid = ""
                    try:
                        # VortalGrid rows expose the detail page through a
                        # "Detalle" anchor whose onclick embeds
                        # noticeUID='CO1.NTC.xxxxx'; plain a[href] is only
                        # javascript:void(0). Extract the UID and build the
                        # real OpportunityDetail URL.
                        links = el.locator("a[href]")
                        for j in range(min(links.count(), 8)):
                            a = links.nth(j)
                            try:
                                oc = a.get_attribute("onclick", timeout=800) or ""
                            except Exception:
                                oc = ""
                            m_uid = re.search(r"noticeUID='\s*\+\s*'([^']+)'", oc)
                            if m_uid:
                                notice_uid = m_uid.group(1)
                                href = ("/Public/Tendering/OpportunityDetail/Index"
                                        f"?noticeUID={notice_uid}&isFromPublicArea=True")
                                break
                            try:
                                h = a.get_attribute("href", timeout=800) or ""
                            except Exception:
                                h = ""
                            if h and not h.startswith("javascript:"):
                                href = h
                                break
                    except Exception:
                        pass
                    row = {"text": text, "url": href}
                    if notice_uid:
                        row["notice_uid"] = notice_uid
                    rows.append(row)
                if rows:
                    return rows
        except Exception:
            continue
    return rows


def _row_to_tender(row, index):
    text = row["text"]
    url = row.get("url") or ""
    # Process id: prefer the noticeUID extracted from the detail link
    # (CO1.NTC.NNNNNNN - the canonical SECOP II identifier); fall back to
    # patterns inside the row text.
    pid = row.get("notice_uid") or ""
    if not pid:
        m = re.search(r"\b(CO\d\.NTC\.\d+|[A-Z]{2}\d?\.\d{6,}|\d{10,})\b", text)
        if m:
            pid = m.group(1)
    if not pid:
        # Stable fallback id derived from row content so re-encountered
        # tenders dedup correctly across runs (index-based ids were unstable).
        pid = "SECOP-PW-" + hashlib.md5(text.encode("utf-8")).hexdigest()[:12]

    # Department detection: row text first, then the region filter hint
    dept = ""
    for d in CARIBBEAN_DEPARTMENTS_UI:
        if _norm(d) in text:
            dept = d
            break
    if not dept:
        hint = row.get("_region_hint") or ""
        for d in CARIBBEAN_DEPARTMENTS_UI:
            if _norm(d) == _norm(hint):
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
    norm_text = _norm(text)
    relevant = any(k in norm_text for k in MEDICAL_KEYWORDS) and not any(
        t in norm_text for t in EXCLUDED_TERMS
    )
    # Maintenance-only service contracts (e.g. "prestación de servicios de
    # mantenimiento preventivo y correctivo de equipos biomédicos") are not
    # sellable goods - exclude them unless goods markers are also present.
    service_only = bool(
        relevant
        and _MAINTENANCE_RE.search(norm_text)
        and _MAINTENANCE_CTX_RE.search(norm_text)
        and not _GOODS_MARKERS_RE.search(norm_text)
    )
    if service_only:
        relevant = False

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
        "_service_only": service_only,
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


def _first_visible(page, selector, timeout=1500):
    """Return the first VISIBLE locator matching any candidate selector."""
    for sel in selector if isinstance(selector, (list, tuple)) else [selector]:
        try:
            loc = page.locator(sel)
            n = loc.count()
            for i in range(min(n, 10)):
                cand = loc.nth(i)
                try:
                    if cand.is_visible(timeout=timeout):
                        return cand
                except Exception:
                    continue
        except Exception:
            continue
    return None


def _field_value(loc):
    """Read back an input/select value for post-fill verification."""
    if loc is None:
        return None
    try:
        return loc.input_value(timeout=1000)
    except Exception:
        try:
            return loc.evaluate("el => el.value")
        except Exception:
            return None


def _grid_signature(page):
    """Signature of the results grid used to detect real updates."""
    try:
        return page.locator(GRID_SELECTOR).first.inner_text(timeout=2500)[:4000]
    except Exception:
        return ""


def _wait_grid_update(page, baseline, timeout=15000, early_exit_polls=6):
    """Poll until the results grid content actually changes.

    Returns True when a different signature is observed, False on timeout
    or when the signature stays stable for early_exit_polls consecutive
    polls (early exit only makes sense once the AJAX round-trip is known
    to have completed; pass None to always wait the full timeout).
    """
    deadline = time.time() + timeout
    stable_polls = 0
    while time.time() < deadline:
        sig = _grid_signature(page)
        if sig and sig != baseline:
            return True
        stable_polls += 1
        if early_exit_polls is not None and stable_polls >= early_exit_polls:
            return False
        time.sleep(1.0)
    return False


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
KEYWORD_MAX_PAGES = int(os.getenv("SECOP_KEYWORD_MAX_PAGES", "6"))
MAX_DETAIL_VISITS = int(os.getenv("MAX_PLAYWRIGHT_DETAILS", "15"))
SECOP_BASE = "https://community.secop.gov.co"
# Verified against live SECOP II DOM (artifacts/debug_secop_empty.html):
# the advanced-search panel (trAdvancedSearchParams, display:block) is the
# visible one; the quick-search panel is display:none. Candidates are tried
# in order and the first VISIBLE one is used.
#
# Phase-2 live verification: #txtDescription maps to the `description=`
# param of AdvancedSearchAjax2 and is the real free-text keyword field
# (single-word queries return real rows). #txtProcedureDataAdvancedSearch
# (procedureData=) does NOT behave as free text - it returned 0 rows even
# for common terms like 'hospital'. Kept only as a fallback.
SEARCH_INPUT_CANDIDATES = [
    "#txtDescription",
    "#txtProcedureDataAdvancedSearch",
    "#txtAllWords2Search",
    "input[type='search']",
    "input[placeholder*='Buscar']",
    "input[name*='buscar']",
    "form input[type='text']",
]
SEARCH_BUTTON_CANDIDATES = [
    "#btnSearchButton",
    "#btnGoButton",
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('Buscar')",
]
GRID_SELECTOR = "table.VortalGrid"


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
        session_desc = "loaded" if storage_state else "MISSING"
        print(f"DEBUG: session file {session_desc} ({SESSION_PATH})")
        # Interactive mode ALWAYS runs headed so the user can watch and
        # solve CAPTCHAs manually in the same window/session.
        headless = not INTERACTIVE_CAPTCHA
        if INTERACTIVE_CAPTCHA:
            print("DEBUG: SECOP_INTERACTIVE_CAPTCHA=true - launching VISIBLE (headed) browser")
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
            # Single retry (5-10s) ONLY for transient failures:
            # navigation_timeout or HTTP 5xx. http_403, blocked_waf and
            # blocked_captcha are hard stops - never retried.
            resp = None
            for nav_attempt in (1, 2):
                try:
                    resp = page.goto(SECOP_URL, wait_until="domcontentloaded", timeout=45000)
                except Exception as nav_err:
                    nav_kind = "navigation_timeout" if "Timeout" in type(nav_err).__name__ else "navigation_error"
                    print(f"DEBUG ERROR: {nav_kind} (attempt {nav_attempt}/2): {type(nav_err).__name__}: {nav_err}")
                    if nav_kind == "navigation_timeout" and nav_attempt == 1:
                        retry_delay = random.uniform(5, 10)
                        print(f"DEBUG: transient navigation_timeout - one retry in {retry_delay:.1f}s (session {session_desc})")
                        time.sleep(retry_delay)
                        continue
                    _save_debug(page)
                    print(f"DEBUG: giving up after {nav_kind} - session file was {session_desc}")
                    return [], nav_kind
                if resp is not None and resp.status >= 500 and nav_attempt == 1:
                    retry_delay = random.uniform(5, 10)
                    print(f"DEBUG: HTTP {resp.status} server error - one retry in {retry_delay:.1f}s (session {session_desc})")
                    time.sleep(retry_delay)
                    resp = None
                    continue
                break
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
                print(f"DEBUG: HTTP {resp.status} access error - NO retry (session file was {session_desc})")
                return [], f"http_{resp.status}"
            block_reason = _block_reason(page)
            print(f"DEBUG: Post-navigation block classification: {block_reason or 'none'}")
            if block_reason:
                if block_reason == "captcha" and INTERACTIVE_CAPTCHA and not captcha_assisted:
                    # Same page, same context, same session - the browser is
                    # already headed in interactive mode, so the user solves
                    # the challenge in place and scraping continues here.
                    captcha_assisted = True
                    print("DEBUG: CAPTCHA detected - waiting for manual solve on the same page...")
                    if _wait_captcha_solved(page, ctx):
                        _human_delay()
                    else:
                        return [], "captcha_unsolved"
                else:
                    _save_debug(page)
                    # Separate statuses: captcha challenges are solvable
                    # manually; WAF/HTTP blocks are hard access errors.
                    # No retry - session context logged for diagnosis.
                    print(f"DEBUG: {block_reason} block - NO retry (session file was {session_desc})")
                    return [], f"blocked_{block_reason}"

            # --- Native filters verified against live SECOP II DOM ---
            dept_filter_applied = False

            # The AJAX URL sends displayAdvancedParams from the LIVE DOM
            # state of #trAdvancedSearchParams - if the advanced panel is
            # hidden the server ignores region/status/date filters. Make
            # sure it is the visible one before touching any field.
            try:
                adv_panel = page.locator("#trAdvancedSearchParams").first
                if adv_panel.count() and not adv_panel.is_visible(timeout=1000):
                    toggle = _first_visible(
                        page,
                        ["#lnkAdvancedSearch", "a:has-text('Búsqueda avanzada')",
                         "a:has-text('Busqueda avanzada')"],
                        timeout=1000,
                    )
                    if toggle is not None:
                        toggle.click()
                        _human_delay(0.5, 1.0)
                        print("DEBUG: Expanded advanced search panel")
            except Exception as panel_err:
                print(f"DEBUG: advanced panel check failed: {panel_err}")

            # Open-state filter: #selRequestStatus -> "Publicado" (value 50)
            state_select = None
            try:
                state_select = page.locator("#selRequestStatus").first
                if state_select.count():
                    try:
                        state_select.select_option(label="Publicado", timeout=1500)
                        print("DEBUG: Selected state filter: Publicado")
                    except Exception:
                        try:
                            state_select.select_option(value="50", timeout=1000)
                            print("DEBUG: Selected state filter: Publicado (value=50)")
                        except Exception as e2:
                            print(f"DEBUG: Could not set state filter: {e2}")
                    state_val = _field_value(state_select)
                    print(f"DEBUG: State filter verify: selRequestStatus={state_val!r}")
            except Exception as state_err:
                print(f"DEBUG: State filter step failed: {state_err}")

            # Publish-date window (Colombia local time): the portal defaults
            # to a +/-90 day range, so BOTH ends must be pinned or tenders
            # outside the lookback window leak in. Format matches the live
            # field: dd/mm/yyyy h:mm AM/PM.
            now_col = datetime.now(COLOMBIA_TZ)
            date_from_dt = now_col - timedelta(days=days_offset)
            date_from_str = date_from_dt.strftime("%d/%m/%Y 12:00 AM")
            date_to_str = now_col.strftime("%d/%m/%Y 11:59 PM")
            date_from = page.locator("#dtmbPublishDateFrom_txt").first
            date_to = page.locator("#dtmbPublishDateTo_txt").first
            try:
                if date_from.count() and date_from.is_visible(timeout=1000):
                    date_from.fill(date_from_str, timeout=2000)
                    try:
                        date_from.press("Tab")
                    except Exception:
                        pass
                if date_to.count() and date_to.is_visible(timeout=1000):
                    date_to.fill(date_to_str, timeout=2000)
                    try:
                        date_to.press("Tab")
                    except Exception:
                        pass
                print(f"DEBUG: Publish window set: {date_from_str} .. {date_to_str} "
                      f"(days_offset={days_offset}, tz=America/Bogota)")
                print(f"DEBUG: Publish window verify: from={_field_value(date_from)!r} "
                      f"to={_field_value(date_to)!r}")
            except Exception as date_err:
                print(f"DEBUG: Publish date filter step failed: {date_err}")

            # Department: no dropdown exists - #txtRegion is a free-text
            # "region" field. It is set per-keyword below (rotating through
            # the 7 Caribbean departments) to keep request volume low.
            region_input = page.locator("#txtRegion").first
            dept_select_fallback = page.locator(
                "select[name*='departamento'], select[id*='departamento']"
            ).first
            if dept_select_fallback.count():
                try:
                    dept_select_fallback.select_option(label=CARIBBEAN_DEPARTMENTS_UI[0], timeout=1000)
                    dept_filter_applied = True
                except Exception:
                    pass

            def _add_row(row, region_hint=""):
                """Dedup row into raw_rows; returns True when newly added.

                Key = detail URL when present, else the FULL row text - the
                previous [:120] truncation collided when rows shared a long
                common prefix, collapsing distinct tenders into one.
                """
                key = row.get("url") or row["text"]
                if region_hint:
                    row.setdefault("_region_hint", region_hint)
                is_new = key not in raw_rows
                raw_rows.setdefault(key, row)
                return is_new

            PAGINATOR_CANDIDATES = [
                "a.VortalGradualBindPaginatorButton",
                "a[id*='goToPage_MoreItems']",
                "a[id*='Paginator_goToPage']",
                "a:has-text('Ver más')",
                "a:has-text('Siguiente')",
            ]

            def _harvest_rows(max_pages, region_hint=""):
                """Extract rows page-by-page via the 'Ver más' paginator.

                Verified against the live portal: each click fires
                ResultListGoToPage (postAction AJAX) and the grid either
                APPENDS a batch or REPLACES its content - dedup in raw_rows
                makes both behaviors safe. Stops when the paginator is gone
                or two consecutive rounds add zero new rows. Returns
                (new_count, partial) where partial=True means the page
                limit was hit while the paginator was still available -
                more results may exist beyond what was harvested.
                """
                new_count = 0
                stagnant = 0
                hit_limit = False
                for page_num in range(1, max_pages + 1):
                    rows = _extract_rows(page)
                    page_new = 0
                    for row in rows:
                        if _add_row(row, region_hint):
                            page_new += 1
                            new_count += 1
                    print(f"DEBUG: harvest page {page_num}: {len(rows)} raw rows, {page_new} new")
                    if page_num >= max_pages:
                        hit_limit = True
                        break
                    nxt = _first_visible(page, PAGINATOR_CANDIDATES, timeout=1000)
                    if nxt is None:
                        break
                    baseline = _grid_signature(page)
                    try:
                        with page.expect_response(
                            lambda r: ("GoToPage" in r.url or "ResultList" in r.url)
                                      and r.request.method in ("GET", "POST"),
                            timeout=15000,
                        ) as pg_info:
                            nxt.click()
                        print(f"DEBUG: paginator response: HTTP {pg_info.value.status} {pg_info.value.url[:120]}")
                    except Exception as pg_err:
                        print(f"DEBUG WARNING: paginator click/response issue: {pg_err}")
                        try:
                            nxt.click()
                        except Exception:
                            break
                    _wait_grid_update(page, baseline, timeout=12000, early_exit_polls=8)
                    if page_new == 0:
                        stagnant += 1
                        if stagnant >= 2:
                            break
                    else:
                        stagnant = 0
                # Partial only when the page cap stopped us AND the portal
                # still offers another page - otherwise the harvest covered
                # every available result.
                partial = hit_limit and _first_visible(
                    page, PAGINATOR_CANDIDATES, timeout=800) is not None
                return new_count, partial

            # --- Stage 1: niche keyword searches (rotated daily) ---
            raw_rows = {}
            search_input = _first_visible(page, SEARCH_INPUT_CANDIDATES)
            print(f"DEBUG: Visible search input: {'found' if search_input is not None else 'NONE'}")
            keywords = _keyword_rotation()
            print(f"DEBUG: Niche keyword rotation: {keywords}")

            # Phase-2 single-shot test mode: SECOP_TEST_KEYWORD (+ optional
            # SECOP_TEST_DEPT) limits Stage 1 to ONE keyword/department so
            # extracted rows can be compared against the visible portal.
            test_kw = os.getenv("SECOP_TEST_KEYWORD", "").strip()
            test_dept = os.getenv("SECOP_TEST_DEPT", "").strip()
            if test_kw:
                keywords = [test_kw]
                print(f"DEBUG: TEST MODE - single keyword {test_kw!r}, dept={test_dept or 'rotating'}")

            searches_run = 0
            searches_log = []
            # Clear sibling text fields once so a stale value can never
            # AND-filter every search (description/procedureData/reference
            # params are combined server-side).
            for stale_sel in ("#txtProcedureDataAdvancedSearch", "#txtReference", "#txtDescription"):
                try:
                    stale_loc = page.locator(stale_sel).first
                    if stale_loc.count() and stale_loc.is_visible(timeout=500):
                        stale_loc.fill("", timeout=1000)
                except Exception:
                    pass
            if search_input is not None:
                searches_run = 0

                def _execute_search(term, dept):
                    """Run ONE portal search for `term` scoped to `dept`.

                    Returns a stats dict; status 'blocked_*' means the caller
                    must stop all searching. Every filter is applied and
                    read back BEFORE submit; the grid is awaited for a real
                    update before harvesting.
                    """
                    nonlocal searches_run, dept_filter_applied
                    stats = {"term": term, "dept": dept, "status": "pending"}
                    try:
                        # Apply filters and READ THEM BACK before submitting -
                        # a silent fill failure would otherwise produce an
                        # unfiltered search that looks like real results.
                        region_val = kw_val = None
                        if region_input.count():
                            try:
                                region_input.fill(dept, timeout=1500)
                                region_val = _field_value(region_input)
                                dept_filter_applied = True
                            except Exception as reg_err:
                                print(f"DEBUG: region fill failed for {dept}: {reg_err}")
                                stats["status"] = "region_fill_failed"
                        search_input.fill(term, timeout=3000)
                        kw_val = _field_value(search_input)
                        if not kw_val or _norm(kw_val) != _norm(term):
                            print(f"DEBUG WARNING: keyword verify mismatch: expected {term!r} got {kw_val!r}")
                        _human_delay(0.5, 1.2)
                        btn = _first_visible(page, SEARCH_BUTTON_CANDIDATES, timeout=800)

                        # SECOP II search is AJAX (AdvancedSearchAjax2 /
                        # QuickSearchAjax) - the onclick handler reads every
                        # filter live via $.getURIVal, so the values verified
                        # above are what the server receives.
                        baseline_sig = _grid_signature(page)
                        ajax_seen = False
                        ajax_status = None
                        submitted = False

                        def _submit_once():
                            """Submit the search EXACTLY once - a second
                            click/Enter after a slow AJAX response would
                            double-submit the same query."""
                            nonlocal submitted
                            if submitted:
                                return
                            submitted = True
                            if btn is not None:
                                try:
                                    btn.click()
                                    return
                                except Exception as click_err:
                                    print(f"DEBUG WARNING: search button click failed: {click_err}")
                            try:
                                search_input.press("Enter")
                            except Exception as enter_err:
                                print(f"DEBUG WARNING: search submit failed: {enter_err}")

                        try:
                            with page.expect_response(
                                lambda r: ("AdvancedSearchAjax" in r.url or "QuickSearchAjax" in r.url)
                                          and r.request.method in ("GET", "POST"),
                                timeout=20000,
                            ) as resp_info:
                                _submit_once()
                            ajax_resp = resp_info.value
                            ajax_seen = True
                            ajax_status = ajax_resp.status
                            print(f"DEBUG: search AJAX response #{searches_run + 1}: HTTP {ajax_status} {ajax_resp.url[:140]}")
                        except Exception as ajax_err:
                            # Do NOT resubmit - the request may still be in
                            # flight. The grid-update wait below covers it.
                            print(f"DEBUG WARNING: no search AJAX response captured: {ajax_err}")
                        _human_delay(1.5, 3.0)

                        # Wait for the grid to actually refresh before
                        # harvesting, so we never read stale results. Early
                        # exit only when the AJAX response was seen; without
                        # it the request may still be in flight.
                        grid_updated = _wait_grid_update(
                            page, baseline_sig,
                            early_exit_polls=6 if ajax_seen else None,
                        )
                        searches_run += 1

                        # Re-verify persistent filters survived the search.
                        state_now = _field_value(state_select) if state_select is not None and state_select.count() else None
                        pub_from_now = (_field_value(date_from) or "")[:10]
                        pub_to_now = (_field_value(date_to) or "")[:10]
                        filters_ok = (
                            (state_now in (None, "50", "Publicado"))
                            and (not pub_from_now or pub_from_now == date_from_str[:10])
                            and (not pub_to_now or pub_to_now == date_to_str[:10])
                        )

                        rows_before = len(raw_rows)
                        _, harvest_partial = _harvest_rows(KEYWORD_MAX_PAGES, region_hint=dept)
                        n_total = len(raw_rows) - rows_before
                        stats.update({
                            "status": "ok" if ajax_seen else "no_ajax_response",
                            "ajax_status": ajax_status,
                            "grid_updated": grid_updated,
                            "filters_ok": filters_ok,
                            "region_field": region_val,
                            "keyword_field": kw_val,
                            "rows_new": n_total,
                            "pagination": "partial_page_limit" if harvest_partial else "complete",
                        })
                        print(
                            f"SEARCH RESULT: keyword={term!r} dept={dept!r} "
                            f"dates={date_from_str}..{date_to_str} "
                            f"region={region_val!r} kw_field={kw_val!r} "
                            f"state={state_now!r} pub_from={pub_from_now!r} "
                            f"ajax={ajax_seen} http={ajax_status} "
                            f"grid_updated={grid_updated} filters_ok={filters_ok} "
                            f"rows_new={n_total} pagination={stats['pagination'].upper()}"
                        )
                        # Log actual grid content so we can tell real results
                        # apart from the 'No existen resultados' empty state.
                        try:
                            grows = page.locator(f"{GRID_SELECTOR} tbody tr")
                            gn = grows.count()
                            print(f"DEBUG: grid rows after search #{searches_run}: {gn}")
                            for gi in range(min(gn, 4)):
                                gtxt = (grows.nth(gi).inner_text(timeout=1000) or "").replace("\n", " | ")[:180]
                                print(f"DEBUG:   grid[{gi}]: {gtxt}")
                        except Exception as grid_err:
                            print(f"DEBUG WARNING: grid log failed: {grid_err}")
                        if searches_run == 1:
                            _save_debug(page, "debug_after_search_1")
                        kw_block = _block_reason(page)
                        if kw_block:
                            print(f"DEBUG WARNING: {kw_block} block during search '{term}' - stopping searches")
                            stats["status"] = f"blocked_{kw_block}"
                        _human_delay(1.5, 3.0)
                    except Exception as kw_err:
                        stats["status"] = f"error:{type(kw_err).__name__}"
                        print(f"DEBUG WARNING: search '{term}' failed: {kw_err}")
                    return stats

                stop_searching = False
                for i, kw in enumerate(keywords):
                    if stop_searching:
                        break
                    # Every configured keyword is attempted; the Caribbean
                    # department cycles per keyword so the rotation never
                    # silently drops a term.
                    dept = test_dept or CARIBBEAN_DEPARTMENTS_UI[i % len(CARIBBEAN_DEPARTMENTS_UI)]
                    entry = {"keyword": kw, "dept": dept, "status": "pending", "terms": []}
                    searches_log.append(entry)
                    try:
                        # Phrase first - precise when it hits. The portal's
                        # description field ANDs all terms, so multi-word
                        # phrases usually return 0; when that happens fall
                        # back to single words so opportunities are not
                        # silently missed.
                        stats = _execute_search(kw, dept)
                        entry["terms"].append(stats)
                        words = [w for w in re.split(r"\s+", kw) if len(w) >= 3]
                        if (stats.get("rows_new", 0) == 0 and len(words) > 1
                                and not str(stats.get("status", "")).startswith("blocked")):
                            print(f"DEBUG: phrase {kw!r} returned 0 new rows - retrying word-by-word")
                            for w in words:
                                wstats = _execute_search(w, dept)
                                entry["terms"].append(wstats)
                                if str(wstats.get("status", "")).startswith("blocked"):
                                    break
                        term_stats = entry["terms"]
                        entry["rows_new"] = sum(s.get("rows_new", 0) for s in term_stats)
                        if any(str(s.get("status", "")).startswith("blocked") for s in term_stats):
                            entry["status"] = next(
                                s["status"] for s in term_stats
                                if str(s.get("status", "")).startswith("blocked"))
                            stop_searching = True
                        elif any(s.get("status") == "ok" for s in term_stats):
                            entry["status"] = "ok"
                        else:
                            entry["status"] = term_stats[-1].get("status", "error") if term_stats else "error"
                    except Exception as kw_err:
                        entry["status"] = f"error:{type(kw_err).__name__}"
                        print(f"DEBUG WARNING: keyword '{kw}' search failed: {kw_err}")
                        continue
                    _human_delay(1.5, 3.0)

                for s in searches_log:
                    if s["status"] == "pending":
                        s["status"] = "skipped_after_block" if stop_searching else "skipped"
                ok_searches = [s for s in searches_log if s["status"] == "ok"]
                failed = [s for s in searches_log if s["status"] != "ok"]
                total_terms = sum(len(s.get("terms", [])) for s in searches_log)
                print(f"DEBUG: searches summary: {len(ok_searches)}/{len(searches_log)} keywords ok "
                      f"({total_terms} portal searches executed)")
                for s in failed:
                    print(f"DEBUG:   keyword not-ok: {s['keyword']!r} -> {s['status']}")
            else:
                print("DEBUG: No visible search input found - single unfiltered harvest")
                btn = _first_visible(page, SEARCH_BUTTON_CANDIDATES, timeout=1000)
                if btn is not None:
                    btn.click()
                    _human_delay(2.5, 4.0)
                    try:
                        page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        page.wait_for_timeout(2500)
                _, unfiltered_partial = _harvest_rows(MAX_PAGES)
                if unfiltered_partial:
                    print("DEBUG: unfiltered harvest PARTIAL - page limit reached with results remaining")

            print(f"DEBUG: Stage 1 collected {len(raw_rows)} unique raw rows from {searches_run} keyword searches")

            # Dump raw Stage-1 rows separately from the Stage-2 shortlist so
            # retrieved-vs-accepted records can be compared offline.
            try:
                os.makedirs(ARTIFACTS_DIR, exist_ok=True)
                import json as _json
                dump = [{
                    "text": r.get("text", "")[:600],
                    "url": r.get("url", ""),
                    "notice_uid": r.get("notice_uid", ""),
                    "dept_hint": r.get("_region_hint", ""),
                } for r in raw_rows.values()]
                with open(os.path.join(ARTIFACTS_DIR, "secop_stage1_raw.json"), "w", encoding="utf-8") as fh:
                    _json.dump(dump, fh, ensure_ascii=False, indent=1)
                print(f"DEBUG: dumped {len(dump)} raw rows to artifacts/secop_stage1_raw.json")
            except Exception as dump_err:
                print(f"DEBUG WARNING: raw rows dump failed: {dump_err}")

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
                    # Conservative pacing between detail visits - SECOP II
                    # rate-limits aggressively (WAF blocks observed after
                    # ~5 rapid visits). No retries on block: we stop.
                    _human_delay(2.5, 5.0)
                    page.goto(abs_url, wait_until="domcontentloaded", timeout=45000)
                    _human_delay(3.0, 6.0)
                    detail_budget -= 1
                    det_block = _block_reason(page)
                    if det_block:
                        print(f"DEBUG WARNING: {det_block} block on detail page - stopping detail visits (no retry)")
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
                    det_kind = "navigation_timeout" if "Timeout" in type(det_err).__name__ else "detail_error"
                    print(f"DEBUG WARNING: detail visit {det_kind} for {t.get('id_contrato')}: {det_err}")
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
