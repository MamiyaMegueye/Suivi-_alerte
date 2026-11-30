r"""
Compare, abonné par abonné, le volume calculé par extraire_volume_mensuel.py
avec un état EGF (Etat_FacturesGlobal…xlsx) d'un centre, pour un mois.

Lecture seule d'Oracle. Rien n'est modifié dans la plateforme.

Utilisation (dans le dossier alerte-baisse) :
    .\.venv\Scripts\python.exe comparer_egf.py --egf "C:\Users\P C\Downloads\Etat_FacturesGlobal (54).xlsx" --centre 91 --mois 2026-11

Résultat : exports\comparaison_egf_<centre>_<mois>.xlsx, et un résumé à l'écran.
Le volume de l'extraction est donné de deux façons :
  - centre ACTUEL de l'abonné (règle de l'extraction) ;
  - centre ÉCRIT SUR LA FACTURE (règle de l'EGF).
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

RACINE = Path(__file__).resolve().parent
sys.path.insert(0, str(RACINE))

from openpyxl import Workbook, load_workbook                       # noqa: E402
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # noqa: E402

from src import config, oracle_client                              # noqa: E402

HISTORIQUE_MOIS = 72

# Même calcul que extraire_volume_mensuel.py, mais une ligne par facture, avec
# le centre de l'abonné (STR_ABN) ET le centre de la facture (STR_FACT).
SQL = """
WITH f AS (
    SELECT fm.FACT_ID, fm.ABN_ID, fm.STR_ID AS STR_FACT, fm.TYPE_FACT, fm.FACT_ANNEE,
           fm.FACT_PERIODE, fm.FACT_DATE, NVL(fm.FAT_QTE_CONS, 0) AS VOL,
           COUNT(CASE WHEN fm.TYPE_FACT NOT IN (1, 7) THEN 1 END) OVER (
               PARTITION BY fm.ABN_ID ORDER BY fm.FACT_DATE, fm.FACT_ID
               ROWS UNBOUNDED PRECEDING) AS SEG
    FROM CRM_SNDE.S_FACTURE_M fm
    WHERE NVL(fm.FLAGANNULLE, 0) = 0
      AND fm.FACT_DATE >= :d_hist
      AND fm.ABN_ID IN (SELECT x.ABN_ID FROM CRM_SNDE.S_FACTURE_M x
                        WHERE x.FACT_ANNEE = :a AND x.FACT_PERIODE = :m
                          AND (x.STR_ID = :c OR x.ABN_ID IN (SELECT ABN_ID FROM CRM_SNDE.S_ABONNEMENT WHERE STR_ID = :c)))
),
ann AS (
    SELECT fm.FACT_ID, fm.ABN_ID, fm.STR_ID AS STR_FACT, fm.FACT_ANNEE, fm.FACT_PERIODE,
           fm.FACT_DATE, NVL(fm.FAT_QTE_CONS, 0) AS VOL
    FROM CRM_SNDE.S_FACTURE_M fm
    WHERE fm.FLAGANNULLE = 1
      AND fm.FACT_DATE >= :d_hist
      AND fm.ABN_ID IN (SELECT ABN_ID FROM f)
),
est AS (
    SELECT ABN_ID, SEG, SUM(VOL) AS VOL_EST FROM f WHERE TYPE_FACT = 1 GROUP BY ABN_ID, SEG
),
red AS (
    SELECT r.FACT_ID,
           MAX(a.VOL)        KEEP (DENSE_RANK LAST ORDER BY a.FACT_DATE) AS ANN_VOL,
           MAX(a.FACT_ANNEE) KEEP (DENSE_RANK LAST ORDER BY a.FACT_DATE) AS ANN_ANNEE
    FROM f r JOIN ann a ON a.ABN_ID = r.ABN_ID AND a.FACT_DATE < r.FACT_DATE
    WHERE r.TYPE_FACT = 7
    GROUP BY r.FACT_ID
),
lignes AS (
    SELECT f.FACT_ID, f.ABN_ID, f.STR_FACT, f.TYPE_FACT, f.FACT_ANNEE, f.FACT_PERIODE, f.FACT_DATE,
           f.VOL AS CONSO,
           CASE WHEN f.TYPE_FACT = 7 THEN
                     CASE WHEN rd.ANN_ANNEE = f.FACT_ANNEE THEN f.VOL - rd.ANN_VOL ELSE 0 END
                WHEN f.TYPE_FACT <> 1 THEN f.VOL - NVL(e.VOL_EST, 0)
                ELSE f.VOL END AS VOL,
           0 AS ANNULEE
    FROM f
    LEFT JOIN est e ON f.TYPE_FACT NOT IN (1, 7) AND e.ABN_ID = f.ABN_ID AND e.SEG = f.SEG - 1
    LEFT JOIN red rd ON rd.FACT_ID = f.FACT_ID
    UNION ALL
    SELECT a.FACT_ID, a.ABN_ID, a.STR_FACT, -1, a.FACT_ANNEE, a.FACT_PERIODE, a.FACT_DATE,
           a.VOL, a.VOL, 1
    FROM ann a
    WHERE EXISTS (SELECT 1 FROM f r WHERE r.ABN_ID = a.ABN_ID AND r.TYPE_FACT = 7 AND r.FACT_DATE > a.FACT_DATE)
)
SELECT l.FACT_ID, l.ABN_ID, ab.STR_ID AS STR_ABN, l.STR_FACT, ab.GRP_ID, l.TYPE_FACT,
       l.FACT_DATE, l.CONSO, l.VOL, l.ANNULEE
