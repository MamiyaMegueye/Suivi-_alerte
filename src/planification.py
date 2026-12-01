"""
Onglet « Planification » — planning annuel des relèves et chutes du mois.

Pour une année : le planning (PLANIF_RELEVE / PLANIFDETAILLE, copie locale)
de chaque secteur, mois par mois, et pour chaque mois planifié la facturation
du secteur comparée à sa référence :
  * secteur planifié 10 mois ou plus (gros consommateurs, mensuels) : N-1 ;
  * sinon (bimestriel) : N-2.
Volume = factures relevées, estimées et forfaits non annulées (S_FACTURE_M,
brut, par cycle FACT_ANNEE/FACT_PERIODE — comme l'EGF exporté par cycle).

Sans centre : une ligne par centre (somme des secteurs planifiés du mois).
Avec centre : une ligne par secteur.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Query

from src import config, db

router = APIRouter(tags=["planification"])

MENSUEL_MIN_MOIS = 10          # planifié au moins 10 mois sur 12 → mensuel (N-1)


def _seuil() -> float:
    return float(getattr(config, "SEUIL_BAISSE_M3", 1000) or 1000)


def _k(a: int, m: int) -> int:
    return a * 100 + m


def _dec(k: int, n: int) -> int:
    a, m = divmod(k, 100)
    t = a * 12 + (m - 1) + n
    return (t // 12) * 100 + t % 12 + 1


def _num(v, d=0.0):
    try:
        return float(v) if v is not None else d
    except (TypeError, ValueError):
        return d


def _jour(v):
    return v.isoformat()[:10] if hasattr(v, "isoformat") else (str(v)[:10] if v else None)


def calculer(annee: int, str_id: int | None = None, zone: int | None = None,
             tous_secteurs: bool = False) -> dict:
    seuil = _seuil()
    auj = date.today()
    k_auj = _k(auj.year, auj.month)
    exclus = ", ".join(str(int(x)) for x in config.PSEUDO_STRUCTURES) or "-1"
    filtre_c = f"AND pr.STR_ID = {int(str_id)}" if str_id is not None else ""

    plan = db.lignes(f"""
        SELECT pr.STR_ID, pr.SECT_ID, pd.MOIS,
               MAX(pd.DATEDEBUTSEMAINE) AS D_RELEVE, MAX(pd.DATEDEBUTFACT) AS D_FACT
        FROM raw_planif_releve pr
        JOIN raw_planif_detaille pd ON pd.PLAN_REL_ID = pr.PLAN_REL_ID
        WHERE pd.ANNEE = ? AND pr.STR_ID NOT IN ({exclus}) {filtre_c}
        GROUP BY pr.STR_ID, pr.SECT_ID, pd.MOIS""", [int(annee)])

    centres = {int(r["CENTRE_ID"]): r for r in db.lignes(
        "SELECT CENTRE_ID, TRIM(CENTRE_LIB) AS CENTRE, ZONE_ID FROM ref_centre")}
    for cid, r in centres.items():
        r["ZONE_ID"] = config.sous_zone_de(cid) or r.get("ZONE_ID")
        r["ZONE"] = config.zone_libelle(r["ZONE_ID"])
    if zone is not None:
        z = int(zone)
        ids = (set(config.SOUS_ZONES[z][1]) if z in config.SOUS_ZONES
               else {cid for cid, r in centres.items() if str(r.get("ZONE_ID")) == str(z)})
        plan = [p for p in plan if int(p["STR_ID"]) in ids]

    secteurs = {int(r["SECT_ID"]): r for r in db.lignes(
        "SELECT SECT_ID, TRIM(SECT_CODE) AS CODE, TRIM(SECT_LIB) AS LIB FROM ref_secteur")}

    # Factures et saisies : de N-2 du 1er mois jusqu'à décembre
    kmin, kmax = _dec(_k(annee, 1), -2), _k(annee, 12)
    ids_c = sorted({int(p["STR_ID"]) for p in plan}) or [-1]
    liste = ", ".join(str(x) for x in ids_c)
    fac = {}
    for r in db.lignes(f"""
        SELECT STR_ID, SECT_ID, FACT_ANNEE * 100 + FACT_PERIODE AS K,
               SUM(COALESCE(FAT_QTE_CONS, 0)) AS VOL, COUNT(DISTINCT ABN_ID) AS NB,
               MIN(FACT_DATE) AS D1
        FROM raw_facture_m
        WHERE TYPE_FACT IN (0, 1, 2) AND COALESCE(FLAGANNULLE, 0) = 0
          AND FACT_ANNEE * 100 + FACT_PERIODE BETWEEN ? AND ?
          AND STR_ID IN ({liste})
        GROUP BY STR_ID, SECT_ID, FACT_ANNEE * 100 + FACT_PERIODE""", [kmin, kmax]):
        fac[(int(r["STR_ID"]), int(r["SECT_ID"]), int(r["K"]))] = r
    sai = {}
    for r in db.lignes(f"""
        SELECT STR_ID, SECT_ID, REL_ANNEE * 100 + REL_MOIS AS K,
               COUNT(DISTINCT CASE WHEN REL_DATE IS NOT NULL THEN CPT_REF END) AS SAISIS,
               COUNT(DISTINCT CPT_REF) AS PREPARES
        FROM raw_releve
        WHERE REL_ANNEE = ? AND STR_ID IN ({liste})
        GROUP BY STR_ID, SECT_ID, REL_ANNEE * 100 + REL_MOIS""", [int(annee)]):
        sai[(int(r["STR_ID"]), int(r["SECT_ID"]), int(r["K"]))] = r
    try:
        depuis = int(db.valeur("SELECT MIN(FACT_ANNEE * 100 + FACT_PERIODE) FROM raw_facture_m "
                               "WHERE TYPE_FACT = 0 AND COALESCE(FLAGANNULLE, 0) = 0") or 0)
    except Exception:  # noqa: BLE001
        depuis = 0

    # Planning par secteur
    par_sect: dict[tuple[int, int], dict[int, dict]] = {}
    for p in plan:
        par_sect.setdefault((int(p["STR_ID"]), int(p["SECT_ID"])), {})[int(p["MOIS"])] = p

    lignes = []
    for (s, c), mois in par_sect.items():
        mensuel = len(mois) >= MENSUEL_MIN_MOIS
        se, ce = secteurs.get(c, {}), centres.get(s, {})
        cases = {}
        for m in range(1, 13):
            k = _k(annee, m)
            f = fac.get((s, c, k))
            if m not in mois:
                cases[m] = {"planifie": False,
                            "hors_planning": bool(f), "vol_n": round(_num(f["VOL"])) if f else None}
                continue
            p = mois[m]
            kref = _dec(k, -1 if mensuel else -2)
            fr = fac.get((s, c, kref))
            vol_n = round(_num(f["VOL"])) if f else 0
            vol_r = round(_num(fr["VOL"])) if fr else 0
            sa = sai.get((s, c, k)) or {}
            case = {"planifie": True, "date_releve": _jour(p["D_RELEVE"]),
                    "cycle_ref": kref, "vol_ref": vol_r, "vol_n": vol_n,
                    "nb_n": int(_num((f or {}).get("NB"))), "nb_ref": int(_num((fr or {}).get("NB"))),
                    "date_fact": _jour((f or {}).get("D1")),
                    "saisis": int(_num(sa.get("SAISIS"))), "prepares": int(_num(sa.get("PREPARES")))}
            if depuis and k < depuis:
                st = "SANS DONNÉES"
            elif f:
                if not vol_r or (depuis and kref < depuis):
                    st = "PAS DE RÉF."
                else:
                    ec = vol_n - vol_r
                    case["ecart"] = ec
                    case["ecart_pct"] = round(100 * ec / vol_r, 1)
                    st = ("CHUTE" if ec <= -seuil else "BAISSE" if ec < 0
                          else "HAUSSE" if ec > 0 else "STABLE")
            elif k < k_auj:
                st = "NON FACTURÉ"
            else:
                st = "EN SAISIE" if case["saisis"] else "À VENIR"
            case["statut"] = st
            cases[m] = case
        lignes.append({"STR_ID": s, "SECT_ID": c, "CENTRE": ce.get("CENTRE"), "ZONE": ce.get("ZONE"),
                       "SECTEUR": se.get("CODE"), "LIBELLE": se.get("LIB"),
                       "RYTHME": "Mensuel (N-1)" if mensuel else "Bimestriel (N-2)",
                       "NB_MOIS": len(mois), "mois": cases})

    def cle_sect(r):
        code = str(r["SECTEUR"] or "")
        return (str(r["ZONE"] or ""), str(r["CENTRE"] or ""),
                (0, int(code)) if code.isdigit() else (1, code))
    lignes.sort(key=cle_sect)

    # Synthèse par centre et par mois (secteurs planifiés du mois)
    def agg(rows, m):
        cs = [r["mois"][m] for r in rows if r["mois"][m].get("planifie")]
        fact = [x for x in cs if x.get("statut") in ("CHUTE", "BAISSE", "HAUSSE", "STABLE")]
        return {"planifies": len(cs),
                "factures": sum(1 for x in cs if x.get("nb_n")),
                "non_factures": sum(1 for x in cs if x.get("statut") == "NON FACTURÉ"),
                "chutes": sum(1 for x in cs if x.get("statut") == "CHUTE"),
                "vol_ref": sum(x["vol_ref"] for x in fact), "vol_n": sum(x["vol_n"] for x in fact),
                "ecart": sum(x["vol_n"] - x["vol_ref"] for x in fact),
                "sans_donnees": all(x.get("statut") == "SANS DONNÉES" for x in cs) if cs else False}
    par_centre = {}
    for r in lignes:
        par_centre.setdefault(r["STR_ID"], []).append(r)
    synth = []
    for s, rows in par_centre.items():
        ce = centres.get(s, {})
        mois = {}
        for m in range(1, 13):
            a = agg(rows, m)
            a["ecart_pct"] = round(100 * a["ecart"] / a["vol_ref"], 1) if a["vol_ref"] else None
            mois[m] = a
        synth.append({"STR_ID": s, "CENTRE": ce.get("CENTRE"), "ZONE": ce.get("ZONE"),
                      "NB_SECTEURS": len(rows), "mois": mois})
    synth.sort(key=lambda r: (str(r["ZONE"] or ""), str(r["CENTRE"] or "")))
    total = {}
    for m in range(1, 13):
        a = {k: sum(x["mois"][m][k] for x in synth) for k in
             ("planifies", "factures", "non_factures", "chutes", "vol_ref", "vol_n", "ecart")}
        a["ecart_pct"] = round(100 * a["ecart"] / a["vol_ref"], 1) if a["vol_ref"] else None
        total[m] = a

    return {"annee": annee, "str_id": str_id, "seuil_m3": seuil, "mois_courant": k_auj,
            "donnees_depuis": depuis or None, "centres": synth, "total": total,
            "secteurs": lignes if (str_id is not None or tous_secteurs) else []}


@router.get("/api/planification")
def api_planification(annee: int | None = Query(None, ge=2020, le=2100),
                      str_id: int | None = Query(None),
                      zone: int | None = Query(None, ge=1, le=99)) -> dict:
    return calculer(annee or date.today().year, str_id, zone)


# ============================================================
# Respect du planning annuel : date planifiée INITIALE figée
# ============================================================
# La CRM permet de modifier la date d'un secteur après coup. La copie locale
# (raw_planif_detaille) est mise à jour à chaque chargement : sans trace, un
# secteur relevé en retard puis « replanifié » paraîtrait à l'heure.
# planif_reference garde la PREMIÈRE date vue pour chaque secteur et chaque
# mois, la date actuelle et le nombre de modifications.

_DDL_REF = """
CREATE TABLE IF NOT EXISTS planif_reference (
    STR_ID BIGINT, SECT_ID BIGINT, ANNEE BIGINT, MOIS BIGINT,
    DATE_INITIALE TIMESTAMP, DATE_ACTUELLE TIMESTAMP,
    PREMIERE_VUE TIMESTAMP, DERNIERE_MODIF TIMESTAMP, NB_MODIFS BIGINT
)"""

_SQL_ACTUEL = """
    SELECT pr.STR_ID, pr.SECT_ID, pd.ANNEE, pd.MOIS, MAX(pd.DATEDEBUTSEMAINE) AS D
    FROM raw_planif_releve pr
    JOIN raw_planif_detaille pd ON pd.PLAN_REL_ID = pr.PLAN_REL_ID
    WHERE pd.DATEDEBUTSEMAINE IS NOT NULL
    GROUP BY pr.STR_ID, pr.SECT_ID, pd.ANNEE, pd.MOIS"""


def figer_planning() -> int:
    """Enregistre les nouvelles lignes du planning et les changements de date.
    Appelé après chaque chargement du planning (ETL) et avant chaque calcul."""
    db.executer(_DDL_REF)
    db.executer(f"""
        UPDATE planif_reference AS r
        SET DATE_ACTUELLE = c.D, NB_MODIFS = COALESCE(r.NB_MODIFS, 0) + 1,
            DERNIERE_MODIF = current_timestamp
        FROM ({_SQL_ACTUEL}) AS c
        WHERE r.STR_ID = c.STR_ID AND r.SECT_ID = c.SECT_ID
          AND r.ANNEE = c.ANNEE AND r.MOIS = c.MOIS
          AND CAST(c.D AS DATE) <> CAST(r.DATE_ACTUELLE AS DATE)""")
    n = db.valeur("SELECT COUNT(*) FROM planif_reference") or 0
    db.executer(f"""
        INSERT INTO planif_reference
        SELECT c.STR_ID, c.SECT_ID, c.ANNEE, c.MOIS, c.D, c.D, current_timestamp, NULL, 0
        FROM ({_SQL_ACTUEL}) AS c
        WHERE NOT EXISTS (SELECT 1 FROM planif_reference r
                          WHERE r.STR_ID = c.STR_ID AND r.SECT_ID = c.SECT_ID
                            AND r.ANNEE = c.ANNEE AND r.MOIS = c.MOIS)""")
    return int((db.valeur("SELECT COUNT(*) FROM planif_reference") or 0) - n)


def retards_planning(annee: int, mois: int | None = None, zone: int | None = None) -> dict:
    """Secteurs planifiés dont la relève n'a pas respecté la date initiale du planning.
    Réalisation = date de clôture (CLOTURE_SECTEUR, CLOTURE = 1), à défaut la
    première facture relevée du cycle."""
    try:
        figer_planning()
    except Exception:  # noqa: BLE001
        pass
    auj = date.today()
    exclus = ", ".join(str(int(x)) for x in config.PSEUDO_STRUCTURES) or "-1"
    cond_m = f"AND r.MOIS = {int(mois)}" if mois else \
        (f"AND r.MOIS <= {auj.month}" if int(annee) == auj.year else "")
    rows = db.lignes(f"""
        WITH clo AS (
            SELECT STR_ID, SECT_ID, ANNEE, MOIS, CLOTURE, DATE_CLOT, NBABO, POURCTRAITER,
                   ROW_NUMBER() OVER (PARTITION BY STR_ID, SECT_ID, ANNEE, MOIS
                                      ORDER BY IDCLOTURE DESC) AS rn
            FROM raw_cloture_secteur WHERE ANNEE = ?
        ),
        fac AS (
            SELECT STR_ID, SECT_ID, FACT_PERIODE AS MOIS, MIN(FACT_DATE) AS D_FACT
            FROM raw_facture_m
            WHERE FACT_ANNEE = ? AND TYPE_FACT = 0 AND COALESCE(FLAGANNULLE, 0) = 0
            GROUP BY STR_ID, SECT_ID, FACT_PERIODE
        ),
        sai AS (
            SELECT STR_ID, SECT_ID, REL_MOIS AS MOIS,
                   COUNT(DISTINCT CASE WHEN REL_DATE IS NOT NULL THEN CPT_REF END) AS SAISIS,
                   COUNT(DISTINCT CPT_REF) AS PREPARES,
                   MIN(REL_DATE) AS S1, MAX(REL_DATE) AS S2
            FROM raw_releve WHERE REL_ANNEE = ?
            GROUP BY STR_ID, SECT_ID, REL_MOIS
        )
        SELECT r.STR_ID, r.SECT_ID, r.MOIS, r.DATE_INITIALE, r.DATE_ACTUELLE, r.NB_MODIFS,
               c.CLOTURE, c.DATE_CLOT, c.NBABO, c.POURCTRAITER,
               f.D_FACT, s.SAISIS, s.PREPARES, s.S1, s.S2
        FROM planif_reference r
        LEFT JOIN clo c ON c.STR_ID = r.STR_ID AND c.SECT_ID = r.SECT_ID
                       AND c.ANNEE = r.ANNEE AND c.MOIS = r.MOIS AND c.rn = 1
        LEFT JOIN fac f ON f.STR_ID = r.STR_ID AND f.SECT_ID = r.SECT_ID AND f.MOIS = r.MOIS
        LEFT JOIN sai s ON s.STR_ID = r.STR_ID AND s.SECT_ID = r.SECT_ID AND s.MOIS = r.MOIS
        WHERE r.ANNEE = ? AND r.STR_ID NOT IN ({exclus}) {cond_m}""",
        [int(annee)] * 4)

    centres = {int(r["CENTRE_ID"]): r for r in db.lignes(
        "SELECT CENTRE_ID, TRIM(CENTRE_LIB) AS CENTRE, ZONE_ID FROM ref_centre")}
    for cid, r in centres.items():
        r["ZONE_ID"] = config.sous_zone_de(cid) or r.get("ZONE_ID")
        r["ZONE"] = config.zone_libelle(r["ZONE_ID"])
    if zone is not None:
        z = int(zone)
        ids = (set(config.SOUS_ZONES[z][1]) if z in config.SOUS_ZONES
               else {cid for cid, r in centres.items() if str(r.get("ZONE_ID")) == str(z)})
        rows = [x for x in rows if int(x["STR_ID"]) in ids]
    secteurs = {int(r["SECT_ID"]): r for r in db.lignes(
        "SELECT SECT_ID, TRIM(SECT_CODE) AS CODE, TRIM(SECT_LIB) AS LIB FROM ref_secteur")}

    def jour(v):
        if v is None:
            return None
        return v.date() if hasattr(v, "date") else date.fromisoformat(str(v)[:10])

    out = []
    for x in rows:
        d0 = jour(x["DATE_INITIALE"])
        if d0 is None:
            continue
        d_clot = jour(x["DATE_CLOT"]) if int(_num(x.get("CLOTURE"))) == 1 else None
        d_real = d_clot or jour(x["D_FACT"])
        if d_real:
            retard = (d_real - d0).days
            statut = "RÉALISÉ EN RETARD" if retard > 0 else "RESPECTÉ"
        elif auj > d0:
            retard = (auj - d0).days
            statut = "NON RÉALISÉ"
        else:
            retard = None
            statut = "À VENIR"
        ce, se = centres.get(int(x["STR_ID"]), {}), secteurs.get(int(x["SECT_ID"]), {})
        pr = int(_num(x.get("PREPARES")))
        out.append({
            "ZONE": ce.get("ZONE"), "CENTRE": ce.get("CENTRE"), "STR_ID": int(x["STR_ID"]),
            "SECTEUR": se.get("CODE"), "LIBELLE": se.get("LIB"), "MOIS": int(x["MOIS"]),
            "DATE_PLANIFIEE": _jour(d0), "DATE_ACTUELLE": _jour(jour(x["DATE_ACTUELLE"])),
            "DATE_MODIFIEE": jour(x["DATE_ACTUELLE"]) != d0, "NB_MODIFS": int(_num(x.get("NB_MODIFS"))),
            "DATE_CLOTURE": _jour(d_clot), "DATE_1RE_FACTURE": _jour(jour(x["D_FACT"])),
            "DATE_REALISATION": _jour(d_real), "RETARD_JOURS": retard, "STATUT": statut,
            "SAISIS": int(_num(x.get("SAISIS"))), "A_RELEVER": pr or None,
            "PCT_SAISIE": round(100 * _num(x.get("SAISIS")) / pr, 1) if pr else None,
            "FIN_SAISIE": _jour(jour(x["S2"])), "PARC": x.get("NBABO"),
        })
    ordre = {"NON RÉALISÉ": 0, "RÉALISÉ EN RETARD": 1, "À VENIR": 2, "RESPECTÉ": 3}
    out.sort(key=lambda r: (ordre.get(r["STATUT"], 9), -(r["RETARD_JOURS"] or 0)))
    try:
        depuis = db.valeur("SELECT MIN(PREMIERE_VUE) FROM planif_reference")
    except Exception:  # noqa: BLE001
        depuis = None
    return {"annee": annee, "mois": mois, "secteurs": out, "suivi_depuis": _jour(depuis),
            "compte": {k: sum(1 for r in out if r["STATUT"] == k) for k in ordre}}


@router.get("/api/planification/retards")
def api_retards_planning(annee: int | None = Query(None, ge=2020, le=2100),
                         mois: int | None = Query(None, ge=1, le=12),
                         zone: int | None = Query(None, ge=1, le=99)) -> dict:
    return retards_planning(annee or date.today().year, mois, zone)


# ============================================================
# Export Excel du planning (onglet Planification)
# ============================================================
_MOIS_LIB = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]


@router.get("/api/planification/export")
def api_planification_export(annee: int | None = Query(None, ge=2020, le=2100),
                             mois: int | None = Query(None, ge=1, le=12),
                             str_id: int | None = Query(None),
                             zone: int | None = Query(None, ge=1, le=99)):
    """Liste complète des secteurs planifiés (une ligne par secteur et par mois),
    filtrée par année, mois, zone et centre."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from fastapi.responses import Response

    an = annee or date.today().year
    d = calculer(an, str_id, zone, tous_secteurs=True)
    lignes = []
    for r in d["secteurs"]:
            s = r["STR_ID"]
            for m in range(1, 13):
                if mois and m != int(mois):
                    continue
                x = r["mois"].get(m) or {}
                if not x.get("planifie"):
                    continue
                dr = x.get("date_releve")
                lignes.append([r.get("ZONE"), s, r.get("CENTRE"), r.get("SECTEUR"), r.get("LIBELLE"),
                               _MOIS_LIB[m - 1], "/".join(reversed(dr.split("-"))) if dr else ""])

    wb = Workbook()
    ws = wb.active
    ws.title = "Planning"
    titre = f"Planning des relèves {an}" + (f" — {_MOIS_LIB[int(mois) - 1]}" if mois else "")
    ws.append([titre + f" — {len(lignes)} secteur(s) planifié(s)"])
    ws["A1"].font = Font(bold=True, size=12, color="1F3A5F")
    ws.append([])
    ws.append(["Zone", "Code centre", "Centre", "N° secteur", "Secteur", "Mois", "Date planifiée"])
    for c in ws[3]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3A5F")
        c.alignment = Alignment(horizontal="center", vertical="center")
    for l in lignes:
        ws.append(l)
    for col, w in zip("ABCDEFG", (18, 11, 22, 10, 32, 12, 14)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:G{ws.max_row}"
    buf = io.BytesIO()
    wb.save(buf)
    nom = f"planning_{an}" + (f"_{int(mois):02d}" if mois else "") + ".xlsx"
    return Response(buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nom}"'})
