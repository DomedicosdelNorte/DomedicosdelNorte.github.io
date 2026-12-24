#!/usr/bin/env python3
"""
SECOP II Monitoring Agent - Domédicos del Norte
Automated monitoring of SECOP II public procurement for medical supply/furniture tenders
across the Colombian Caribbean Region (Costa Caribe).
Uses the jbjy-vk9h.json dataset endpoint.
Filters tenders published in the last 60 days using fecha_de_inicio_del_contrato and appends them to a Google Sheet.
"""

import requests
import os
import json
import base64
import unicodedata
import re
from datetime import datetime, timedelta, timezone
import gspread
from google.oauth2.service_account import Credentials

# Configuration
SECOPII_API_URL = "https://www.datos.gov.co/resource/jbjy-vk9h.json"
PROCESOS_API_URL = "https://www.datos.gov.co/resource/p6dx-8zbt.json"
DAYS_TO_FILTER = 60  # 2-month window for active opportunities
DAYS_INTELLIGENCE = 365  # 12-month window for intelligence tab
API_LIMIT = 1000
COLOMBIA_TZ = timezone(timedelta(hours=-5))  # America/Bogota (UTC-5)

# Worksheet names
WORKSHEET_OPORTUNIDADES = "Hoja 1"
WORKSHEET_INTELIGENCIA = "Inteligencia de Compras"

# Caribbean Region Departments (Costa Caribe) - with accent variations
CARIBBEAN_DEPARTMENTS = [
    'atlántico', 'atlantico',
    'bolívar', 'bolivar',
    'magdalena',
    'cesar',
    'córdoba', 'cordoba',
    'sucre',
    'la guajira', 'guajira'
]

# High-Priority Entity NITs and Names (normalized NIT digits)
PRIORITY_ENTITIES = {
    '890102006': ['gobernacion del atlantico', 'secretaria de salud departamental del atlantico'],
    '890102018': ['alcaldia distrital de barranquilla', 'secretaria distrital de salud de barranquilla'],
    '890480059': ['gobernacion de bolivar', 'secretaria de salud de bolivar'],
    '890480184': ['dadis', 'departamento administrativo distrital de salud de cartagena'],
    '800103920': ['gobernacion del magdalena', 'secretaria seccional de salud del magdalena'],
    '892399999': ['gobernacion del cesar'],
    '800098911': ['alcaldia de valledupar'],
    '800103935': ['gobernacion de cordoba'],
    '800096734': ['alcaldia de monteria'],
    '892280021': ['gobernacion de sucre'],
    '800104062': ['alcaldia de sincelejo'],
    '892115015': ['gobernacion de la guajira'],
    '892115007': ['alcaldia de riohacha']
}

# ESE hospitals / health institutions - High Priority group (verified via
# SECOP open data jbjy-vk9h, medical-contract volume last 12 months;
# >=56 contracts/yr or flagship referral hospitals). NIT keys are the BASE
# nit (verification digit stored separately below); _nit_equivalent()
# accepts both the base-only and base+DV forms SECOP uses in nit_entidad.
PRIORITY_ENTITIES.update({
    '891780008': ['hospital departamental san rafael', 'san rafael santa marta'],
    '891780185': ['hospital universitario julio mendez barreneche', 'julio mendez barreneche', 'hospital universitario del magdalena'],
    '800130625': ['hospital san cristobal de cienaga', 'san cristobal de cienaga'],
    '819001483': ['hospital fray luis de leon', 'fray luis de leon'],
    '800154347': ['hospital la candelaria'],
    '901362090': ['unidad prestadora de salud atlantic', 'ups atlantic', 'ups del atlantic'],
    '901541021': ['hospital naval de cartagena', 'armada nacional hospital', 'hospital naval'],
    '900208532': ['centro de salud sampues', 'sampues'],
    '819004070': ['alejandro prospero reverand', 'prospero reverand'],
    '806010305': ['hospital local cartagena de indias', 'cartagena de indias e.s.e'],
    '802016407': ['regional de aseguramiento en salud', 'regional de aseguramiento'],
    '900196366': ['hospital san antonio de padua', 'san antonio de padua', 'simiti'],
    '806006537': ['hospital local de calamar', 'calamar'],
    '802010401': ['hospital de manati', 'manati atlantic'],
    '900042103': ['hospital universitario del caribe'],
})

# Secondary Monitoring group - lower historical medical-procurement volume
# or no volume data yet. Still recognized healthcare entities.
SECONDARY_ENTITIES = {
    '900149064': ['policia metropolitana de cartagena', 'sanidad bolivar'],
    '819003632': ['hospital local zona bananera', 'zona bananera'],
    '819002534': ['hospital nuestra senora del carmen', 'guamal'],
    '900800975': ['unidad prestadora de salud cordoba', 'ups cordoba'],
    '900206237': ['centro de salud de coloso', 'coloso'],
    '806001061': ['clinica maternidad rafael calvo', 'maternidad rafael calvo', 'rafael calvo'],
    '812000300': ['hospital sagrado corazon de jesus', 'sagrado corazon'],
    '892115010': ['hospital san rafael nivel ii', 'san rafael la guajira'],
    '800193912': ['hospital san rafael de chinu', 'san rafael de chinu', 'chinu'],
    '806013609': ['hospital local santa catalina de alejandria', 'santa catalina de alejandria'],
    '812001792': ['camu de purisima', 'camu purisima', 'purisima cordoba']
}

# DIAN mod-11 verification digits for the entity base NITs above. Validated
# against SECOP-stored values (901362090->4, 901541021->4, 800193912->1) and
# the official NIT 900042103-5 of ESE Hospital Universitario del Caribe.
ENTITY_NIT_VERIFICATION_DIGITS = {
    '891780008': '7', '891780185': '2', '800130625': '2', '819001483': '1',
    '800154347': '3', '901362090': '4', '901541021': '4', '900208532': '6',
    '819004070': '5', '806010305': '8', '802016407': '3', '900196366': '6',
    '806006537': '4', '802010401': '2', '900042103': '5',
    '900149064': '7', '819003632': '1', '819002534': '1', '900800975': '3',
    '900206237': '9', '806001061': '8', '812000300': '0', '892115010': '5',
    '800193912': '1', '806013609': '5', '812001792': '5'
}

# UNSPSC Codes - Families 42 & 43 (Medical Equipment & Supplies)
UNSPSC_EXACT_CODES = [
    # Textiles & Medical Apparel
    '42131500', '42131600', '42131700', '42132100', '42132200',
    # Patient Care, Supplies & Treatment
    '42141500', '42141501', '42141502', '42141503', '42141504',
    '42141600', '42141601', '42141602', '42141603', '42141605', '42141606', '42141607', '42141608',
    '42141700', '42141701', '42141702', '42141703', '42141705',
    '42141800', '42141801', '42141802', '42141803', '42141804', '42141805', '42141806', '42141807', '42141808', '42141809', '42141810', '42141811', '42141812', '42141813', '42141814', '42141815', '42141816',
    '42141900', '42141901', '42141902', '42141903', '42141904', '42141905',
    '42142000', '42142001', '42142002', '42142003', '42142004', '42142005', '42142006', '42142007',
    '42142100', '42142101', '42142102', '42142103', '42142104', '42142105', '42142106', '42142107', '42142108', '42142109', '42142110', '42142111', '42142112', '42142113', '42142114', '42142119', '42142120', '42142121',
    '42142200', '42142300', '42142400', '42142500', '42142501', '42142502', '42142503', '42142504', '42142505', '42142506', '42142507', '42142509', '42142510', '42142511', '42142512', '42142513', '42142514', '42142515', '42142516', '42142517', '42142518', '42142538',
    '42142600', '42142700', '42142800', '42142900',
    '42143100', '42143200', '42143300', '42143400', '42143500', '42143600', '42143700', '42143800', '42143900',
    '42144000', '42144100', '42144200', '42144300',
    # Dental Equipment & Supplies
    '42151500', '42151600', '42151700', '42151800', '42151900', '42152000', '42152100', '42152200', '42152300', '42152400', '42152500', '42152600', '42152700', '42152800',
    # Emergency, Dialysis, Diagnostic, Rehab, Sterilization & Surgical
    '42170000', '42180000', '42191900', '42200000', '42210000', '42220000', '42230000', '42240000', '42250000', '42260000', '42270000', '42280000', '42290000', '42300000', '42310000', '42320000',
    # Medical gases (segment 12) - verified in SECOP II Caribbean contracts:
    # 12141904 = Oxygen O (oxigeno/aire medicinal, 137 contracts region-wide).
    # ON HOLD: 12141900 = class-level catch-all for the 1214 family - high
    # noise risk (industrial gases share the class); revisit only if 12141904
    # shows false negatives.
    '12141904'
]

# UNSPSC Family Prefixes (to match any code starting with these)
UNSPSC_FAMILY_PREFIXES = [
    '4213', '4214', '4215', '4216', '4217', '4218', '4219',
    '4220', '4221', '4222', '4223', '4224', '4225', '4226', '4227', '4228', '4229', '4230', '4231', '4232'
]

# Candidate UNSPSC family prefixes - DISABLED by default. When enabled via
# SECOP_ENABLE_LAB_PREFIX=1 they only qualify a tender when it also shows
# medical keyword context OR a recognized healthcare entity (see
# check_medical_relevance). 4112 = Laboratory supplies and fixtures
# (segment 41): verified heavy use in Caribbean health contracts
# (41121500 pipettes/liquid handling - 128 contracts, 41122400 laboratory
# implements - 45, 41121800 lab glassware/plasticware - 31) but the family
# also covers general lab goods, hence controlled testing first.
ENABLE_LAB_PREFIX = os.environ.get('SECOP_ENABLE_LAB_PREFIX', '').strip().lower() in ('1', 'true', 'yes', 'on')
UNSPSC_CANDIDATE_PREFIXES = {
    '4112': 'Laboratory supplies and fixtures (segment 41) - controlled test'
}

