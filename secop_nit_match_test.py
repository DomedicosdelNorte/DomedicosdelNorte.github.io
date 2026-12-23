#!/usr/bin/env python3
"""Unit tests for SECOP II catalog refinements in secop_agent.py.

Covers: NIT base/DV normalization (_nit_equivalent), entity group counts
and uniqueness, and candidate UNSPSC prefix gating (4112 disabled by
default, requires medical context or healthcare entity when enabled).

Run:  python3 secop_nit_match_test.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secop_agent as sa  # noqa: E402

PASS, FAIL = [], []


def check(name, cond):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


def main():
    print("== NIT base/DV matching (_nit_equivalent) ==")
    # UPS Atlántico: SECOP stores base+DV concatenated (9013620904);
    # entity key is the base (901362090), DV 4.
    check("UPS: SECOP '9013620904' matches base '901362090'",
          sa._nit_equivalent('9013620904', '901362090'))
    check("UPS: base-only '901362090' matches",
          sa._nit_equivalent('901362090', '901362090'))
    check("UPS: wrong DV '9013620909' rejected",
          not sa._nit_equivalent('9013620909', '901362090'))
    check("UPS: unrelated NIT rejected",
          not sa._nit_equivalent('890102006', '901362090'))

    # Hospital Naval de Cartagena: SECOP '9015410214', base 901541021 DV 4.
    check("Naval: SECOP '9015410214' matches base '901541021'",
          sa._nit_equivalent('9015410214', '901541021'))
    check("Naval: hyphenated '901.541.021-4' matches",
          sa._nit_equivalent('901.541.021-4', '901541021'))
    check("Naval: wrong DV '9015410215' rejected",
          not sa._nit_equivalent('9015410215', '901541021'))

    # ESE Hospital San Rafael de Chinú: SECOP '8001939121', base 800193912 DV 1.
    check("Chinú: SECOP '8001939121' matches base '800193912'",
          sa._nit_equivalent('8001939121', '800193912'))
    check("Chinú: wrong DV '8001939122' rejected",
          not sa._nit_equivalent('8001939122', '800193912'))

    # ESE Hospital Universitario del Caribe: SECOP base-only '900042103',
    # official NIT 900042103-5 (DV in table).
    check("HUC: base-only '900042103' matches",
          sa._nit_equivalent('900042103', '900042103'))
    check("HUC: base+DV '9000421035' matches",
          sa._nit_equivalent('9000421035', '900042103'))
    check("HUC: wrong DV '9000421039' rejected",
          not sa._nit_equivalent('9000421039', '900042103'))

    # Original 13 entities (no DV table entry) still match exactly and by base.
    check("Original: '890102006' exact match",
          sa._nit_equivalent('890102006', '890102006'))
    check("Original: base+DV '8901020061' matches via base",
          sa._nit_equivalent('8901020061', '890102006'))

    print("== Entity groups: counts and uniqueness ==")
    all_keys = list(sa.PRIORITY_ENTITIES) + list(sa.SECONDARY_ENTITIES)
    check("Priority entities = 28 (13 original + 15 high)",
          len(sa.PRIORITY_ENTITIES) == 28)
    check("Secondary entities = 11", len(sa.SECONDARY_ENTITIES) == 11)
    check("Total entities = 39", len(all_keys) == 39)
    check("No duplicate NITs across groups", len(set(all_keys)) == len(all_keys))
    check("No entity NIT collides with an original 13",
          not (set(sa.SECONDARY_ENTITIES) & {
              '890102006', '890102018', '890480059', '890480184', '800103920',
              '892399999', '800098911', '800103935', '800096734', '892280021',
              '800104062', '892115015', '892115007'}))
    check("All new NITs are 9-digit bases",
          all(len(k) == 9 for k in
              list(sa.PRIORITY_ENTITIES)[13:] + list(sa.SECONDARY_ENTITIES)))
    check("DV table covers all 26 new entities",
          set(sa.ENTITY_NIT_VERIFICATION_DIGITS) ==
          set(list(sa.PRIORITY_ENTITIES)[13:] + list(sa.SECONDARY_ENTITIES)))
    check("Coloso 900206237 present in secondary",
          '900206237' in sa.SECONDARY_ENTITIES)

    print("== UNSPSC catalog ==")
    check("4216 dialysis prefix active", '4216' in sa.UNSPSC_FAMILY_PREFIXES)
    check("4112 NOT in active prefixes", '4112' not in sa.UNSPSC_FAMILY_PREFIXES)
    check("4112 in candidate prefixes", '4112' in sa.UNSPSC_CANDIDATE_PREFIXES)
    check("12141904 Oxygen O active",
          '12141904' in sa.UNSPSC_EXACT_CODES)
    check("12141900 on hold (not active)",
          '12141900' not in sa.UNSPSC_EXACT_CODES)
    check("Exact codes = 142", len(sa.UNSPSC_EXACT_CODES) == 142)
    check("Family prefixes = 20", len(sa.UNSPSC_FAMILY_PREFIXES) == 20)

    print("== Candidate prefix gating (4112) ==")
    lab_tender = {
        'objeto_del_contrato': 'ADQUISICION DE REACTIVOS E INSUMOS PARA LABORATORIO',
        'codigo_de_categoria_principal': 'V1.41121500',
        'nit_entidad': '', 'nombre_entidad': '',
    }
    no_context = {
        'objeto_del_contrato': 'COMPRA DE UTILES DE ESCRITORIO Y PAPELERIA',
        'codigo_de_categoria_principal': 'V1.41122400',
        'nit_entidad': '', 'nombre_entidad': '',
    }
    health_entity = {
        'objeto_del_contrato': 'SUMINISTRO DE ELEMENTOS PARA ANALISIS',
        'codigo_de_categoria_principal': 'V1.41121800',
        'nit_entidad': '9013620904',
        'nombre_entidad': 'UNIDAD PRESTADORA DE SALUD ATLANTICO',
    }
    # Default: candidate disabled -> 4112 codes do not qualify at all
    rel_default, _ = sa.check_medical_relevance(lab_tender)
    check("4112 disabled by default: tender rejected", not rel_default)

    # Simulate enabled flag
    sa.ENABLE_LAB_PREFIX = True
    rel_lab, reason_lab = sa.check_medical_relevance(lab_tender)
    check("4112 enabled + medical context -> accepted",
          rel_lab and 'candidate' in reason_lab)
    rel_none, _ = sa.check_medical_relevance(no_context)
    check("4112 enabled + no context/entity -> rejected", not rel_none)
    rel_ent, reason_ent = sa.check_medical_relevance(health_entity)
    check("4112 enabled + healthcare entity (UPS NIT base+DV) -> accepted",
          rel_ent)
    sa.ENABLE_LAB_PREFIX = False

    # Active codes unaffected by flag
    oxygen = {'objeto_del_contrato': 'SUMINISTRO DE OXIGENO MEDICINAL',
              'codigo_de_categoria_principal': 'V1.12141904',
              'nit_entidad': '', 'nombre_entidad': ''}
    rel_o2, _ = sa.check_medical_relevance(oxygen)
    check("12141904 oxygen still matches with flag off", rel_o2)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == '__main__':
    main()
