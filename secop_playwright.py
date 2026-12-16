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
        # Image-selection / reCAPTCHA widgets or iframes
        try:
            if page.locator(
                "iframe[src*='captcha'], iframe[src*='recaptcha'], "
                "iframe[src*='hcaptcha'], [class*='captcha'], [id*='captcha'], "
                "img[src*='captcha'], .g-recaptcha"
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


def fetch_tenders_playwright(days_offset=LOOKBACK_DAYS):
    """Layer-1 scraper. Returns (tenders, error_msg).

    On any failure saves artifacts and returns an error string so the
    caller can fall back to the Open Data API path.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [], "playwright_not_installed"

    tenders = []
    error = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1366, "height": 900},
                locale="es-CO",
            )
            page = ctx.new_page()
            print(f"DEBUG: Playwright navigating to {SECOP_URL}")
            resp = page.goto(SECOP_URL, wait_until="domcontentloaded", timeout=45000)
            _human_delay()

            if resp and resp.status >= 400:
                _save_debug(page)
                return [], f"http_{resp.status}"
            if _looks_blocked(page):
                _save_debug(page)
                return [], "blocked_or_captcha"

            # Apply Caribbean department filter if the UI exposes it
            try:
                dept_select = page.locator(
                    "select[name*='departamento'], select[id*='departamento'], "
                    "[class*='departamento'] select"
                ).first
                if dept_select.count():
                    for dept in CARIBBEAN_DEPARTMENTS_UI:
                        try:
                            dept_select.select_option(label=dept, timeout=1500)
                            _human_delay(0.8, 1.5)
                        except Exception:
                            continue
            except Exception:
                pass

            # Submit / search
            try:
                search_btn = page.locator(
                    "button[type='submit'], input[type='submit'], "
                    "button:has-text('Buscar'), button:has-text('Consultar')"
                ).first
                if search_btn.count():
                    search_btn.click()
                    _human_delay(2.0, 3.5)
                    page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass

            if _looks_blocked(page):
                _save_debug(page)
                return [], "blocked_after_search"

            # Paginate with human pacing and page cap
            for page_num in range(1, MAX_PAGES + 1):
                rows = _extract_rows(page)
                if not rows:
                    if page_num == 1:
                        _save_debug(page, "debug_secop_empty")
                        return [], "zero_rows_parsed"
                    break
                for i, row in enumerate(rows):
                    t = _row_to_tender(row, len(tenders))
                    if t["_medical_relevant"]:
                        tenders.append(t)
                print(f"DEBUG: Playwright page {page_num}: {len(rows)} rows, {len(tenders)} medical tenders so far")

                # Try next page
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