# Medical Supply & Furniture Keywords (case-insensitive, accent-normalized)
MEDICAL_KEYWORDS = [
    'suministros medicos', 'suministros médicos',
    'equipos medicos', 'equipos médicos',
    'insumos medicos', 'insumos médicos',
    'material medico', 'material médico',
    'dispositivos medicos', 'dispositivos médicos',
    'equipo biomedico', 'equipo biomédico',
    'cama hospitalaria', 'camilla', 'dotacion hospitalaria', 'dotación hospitalaria',
    'quirurgico', 'quirúrgico', 'quirurg', 'instrumental', 'silla de ruedas', 'sillas de ruedas',
    'consultorio', 'clinico', 'clínico',
    'esterilizacion', 'esterilización', 'odontologico', 'odontológico', 'rehabilitacion', 'rehabilitación',
    'insumos hospitalarios', 'insumos clinicos', 'insumos clínicos',
    'material quirurgico', 'material quirúrgico',
    'biomedico', 'biomédico', 'hospitalario', 'ortoped',
    'mobiliario hospitalario', 'movilidad reducida', 'monitor de signos',
    'monitor de paciente', 'monitores de paciente',
    # Specific medical devices (mirror secop_playwright MEDICAL_KEYWORDS)
    'desfibrilador', 'electrocardiografo', 'succionador',
    'tensiometro', 'oximetro', 'pulsoximetro', 'glucometro',
    'fonendoscopio', 'estetoscopio', 'ecografo', 'autoclave',
    'incubadora', 'hiperbarica', 'oxigenoterapia', 'respirador',
    # Respiratory / oxygen therapy
    'oxigeno medicinal', 'oxigeno', 'concentrador', 'concentradores',
    'respiratorio', 'ventilador', 'ventilacion mecanica', 'ventilación mecánica'
]

# Generic Furniture/Supply Keywords - these alone do NOT qualify a tender.
# They require an explicit medical/clinical context term to match.
GENERIC_FURNITURE_KEYWORDS = [
    'mobiliarios?', 'muebles?', 'sillas?', 'mesas?', 'enseres',
    'camas?', 'dotaciones?', 'equipamientos?', 'equipos?'
]
_GENERIC_FURNITURE_RE = re.compile(
    r'\b(?:' + '|'.join(GENERIC_FURNITURE_KEYWORDS) + r')\b'
)

# Explicit Medical/Clinical Context stems - matched as word-prefixes on
# normalized text (leading word boundary, suffixes allowed).
MEDICAL_CONTEXT_KEYWORDS = [
    'clinic', 'hospital', 'medic', 'biomed', 'salud',
    'camill', 'consultori', 'quirurg', 'quirofan', 'enfermer',
    'ambulanci', 'laboratori', 'odonto', 'urgencia', 'cirugia',
    'diagnostic', 'imagenolog', 'radiolog', 'rehabilit',
    'fisioterap', 'terapia', 'terapeut', 'pediatri', 'instrumental',
    'esteriliz', 'optometr', 'vacun', 'farmac', 'droguer',
    'ips', 'rayos x', 'empresa social del estado'
]
_MEDICAL_CONTEXT_RE = re.compile(
    r'\b(?:' + '|'.join(sorted(MEDICAL_CONTEXT_KEYWORDS, key=len, reverse=True)) + r')'
)
# "E.S.E." (Empresa Social del Estado): the dotted form is unambiguous, and a
# bare uppercase "ESE" only counts when the text is not entirely uppercase -
# in all-caps text it collides with the Spanish demonstrative pronoun "ese".
_ESE_DOTTED_RE = re.compile(r'\be\.s\.e\.?\b', re.IGNORECASE)
_ESE_UPPER_RE = re.compile(r'\bESE\b')

def _has_ese_entity(objeto_raw):
    s = str(objeto_raw)
    if _ESE_DOTTED_RE.search(s):
        return True
    return s != s.upper() and bool(_ESE_UPPER_RE.search(s))

# UNSPSC Furnishings segment (56xx) - broad furniture/office codes that
# require medical context just like the generic keywords above.
UNSPSC_FURNITURE_PREFIXES = [
    '5610', '5611', '5612', '5613', '5614', '5615', '5616', '5617', '5618', '5619'
]

# Non-Medical Sector Exclusions - gastronomy, education, office, military,
# hospitality, etc. Normalized substring matching (case/accent-insensitive).
NON_MEDICAL_SECTOR_FILTERS = [
    # Gastronomy / food service
    'gastronomia', 'restaurante', 'cocina', 'cafeteria', 'comedor',
    'casino', 'refrigerio', 'almuerzo', 'alimentacion',
    # Education / childcare / recreation
    'escolar', 'educativ', 'aula', 'preescolar', 'escuela', 'colegio',
    'universidad', 'biblioteca', 'guarderia', 'ludico',
    # Office / administrative
    'oficina', 'escritorio', 'papeleria',
    # Other non-medical sectors
    'militar', 'vehiculo', 'ferreteria', 'hotel', 'hostal', 'hospedaje',
    'iglesia', 'templo', 'deportivo', 'gimnasio', 'coliseo',
    'aire acondicionado',
    # Non-medical procurement types / research & logistics
    'fitotecnia', 'grupo de investigacion', 'grupo de investigación',
    'proyecto ambiental', 'institucion educativa', 'institución educativa',
    'suministro de transporte', 'material logistico', 'material logístico',
    'publicitario', 'preimpreso',
    # Civil works / public infrastructure (not medical supplies)
    'obra civil', 'obra publica', 'obra pública', 'paviment', 'vial',
    'acueducto', 'alcantarillado', 'irrigacion', 'irrigación',
    'construccion', 'construcción', 'adecuacion', 'adecuación',
    'mantenimiento de vias', 'mantenimiento de vías', 'red vial',
    'demarcacion', 'demarcación', 'semaforizacion', 'semaforización',
    'andenes', 'andén', 'cunetas', 'box culvert',
    # Civil/structural engineering (bridges, buildings, soil, roads)
    'puente', 'estructural', 'estructura', 'cimentacion', 'geotecnia',
    'topograf', 'predial', 'catastro', 'suelo', 'estribo', 'tablero',
    'movimiento de tierras', 'andenes', 'andén',
    # IT / computing / office technology
    'comput', 'informatica', 'software', 'licencia', 'impresora',
    'toner', 'tinta', 'servidor', 'router', 'switch', 'firewall',
    'videovigilancia', 'camara de seguridad', 'camara ip',
    'telefonia', 'pbx', 'internet',
    # Industrial gases (not medical oxygen)
    'oxigeno industrial', 'gas industrial', 'acetileno', 'soldadura',
    'ventilador de techo', 'ventiladores de techo', 'ventilador industrial',
    # Records / archive management services
    'gestion documental', 'gestión documental', 'documental',
    'gestion de archivos', 'gestión de archivos', 'archivo',
    'depósito documental', 'deposito documental', 'microfilm',
    'digitalizacion', 'digitalización'
]

# Negative Filter - HR/Staffing/Non-Supply Services (case-insensitive, accent-normalized)
STAFFING_NEGATIVE_FILTERS = [
    # Service/staffing phrasing (singular + plural variants)
    'prestacion de servicio', 'prestación de servicio',
    'servicios personales', 'servicio personal',
    'prestar servicio', 'prestar los servicios',
    'servicio profesional', 'servicios profesionales', 'servicios tecnicos', 'servicio tecnico',
    'servicios de apoyo', 'apoyo tecnico', 'apoyo técnico',
    'apoyo a la gestion', 'apoyo a la gestión',
    'acompanamiento', 'acompañamiento',
    'interventoria', 'interventoría',
    'consultoria', 'consultoría',
    'asesoria', 'asesoría',
    'honorarios', 'nomina', 'nómina',
    # Non-supply roles & operations
    'auxiliar de enfermeria', 'auxiliar de enfermería',
    'enfermero', 'enfermera', 'medico general', 'médico general',
    'especialista', 'conductor', 'conductor de ambulancia',
    'aseo', 'vigilancia', 'contador', 'abogado',
    'psicologo', 'psicólogo', 'trabajador social',
    'operador de maquinaria',
    'auxiliar clinico', 'camillero', 'camillera',
    # Non-medical services
    'divulgacion', 'divulgación', 'radial', 'pauta',
    'alimentacion', 'alimentación', 'refrigerio', 'refrigerio',
    'almuerzo',
    # Maintenance & works
    'mantenimiento preventivo', 'mantenimiento correctivo',
    'mantenimiento', 'obra', 'mejoramiento de la via', 'mejoramiento de la vía',
    'vulnerabilidad sismica', 'vulnerabilidad sísmica',
    'comodato', 'residuos'
]

# Procurement Modalities (case-insensitive, accent-normalized)
PROCUREMENT_MODALITIES = [
    'licitacion publica', 'licitación pública',
    'licitacion publica obra', 'licitación pública obra',
    'licitacion publica suministro', 'licitación pública suministro',
    'subasta inversa', 'seleccion abreviada subasta inversa',
    'seleccion abreviada de menor cantidad',
    'minima cantidad', 'mínima cantidad',
    'contratacion directa', 'contratación directa',
    'regimen especial', 'régimen especial',
    'regimen especial con ofertas', 'régimen especial con ofertas'
]

