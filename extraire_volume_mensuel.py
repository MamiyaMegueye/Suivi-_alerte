r"""
Volume facturé TOTAL par mois et par centre, extrait d'Oracle (lecture seule)
et mis en forme dans un Excel « bleu dégradé » comme les exports de la plateforme.

Règle proche de l'EGF (Etat_FacturesGlobal, colonne V_FACTURE) :
  - redressements (TYPE_FACT 7) comme l'EGF : volume = redressement − facture
    annulée qu'il remplace (0 si celle-ci est d'une année antérieure), et la
    facture annulée reste comptée dans son mois ;
  - TOUTES les factures non annulées, quel que soit leur type (relevée,
    estimée, forfaitaire, mutation, arrêt de compte, nouvel abonnement…) ;
  - volume NET, comme la colonne V_FACTURE de l'EGF : toute facture non
    estimée (relevée, mutation, débit intercalaire, forfaitaire, arrêt…)
    rembourse les estimées du même abonné émises depuis la facture non estimée
    précédente ; ces estimées sont déduites ;
  - abonnés groupés COMPRIS (feuilles « (EGF) » : sans les groupés) ;
  - facture comptée dans le centre ACTUEL de l'abonné (S_ABONNEMENT) ;
  - directions et entités « zone » exclues (config.PSEUDO_STRUCTURES).

Utilisation (dans le dossier alerte-baisse) :
    .\.venv\Scripts\python.exe extraire_volume_mensuel.py
    .\.venv\Scripts\python.exe extraire_volume_mensuel.py --debut 2026-01 --fin 2026-11

Sans dates : de janvier de l'année en cours jusqu'au mois en cours.
Le fichier est écrit dans le dossier « exports » du projet.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

RACINE = Path(__file__).resolve().parent
sys.path.insert(0, str(RACINE))

from openpyxl import Workbook                                       # noqa: E402
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # noqa: E402
from openpyxl.utils import get_column_letter                        # noqa: E402

from src import config, oracle_client                               # noqa: E402

MOIS_FR = ["janv.", "févr.", "mars", "avr.", "mai", "juin",
           "juil.", "août", "sept.", "oct.", "nov.", "déc."]
HISTORIQUE_MOIS = 72   # estimées à rembourser recherchées depuis 2020 (EGF : estimées anciennes comprises)

SQL = """
WITH f AS (
    SELECT fm.FACT_ID, fm.ABN_ID, fm.TYPE_FACT, fm.FACT_ANNEE, fm.FACT_PERIODE, fm.FACT_DATE,
           NVL(fm.FAT_QTE_CONS, 0) AS VOL,
           -- n° du « tronçon » entre deux factures non estimées : comme
           -- V_FACTURE de l'EGF, toute facture non estimée (relevée, mutation,
           -- débit intercalaire, forfaitaire, arrêt…) rembourse les estimées
           -- émises depuis la précédente. Les redressements (7) n'en font pas partie.
           COUNT(CASE WHEN fm.TYPE_FACT NOT IN (1, 7) THEN 1 END) OVER (
               PARTITION BY fm.ABN_ID ORDER BY fm.FACT_DATE, fm.FACT_ID
               ROWS UNBOUNDED PRECEDING) AS SEG
    FROM CRM_SNDE.S_FACTURE_M fm
    WHERE NVL(fm.FLAGANNULLE, 0) = 0
      AND fm.FACT_DATE >= :d_hist
),
-- factures annulées (remplacées par un redressement)
ann AS (
    SELECT fm.ABN_ID, fm.FACT_ANNEE, fm.FACT_PERIODE, fm.FACT_DATE, NVL(fm.FAT_QTE_CONS, 0) AS VOL
    FROM CRM_SNDE.S_FACTURE_M fm
    WHERE fm.FLAGANNULLE = 1
      AND fm.FACT_DATE >= :d_hist
),
est AS (
    SELECT ABN_ID, SEG, SUM(VOL) AS VOL_EST
    FROM f WHERE TYPE_FACT = 1
    GROUP BY ABN_ID, SEG
),
-- facture annulée la plus récente avant chaque redressement
red AS (
    SELECT r.FACT_ID,
           MAX(a.VOL)        KEEP (DENSE_RANK LAST ORDER BY a.FACT_DATE) AS ANN_VOL,
           MAX(a.FACT_ANNEE) KEEP (DENSE_RANK LAST ORDER BY a.FACT_DATE) AS ANN_ANNEE
    FROM f r
    JOIN ann a ON a.ABN_ID = r.ABN_ID AND a.FACT_DATE < r.FACT_DATE
    WHERE r.TYPE_FACT = 7
    GROUP BY r.FACT_ID
),
lignes AS (
    SELECT f.ABN_ID, f.FACT_ANNEE, f.FACT_PERIODE,
           CASE
               -- redressement (EGF : V_FACTURE = DIFF_VF_RF) : volume du
               -- redressement moins celui de la facture annulée, si elle est
               -- de la même année ; facture d'une année antérieure : 0
               WHEN f.TYPE_FACT = 7 THEN
                    CASE WHEN rd.ANN_ANNEE = f.FACT_ANNEE THEN f.VOL - rd.ANN_VOL ELSE 0 END
               WHEN f.TYPE_FACT <> 1 THEN f.VOL - NVL(e.VOL_EST, 0)
               ELSE f.VOL
           END AS VOL
    FROM f
    LEFT JOIN est e ON f.TYPE_FACT NOT IN (1, 7) AND e.ABN_ID = f.ABN_ID AND e.SEG = f.SEG - 1
    LEFT JOIN red rd ON rd.FACT_ID = f.FACT_ID
    UNION ALL
    -- la facture annulée puis redressée reste comptée dans son mois (comme l'EGF)
    SELECT a.ABN_ID, a.FACT_ANNEE, a.FACT_PERIODE, a.VOL
    FROM ann a
    WHERE EXISTS (SELECT 1 FROM f r
                  WHERE r.ABN_ID = a.ABN_ID AND r.TYPE_FACT = 7 AND r.FACT_DATE > a.FACT_DATE)
)
SELECT ab.STR_ID, l.FACT_ANNEE, l.FACT_PERIODE,
       SUM(l.VOL) AS VOL_NET,
       0          AS VOL_BRUT,
       -- même volume sans les abonnés groupés (S_ABONNEMENT.GRP_ID) : base de l'EGF
       SUM(CASE WHEN ab.GRP_ID IS NULL THEN l.VOL END) AS VOL_HORS_GRP,
       COUNT(*)   AS NB_FACTURES
FROM lignes l
JOIN CRM_SNDE.S_ABONNEMENT ab ON ab.ABN_ID = l.ABN_ID
WHERE l.FACT_ANNEE * 100 + l.FACT_PERIODE BETWEEN :c1 AND :c2
  AND ab.STR_ID NOT IN ({exclu})
GROUP BY ab.STR_ID, l.FACT_ANNEE, l.FACT_PERIODE
"""

SQL_CENTRES = """
SELECT s.STR_ID, s.STR_LIB_LT, s.ZONE_ID
FROM CRM_SNDE.S_STRUCTURE s
WHERE s.STR_ID NOT IN ({exclu})
"""

# ---- style « bleu dégradé » (mêmes couleurs que les exports de la plateforme)
NAVY, CLAIR, ZEBRE, TEXTE = "0C2D5C", "DBEAFE", "F0F7FF", "0F172A"
DEGRADE = ["1E3A8A", "1E4DA8", "2560B5", "2D73C3", "3586D0", "3D99DD",
           "45A5E5", "4DAFED", "55BAF5", "60A5FA"]
FIN = Side(style="thin", color="BFDBFE")
CADRE = Border(left=FIN, right=FIN, top=FIN, bottom=FIN)
NOMBRE = "#,##0"


def fond(c):
    return PatternFill("solid", fgColor=c)


def cle_mois(texte: str) -> int:
    a, m = texte.split("-")
    return int(a) * 100 + int(m)


def mois_suivants(c1: int, c2: int) -> list[int]:
    res, a, m = [], c1 // 100, c1 % 100
    while a * 100 + m <= c2:
        res.append(a * 100 + m)
        m += 1
        if m > 12:
            a, m = a + 1, 1
    return res


def libelle_mois(c: int) -> str:
    return f"{MOIS_FR[c % 100 - 1]} {c // 100}"


def extraire(c1: int, c2: int):
    a, m = c1 // 100, c1 % 100 - HISTORIQUE_MOIS
    while m < 1:
        a, m = a - 1, m + 12
    exclu = config.exclude_sql()
    print(f"Lecture d'Oracle : {libelle_mois(c1)} → {libelle_mois(c2)} …")
    vols = oracle_client.requete(SQL.format(exclu=exclu),
                                 {"d_hist": datetime(a, m, 1), "c1": c1, "c2": c2})
    centres = oracle_client.requete(SQL_CENTRES.format(exclu=exclu))
    return vols, centres


# Rattachements propres à cette extraction (la plateforme n'est pas modifiée)
ZONES_EN_PLUS = {57: 11,   # 57 WAD NAGA 2 -> NKTT NORD
                 59: 14}   # 59 BOULENOIR  -> NOUADHIBOU


def zone_du_centre(str_id: int, zone_id) -> tuple[int, str]:
    z = ZONES_EN_PLUS.get(int(str_id), config.sous_zone_de(str_id))
    z = z if z is not None else (int(zone_id) if zone_id is not None else 99)
    return z, config.zone_libelle(z)


def ecrire(vols, centres, c1: int, c2: int, chemin: Path):
    """Deux classeurs-feuilles : volume total (groupés compris) et hors groupés (= EGF)."""
    wb = Workbook()
    wb.remove(wb.active)
    _feuilles(wb, vols, centres, c1, c2, "VOL_NET", "", "groupés compris")
    _feuilles(wb, vols, centres, c1, c2, "VOL_HORS_GRP", " (EGF)", "SANS les abonnés groupés, comme l'EGF")
    chemin.parent.mkdir(parents=True, exist_ok=True)
    wb.save(chemin)


def _feuilles(wb, vols, centres, c1, c2, col, suffixe, precision):
    mois = mois_suivants(c1, c2)
    noms = {int(r.STR_ID): (r.STR_LIB_LT, r.ZONE_ID) for r in centres.itertuples()}
    table: dict[int, dict[int, float]] = {}
    for r in vols.itertuples():
        table.setdefault(int(r.STR_ID), {})[int(r.FACT_ANNEE) * 100 + int(r.FACT_PERIODE)] = float(getattr(r, col) or 0)

    # centres groupés par zone (ordre des sous-zones), puis par code
    lignes = []
    for sid, v in table.items():
        nom, zid = noms.get(sid, (f"Centre {sid}", None))
        z, zlib = zone_du_centre(sid, zid)
        lignes.append((z, zlib, sid, (nom or "").strip(), v))
    lignes.sort(key=lambda x: (x[0], x[2]))

    ws = wb.create_sheet(("Volume par centre" + suffixe)[:31])
    ws.sheet_view.showGridLines = False
    entetes = ["Zone", "Centre", "Nom du centre"] + [libelle_mois(c) for c in mois] + ["Total", "Moyenne / mois"]
    nbc = len(entetes)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=nbc)
    ws["A1"] = f"Volume facturé total par centre et par mois (m³), {precision} — {libelle_mois(c1)} à {libelle_mois(c2)}"
    ws["A1"].fill, ws["A1"].font = fond(NAVY), Font(bold=True, size=14, color="FFFFFF")
    ws["A1"].alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = 32
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=nbc)
    ws["A2"] = ("Toutes les factures non annulées (tous types), estimées remboursées déduites comme V_FACTURE de l'EGF ; "
                f"centre actuel de l'abonné. Extrait le {date.today():%d/%m/%Y}.")
    ws["A2"].fill, ws["A2"].font = fond(CLAIR), Font(size=10, color=TEXTE)
    ws["A2"].alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    r = 4
    for j, lib in enumerate(entetes, 1):
        c = ws.cell(r, j, lib)
        c.fill = fond(DEGRADE[min(j - 1, len(DEGRADE) - 1)])
        c.font = Font(bold=True, color="FFFFFF")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = CADRE
    ws.row_dimensions[r].height = 30

    def ligne(r, valeurs_debut, v_mois, style):
        total = sum(v_mois)
        nb = sum(1 for x in v_mois if x)
        vals = valeurs_debut + v_mois + [total, (total / nb) if nb else 0]
        for j, v in enumerate(vals, 1):
            c = ws.cell(r, j, v)
            c.border = CADRE
            if j > 3:
                c.number_format = NOMBRE
            if style == "zebre":
                c.fill = fond(ZEBRE)
            elif style == "zone":
                c.fill, c.font = fond(CLAIR), Font(bold=True, color=NAVY)
            elif style == "total":
                c.fill, c.font = fond(NAVY), Font(bold=True, color="FFFFFF")

    r += 1
    zone_cour, cumul_zone, cumul_tot, n = None, None, [0.0] * len(mois), 0
    par_zone: list[tuple[str, list[float]]] = []
    for z, zlib, sid, nom, v in lignes + [(None, None, None, None, None)]:
        if zone_cour is not None and z != zone_cour[0]:
            ligne(r, [f"Total {zone_cour[1]}", "", ""], cumul_zone, "zone")
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
            par_zone.append((zone_cour[1], cumul_zone))
            r += 2
        if z is None:
            break
        if zone_cour is None or z != zone_cour[0]:
            zone_cour, cumul_zone, n = (z, zlib), [0.0] * len(mois), 0
        v_mois = [v.get(c, 0.0) for c in mois]
        ligne(r, [zlib, sid, nom], v_mois, "zebre" if n % 2 else None)
        cumul_zone = [a + b for a, b in zip(cumul_zone, v_mois)]
        cumul_tot = [a + b for a, b in zip(cumul_tot, v_mois)]
        n += 1
        r += 1
    ligne(r, ["TOTAL SNDE", "", ""], cumul_tot, "total")
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)

    for j, larg in enumerate([16, 8, 26] + [12] * len(mois) + [14, 14], 1):
        ws.column_dimensions[get_column_letter(j)].width = larg
    ws.freeze_panes = "D5"

    # --- feuille 2 : synthèse par zone
    wz = wb.create_sheet(("Par zone" + suffixe)[:31])
    wz.sheet_view.showGridLines = False
    ent2 = ["Zone"] + [libelle_mois(c) for c in mois] + ["Total", "Moyenne / mois"]
    wz.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(ent2))
    wz["A1"] = f"Volume facturé total par zone (m³) — {libelle_mois(c1)} à {libelle_mois(c2)}"
    wz["A1"].fill, wz["A1"].font = fond(NAVY), Font(bold=True, size=14, color="FFFFFF")
    wz.row_dimensions[1].height = 32
    for j, lib in enumerate(ent2, 1):
        c = wz.cell(3, j, lib)
        c.fill = fond(DEGRADE[min(j - 1, len(DEGRADE) - 1)])
        c.font = Font(bold=True, color="FFFFFF")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = CADRE
    for i, (zlib, v) in enumerate(par_zone + [("TOTAL SNDE", cumul_tot)], 4):
        total = sum(v)
        nb = sum(1 for x in v if x)
        for j, val in enumerate([zlib] + v + [total, (total / nb) if nb else 0], 1):
            c = wz.cell(i, j, val)
            c.border = CADRE
            if j > 1:
                c.number_format = NOMBRE
            if zlib == "TOTAL SNDE":
                c.fill, c.font = fond(NAVY), Font(bold=True, color="FFFFFF")
            elif i % 2:
                c.fill = fond(ZEBRE)
    wz.column_dimensions["A"].width = 20
    for j in range(2, len(ent2) + 1):
        wz.column_dimensions[get_column_letter(j)].width = 13
    wz.freeze_panes = "B4"


def main() -> int:
    auj = date.today()
    fin_def = f"{auj.year}-{auj.month:02d}"
    a, m = auj.year, 1          # par défaut : de janvier de l'année en cours
    p = argparse.ArgumentParser(description="Volume facturé total par mois et par centre (Excel).")
    p.add_argument("--debut", default=f"{a}-{m:02d}", help="premier mois AAAA-MM")
    p.add_argument("--fin", default=fin_def, help="dernier mois AAAA-MM")
    args = p.parse_args()
    c1, c2 = cle_mois(args.debut), cle_mois(args.fin)
    if c1 > c2:
        print("--debut doit être avant --fin")
        return 1
    # requête lourde (tous les centres, plusieurs mois) : délai Oracle allongé
    config.ORACLE_QUERY_TIMEOUT_SEC = max(config.ORACLE_QUERY_TIMEOUT_SEC, 1800)
    vols, centres = extraire(c1, c2)
    if vols.empty:
        print("Aucune facture trouvée sur la période.")
        return 1
    chemin = RACINE / "exports" / f"volume_facture_mensuel_{args.debut}_{args.fin}.xlsx"
    ecrire(vols, centres, c1, c2, chemin)
    print(f"Fichier écrit : {chemin}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
