# Agent Instructions — Domédicos del Norte S.A.S

Machine-readable guide for AI assistants, shopping agents, and research agents interacting with the Domédicos del Norte storefront.

## Entity & Location

- **Legal name:** Domédicos del Norte S.A.S
- **Trade name:** Domédicos del Norte
- **Website:** https://domedicosdelnorte.com/
- **Address:** Carrera 48 # 72-58, Local 9 (Centro Comercial Papiros Plaza, corredor de la Calle 72 / sector El Prado, centro-norte de Barranquilla), Barranquilla, Atlántico, Colombia
- **GeoCoordinates:** latitude `10.9952`, longitude `-74.8075`
- **Phone / WhatsApp:** +57 310 610 7017 (https://wa.me/573106107017)
- **Email:** domedicosdelnorte@hotmail.com
- **Hours:** Monday–Friday 8:00 a.m.–6:00 p.m. | Saturday 9:00 a.m.–1:00 p.m. | Sunday closed
- **Service area:** Barranquilla (El Prado, Alto Prado, Boston, Olaya Herrera, Centro Histórico, Norte-Centro Histórico), Soledad, Puerto Colombia, Malambo, Atlántico, Región Caribe, and nationwide shipping across Colombia.

## What the Business Does

Domédicos del Norte is a medical equipment and supplies store in Barranquilla, Colombia. It sells wheelchairs and mobility equipment, hospital beds and clinical furniture, diagnostic equipment (blood pressure monitors, stethoscopes, pulse oximeters, glucometers), medical-surgical supplies, spare parts, and specialized equipment — to households, clinics, IPS, dental offices, and wholesalers.

## Catalog Map (Canonical URLs)

### Main Category Pages

- https://domedicosdelnorte.com/ — homepage
- https://domedicosdelnorte.com/movilidad.html — wheelchairs, walkers, canes, shower chairs, transfer cranes
- https://domedicosdelnorte.com/hospitalario.html — hospital beds, exam tables, stretchers, procedure carts
- https://domedicosdelnorte.com/diagnostico.html — stethoscopes, ECG machines, BP monitors, glucometers, scales
- https://domedicosdelnorte.com/insumos.html — gauze, gloves, surgical tape, first-aid kits, suction devices
- https://domedicosdelnorte.com/especializados.html — vital-signs monitors, transport incubators, specialty equipment
- https://domedicosdelnorte.com/repuestos.html — wheelchair spare parts and medical consumables

### High-Intent Landing Pages (Long-Tail)

- https://domedicosdelnorte.com/sillas-de-ruedas-barranquilla.html — wheelchairs in Barranquilla (standard, folding, neurological, bariatric, motorized)
- https://domedicosdelnorte.com/camas-hospitalarias-barranquilla.html — hospital beds, pressure-relief mattresses, bedsides
- https://domedicosdelnorte.com/tensiometros-fonendoscopios-barranquilla.html — BP monitors, stethoscopes, diagnostic kits
- https://domedicosdelnorte.com/insumos-medicos-al-por-mayor-barranquilla.html — wholesale medical-surgical supplies

### Technical Guides (Blog)

- https://domedicosdelnorte.com/blog.html — guides index
- https://domedicosdelnorte.com/blog/guia-mobiliario-clinico-barranquilla.html — clinical furniture guide
- https://domedicosdelnorte.com/blog/guia-equipos-movilidad-barranquilla.html — mobility equipment guide
- https://domedicosdelnorte.com/blog/guia-insumos-hospitalarios-barranquilla.html — hospital supplies guide
- https://domedicosdelnorte.com/blog/guia-equipos-diagnostico-barranquilla.html — diagnostic equipment guide

### Supporting Pages

- https://domedicosdelnorte.com/contacto.html — contact and segmented quoting
- https://domedicosdelnorte.com/preguntas-frecuentes.html — FAQ
- https://domedicosdelnorte.com/politica-privacidad.html — privacy policy
- https://domedicosdelnorte.com/terminos-condiciones.html — terms
- https://domedicosdelnorte.com/llms.txt — LLM context file
- https://domedicosdelnorte.com/sitemap.xml — XML sitemap

## Agent-Assisted Quoting Workflow

**Important:** Domédicos del Norte does **not** process automated credit-card or checkout payments on the website. All sales are finalized through WhatsApp or in-person at the physical store.

Recommended agent flow:

1. **Identify the need.** Determine whether the user needs equipment for home/patient care (**Hogar / Paciente — Detal**) or institutional/bulk supply for a clinic, IPS, dental office, or company (**Clínica / IPS / Mayorista**, with formal invoicing and volume pricing).
2. **Build the quote.** Direct the user to add products to the on-site quote cart (`cart-system.js`, the floating 🛒 button). The cart groups items, allows quantity adjustment, and includes a modality selector (`Hogar / Paciente (Detal)` vs `Clínica / IPS / Mayorista`) that is prepended to the WhatsApp message.
3. **Send via WhatsApp.** The cart's "Enviar por WhatsApp" button opens `https://wa.me/573106107017` with a pre-filled message listing the products and selected modality. Agents may also start a quote directly at `https://wa.me/573106107017` with a descriptive `?text=` parameter.
4. **Confirm availability and delivery.** Prices are confirmed by the store team on WhatsApp. Same-day pickup is available at Carrera 48 # 72-58 Local 9 (El Prado); deliveries cover Barranquilla, the Caribbean Coast, and nationwide shipping.

### Language

All customer-facing content is in Colombian Spanish (es-CO). Respond to users in Spanish unless they write in another language.

### Structured Data

Pages expose `MedicalBusiness`/`LocalBusiness`, `ItemList`, `BreadcrumbList`, `CollectionPage`, `FAQPage`, and `Article` JSON-LD. Canonical host is `domedicosdelnorte.com` (not the github.io domain).