# Open/pre-execution states for Hoja 1 (active opportunities).
# Process-state names cover SECOP proceso datasets (checked against
# estado_del_procedimiento / fase when present); the contract-state
# entries match the jbjy-vk9h lifecycle values that precede execution
# ('En ejecución', 'Cerrado', 'terminado', 'Modificado', 'cedido', etc.
# are all post-award and therefore excluded from Hoja 1).
ESTADOS_ABIERTOS = [
    'publicado', 'borrador', 'planeacion', 'fase de ofertas',
    'manifestacion de interes', 'convocado', 'abierto',
    'aprobado', 'en aprobacion', 'enviado proveedor'
]

# States that mean the process can no longer receive bids/offers. Checked on
# the authoritative estado fields (not 'fase') so a stale open-looking fase
# cannot resurrect a closed/awarded/evaluating process.
ESTADOS_CERRADOS = [
    'cancelado', 'cerrado', 'seleccionado', 'evaluacion', 'adjudicado',
    'desierto', 'modificado', 'liquidado', 'en ejecucion', 'terminado', 'cedido'
]

# Google Sheets Configuration (from GitHub Secrets)
GCP_SA_KEY = os.getenv("GCP_SA_KEY")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID")
GCP_CREDENTIALS_FILE = "gcp_credentials.json"

# DRY-RUN mode (SECOP_DRY_RUN=true): runs the full SECOP II scan and
# filtering pipeline but performs ZERO Google Sheets writes - no cleanup,
# row deletion, worksheet creation, inserts, updates or appends. Sheet
# reads (dedup lookups) still run so the report shows accurate "would
# append" counts.
DRY_RUN = os.getenv("SECOP_DRY_RUN", "false").lower() in ("1", "true", "yes")

# Google API Scopes
SCOPES = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']

def normalize_text(text):
    """Normalize text by removing accents and converting to lowercase."""
    if not text:
        return ''
    # Remove accents
    text = unicodedata.normalize('NFKD', text).encode('ASCII', 'ignore').decode('ASCII')
    return text.lower()

def normalize_nit(nit):
    """Normalize NIT by removing hyphens and check digits."""
    if not nit:
        return ''
    # Remove all non-digit characters
    return ''.join(c for c in str(nit) if c.isdigit())

def _split_nit_dv(nit):
    """Split a normalized NIT into (base, verification_digit).

    SECOP stores nit_entidad inconsistently: some entities appear as the
    9-digit base only, others as base+DV concatenated (10 digits). A
    10-digit value is split as base(9)+DV; a 9-digit value falls back to
    the ENTITY_NIT_VERIFICATION_DIGITS table when the base is known.
    Returns (digits, None) when no DV can be determined - callers must NOT
    treat a missing DV as a mismatch.
    """
    digits = normalize_nit(nit)
    if not digits:
        return '', None
    if len(digits) == 10:
        return digits[:9], digits[9]
    return digits, ENTITY_NIT_VERIFICATION_DIGITS.get(digits)

def _nit_equivalent(a, b):
    """True when two NIT strings refer to the same entity.

    Accepts exact matches plus base vs base+DV equivalents, but only when
    the verification digits agree or at least one side's DV is unknown -
    the last digit is never stripped blindly.
    """
    da, db = normalize_nit(a), normalize_nit(b)
    if not da or not db:
        return False
    if da == db:
        return True
    base_a, dv_a = _split_nit_dv(da)
    base_b, dv_b = _split_nit_dv(db)
    return base_a == base_b and (dv_a is None or dv_b is None or dv_a == dv_b)

def _is_healthcare_entity(tender):
    """True when the tender's contracting entity is a recognized health
    institution: NIT/name match against priority or secondary entities,
    or an E.S.E. marker in the entity name."""
    if not isinstance(tender, dict):
        return False
    nit = tender.get('nit_entidad', '')
    nombre = normalize_text(tender.get('nombre_entidad', ''))
    for entities in (PRIORITY_ENTITIES, SECONDARY_ENTITIES):
        for key, names in entities.items():
            if (_split_nit_dv(nit)[0] and _nit_equivalent(nit, key)) or \
                    any(n in nombre for n in names):
                return True
    return _has_ese_entity(str(tender.get('nombre_entidad', '')))

def load_gcp_credentials():
    """
    Load GCP service account credentials from environment variable or JSON file.
    Tries raw JSON first, then base64-decoded JSON, then falls back to file.
    """
    print("DEBUG: Loading GCP credentials...")
    
    # Try environment variable as raw JSON first
    if GCP_SA_KEY:
        print(f"DEBUG: GCP_SA_KEY found, length: {len(GCP_SA_KEY)} characters")
        try:
            key_dict = json.loads(GCP_SA_KEY)
            print(f"DEBUG: Successfully loaded GCP_SA_KEY as raw JSON")
            return key_dict
        except (json.JSONDecodeError, ValueError) as e:
            print(f"DEBUG: Failed to parse GCP_SA_KEY as raw JSON: {e}")
            print(f"DEBUG: Trying base64 decoding...")
            try:
                # Add padding if needed (base64 requires length to be multiple of 4)
                padded_key = GCP_SA_KEY
                if len(GCP_SA_KEY) % 4 != 0:
                    padding_needed = 4 - (len(GCP_SA_KEY) % 4)
                    padded_key = GCP_SA_KEY + ('=' * padding_needed)
                    print(f"DEBUG: Added {padding_needed} padding characters to GCP_SA_KEY")
                
                decoded_key = base64.b64decode(padded_key)
                key_dict = json.loads(decoded_key)
                print(f"DEBUG: Successfully decoded GCP_SA_KEY using base64")
                return key_dict
            except Exception as decode_error:
                print(f"DEBUG: Base64 decoding also failed: {decode_error}")
    
    # Fallback to JSON file
    if os.path.exists(GCP_CREDENTIALS_FILE):
        print(f"DEBUG: Loading credentials from file: {GCP_CREDENTIALS_FILE}")
        try:
            with open(GCP_CREDENTIALS_FILE, 'r') as f:
                key_dict = json.load(f)
            print(f"DEBUG: Successfully loaded credentials from JSON file")
            return key_dict
        except Exception as e:
            print(f"DEBUG ERROR: Failed to load credentials from file: {e}")
    
    raise ValueError("No valid GCP credentials found in environment variable or gcp_credentials.json file")

def get_google_sheets_client():
    """Authenticate with Google Sheets using service account key."""
    try:
        print("DEBUG: Attempting to authenticate with Google Sheets...")
        print(f"DEBUG: SPREADSHEET_ID: {SPREADSHEET_ID}")
        
        # Load credentials from environment variable or JSON file
        key_dict = load_gcp_credentials()
        
        print(f"DEBUG: Service account email: {key_dict.get('client_email', 'N/A')}")
        
        # Initialize credentials using modern google-auth library
        creds = Credentials.from_service_account_info(key_dict, scopes=SCOPES)
        client = gspread.authorize(creds)
        print("DEBUG: Successfully authenticated with Google Sheets")
        return client
    except Exception as e:
        print(f"DEBUG ERROR: Exception during Google Sheets authentication: {type(e).__name__}: {e}")
        import traceback
        print(f"DEBUG ERROR: Traceback: {traceback.format_exc()}")
        return None

DATE_FORMATS = ['%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d']

def _parse_date_str(date_str):
    """Parse a SECOP date string into an aware COLOMBIA_TZ datetime, or None."""
    if not date_str or not isinstance(date_str, str):
        return None
    date_str = date_str.strip()
    if not date_str or date_str in ('N/A', 'n/a', '-'):
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(date_str, fmt).replace(tzinfo=COLOMBIA_TZ)
        except ValueError:
            continue
    return None

def parse_tender_date(tender):
    """Parse and validate tender date from multiple fields.

    Returns a timezone-aware datetime in COLOMBIA_TZ so it can be safely
    compared against cutoff times (also COLOMBIA_TZ aware). Returns None
    when no valid date is found.

    Field preference is fecha_de_inicio_del_contrato -> fecha_de_firma ->
    fecha_publicacion, but a future contract START date does not disqualify
    the record: the first parseable date that is not in the future wins, so
    recently signed contracts starting next month still surface via their
    signature/publication date. If every parseable date is in the future the
    earliest one is returned and rejected downstream as expected.
    """
    if not isinstance(tender, dict):
        return None

    now = datetime.now(COLOMBIA_TZ)
    future_fallback = None

    for field in ('fecha_de_inicio_del_contrato', 'fecha_de_firma', 'fecha_publicacion'):
        parsed = _parse_date_str(tender.get(field))
        if parsed is None:
            continue
        if parsed <= now:
            return parsed
        if future_fallback is None or parsed < future_fallback:
            future_fallback = parsed

    return future_fallback