FROM lignes l
JOIN CRM_SNDE.S_ABONNEMENT ab ON ab.ABN_ID = l.ABN_ID
WHERE l.FACT_ANNEE = :a AND l.FACT_PERIODE = :m
  AND (ab.STR_ID = :c OR l.STR_FACT = :c)
"""

NAVY, CLAIR, TEXTE = "0C2D5C", "DBEAFE", "0F172A"
DEG = ["1E3A8A", "1E4DA8", "2560B5", "2D73C3", "3586D0", "3D99DD", "45A5E5", "4DAFED", "55BAF5", "60A5FA"]
FIN = Side(style="thin", color="BFDBFE")
CADRE = Border(left=FIN, right=FIN, top=FIN, bottom=FIN)


def lire_egf(chemin: Path, centre: int) -> dict[str, dict]:
    ws = load_workbook(chemin, data_only=True).worksheets[0]
    entete = None
    res: dict[str, dict] = defaultdict(lambda: {"vf": 0.0, "conso": 0.0, "nb": 0, "types": set(), "nom": ""})
    for ligne in ws.iter_rows(values_only=True):
        if entete is None:
            if ligne and any(str(x or "").strip() == "V_FACTURE" for x in ligne):
                entete = {str(x or "").strip(): i for i, x in enumerate(ligne)}
            continue
        if not ligne or ligne[0] in (None, ""):
            continue
        if str(ligne[entete["Centre"]]).strip() != str(centre):
            continue
        ref = str(ligne[entete["Référence"]]).strip()
        num = lambda k: float(ligne[entete[k]]) if ligne[entete[k]] not in (None, "") else 0.0  # noqa: E731
        r = res[ref]
        r["vf"] += num("V_FACTURE")
        r["conso"] += num("Consommation")
        r["nb"] += 1
        r["types"].add(str(ligne[entete["Type facture"]]).replace("Facture ", ""))
        r["nom"] = str(ligne[entete["Nom"]] or "").strip()
    if entete is None:
        raise SystemExit("Colonne V_FACTURE introuvable dans le fichier EGF.")
    return res


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--egf", required=True)
    p.add_argument("--centre", type=int, required=True)
    p.add_argument("--mois", required=True, help="AAAA-MM")
    args = p.parse_args()
    a, m = (int(x) for x in args.mois.split("-"))
    ah, mh = a, m - HISTORIQUE_MOIS
    while mh < 1:
        ah, mh = ah - 1, mh + 12
    config.ORACLE_QUERY_TIMEOUT_SEC = max(config.ORACLE_QUERY_TIMEOUT_SEC, 1800)

    print("Lecture de l'EGF…")
    egf = lire_egf(Path(args.egf), args.centre)
    print("Lecture d'Oracle…")
    df = oracle_client.requete(SQL, {"d_hist": datetime(ah, mh, 1), "a": a, "m": m, "c": args.centre})

    ext = defaultdict(lambda: {"abn": 0.0, "fact": 0.0, "str_abn": None, "str_fact": set(), "grp": None})
    import pandas as pd
    for r in df.itertuples():
        k = str(int(r.ABN_ID))
        grp = None if pd.isna(r.GRP_ID) else r.GRP_ID
        e = ext[k]
        e["str_abn"], e["grp"] = int(r.STR_ABN), grp
        e["str_fact"].add(int(r.STR_FACT))
        v = float(r.VOL or 0)
        if int(r.STR_ABN) == args.centre and grp is None:
            e["abn"] += v
        if int(r.STR_FACT) == args.centre and grp is None:
            e["fact"] += v

    tot_egf = sum(x["vf"] for x in egf.values())
    tot_abn = sum(x["abn"] for x in ext.values())
    tot_fact = sum(x["fact"] for x in ext.values())

    lignes = []
    for k in sorted(set(egf) | set(ext)):
        g, e = egf.get(k), ext.get(k)
        vf = g["vf"] if g else 0.0
        va = e["abn"] if e else 0.0
        vfa = e["fact"] if e else 0.0
        if abs(vf - va) < 0.5 and abs(vf - vfa) < 0.5:
            continue
        if e and e["grp"] is not None:
            cause = "abonné groupé (hors EGF)"
        elif not e:
            cause = "absent de l'extraction"
        elif not g:
            cause = ("abonné du centre, factures dans un autre centre" if e["str_abn"] == args.centre
                     else "absent de l'EGF")
        elif e["str_abn"] != args.centre:
            cause = f"abonné aujourd'hui au centre {e['str_abn']}"
        elif args.centre not in e["str_fact"] or len(e["str_fact"]) > 1:
            cause = "facture écrite dans un autre centre : " + ", ".join(map(str, sorted(e["str_fact"])))
        else:
            cause = "volume différent (estimées / redressement)"
        lignes.append([k, (g or {}).get("nom", ""), ", ".join(sorted((g or {}).get("types", []))),
                       vf, va, vfa, va - vf, cause])

    par_cause = defaultdict(lambda: [0, 0.0])
    for l in lignes:
        par_cause[l[7]][0] += 1
        par_cause[l[7]][1] += l[6]

    print(f"\nCentre {args.centre}, {args.mois} (sans groupés)")
    print(f"  EGF V_FACTURE                         : {tot_egf:,.0f}".replace(",", " "))
    print(f"  Extraction, centre actuel de l'abonné : {tot_abn:,.0f}".replace(",", " "))
    print(f"  Extraction, centre de la facture      : {tot_fact:,.0f}".replace(",", " "))
    print("  Écart (centre actuel − EGF) par cause :")
    for c, (n, v) in sorted(par_cause.items(), key=lambda x: -abs(x[1][1])):
        print(f"    {c:<55} {n:>5} abonnés  {v:>10,.0f}".replace(",", " "))

    wb = Workbook()
    ws = wb.active
    ws.title = "Synthèse"
    ws.sheet_view.showGridLines = False
    ws.merge_cells("A1:D1")
    ws["A1"] = f"Comparaison extraction / EGF — centre {args.centre}, {args.mois} (sans groupés)"
    ws["A1"].fill, ws["A1"].font = PatternFill("solid", fgColor=NAVY), Font(bold=True, size=14, color="FFFFFF")
    ws.row_dimensions[1].height = 30
    syn = [("EGF V_FACTURE", tot_egf), ("Extraction — centre actuel de l'abonné", tot_abn),
           ("Extraction — centre de la facture", tot_fact), ("Écart (centre actuel − EGF)", tot_abn - tot_egf)]
    for i, (l, v) in enumerate(syn, 3):
        ws.cell(i, 1, l).font = Font(bold=True, color=NAVY)
        c = ws.cell(i, 2, round(v))
        c.number_format = "+#,##0;-#,##0;0" if i == 6 else "#,##0"
    ws.cell(8, 1, "Écart par cause").font = Font(bold=True, size=12, color=NAVY)
    for j, h in enumerate(["Cause", "Abonnés", "Écart (m³)"], 1):
        c = ws.cell(9, j, h)
        c.fill, c.font, c.border = PatternFill("solid", fgColor=DEG[j - 1]), Font(bold=True, color="FFFFFF"), CADRE
    for i, (cname, (n, v)) in enumerate(sorted(par_cause.items(), key=lambda x: -abs(x[1][1])), 10):
        for j, val in enumerate([cname, n, round(v)], 1):
            c = ws.cell(i, j, val)
            c.border = CADRE
            if j == 3:
                c.number_format = "+#,##0;-#,##0;0"
    ws.column_dimensions["A"].width = 58
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 14

    wd = wb.create_sheet("Abonnés en écart")
    wd.sheet_view.showGridLines = False
    ent = ["Réf. abonné", "Nom (EGF)", "Types de facture (EGF)", "EGF V_FACTURE",
           "Extraction (centre actuel)", "Extraction (centre facture)", "Écart", "Cause probable"]
    for j, h in enumerate(ent, 1):
        c = wd.cell(1, j, h)
        c.fill = PatternFill("solid", fgColor=DEG[min(j - 1, len(DEG) - 1)])
        c.font, c.border = Font(bold=True, color="FFFFFF"), CADRE
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    lignes.sort(key=lambda l: -abs(l[6]))
    for i, l in enumerate(lignes, 2):
        for j, v in enumerate(l, 1):
            c = wd.cell(i, j, round(v) if isinstance(v, float) else v)
            c.border = CADRE
            if j in (4, 5, 6):
                c.number_format = "#,##0"
            if j == 7:
                c.number_format = "+#,##0;-#,##0;0"
            if i % 2:
                c.fill = PatternFill("solid", fgColor="F0F7FF")
    for j, w in enumerate([13, 32, 26, 14, 16, 16, 11, 55], 1):
        wd.column_dimensions[chr(64 + j)].width = w
    wd.freeze_panes = "A2"

    sortie = RACINE / "exports" / f"comparaison_egf_{args.centre}_{args.mois}.xlsx"
    sortie.parent.mkdir(exist_ok=True)
    wb.save(sortie)
    print(f"\nFichier : {sortie}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