def fetch_tenders(days_offset=DAYS_TO_FILTER):
    """Fetch tenders from SECOP II API with date filter in query parameters."""
    try:
        print(f"DEBUG: API URL: {SECOPII_API_URL}")
        print(f"DEBUG: Requesting tenders from SECOP II API...")
        
        # Calculate date cutoff for specified days in Colombia timezone
        colombia_now = datetime.now(COLOMBIA_TZ)
        cutoff_date = (colombia_now - timedelta(days=days_offset)).strftime('%Y-%m-%d')
        today_date = colombia_now.strftime('%Y-%m-%d')
        
        print(f"DEBUG: Colombia current date: {today_date}")
        print(f"DEBUG: Date filter: >= {cutoff_date} and <= {today_date} (window: {days_offset} days)")
        
        # Build query parameters with date filter
        params = {
            '$where': f"fecha_de_inicio_del_contrato >= '{cutoff_date}' AND fecha_de_inicio_del_contrato <= '{today_date}'",
            '$order': 'fecha_de_inicio_del_contrato DESC',
            '$limit': API_LIMIT
        }
        
        print(f"DEBUG: Query parameters: {params}")
        response = requests.get(SECOPII_API_URL, params=params, timeout=30)
        print(f"DEBUG: Response status code: {response.status_code}")
        response.raise_for_status()
        data = response.json()
        
        # Validate data structure
        if not isinstance(data, list):
            print(f"DEBUG WARNING: API returned non-list data type: {type(data)}")
            return []
        
        if not data:
            print(f"DEBUG: API returned empty list (no tenders found for this period)")
            return []
        
        print(f"DEBUG: Raw count of tenders returned by API: {len(data)}")
        print(f"Successfully fetched {len(data)} tenders")
        return data
    except requests.exceptions.Timeout:
        print(f"DEBUG WARNING: API request timed out after 30 seconds")
        return []
    except requests.exceptions.RequestException as e:
        print(f"DEBUG WARNING: API request failed: {type(e).__name__}: {e}")
        return []
    except json.JSONDecodeError as e:
        print(f"DEBUG WARNING: Failed to parse JSON response: {e}")
        return []
    except Exception as e:
        print(f"DEBUG ERROR: Unexpected exception during API fetch: {type(e).__name__}: {e}")
        import traceback
        print(f"DEBUG ERROR: Traceback: {traceback.format_exc()}")
        return []

# SECOP II Procesos de Contratación fields we map into the internal tender shape
PROCESOS_SELECT_FIELDS = (
    "entidad,nit_entidad,departamento_entidad,ciudad_entidad,"
    "id_del_proceso,referencia_del_proceso,"
    "nombre_del_procedimiento,descripci_n_del_procedimiento,"
    "fase,estado_del_procedimiento,estado_de_apertura_del_proceso,adjudicado,"
    "modalidad_de_contratacion,tipo_de_contrato,subtipo_de_contrato,"
    "precio_base,codigo_principal_de_categoria,categorias_adicionales,urlproceso,"
    "fecha_de_ultima_publicaci,fecha_de_publicacion_del,fecha_de_publicacion_fase_3,"
    "fecha_de_recepcion_de,fecha_de_apertura_de_respuesta,fecha_de_apertura_efectiva,"
    "fecha_adjudicacion,valor_total_adjudicacion,"
    "nombre_del_proveedor,nit_del_proveedor_adjudicado"
)

def normalize_proceso_record(record):
    """Map a SECOP II Procesos (p6dx-8zbt) record into the tender dict shape
    used by filter_tenders/append_tenders_to_sheet."""
    if not isinstance(record, dict):
        return None

    pub_date = (record.get('fecha_de_ultima_publicaci')
                or record.get('fecha_de_publicacion_del')
                or record.get('fecha_de_publicacion_fase_3')
                or record.get('fecha_de_recepcion_de')
                or '')

    nombre = str(record.get('nombre_del_procedimiento') or '').strip()
    descripcion = str(record.get('descripci_n_del_procedimiento') or '').strip()
    objeto = ' - '.join(p for p in (nombre, descripcion) if p)

    estado = str(record.get('estado_del_procedimiento') or '').strip()
    fase = str(record.get('fase') or '').strip()
    estado_display = estado
    if fase and normalize_text(fase) not in normalize_text(estado):
        estado_display = f"{estado} - {fase}" if estado else fase

    return {
        'id_contrato': record.get('id_del_proceso') or record.get('referencia_del_proceso') or '',
        'fecha_de_inicio_del_contrato': pub_date,
        'fecha_publicacion': record.get('fecha_de_publicacion_del') or pub_date,
        'fecha_de_firma': record.get('fecha_adjudicacion') or '',
        # Offer-deadline candidates used by proceso_deadline_expired()
        'fecha_de_recepcion_de': record.get('fecha_de_recepcion_de') or '',
        'fecha_de_cierre': record.get('fecha_de_cierre') or '',
        'fecha_limite': record.get('fecha_limite') or record.get('fecha_limite_recepcion') or '',
        'fecha_de_apertura_de_respuesta': record.get('fecha_de_apertura_de_respuesta') or '',
        'fecha_de_apertura_efectiva': record.get('fecha_de_apertura_efectiva') or '',
        'departamento': record.get('departamento_entidad') or '',
        'nombre_entidad': record.get('entidad') or '',
        'nit_entidad': record.get('nit_entidad') or '',
        'ciudad': record.get('ciudad_entidad') or '',
        'objeto_del_contrato': objeto,
        'codigo_de_categoria_principal': record.get('codigo_principal_de_categoria') or '',
        'categorias_adicionales': record.get('categorias_adicionales') or '',
        'modalidad_de_contratacion': record.get('modalidad_de_contratacion') or '',
        'tipo_de_contrato': record.get('tipo_de_contrato') or '',
        'subtipo_de_contrato': record.get('subtipo_de_contrato') or '',
        'estado_contrato': estado_display,
        'estado_del_procedimiento': estado,
        'fase': fase,
        'estado_de_apertura_del_proceso': record.get('estado_de_apertura_del_proceso') or '',
        'adjudicado': record.get('adjudicado') or '',
        'valor_del_contrato': record.get('precio_base') or record.get('valor_total_adjudicacion') or 0,
        'urlproceso': record.get('urlproceso') or {},
        'proveedor_adjudicado': record.get('nombre_del_proveedor') or '',
        'documento_proveedor': record.get('nit_del_proveedor_adjudicado') or '',
        '_source': 'procesos'
    }

def fetch_procesos(days_offset=DAYS_TO_FILTER):
    """Fetch open procurement processes from SECOP II Procesos dataset (p6dx-8zbt).

    Returns records normalized to the internal tender shape via
    normalize_proceso_record(). Caribbean departments and the publication-date
    window are pushed into the Socrata $where clause.
    """
    try:
        print(f"DEBUG: API URL: {PROCESOS_API_URL}")
        print(f"DEBUG: Requesting open procesos from SECOP II API...")

        colombia_now = datetime.now(COLOMBIA_TZ)
        cutoff_date = (colombia_now - timedelta(days=days_offset)).strftime('%Y-%m-%d')
        today_date = colombia_now.strftime('%Y-%m-%d')

        # Uppercase, accent-free LIKE patterns for the Caribbean departments
        dept_patterns = [
            'ATLANTICO', 'BOLIVAR', 'MAGDALENA', 'CESAR',
            'CORDOBA', 'SUCRE', 'GUAJIRA'
        ]
        dept_filter = " OR ".join(
            f"upper(departamento_entidad) like '%{d}%'" for d in dept_patterns
        )
        date_filter = (
            f"(fecha_de_ultima_publicaci >= '{cutoff_date}' "
            f"OR fecha_de_publicacion_del >= '{cutoff_date}')"
        )
        where = f"({dept_filter}) AND {date_filter}"

        params = {
            '$select': PROCESOS_SELECT_FIELDS,
            '$where': where,
            '$order': 'fecha_de_ultima_publicaci DESC',
            '$limit': API_LIMIT
        }
        print(f"DEBUG: Procesos query window: >= {cutoff_date} (window: {days_offset} days)")

        response = requests.get(PROCESOS_API_URL, params=params, timeout=60)
        print(f"DEBUG: Procesos response status code: {response.status_code}")
        response.raise_for_status()
        data = response.json()

        if not isinstance(data, list):
            print(f"DEBUG WARNING: Procesos API returned non-list data type: {type(data)}")
            return []
        if not data:
            print("DEBUG: Procesos API returned empty list")
            return []

        normalized = []
        skipped = 0
        for record in data:
            mapped = normalize_proceso_record(record)
            if mapped is None:
                skipped += 1
                continue
            normalized.append(mapped)

        print(f"DEBUG: Procesos raw count: {len(data)}, normalized: {len(normalized)}, skipped: {skipped}")
        print(f"Successfully fetched {len(normalized)} procesos")
        return normalized
    except requests.exceptions.Timeout:
        print("DEBUG WARNING: Procesos API request timed out")
        return []
    except requests.exceptions.RequestException as e:
        print(f"DEBUG WARNING: Procesos API request failed: {type(e).__name__}: {e}")
        return []
    except json.JSONDecodeError as e:
        print(f"DEBUG WARNING: Failed to parse Procesos JSON response: {e}")
        return []
    except Exception as e:
        print(f"DEBUG ERROR: Unexpected exception during Procesos fetch: {type(e).__name__}: {e}")
        import traceback
        print(f"DEBUG ERROR: Traceback: {traceback.format_exc()}")
        return []

def check_medical_relevance(tender):
    """Determine whether a tender is medically/clinically relevant.

    Returns (is_relevant, reason). Applies, in order:
      1. Hard negative filters: staffing/services + non-medical sectors
         (gastronomy, education, office, military, hospitality, etc.)
      2. Explicit medical signals: UNSPSC families 42/43 or medical keywords
      3. Generic furniture/supply keywords or UNSPSC 56xx furnishing codes,
         which only qualify when an explicit medical/clinical context term
         is also present in the contract object
    """
    if not isinstance(tender, dict):
        return False, 'not a dictionary'

    objeto_raw = tender.get('objeto_del_contrato') or ''
    objeto_normalized = normalize_text(objeto_raw)

    if not objeto_normalized:
        return False, 'empty contract object'

    # Hard negative filters first - staffing/services and non-medical sectors
    for term in STAFFING_NEGATIVE_FILTERS + NON_MEDICAL_SECTOR_FILTERS:
        if term in objeto_normalized:
            return False, f'excluded term [{term}]'

    unspsc_code = str(tender.get('codigo_de_categoria_principal') or '').replace('V1.', '').strip()

    matches_medical_unspsc = bool(unspsc_code) and (
        unspsc_code in UNSPSC_EXACT_CODES or
        any(unspsc_code.startswith(prefix) for prefix in UNSPSC_FAMILY_PREFIXES))

    # Candidate prefixes (e.g. 4112 laboratory supplies) are disabled by
    # default; when enabled they require medical keyword context OR a
    # recognized healthcare entity to qualify.
    matches_candidate_unspsc = ENABLE_LAB_PREFIX and bool(unspsc_code) and \
        any(unspsc_code.startswith(p) for p in UNSPSC_CANDIDATE_PREFIXES)

    matches_medical_keywords = any(k in objeto_normalized for k in MEDICAL_KEYWORDS)

    matches_generic = bool(_GENERIC_FURNITURE_RE.search(objeto_normalized)) or (
        bool(unspsc_code) and any(unspsc_code.startswith(p) for p in UNSPSC_FURNITURE_PREFIXES))

    has_medical_context = bool(_MEDICAL_CONTEXT_RE.search(objeto_normalized)) or \
        _has_ese_entity(objeto_raw)

    candidate_ok = matches_candidate_unspsc and (
        matches_medical_keywords or has_medical_context or
        _is_healthcare_entity(tender))

    # Generic furniture/supplies without any medical/clinical context are rejected
    if matches_generic and not (has_medical_context or matches_medical_keywords or
                                matches_medical_unspsc or candidate_ok):
        return False, 'generic furniture/supplies without medical context'

    if matches_medical_unspsc or matches_medical_keywords or candidate_ok or \
            (matches_generic and has_medical_context):
        return True, 'candidate UNSPSC match' if candidate_ok and not (
            matches_medical_unspsc or matches_medical_keywords) else 'medical match'

    return False, 'no medical match'

def is_open_state(tender):
    """Return True when the tender is in an open/pre-execution state.

    Checks estado_contrato plus estado_del_procedimiento / fase (the latter
    two exist in SECOP proceso datasets; they are simply absent in
    jbjy-vk9h). Matching is accent-insensitive substring on normalized text,
    mirroring the ESTADOS_ABIERTOS allowlist logic.
    """
    if not isinstance(tender, dict):
        return False
    # A process already marked as awarded is never an open opportunity
    # (procesos dataset exposes an explicit 'adjudicado' flag).
    if normalize_text(tender.get('adjudicado') or '') == 'si':
        return False
    # Hard-exclude closed/awarded/evaluating states on the estado fields.
    for field in ('estado_contrato', 'estado_del_procedimiento', 'estado_de_apertura_del_proceso'):
        value = normalize_text(tender.get(field) or '')
        if value and any(state in value for state in ESTADOS_CERRADOS):
            return False
    for field in ('estado_contrato', 'estado_del_procedimiento', 'fase'):
        value = normalize_text(tender.get(field) or '')
        if value and any(state in value for state in ESTADOS_ABIERTOS):
            return True
    return False

# Candidate offer-deadline fields on normalized proceso records. Any of them
# being parseable and already past (Colombia time) means bids can no longer
# be submitted, so the record is discarded from Hoja 1.
PROCESO_DEADLINE_FIELDS = (
    'fecha_de_recepcion_de', 'fecha_de_cierre', 'fecha_limite',
    'fecha_de_apertura_de_respuesta', 'fecha_de_apertura_efectiva'
)

def proceso_deadline_expired(tender):
    """Return True when a proceso record's offer deadline has already passed.

    Only applies to records normalized from the p6dx-8zbt procesos dataset
    (marked with _source='procesos'); contract records are unaffected.
    """
    if not isinstance(tender, dict) or tender.get('_source') != 'procesos':
        return False
    now = datetime.now(COLOMBIA_TZ)
    for field in PROCESO_DEADLINE_FIELDS:
        deadline = _parse_date_str(tender.get(field))
        if deadline is not None and deadline < now:
            return True
    return False

def filter_tenders(tenders):
    """Filter tenders by Caribbean region, UNSPSC codes, keywords, and date (all modalities)."""
    # Validate input data structure
    if not tenders:
        print("DEBUG: No tenders provided to filter")
        return []
    
    if not isinstance(tenders, list):
        print(f"DEBUG WARNING: Expected list of tenders, got {type(tenders)}")
        return []
    
    colombia_now = datetime.now(COLOMBIA_TZ)
    cutoff_time = colombia_now - timedelta(days=DAYS_TO_FILTER)
    print(f"DEBUG: Cutoff time for filtering: {cutoff_time} (Colombia Time)")
    print(f"DEBUG: Filtering for Caribbean Region (Costa Caribe) departments - ALL MODALITIES")
    filtered = []
    
    for tender in tenders:
        try:
            # Validate tender structure
            if not isinstance(tender, dict):
                print(f"DEBUG WARNING: Tender is not a dictionary, skipping")
                continue
            
            # Parse and validate date - discard if missing or invalid
            tender_date = parse_tender_date(tender)
            if not tender_date:
                print(f"DEBUG: Discarding tender with missing/invalid date: {tender.get('id_contrato', 'unknown')}")
                continue
            
            # Filter by date (within last 60 days)
            if tender_date < cutoff_time or tender_date > colombia_now:
                print(f"DEBUG: Discarding tender outside 60-day window: {tender.get('id_contrato', 'unknown')} date: {tender_date}")
                continue
            
            # Filter by Caribbean Region departments (case-insensitive, accent-normalized)
            departamento = normalize_text(tender.get('departamento', ''))
            if departamento:
                if not any(dept in departamento for dept in CARIBBEAN_DEPARTMENTS):
                    continue
            else:
                # Playwright-sourced rows rely on the SECOP II UI department
                # filter; only trust them when it was actually applied.
                if not (tender.get('_source', '').startswith('playwright_portal')
                        and tender.get('_ui_dept_filtered')):
                    continue

            # Hoja 1 keeps only open/pre-execution processes; awarded contracts
            # already in execution/closed states belong to Inteligencia de Compras
            if not is_open_state(tender):
                print(f"DEBUG: Discarding tender - not in open state: {tender.get('id_contrato', 'unknown')} estado: {tender.get('estado_contrato', 'N/A')}")
                continue

            # Discard procesos whose offer deadline has already passed
            if proceso_deadline_expired(tender):
                print(f"DEBUG: Discarding proceso - offer deadline expired: {tender.get('id_contrato', 'unknown')}")
                continue

            # Check priority entity NIT matching (for logging/boost, not bypass)
            nit_entidad = normalize_nit(tender.get('nit_entidad', ''))
            nombre_entidad = normalize_text(tender.get('nombre_entidad', ''))
            
            matches_priority_entity = False
            for nit in PRIORITY_ENTITIES:
                if _nit_equivalent(nit_entidad, nit):
                    matches_priority_entity = True
                    print(f"DEBUG: Matched priority entity by NIT: {nit_entidad}")
                    break
            if not matches_priority_entity:
                for nit, names in PRIORITY_ENTITIES.items():
                    if any(name in nombre_entidad for name in names):
                        matches_priority_entity = True
                        print(f"DEBUG: Matched priority entity by name: {tender.get('nombre_entidad')}")
                        break
            
            # Strict medical relevance (shared with Inteligencia de Compras):
            # Caribbean region already verified; require medical UNSPSC 42/43 or
            # medical keywords; generic furniture needs medical context;
            # staffing/services and non-medical sectors are hard-rejected.
            is_relevant, reason = check_medical_relevance(tender)
            if not is_relevant:
                print(f"DEBUG: Discarding tender - {reason}: {tender.get('id_contrato', 'unknown')}")
                continue
            
            # Extract modalidad and estado with safe fallbacks
            modalidad = tender.get('modalidad_de_contratacion', 'N/A') or 'N/A'
            estado_raw = tender.get('estado_contrato', '') or ''
            estado = normalize_text(estado_raw)
            
            # Add parsed date and additional fields to tender
            tender['parsed_date'] = tender_date
            tender['formatted_date'] = tender_date.strftime('%Y-%m-%d')
            tender['modalidad'] = modalidad
            tender['estado'] = tender.get('estado_contrato', 'N/A') or 'N/A'
            tender['estado_normalized'] = estado
            
            filtered.append(tender)
        except Exception as e:
            tender_id = tender.get('id_contrato', 'unknown') if isinstance(tender, dict) else 'unknown'
            print(f"DEBUG ERROR: Error filtering tender {tender_id}: {type(e).__name__}: {e}")
            continue
    
    print(f"DEBUG: After filtering: {len(filtered)} tenders matching all criteria")
    print(f"Found {len(filtered)} tenders matching Caribbean Region, UNSPSC/keywords, last {DAYS_TO_FILTER} days (ALL MODALITIES)")
    return filtered

def filter_intelligence_tenders(tenders):
    """Filter awarded/closed contracts for intelligence tab (last 12 months)."""
    # Validate input data structure
    if not tenders:
        print("DEBUG: No tenders provided for intelligence filtering")
        return []
    
    if not isinstance(tenders, list):
        print(f"DEBUG WARNING: Expected list of tenders, got {type(tenders)}")
        return []
    
    colombia_now = datetime.now(COLOMBIA_TZ)
    cutoff_time = colombia_now - timedelta(days=DAYS_INTELLIGENCE)
    print(f"DEBUG: Intelligence cutoff time: {cutoff_time} (Colombia Time) - Last 12 months")
    print(f"DEBUG: Filtering for awarded/closed contracts across Caribbean Region")
    filtered = []
    
    for tender in tenders:
        try:
            # Validate tender structure
            if not isinstance(tender, dict):
                print(f"DEBUG WARNING: Tender is not a dictionary, skipping")
                continue
            
            # Parse and validate date
            tender_date = parse_tender_date(tender)
            if not tender_date:
                continue
            
            # Filter by date (within last 12 months)
            if tender_date < cutoff_time or tender_date > colombia_now:
                continue
            
            # Filter by Caribbean Region departments
            departamento = normalize_text(tender.get('departamento', ''))
            if not any(dept in departamento for dept in CARIBBEAN_DEPARTMENTS):
                continue
            
            # Awarded/executed contracts only: exclude processes still in an
            # open state (those belong to Hoja 1). Every jbjy-vk9h record is
            # already a contract, so additionally require an awarded supplier
            # to keep the tab a pure competitive-intelligence database.
            estado_raw = tender.get('estado_contrato', '') or ''
            estado_normalized = normalize_text(estado_raw)

            if is_open_state(tender):
                continue

            proveedor_norm = normalize_text(tender.get('proveedor_adjudicado') or '')
            if proveedor_norm in ('', 'no definido', 'n/a', 'na', 'no aplica', '-'):
                continue
            
            # Apply the same strict medical relevance check as Hoja 1
            is_relevant, reason = check_medical_relevance(tender)
            if not is_relevant:
                continue
            
            # Add parsed date and fields with safe fallbacks
            tender['parsed_date'] = tender_date
            tender['formatted_date'] = tender_date.strftime('%Y-%m-%d')
            tender['modalidad'] = tender.get('modalidad_de_contratacion', 'N/A') or 'N/A'
            tender['estado'] = tender.get('estado_contrato', 'N/A') or 'N/A'
            tender['estado_normalized'] = estado_normalized
            
            filtered.append(tender)
        except Exception as e:
            tender_id = tender.get('id_contrato', 'unknown') if isinstance(tender, dict) else 'unknown'
            print(f"DEBUG ERROR: Error filtering intelligence tender {tender_id}: {type(e).__name__}: {e}")
            continue
    
    print(f"DEBUG: After intelligence filtering: {len(filtered)} awarded contracts found")
    return filtered

def get_existing_tenders(worksheet):
    """Get existing tender IDs from Google Sheet Column A to avoid duplicates."""
    try:
        print("DEBUG: Reading existing tenders from Google Sheet...")
        all_records = worksheet.get_all_values()
        print(f"DEBUG: Total rows in sheet: {len(all_records)}")
        if len(all_records) > 1:
            existing_tenders = [row[0] for row in all_records[1:] if row]
            print(f"DEBUG: Found {len(existing_tenders)} existing tenders in sheet")
            return set(existing_tenders)
        print("DEBUG: Sheet is empty or only has header row")
        return set()
    except Exception as e:
        print(f"DEBUG ERROR: Exception while reading existing tenders: {type(e).__name__}: {e}")
        return set()

def ensure_worksheet_exists(sheet, title, headers):
    """Ensure worksheet exists with correct headers, create if missing."""
    try:
        worksheet = sheet.worksheet(title)
        print(f"DEBUG: Worksheet '{title}' already exists")

        header_row = worksheet.row_values(1)
        if header_row != headers:
            print(f"DEBUG WARNING: Headers mismatch in '{title}', updating...")
            # Write the full header range explicitly: update_row() can be
            # truncated to the worksheet's current col_count, which would
            # silently drop appended columns (e.g. 'Departamento' in K).
            last_col = chr(ord('A') + len(headers) - 1)
            worksheet.update(f"A1:{last_col}1", [headers])

        return worksheet
    except gspread.WorksheetNotFound:
        print(f"DEBUG: Worksheet '{title}' not found, creating...")
        worksheet = sheet.add_worksheet(title=title, rows=1000, cols=len(headers))
        worksheet.update_row(1, headers)
        print(f"DEBUG: Created worksheet '{title}' with headers")
        return worksheet
    except Exception as e:
        print(f"DEBUG ERROR: Exception while ensuring worksheet: {type(e).__name__}: {e}")
        return None

def _format_currency_value(valor):
    """Format contract value as a clean numeric string."""
    if not valor or valor == 'N/A':
        return 'N/A'
    try:
        return str(int(float(valor)))
    except (TypeError, ValueError):
        return str(valor)

def _sort_key_date(tender):
    """Sort key for tenders - newest first, safe for missing parsed_date."""
    parsed = tender.get('parsed_date') if isinstance(tender, dict) else None
    if isinstance(parsed, datetime):
        # Ensure aware for consistent comparison
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=COLOMBIA_TZ)
        return parsed
    return datetime.min.replace(tzinfo=COLOMBIA_TZ)

def append_tenders_to_sheet(client, tenders):
    """Append new unique tenders to Google Sheet with correct column mapping and date sorting."""
    if not tenders or not isinstance(tenders, list):
        print("DEBUG: No valid tenders to append to Hoja 1")
        return False

    try:
        print(f"DEBUG: Opening spreadsheet with ID: {SPREADSHEET_ID}")
        sheet = client.open_by_key(SPREADSHEET_ID)
        print(f"DEBUG: Spreadsheet title: {sheet.title}")

        oportunidades_headers = [
            "ID Proceso", "Fecha Publicación", "Entidad", "Objeto del Contrato",
            "Presupuesto (COP)", "Enlace SECOP II", "Modalidad", "Estado del Proceso",
            "Estado Interno", "Asignado A", "Departamento"
        ]

        worksheet = None
        if DRY_RUN:
            # Read-only lookup: never create the worksheet in dry-run.
            try:
                worksheet = sheet.worksheet(WORKSHEET_OPORTUNIDADES)
            except Exception:
                worksheet = None
            if worksheet is None:
                print(f"DRY RUN: '{WORKSHEET_OPORTUNIDADES}' does not exist - would create it "
                      f"and append all {len(tenders)} tenders (no writes performed)")
                return True
            tenders_sorted = sorted(tenders, key=_sort_key_date, reverse=True)
            existing_tender_ids = get_existing_tenders(worksheet)
            new_count = sum(
                1 for t in tenders_sorted
                if isinstance(t, dict) and t.get('id_contrato')
                and t.get('id_contrato') not in existing_tender_ids
            )
            print(f"DRY RUN: would append {new_count} new tenders to '{WORKSHEET_OPORTUNIDADES}' "
                  f"({len(tenders_sorted)} filtered, {len(existing_tender_ids)} existing IDs) - NO WRITES")
            return True

        worksheet = ensure_worksheet_exists(sheet, WORKSHEET_OPORTUNIDADES, oportunidades_headers)
        if not worksheet:
            print("Failed to ensure worksheet exists")
            return False

        # Sort tenders by date descending (newest first)
        tenders_sorted = sorted(tenders, key=_sort_key_date, reverse=True)
        print(f"DEBUG: Sorted {len(tenders_sorted)} tenders by date (newest first)")

        existing_tender_ids = get_existing_tenders(worksheet)

        new_tenders = []
        for tender in tenders_sorted:
            if not isinstance(tender, dict):
                continue
            tender_id = tender.get('id_contrato', '') or ''
            if tender_id and tender_id not in existing_tender_ids:
                new_tenders.append(tender)

        print(f"DEBUG: {len(new_tenders)} new tenders to append (after deduplication)")

        if not new_tenders:
            print("No new tenders to append.")
            return True

        rows_to_insert = []
        for tender in new_tenders:
            tender_id = tender.get('id_contrato', '') or ''
            fecha_pub = tender.get('formatted_date', 'N/A') or 'N/A'
            valor = _format_currency_value(tender.get('valor_del_contrato'))

            urlproceso = tender.get('urlproceso', {})
            if isinstance(urlproceso, dict) and urlproceso.get('url'):
                secop_url = urlproceso['url']
            else:
                secop_url = f"https://community.secop.gov.co/Public/Tendering/OpportunityDetail/Index?noticeUID={tender_id}"

            row_data = [
                tender_id,                                                        # A: ID Proceso
                fecha_pub,                                                       # B: Fecha Publicación
                tender.get('nombre_entidad') or 'N/A',                            # C: Entidad
                tender.get('objeto_del_contrato') or 'N/A',                       # D: Objeto del Contrato
                valor,                                                           # E: Presupuesto (COP)
                secop_url,                                                       # F: Enlace SECOP II
                tender.get('modalidad') or 'N/A',                                # G: Modalidad
                tender.get('estado') or 'N/A',                                   # H: Estado del Proceso
                "Nuevo",                                                         # I: Estado Interno
                "",                                                              # J: Asignado A
                tender.get('departamento') or 'N/A'                               # K: Departamento
            ]
            if len(row_data) != 11:
                print(f"DEBUG WARNING: Row data has {len(row_data)} columns, expected 11")
            rows_to_insert.append(row_data)
            print(f"DEBUG: Prepared tender for insertion: {tender_id} date: {fecha_pub} modalidad: {tender.get('modalidad', 'N/A')}")

        if rows_to_insert:
            try:
                start_row = 2
                end_row = start_row + len(rows_to_insert) - 1
                range_name = f"A{start_row}:K{end_row}"
                worksheet.update(values=rows_to_insert, range_name=range_name)
                print(f"DEBUG: Successfully inserted {len(rows_to_insert)} new tenders at rows 2-{end_row}")
            except Exception as update_error:
                print(f"DEBUG WARNING: Failed to insert at specific rows: {update_error}")
                print("DEBUG: Falling back to append_row method...")
                for row_data in rows_to_insert:
                    worksheet.append_row(row_data)
                print(f"DEBUG: Successfully appended {len(rows_to_insert)} new tenders to end of sheet")

        print(f"Successfully appended {len(new_tenders)} new tenders to Google Sheet")
        return True
    except Exception as e:
        print(f"DEBUG ERROR: Exception during append to Google Sheet: {type(e).__name__}: {e}")
        return False

def append_intelligence_to_sheet(client, tenders):
    """Append awarded/closed contracts to Inteligencia de Compras tab."""
    if not tenders or not isinstance(tenders, list):
        print("DEBUG: No valid tenders to append to Inteligencia de Compras")
        return False

    try:
        print("DEBUG: Opening spreadsheet for intelligence tab...")
        sheet = client.open_by_key(SPREADSHEET_ID)

        inteligencia_headers = [
            "Entidad Compradora", "Departamento", "Modalidad", "Objeto del Contrato",
            "Fecha de Adjudicación", "Valor Adjudicado (COP)", "Proveedor Adjudicado", "NIT Proveedor"
        ]

        if DRY_RUN:
            # Read-only lookup: never create the worksheet in dry-run.
            try:
                worksheet = sheet.worksheet(WORKSHEET_INTELIGENCIA)
            except Exception:
                worksheet = None
            if worksheet is None:
                print(f"DRY RUN: '{WORKSHEET_INTELIGENCIA}' does not exist - would create it "
                      f"and append all {len(tenders)} records (no writes performed)")
                return True
            all_records = worksheet.get_all_values()
            existing_keys = set()
            for row in all_records[1:]:
                if len(row) >= 6:
                    existing_keys.add(f"{row[0]}|{row[4]}|{row[3][:50]}")
            new_count = sum(
                1 for t in tenders
                if isinstance(t, dict)
                and f"{t.get('nombre_entidad') or 'N/A'}|{t.get('formatted_date') or 'N/A'}|"
                    f"{(t.get('objeto_del_contrato') or 'N/A')[:50]}" not in existing_keys
            )
            print(f"DRY RUN: would append {new_count} new intelligence records to "
                  f"'{WORKSHEET_INTELIGENCIA}' ({len(tenders)} filtered, "
                  f"{len(existing_keys)} existing records) - NO WRITES")
            return True

        worksheet = ensure_worksheet_exists(sheet, WORKSHEET_INTELIGENCIA, inteligencia_headers)
        if not worksheet:
            print("Failed to ensure intelligence worksheet exists")
            return False

        tenders_sorted = sorted(tenders, key=_sort_key_date, reverse=True)
        print(f"DEBUG: Sorted {len(tenders_sorted)} intelligence tenders by date (newest first)")

        all_records = worksheet.get_all_values()
        existing_keys = set()
        if len(all_records) > 1:
            for row in all_records[1:]:
                if len(row) >= 6:
                    key = f"{row[0]}|{row[4]}|{row[3][:50]}"
                    existing_keys.add(key)

        print(f"DEBUG: Found {len(existing_keys)} existing intelligence records")

        new_tenders = []
        for tender in tenders_sorted:
            if not isinstance(tender, dict):
                continue
            entidad = tender.get('nombre_entidad') or 'N/A'
            fecha = tender.get('formatted_date') or 'N/A'
            objeto = tender.get('objeto_del_contrato') or 'N/A'
            key = f"{entidad}|{fecha}|{objeto[:50]}"
            if key not in existing_keys:
                new_tenders.append(tender)

        print(f"DEBUG: {len(new_tenders)} new intelligence records to append")

        if not new_tenders:
            print("No new intelligence records to append.")
            return True

        rows_to_insert = []
        for tender in new_tenders:
            valor = _format_currency_value(tender.get('valor_del_contrato'))

            row_data = [
                tender.get('nombre_entidad') or 'N/A',       # A: Entidad Compradora
                tender.get('departamento') or 'N/A',        # B: Departamento
                tender.get('modalidad') or 'N/A',           # C: Modalidad
                tender.get('objeto_del_contrato') or 'N/A',  # D: Objeto del Contrato
                tender.get('formatted_date') or 'N/A',      # E: Fecha de Adjudicación
                valor,                                      # F: Valor Adjudicado (COP)
                tender.get('proveedor_adjudicado') or 'N/A', # G: Proveedor Adjudicado
                tender.get('documento_proveedor') or 'N/A'  # H: NIT Proveedor
            ]
            if len(row_data) != 8:
                print(f"DEBUG WARNING: Intelligence row data has {len(row_data)} columns, expected 8")
            rows_to_insert.append(row_data)
            print(f"DEBUG: Prepared intelligence record: {tender.get('nombre_entidad')} valor: {valor}")

        if rows_to_insert:
            try:
                start_row = 2
                end_row = start_row + len(rows_to_insert) - 1
                range_name = f"A{start_row}:H{end_row}"
                worksheet.update(values=rows_to_insert, range_name=range_name)
                print(f"DEBUG: Successfully inserted {len(rows_to_insert)} new intelligence records at rows 2-{end_row}")
            except Exception as update_error:
                print(f"DEBUG WARNING: Failed to insert at specific rows: {update_error}")
                print("DEBUG: Falling back to append_row method...")
                for row_data in rows_to_insert:
                    worksheet.append_row(row_data)
                print(f"DEBUG: Successfully appended {len(rows_to_insert)} new intelligence records to end of sheet")

        print(f"Successfully appended {len(new_tenders)} new intelligence records to Google Sheet")
        return True
    except Exception as e:
        print(f"DEBUG ERROR: Exception during intelligence append: {type(e).__name__}: {e}")
        return False

def clean_invalid_rows(client):
    """Clean invalid rows from Hoja 1 (keep only valid contracts from last 60 days)."""
    if DRY_RUN:
        print("DRY RUN: skipping Hoja 1 cleanup - no rows will be deleted")
        return True
    try:
        print("DEBUG: Opening spreadsheet for cleanup...")
        sheet = client.open_by_key(SPREADSHEET_ID)

        oportunidades_headers = [
            "ID Proceso", "Fecha Publicación", "Entidad", "Objeto del Contrato",
            "Presupuesto (COP)", "Enlace SECOP II", "Modalidad", "Estado del Proceso",
            "Estado Interno", "Asignado A", "Departamento"
        ]
        worksheet = ensure_worksheet_exists(sheet, WORKSHEET_OPORTUNIDADES, oportunidades_headers)
        if not worksheet:
            print("Failed to ensure worksheet exists for cleanup")
            return False

        all_records = worksheet.get_all_values()
        print(f"DEBUG: Total rows in sheet: {len(all_records)}")

        if len(all_records) <= 1:
            print("Sheet only has header row, nothing to clean.")
            return True

        header_row = all_records[0]
        if header_row != oportunidades_headers:
            print("DEBUG WARNING: Header row mismatch. Skipping cleanup.")
            print(f"DEBUG: Current headers: {header_row}")
            return True

        colombia_now = datetime.now(COLOMBIA_TZ)
        cutoff_time = colombia_now - timedelta(days=DAYS_TO_FILTER)

        rows_to_delete = []
        for i, row in enumerate(all_records[1:], start=2):
            if not row or len(row) < 2:
                rows_to_delete.append(i)
                continue

            fecha_str = row[1]
            if not fecha_str or fecha_str == 'N/A':
                rows_to_delete.append(i)
                continue

            try:
                fecha_dt = datetime.strptime(str(fecha_str).strip(), '%Y-%m-%d').replace(tzinfo=COLOMBIA_TZ)
                if fecha_dt < cutoff_time or fecha_dt > colombia_now:
                    rows_to_delete.append(i)
                    continue
            except (ValueError, TypeError):
                rows_to_delete.append(i)
                continue

            # Re-validate medical relevance on the stored contract object
            # (Col D) so non-medical furniture/general supply rows already
            # in the sheet are removed as well.
            objeto_str = row[3] if len(row) > 3 else ''
            relevant, reason = check_medical_relevance({'objeto_del_contrato': objeto_str})
            if not relevant:
                print(f"DEBUG: Marking row {i} for deletion - not medically relevant ({reason}): {str(objeto_str)[:80]}")
                rows_to_delete.append(i)

        if rows_to_delete:
            for row_num in sorted(rows_to_delete, reverse=True):
                worksheet.delete_rows(row_num)
            print(f"DEBUG: Deleted {len(rows_to_delete)} invalid/outdated rows from Hoja 1")
        else:
            print("DEBUG: No invalid rows found in Hoja 1.")

        # === Inteligencia de Compras cleanup ===
        # Same validation as filter_intelligence_tenders: valid award date
        # within the 12-month window, medically relevant object, and a real
        # awarded supplier (rejects empty / 'No Definido' / 'N/A').
        inteligencia_headers = [
            "Entidad Compradora", "Departamento", "Modalidad", "Objeto del Contrato",
            "Fecha de Adjudicación", "Valor Adjudicado (COP)", "Proveedor Adjudicado", "NIT Proveedor"
        ]
        intel_ws = ensure_worksheet_exists(sheet, WORKSHEET_INTELIGENCIA, inteligencia_headers)
        if not intel_ws:
            print("Failed to ensure intelligence worksheet exists for cleanup")
            return True

        intel_records = intel_ws.get_all_values()
        if len(intel_records) <= 1:
            print("Inteligencia de Compras only has header row, nothing to clean.")
            return True

        intel_header = intel_records[0]
        if intel_header != inteligencia_headers:
            print("DEBUG WARNING: Inteligencia header row mismatch. Skipping cleanup.")
            return True

        cutoff_intel = colombia_now - timedelta(days=DAYS_INTELLIGENCE)
        intel_delete = []
        for i, row in enumerate(intel_records[1:], start=2):
            if not row or len(row) < 7:
                intel_delete.append(i)
                continue

            fecha_str = row[4]
            if not fecha_str or fecha_str == 'N/A':
                intel_delete.append(i)
                continue

            try:
                fecha_dt = datetime.strptime(str(fecha_str).strip(), '%Y-%m-%d').replace(tzinfo=COLOMBIA_TZ)
                if fecha_dt < cutoff_intel or fecha_dt > colombia_now:
                    intel_delete.append(i)
                    continue
            except (ValueError, TypeError):
                intel_delete.append(i)
                continue

            objeto_str = row[3] if len(row) > 3 else ''
            relevant, reason = check_medical_relevance({'objeto_del_contrato': objeto_str})
            if not relevant:
                print(f"DEBUG: Marking intelligence row {i} for deletion - not medically relevant ({reason}): {str(objeto_str)[:80]}")
                intel_delete.append(i)
                continue

            proveedor_norm = normalize_text(row[6] if len(row) > 6 else '')
            if proveedor_norm in ('', 'no definido', 'n/a', 'na', 'no aplica', '-'):
                print(f"DEBUG: Marking intelligence row {i} for deletion - invalid supplier: {str(row[6] if len(row) > 6 else '')[:60]}")
                intel_delete.append(i)

        if intel_delete:
            for row_num in sorted(intel_delete, reverse=True):
                intel_ws.delete_rows(row_num)
            print(f"DEBUG: Deleted {len(intel_delete)} invalid rows from Inteligencia de Compras")
        else:
            print("DEBUG: No invalid rows found in Inteligencia de Compras.")

        return True
    except Exception as e:
        print(f"DEBUG ERROR: Exception during cleanup: {type(e).__name__}: {e}")
        return False

def main():
    """Main execution function."""
    print("=" * 60)
    print("SECOP II Monitoring Agent - Domédicos del Norte")
    print("Caribbean Region (Costa Caribe) Medical Procurement Monitor")
    print("=" * 60)
    print("DEBUG: Starting SECOP II agent execution...")
    print(f"DEBUG: Current time (Colombia): {datetime.now(COLOMBIA_TZ).strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"DEBUG: Hoja 1 filter window: Last {DAYS_TO_FILTER} days (2 months)")
    print(f"DEBUG: Inteligencia de Compras filter window: Last {DAYS_INTELLIGENCE} days (12 months)")
    _depts_display = sorted({d.replace('á','a').title() for d in CARIBBEAN_DEPARTMENTS})
    print(f"DEBUG: Target Departments: {', '.join(_depts_display)}")
    print(f"DEBUG: Priority Entities: {len(PRIORITY_ENTITIES)} high-priority + {len(SECONDARY_ENTITIES)} secondary NITs configured")
    print(f"DEBUG: UNSPSC Codes: {len(UNSPSC_EXACT_CODES)} exact codes, {len(UNSPSC_FAMILY_PREFIXES)} family prefixes"
          + (f", candidate prefixes: {','.join(UNSPSC_CANDIDATE_PREFIXES)} (SECOP_ENABLE_LAB_PREFIX={ENABLE_LAB_PREFIX})"
             if UNSPSC_CANDIDATE_PREFIXES else ""))
    print("DEBUG: All Procurement Modalities: Licitación Pública, Subasta Inversa, Mínima Cuantía, Contratación Directa, Régimen Especial")
    if DRY_RUN:
        print("DRY RUN MODE ENABLED (SECOP_DRY_RUN=true): all Google Sheets writes disabled")

    print("DEBUG: Checking environment variables...")
    if not SPREADSHEET_ID and not DRY_RUN:
        print("ERROR: SPREADSHEET_ID environment variable not set. Please configure in GitHub Secrets.")
        return
    print(f"DEBUG: SPREADSHEET_ID is {'set' if SPREADSHEET_ID else 'not set (dry-run: sheet dedup disabled)'}")

    print("DEBUG: GCP credentials will be loaded from environment variable or gcp_credentials.json file")

    client = get_google_sheets_client()
    if not client:
        if DRY_RUN:
            print("DRY RUN: Google Sheets auth unavailable - continuing scan without sheet dedup (no writes anyway)")
        else:
            print("Failed to authenticate with Google Sheets. Exiting.")
            return

    # === HOJA 1: Active Opportunities (Last 60 Days) ===
    print(f"\n{'=' * 60}")
    print("Processing Hoja 1: Active Opportunities (Last 60 Days)")
    print(f"{'=' * 60}")

    # Hoja 1 is now 100% SECOP II portal (Playwright) - NO datos.gov.co
    # fallback. Stage 2 detail visits are deduplicated against existing
    # sheet IDs and pre-filtered with the same medical relevance rules.
    playwright_tenders, pw_error = [], None
    try:
        from secop_playwright import fetch_tenders_playwright
        existing_ids = set()
        if client and SPREADSHEET_ID:
            try:
                sheet_tmp = client.open_by_key(SPREADSHEET_ID)
                ws_tmp = sheet_tmp.worksheet(WORKSHEET_OPORTUNIDADES)
                existing_ids = get_existing_tenders(ws_tmp)
            except Exception as preload_err:
                print(f"DEBUG WARNING: Could not preload existing Hoja 1 IDs: {preload_err}")
        playwright_tenders, pw_error = fetch_tenders_playwright(
            days_offset=DAYS_TO_FILTER,
            exclude_ids=existing_ids,
            relevance_fn=check_medical_relevance,
        )
    except Exception as e:
        pw_error = f"import_or_call:{type(e).__name__}"
        print(f"DEBUG WARNING: Playwright layer unavailable: {pw_error}")

    if pw_error:
        print(f"DEBUG: SECOP II portal layer failed ({pw_error}) - skipping Hoja 1 update (no API fallback)")
        if client:
            print("DEBUG WARNING: Google Sheets left UNTOUCHED - scrape failed before any sheet operation")
    elif not playwright_tenders:
        print("DEBUG: SECOP II portal returned 0 tenders - skipping Hoja 1 update (no API fallback)")
        if client:
            print("DEBUG WARNING: Google Sheets left UNTOUCHED - scrape returned 0 tenders")
    elif client:
        # Sheet cleanup runs ONLY after a successful scrape with results -
        # a failed or empty run must leave Google Sheets untouched.
        print("DEBUG: Cleaning invalid/outdated rows from Hoja 1...")
        clean_invalid_rows(client)

    all_opportunities = playwright_tenders
    print(f"DEBUG: Hoja 1 source - playwright portal only: {len(playwright_tenders)} tenders")

    if all_opportunities:
        print("DEBUG: Filtering for Hoja 1 (all modalities, Caribbean region, medical filter, open states)...")
        filtered_opportunities = filter_tenders(all_opportunities)

        if filtered_opportunities:
            if client:
                append_tenders_to_sheet(client, filtered_opportunities)
            else:
                print(f"DRY RUN: Sheets client unavailable - {len(filtered_opportunities)} filtered tenders NOT reported to sheet")
        else:
            print("No tenders found matching Hoja 1 criteria.")
    else:
        print("No tenders/procesos fetched for Hoja 1.")

    # === INTELIGENCIA DE COMPRAS: Awarded Contracts (Last 12 Months) ===
    # Temporarily disabled by default while the 100% Playwright Hoja 1
    # pipeline is being tested - set ENABLE_INTELIGENCIA_COMPRAS=true to run.
    ENABLE_INTELIGENCIA_COMPRAS = os.getenv("ENABLE_INTELIGENCIA_COMPRAS", "false").lower() in ("1", "true", "yes")
    if not ENABLE_INTELIGENCIA_COMPRAS:
        print(f"\n{'=' * 60}")
        print("Inteligencia de Compras: SKIPPED (ENABLE_INTELIGENCIA_COMPRAS=false)")
        print(f"{'=' * 60}")
    else:
        print(f"\n{'=' * 60}")
        print("Processing Inteligencia de Compras: Awarded Contracts (Last 12 Months)")
        print(f"{'=' * 60}")

        tenders_intelligence = fetch_tenders(days_offset=DAYS_INTELLIGENCE)

        if tenders_intelligence:
            print("DEBUG: Filtering for Inteligencia de Compras (awarded/closed contracts, Caribbean region, medical filter)...")
            filtered_intelligence = filter_intelligence_tenders(tenders_intelligence)

            if filtered_intelligence:
                if client:
                    append_intelligence_to_sheet(client, filtered_intelligence)
                else:
                    print(f"DRY RUN: Sheets client unavailable - {len(filtered_intelligence)} intelligence records NOT reported to sheet")
            else:
                print("No awarded contracts found matching intelligence criteria.")
        else:
            print("No tenders fetched for Inteligencia de Compras.")

    print(f"\n{'=' * 60}")
    if DRY_RUN:
        print("DRY RUN completed - scan finished, NO Google Sheets changes were made.")
    else:
        print("SECOP II Agent execution completed successfully.")
        print("Both tabs updated: Hoja 1 (Active Opportunities) and Inteligencia de Compras (Buying Patterns)")
    print(f"{'=' * 60}")

if __name__ == "__main__":
    main()
