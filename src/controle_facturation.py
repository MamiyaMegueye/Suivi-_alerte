"""
Contrôle de facturation des secteurs — onglet « Contrôle facturation ».

Question : quels secteurs n'ont PAS été relevés / facturés sur le cycle N,
alors que leur rythme habituel l'exigeait ?

Règles (S_FACTURE_M, lecture seule) :
  * Un cycle « compte » pour un secteur s'il a au moins 10 abonnés relevés
    (TYPE_FACT 0) et au moins 20 % de son meilleur cycle des 12 derniers mois.
  * Rythme sur les 6 cycles avant N : relevé >= 5 fois -> MENSUEL (attendu =
    dernier + 1, référence = N-2, même parité que N) ; sinon BIMESTRIEL
    (attendu = dernier + 2, parité du DERNIER cycle relevé, référence = dernier).
  * Aucun cycle relevé sur 6 mois mais au moins un sur les 6 précédents, et
    encore des abonnés actifs équipés d'un compteur -> ABANDONNÉ.
  * Abonnés relevés au cycle de référence -> facturés en N (relevée, estimée
    ou forfait), dans ce secteur ou un autre (redécoupage, mutation).
  * Statuts : NON FACTURÉ (< 20 %), PARTIEL (< 80 %), FACTURÉ EN ESTIMÉ
    (facturé mais < 50 % relevés), DÉCALÉ (relève rattachée au cycle N+1),
    EN ATTENTE (échéance du planning pas encore atteinte), Facturé,
    Pas encore dû (cycle attendu après N), VIDÉ (plus d'abonnés).

Les requêtes sont envoyées centre par centre, le calcul est fait en Python, le
résultat est gardé dans data/controle_facturation.json (lu par l'onglet).
"""
from __future__ import annotations

import io
import json
import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from src import config, db, oracle_client

log = logging.getLogger(__name__)
router = APIRouter(tags=["controle-facturation"])

FICHIER = Path(config.BASE_DIR) / "data" / "controle_facturation.json"

NB_HIST = 6                # cycles analysés pour le rythme
NB_LONG = 12               # fenêtre de l'historique et des abandonnés
MIN_ABONNES = 10
PART_MIN_CYCLE = 0.20
NB_MENSUEL = 5
SEUIL_FACTURE = 0.80
SEUIL_PARTIEL = 0.20
SEUIL_RELEVE = 0.50
# « Facturé en estimé » : petits secteurs non signalés (TARHIL1 20 : 15 abonnés, 180 m³)
MIN_ESTIME_ABONNES = 30
MIN_ESTIME_M3 = 300

MIN_JAMAIS = 30            # abonnés actifs équipés pour signaler un secteur jamais facturé

SUSPECTS = ("NON FACTURÉ", "ABANDONNÉ", "JAMAIS FACTURÉ", "PARTIEL", "FACTURÉ EN ESTIMÉ",
            "DÉCALÉ", "EN ATTENTE", "PARITÉ CHANGÉE", "REDÉCOUPÉ")
ORDRE = {"NON FACTURÉ": 0, "ABANDONNÉ": 1, "JAMAIS FACTURÉ": 1, "PARTIEL": 2,
         "FACTURÉ EN ESTIMÉ": 3, "DÉCALÉ": 4, "EN ATTENTE": 5, "PARITÉ CHANGÉE": 6,
         "REDÉCOUPÉ": 6, "Facturé": 7,
         "Facturé (autre secteur)": 7, "VIDÉ": 8, "Pas encore dû": 9}
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


# ============================================================
# Outils
# ============================================================

def decaler(cle: int, n: int) -> int:
    a, m = divmod(int(cle), 100)
    t = a * 12 + (m - 1) + n
    return (t // 12) * 100 + (t % 12) + 1


def lib(cle) -> str:
    if cle is None or (isinstance(cle, float) and pd.isna(cle)):
        return "—"
    cle = int(cle)
    return f"{cle % 100:02d}/{cle // 100}"


def _num(v, defaut=0):
    try:
        if v is None or pd.isna(v):
            return defaut
    except (TypeError, ValueError):
        pass
    return v


def _fmt(v) -> str:
    return f"{int(round(float(_num(v)))):,}".replace(",", " ")


def _jour(v) -> str:
    if v is None or (not isinstance(v, str) and pd.isna(v)):
        return "—"
    try:
        return pd.Timestamp(v).strftime("%d/%m/%Y")
    except Exception:  # noqa: BLE001
        return str(v)


def _json(v):
    """Rend une valeur sérialisable (numpy, Timestamp, NaN)."""
    if v is None:
        return None
    if isinstance(v, (pd.Timestamp, datetime, date)):
        return pd.Timestamp(v).isoformat()
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, float) and pd.isna(v):
        return None
    return v


class _Oracle:
    def __enter__(self):
        self._ctx = oracle_client.connexion()
        self.conn = self._ctx.__enter__()
        return self

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)

    def df(self, sql: str, params: dict | None = None) -> pd.DataFrame:
        oracle_client._verifier_lecture_seule(sql)
        with self.conn.cursor() as cur:
            cur.arraysize = config.ORACLE_FETCH_BATCH
            cur.prefetchrows = config.ORACLE_FETCH_BATCH + 1
            cur.execute(sql, params or {})
            cols = [d[0].upper() for d in cur.description]
            return pd.DataFrame(cur.fetchall(), columns=cols)


# ============================================================
# Requêtes (un centre à la fois)
# ============================================================

SQL_AGG = """
SELECT fm.SECT_ID, fm.FACT_ANNEE * 100 + fm.FACT_PERIODE AS K, fm.TYPE_FACT,
       COUNT(DISTINCT fm.ABN_ID) AS NB, SUM(NVL(fm.FAT_QTE_CONS, 0)) AS VOL,
       SUM(NVL(fm.FACT_MNT, 0)) AS MNT, MIN(fm.FACT_DATE) AS D1
FROM   CRM_SNDE.S_FACTURE_M fm
WHERE  fm.STR_ID = :s AND fm.FACT_DATE >= :d
  AND  fm.TYPE_FACT IN (0, 1, 2) AND NVL(fm.FLAGANNULLE, 0) = 0
  AND  fm.FACT_ANNEE * 100 + fm.FACT_PERIODE BETWEEN :kmin AND :kmax
GROUP  BY fm.SECT_ID, fm.FACT_ANNEE * 100 + fm.FACT_PERIODE, fm.TYPE_FACT
"""

SQL_ABN = """
SELECT fm.ABN_ID, fm.SECT_ID, fm.TYPE_FACT, fm.FACT_ANNEE * 100 + fm.FACT_PERIODE AS K
FROM   CRM_SNDE.S_FACTURE_M fm
WHERE  fm.STR_ID = :s AND fm.FACT_DATE >= :d
  AND  fm.TYPE_FACT IN (0, 1, 2) AND NVL(fm.FLAGANNULLE, 0) = 0
  AND  fm.FACT_ANNEE * 100 + fm.FACT_PERIODE BETWEEN :kmin AND :kmax
"""

SQL_REL = """
SELECT r.SECT_ID, r.REL_ANNEE * 100 + r.REL_MOIS AS K,
       COUNT(DISTINCT CASE WHEN r.REL_DATE IS NOT NULL THEN r.CPT_REF END) AS SAISIS,
       COUNT(DISTINCT r.CPT_REF) AS PREPARES,
       MIN(r.REL_DATE) AS S1, MAX(r.REL_DATE) AS S2
FROM   CRM_SNDE.S_RELEVE r
WHERE  r.STR_ID = :s AND (r.REL_DATE >= :d OR r.REL_DATE IS NULL)
  AND  r.REL_ANNEE * 100 + r.REL_MOIS BETWEEN :kmin AND :kmax
GROUP  BY r.SECT_ID, r.REL_ANNEE * 100 + r.REL_MOIS
"""

SQL_CLO = """
SELECT c.SECT_ID, c.ANNEE * 100 + c.MOIS AS K, MAX(c.NBABO) AS PARC,
       MAX(c.NBTRAITER) AS SAISIS_DECL, MAX(c.POURCTRAITER) AS PCT_DECL,
       MAX(c.CLOTURE) AS CLOTURE
FROM   CRM_SNDE.CLOTURE_SECTEUR c
WHERE  c.STR_ID = :s AND c.ANNEE * 100 + c.MOIS BETWEEN :kmin AND :kmax
GROUP  BY c.SECT_ID, c.ANNEE * 100 + c.MOIS
"""

SQL_PLANIF = """
SELECT pr.SECT_ID, MAX(pd.DATEDEBUTSEMAINE) AS DATE_PREVUE
FROM   CRM_SNDE.PLANIF_RELEVE  pr
JOIN   CRM_SNDE.PLANIFDETAILLE pd ON pd.PLAN_REL_ID = pr.PLAN_REL_ID
WHERE  pr.STR_ID = :s AND pd.ANNEE = :a AND pd.MOIS = :m
GROUP  BY pr.SECT_ID
"""

SQL_LOC = """
SELECT a.ABN_ID, a.STR_ID AS STR_ACT, a.SECT_ID AS SECT_ACT, NVL(a.ABN_RES, 0) AS RES
FROM   CRM_SNDE.S_ABONNEMENT a
WHERE  a.ABN_ID IN (SELECT fm.ABN_ID FROM CRM_SNDE.S_FACTURE_M fm
                    WHERE fm.STR_ID = :s AND fm.FACT_DATE >= :d
                      AND fm.TYPE_FACT = 0 AND NVL(fm.FLAGANNULLE, 0) = 0
                      AND fm.FACT_ANNEE * 100 + fm.FACT_PERIODE BETWEEN :kmin AND :kmax)
"""

SQL_ACTIFS = """
SELECT a.SECT_ID, COUNT(DISTINCT a.ABN_ID) AS ACTIFS_EQUIPES
FROM   CRM_SNDE.S_ABONNEMENT a
JOIN   CRM_SNDE.S_COMPTEUR_INS ci ON ci.ABN_ID = a.ABN_ID AND ci.CPI_DATE_DEPOSE IS NULL
WHERE  a.STR_ID = :s AND NVL(a.ABN_RES, 0) = 0
GROUP  BY a.SECT_ID
"""


def _entiers(df: pd.DataFrame, cols) -> pd.DataFrame:
    for c in cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=list(cols))
    return df.astype({c: "int64" for c in cols})


def extraire(n: int, zones: list[int] | None = None, noms: list[str] | None = None,
             progression=None) -> dict:
    """Lit Oracle centre par centre. Renvoie les tables brutes."""
    k_long = decaler(n, -NB_LONG)
    k_abn = decaler(n, -NB_HIST)
    n1 = decaler(n, 1)
    d_long = datetime(*divmod(decaler(k_long, -1), 100), 1)
    d_abn = datetime(*divmod(decaler(k_abn, -1), 100), 1)
    an, mo = divmod(n, 100)

    tables = {k: [] for k in ("agg", "abn", "rel", "clo", "pla", "act", "loc")}
    echecs = []
    with _Oracle() as ora:
        centres = ora.df("SELECT STR_ID, TRIM(STR_LIB_LT) AS CENTRE, ZONE_ID "
                         "FROM CRM_SNDE.S_STRUCTURE")
        centres = _entiers(centres, ["STR_ID"])
        centres = centres[~centres["STR_ID"].isin(config.PSEUDO_STRUCTURES)].copy()
        centres["ZONE_ID"] = [config.sous_zone_de(s) or _num(z, None)
                              for s, z in centres[["STR_ID", "ZONE_ID"]].values]
        centres["ZONE"] = centres["ZONE_ID"].map(config.zone_libelle)
        if noms:
            nn = {x.strip().upper() for x in noms}
            centres = centres[centres["CENTRE"].str.upper().isin(nn)]
        elif zones:
            ids = {c for z in zones for c in config.SOUS_ZONES.get(int(z), ("", ()))[1]}
            centres = centres[centres["STR_ID"].isin(ids)]
        centres = centres.sort_values(["ZONE", "CENTRE"])
        secteurs = ora.df("SELECT SECT_ID, TRIM(CAST(SECT_CODE AS VARCHAR2(50))) AS SECTEUR, "
                          "SECT_LIBLT AS LIBELLE FROM CRM_SNDE.S_SECTEUR")
        secteurs = _entiers(secteurs, ["SECT_ID"])

        total = len(centres)
        for i, (sid, nom) in enumerate(centres[["STR_ID", "CENTRE"]].values, start=1):
            if progression:
                progression(i, total, nom)
            s = int(sid)
            try:
                for cle, sql, prm in (
                    ("agg", SQL_AGG, {"s": s, "d": d_long, "kmin": k_long, "kmax": n}),
                    ("abn", SQL_ABN, {"s": s, "d": d_abn, "kmin": k_abn, "kmax": n}),
                    ("rel", SQL_REL, {"s": s, "d": d_long, "kmin": k_long, "kmax": n1}),
                    ("clo", SQL_CLO, {"s": s, "kmin": k_long, "kmax": n1}),
                    ("pla", SQL_PLANIF, {"s": s, "a": an, "m": mo}),
                    ("act", SQL_ACTIFS, {"s": s}),
                    ("loc", SQL_LOC, {"s": s, "d": d_abn, "kmin": k_abn, "kmax": n}),
                ):
                    d = ora.df(sql, prm)
                    d["STR_ID"] = s
                    tables[cle].append(d)
            except Exception as exc:  # noqa: BLE001
                echecs.append({"centre": nom, "erreur": str(exc).splitlines()[0][:200]})
                log.warning("contrôle facturation — %s : %s", nom, exc)

    out = {k: (pd.concat(v, ignore_index=True) if v else pd.DataFrame()) for k, v in tables.items()}
    out["centres"], out["secteurs"], out["echecs"] = centres, secteurs, echecs
    return out


# ============================================================
# Lecture dans la base locale DuckDB (par défaut : quelques secondes)
# ============================================================
# La base locale contient déjà 24 mois de factures, relevés, clôtures,
# planning, abonnements et compteurs posés, tenus à jour par le watcher.

def _df(sql: str, params: list | None = None) -> pd.DataFrame:
    with db.curseur() as cur:
        return cur.execute(sql, params or []).fetchdf()


def extraire_local(n: int, zones: list[int] | None = None, noms: list[str] | None = None,
                   progression=None) -> dict:
    k_long = decaler(n, -NB_LONG)
    k_abn = decaler(n, -NB_HIST)
    n1 = decaler(n, 1)
    an, mo = divmod(n, 100)
    etapes = 8

    def prog(i, txt):
        if progression:
            progression(i, etapes, txt)

    prog(0, "centres")
    centres = _df("SELECT CENTRE_ID AS STR_ID, TRIM(CENTRE_LIB) AS CENTRE, ZONE_ID FROM ref_centre")
    centres = _entiers(centres, ["STR_ID"])
    centres = centres[~centres["STR_ID"].isin(config.PSEUDO_STRUCTURES)].copy()
    centres["ZONE_ID"] = [config.sous_zone_de(s) or _num(z, None)
                          for s, z in centres[["STR_ID", "ZONE_ID"]].values]
    centres["ZONE"] = centres["ZONE_ID"].map(config.zone_libelle)
    if noms:
        nn = {x.strip().upper() for x in noms}
        centres = centres[centres["CENTRE"].str.upper().isin(nn)]
    elif zones:
        ids = {c for z in zones for c in config.SOUS_ZONES.get(int(z), ("", ()))[1]}
        centres = centres[centres["STR_ID"].isin(ids)]
    centres = centres.sort_values(["ZONE", "CENTRE"])
    liste = ", ".join(str(int(x)) for x in centres["STR_ID"]) or "-1"
    secteurs = _entiers(_df("SELECT SECT_ID, TRIM(SECT_CODE) AS SECTEUR, SECT_LIB AS LIBELLE "
                            "FROM ref_secteur"), ["SECT_ID"])
    kf = "FACT_ANNEE * 100 + FACT_PERIODE"
    t = {}
    prog(1, "factures (synthèse 12 mois)")
    t["agg"] = _df(f"""
        SELECT STR_ID, SECT_ID, {kf} AS K, TYPE_FACT,
               COUNT(DISTINCT ABN_ID) AS NB, SUM(COALESCE(FAT_QTE_CONS, 0)) AS VOL,
               SUM(COALESCE(FACT_MNT, 0)) AS MNT, MIN(FACT_DATE) AS D1
        FROM raw_facture_m
        WHERE TYPE_FACT IN (0, 1, 2) AND COALESCE(FLAGANNULLE, 0) = 0
          AND {kf} BETWEEN ? AND ? AND STR_ID IN ({liste})
        GROUP BY STR_ID, SECT_ID, {kf}, TYPE_FACT""", [k_long, n])
    prog(2, "factures par abonné (6 mois)")
    t["abn"] = _df(f"""
        SELECT DISTINCT ABN_ID, STR_ID, SECT_ID, TYPE_FACT, {kf} AS K
        FROM raw_facture_m
        WHERE TYPE_FACT IN (0, 1, 2) AND COALESCE(FLAGANNULLE, 0) = 0
          AND {kf} BETWEEN ? AND ? AND STR_ID IN ({liste})""", [k_abn, n])
    prog(3, "relevés saisis")
    t["rel"] = _df(f"""
        SELECT STR_ID, SECT_ID, REL_ANNEE * 100 + REL_MOIS AS K,
               COUNT(DISTINCT CASE WHEN REL_DATE IS NOT NULL THEN CPT_REF END) AS SAISIS,
               COUNT(DISTINCT CPT_REF) AS PREPARES,
               MIN(REL_DATE) AS S1, MAX(REL_DATE) AS S2
        FROM raw_releve
        WHERE REL_ANNEE * 100 + REL_MOIS BETWEEN ? AND ?
          AND STR_ID IN ({liste})
        GROUP BY STR_ID, SECT_ID, REL_ANNEE * 100 + REL_MOIS""", [k_long, n1])
    prog(4, "clôtures")
    t["clo"] = _df(f"""
        SELECT STR_ID, SECT_ID, ANNEE * 100 + MOIS AS K, MAX(NBABO) AS PARC,
               MAX(NBTRAITER) AS SAISIS_DECL, MAX(POURCTRAITER) AS PCT_DECL,
               MAX(CLOTURE) AS CLOTURE
        FROM raw_cloture_secteur
        WHERE ANNEE * 100 + MOIS BETWEEN ? AND ? AND STR_ID IN ({liste})
        GROUP BY STR_ID, SECT_ID, ANNEE * 100 + MOIS""", [k_long, n1])
    prog(5, "planning")
    # Date hors de la fenêtre plausible du cycle = erreur de saisie : ignorée.
    t["pla"] = _df(f"""
        SELECT pr.STR_ID, pr.SECT_ID,
               MAX(CASE WHEN year(pd.DATEDEBUTSEMAINE) * 12 + month(pd.DATEDEBUTSEMAINE)
                             BETWEEN ? AND ? THEN pd.DATEDEBUTSEMAINE END) AS DATE_PREVUE
        FROM raw_planif_releve pr
        JOIN raw_planif_detaille pd ON pd.PLAN_REL_ID = pr.PLAN_REL_ID
        WHERE pd.ANNEE = ? AND pd.MOIS = ? AND pr.STR_ID IN ({liste})
        GROUP BY pr.STR_ID, pr.SECT_ID""", [an * 12 + mo - 1, an * 12 + mo + 1, an, mo])
    prog(6, "abonnés actifs équipés")
    t["act"] = _df(f"""
        SELECT a.STR_ID, a.SECT_ID, COUNT(DISTINCT a.ABN_ID) AS ACTIFS_EQUIPES
        FROM raw_abonnement a
        JOIN raw_compteur c ON c.ABN_ID = a.ABN_ID AND c.CPI_DATE_DEPOSE IS NULL
        WHERE COALESCE(a.ABN_RES, 0) = 0 AND a.STR_ID IN ({liste})
        GROUP BY a.STR_ID, a.SECT_ID""")
    prog(7, "secteur actuel des abonnés")
    t["loc"] = _df(f"""
        SELECT ABN_ID, STR_ID AS STR_ACT, SECT_ID AS SECT_ACT, COALESCE(ABN_RES, 0) AS RES
        FROM raw_abonnement
        WHERE ABN_ID IN (SELECT ABN_ID FROM raw_facture_m
                         WHERE TYPE_FACT = 0 AND COALESCE(FLAGANNULLE, 0) = 0
                           AND {kf} BETWEEN ? AND ? AND STR_ID IN ({liste}))""", [k_abn, n])
    prog(8, "analyse")
    t["centres"], t["secteurs"], t["echecs"] = centres, secteurs, []
    try:
        t["donnees_depuis"] = int(db.valeur(
            "SELECT MIN(FACT_ANNEE * 100 + FACT_PERIODE) FROM raw_facture_m "
            "WHERE TYPE_FACT = 0 AND COALESCE(FLAGANNULLE, 0) = 0") or 0) or None
    except Exception:  # noqa: BLE001
        t["donnees_depuis"] = None
    return t


# ============================================================
# Analyse
# ============================================================

def analyser(t: dict, n: int) -> list[dict]:
    agg, abn = t["agg"], t["abn"]
    if agg.empty:
        return []
    agg = _entiers(agg, ["SECT_ID", "K", "TYPE_FACT"])
    for c in ("NB", "VOL", "MNT"):
        agg[c] = pd.to_numeric(agg[c], errors="coerce").fillna(0)
    abn = _entiers(abn, ["ABN_ID", "SECT_ID", "K", "TYPE_FACT"]) if not abn.empty else abn
    n1, n2 = decaler(n, 1), decaler(n, -2)
    hist6 = [decaler(n, -i) for i in range(NB_HIST, 0, -1)]
    tous12 = [decaler(n, -i) for i in range(NB_LONG, 0, -1)]
    cycles_h = tous12 + [n, n1]

    rel_nb = agg[agg["TYPE_FACT"] == 0].groupby(["STR_ID", "SECT_ID", "K"])["NB"].sum()
    rel_nb = rel_nb.rename("NB").reset_index()
    # Cycles significatifs : relevées + estimées + forfaits. Avec les seules
    # relevées, un secteur redécoupé et surtout estimé (TARHIL3 17 : 330
    # factures en 05, puis 72-86 dont 22-38 relevées) perdait tous ses cycles
    # récents et restait comparé à un cycle d'avant le redécoupage.
    tot_nb = agg.groupby(["STR_ID", "SECT_ID", "K"])["NB"].sum().rename("NB").reset_index()
    h = tot_nb[tot_nb["K"].isin(tous12)].copy()
    h["MAX"] = h.groupby(["STR_ID", "SECT_ID"])["NB"].transform("max")
    h = h[(h["NB"] >= MIN_ABONNES) & (h["NB"] >= PART_MIN_CYCLE * h["MAX"])]
    sig = {}
    for s, c, k in h[["STR_ID", "SECT_ID", "K"]].values:
        sig.setdefault((int(s), int(c)), set()).add(int(k))

    # Index des tables annexes
    def index(df, cles, colk=None):
        if df is None or df.empty:
            return {}
        df = _entiers(df.copy(), cles + ([colk] if colk else []))
        res = {}
        for r in df.to_dict("records"):
            k = (r["STR_ID"], r["SECT_ID"]) + ((r[colk],) if colk else ())
            res[k] = r
        return res
    i_rel = index(t["rel"], ["STR_ID", "SECT_ID"], "K")
    i_clo = index(t["clo"], ["STR_ID", "SECT_ID"], "K")
    i_pla = index(t["pla"], ["STR_ID", "SECT_ID"])
    i_act = index(t["act"], ["STR_ID", "SECT_ID"])
    i_agg = {}
    for r in agg.to_dict("records"):
        i_agg.setdefault((r["STR_ID"], r["SECT_ID"], r["K"]), {})[r["TYPE_FACT"]] = r
    centres = {int(r["STR_ID"]): r for r in t["centres"].to_dict("records")}
    secteurs = {int(r["SECT_ID"]): r for r in t["secteurs"].to_dict("records")}

    # Facturation en N, abonné par abonné
    fn = abn[abn["K"] == n] if not abn.empty else abn
    ici = set(map(tuple, fn[["STR_ID", "SECT_ID", "ABN_ID"]].drop_duplicates().values)) if len(fn) else set()
    partout = set(fn["ABN_ID"]) if len(fn) else set()
    partout_rel = set(fn[fn["TYPE_FACT"] == 0]["ABN_ID"]) if len(fn) else set()
    ref_abn, ref_rel = {}, {}
    if len(abn):
        # Abonnés facturés au cycle de référence (relevés, estimés, forfaits)
        at = abn[["STR_ID", "SECT_ID", "K", "ABN_ID"]].drop_duplicates()
        for (s, c, k), g in at.groupby(["STR_ID", "SECT_ID", "K"]):
            ref_abn[(int(s), int(c), int(k))] = g["ABN_ID"].values
        a0 = abn[abn["TYPE_FACT"] == 0][["STR_ID", "SECT_ID", "K", "ABN_ID"]].drop_duplicates()
        for (s, c, k), g in a0.groupby(["STR_ID", "SECT_ID", "K"]):
            ref_rel[(int(s), int(c), int(k))] = set(g["ABN_ID"].values)

    # Secteur actuel de chaque abonné (S_ABONNEMENT) : détecte les déplacements
    loc = {}
    tl = t.get("loc")
    if tl is not None and not tl.empty:
        tl = _entiers(tl.copy(), ["ABN_ID", "STR_ACT", "SECT_ACT"])
        for a, s2, c2, rs in tl[["ABN_ID", "STR_ACT", "SECT_ACT", "RES"]].values:
            loc[int(a)] = (int(s2), int(c2), int(_num(rs)))
    arrivees = {}

    def mois_fact(s2, c2):
        ks = sig.get((s2, c2))
        return " ".join(f"{k % 100:02d}" for k in sorted(ks)) if ks else ""

    def destinations(s, deps):
        cpt = {}
        for d in deps:
            cpt[d] = cpt.get(d, 0) + 1
        out = []
        for (s2, c2), nbd in sorted(cpt.items(), key=lambda x: -x[1]):
            arrivees[(s2, c2)] = arrivees.get((s2, c2), 0) + nbd
            num = (secteurs.get(c2) or {}).get("SECTEUR") or str(c2)
            cen = "" if s2 == s else f"{(centres.get(s2) or {}).get('CENTRE') or s2} "
            mf = mois_fact(s2, c2)
            out.append(f"{cen}{num} : {nbd} ab. ("
                       + (f"facturé en {mf}" if mf else "jamais facturé") + ")")
        return " ; ".join(out)

    def saisie_en_cours(r, s, c):
        """Relève en cours : cycle N, ou N+1 quand la saisie y est plus avancée
        (ex. RIYAD1 96 : 2 index en 11, 347 / 436 en 12)."""
        pn = int(_num((i_rel.get((s, c, n)) or {}).get("PREPARES")))
        pn1 = int(_num((i_rel.get((s, c, n1)) or {}).get("PREPARES")))
        sn, sn1 = r["SAISIS_N"], r["SAISIS_N1"]
        suiv = sn1 > sn or (sn == 0 and sn1 == 0 and pn1 > pn)
        cy, sa, pr = (n1, sn1, pn1) if suiv else (n, sn, pn)
        pr = max(pr, sa)
        r["CYCLE_SAISIE"] = cy
        r["SAISIS_EN_COURS"] = sa
        r["A_SAISIR"] = pr or None
        r["PCT_SAISIE"] = round(100 * sa / pr, 1) if pr else None

    auj = pd.Timestamp(date.today())
    lignes = []
    for (s, c), ks in sig.items():
        ks6 = sorted(k for k in ks if k in hist6)
        dernier = max(ks)
        act = _num((i_act.get((s, c)) or {}).get("ACTIFS_EQUIPES"), 0)
        r = {"STR_ID": s, "SECT_ID": c,
             "HISTORIQUE_MOIS": " ".join(f"{k % 100:02d}" for k in sorted(ks)),
             "DERNIER_CYCLE": dernier, "ACTIFS_EQUIPES": act}

        if not ks6:
            r.update(RYTHME="—", CYCLE_REF=dernier, CYCLE_ATTENDU=decaler(dernier, 2))
        else:
            mens = len(ks6) >= NB_MENSUEL
            r["RYTHME"] = "Mensuel" if mens else "Bimestriel"
            r["CYCLE_ATTENDU"] = decaler(max(ks6), 1 if mens else 2)
            r["CYCLE_REF"] = n2 if (mens and n2 in ks6) else max(ks6)
        ref = r["CYCLE_REF"]
        a_ref = i_agg.get((s, c, ref), {})
        r["VOLUME_REF_M3"] = round(sum(_num(v["VOL"]) for v in a_ref.values()))
        r["MONTANT_REF_MRU"] = round(sum(_num(v["MNT"]) for v in a_ref.values()))
        r["DATE_FACT_REF"] = _json((a_ref.get(0) or {}).get("D1"))
        a_n = i_agg.get((s, c, n), {})
        r["RELEVES_N"] = int(_num((a_n.get(0) or {}).get("NB")))
        r["ESTIMES_N"] = int(sum(_num((a_n.get(tf) or {}).get("NB")) for tf in (1, 2)))
        r["VOLUME_N_M3"] = round(sum(_num(v["VOL"]) for v in a_n.values()))
        r["SAISIS_N"] = int(_num((i_rel.get((s, c, n)) or {}).get("SAISIS")))
        r["SAISIS_N1"] = int(_num((i_rel.get((s, c, n1)) or {}).get("SAISIS")))
        saisie_en_cours(r, s, c)
        clo_n = i_clo.get((s, c, n))
        r["OUVERT_N"] = clo_n is not None
        r["PARC_N"] = _json((clo_n or {}).get("PARC"))
        r["PCT_DECLARE_N"] = _json((clo_n or {}).get("PCT_DECL"))
        r["CLOTURE_N"] = _json((clo_n or {}).get("CLOTURE"))
        prevue = (i_pla.get((s, c)) or {}).get("DATE_PREVUE")
        r["DATE_PREVUE_N"] = _json(prevue)
        a_venir = prevue is not None and not pd.isna(prevue) and pd.Timestamp(prevue) >= auj

        ids = ref_abn.get((s, c, ref))
        if ids is not None and len(ids):
            r["ABONNES_REF"] = len(ids)
            r["FACT_ICI"] = int(sum((s, c, a) in ici for a in ids))
            r["FACT_AILLEURS"] = int(sum((s, c, a) not in ici and a in partout for a in ids))
            r["DONT_RELEVES"] = int(sum(a in partout_rel for a in ids))
            rr = ref_rel.get((s, c, ref), set())
            r["RELEVES_REF"] = int(sum(a in rr for a in ids))
            manq = [int(a) for a in ids if (s, c, a) not in ici and a not in partout]
            res_ = [a for a in manq if a not in loc or loc[a][2] != 0]
            deps = [loc[a][:2] for a in manq
                    if a in loc and loc[a][2] == 0 and loc[a][:2] != (s, c)]
            r["RESILIES"], r["DEPLACES"] = len(res_), len(deps)
            r["DESTINATIONS"] = destinations(s, deps)
        else:
            r["ABONNES_REF"] = int(_num((a_ref.get(0) or {}).get("NB")))
            r["FACT_ICI"] = min(r["RELEVES_N"] + r["ESTIMES_N"], r["ABONNES_REF"])
            r["FACT_AILLEURS"] = 0
            r["DONT_RELEVES"] = min(r["RELEVES_N"], r["ABONNES_REF"])
            r["RESILIES"], r["DEPLACES"], r["DESTINATIONS"] = 0, 0, ""
            r["RELEVES_REF"] = int(_num((a_ref.get(0) or {}).get("NB")))
        base = max(r["ABONNES_REF"], 1)
        p_fact = (r["FACT_ICI"] + r["FACT_AILLEURS"]) / base
        r["PCT_FACTURES"] = round(100 * p_fact)
        r["PCT_RELEVES"] = round(100 * r["DONT_RELEVES"] / base)

        # Statut
        if not ks6:
            if r["RELEVES_N"] >= 0.5 * base:
                st = "Facturé"
            elif act < max(MIN_ABONNES, 0.3 * base):
                st = "VIDÉ"
            else:
                st = "ABANDONNÉ"
        elif r["CYCLE_ATTENDU"] > n:
            # Bimestriel relevé deux mois de suite (ex. 09 puis 10) : il a changé
            # de parité. Pas encore en retard, mais à surveiller (RIYAD1 96, KSAR 19).
            parite = (r["RYTHME"] == "Bimestriel" and len(ks6) >= 2
                      and ks6[-1] == decaler(ks6[-2], 1))
            st = "PARITÉ CHANGÉE" if parite else "Pas encore dû"
        elif p_fact < SEUIL_PARTIEL:
            st = "NON FACTURÉ"
        elif p_fact < SEUIL_FACTURE:
            st = "PARTIEL"
        elif (r["DONT_RELEVES"] / base < SEUIL_RELEVE
              and r["DONT_RELEVES"] / base < r["RELEVES_REF"] / base - 0.20
              and r["ABONNES_REF"] >= MIN_ESTIME_ABONNES
              and (r["VOLUME_REF_M3"] or 0) >= MIN_ESTIME_M3):
            # Suspect seulement si la part relevée CHUTE par rapport à la
            # référence : un secteur toujours estimé à 70 % (TARHIL3 17)
            # n'est pas un nouveau cas.
            st = "FACTURÉ EN ESTIMÉ"
        else:
            st = "Facturé (autre secteur)" if r["FACT_AILLEURS"] > r["FACT_ICI"] else "Facturé"
        if (st in ("NON FACTURÉ", "PARTIEL") and r["DEPLACES"] > 0
                and (r["FACT_ICI"] + r["FACT_AILLEURS"] + r["RESILIES"] + r["DEPLACES"]) / base
                >= SEUIL_FACTURE):
            # Les abonnés « manquants » ont été rattachés à un autre secteur
            # (redécoupage, ex. TEVRAGHZEINA-NORD 3 55 → 56) : pas un oubli de relève.
            st = "REDÉCOUPÉ"
        if st in ("NON FACTURÉ", "PARTIEL"):
            if r["SAISIS_N1"] >= 0.5 * base and r["SAISIS_N"] < 0.2 * base:
                st = "DÉCALÉ"
            elif a_venir and r["CYCLE_ATTENDU"] == n:
                # « En attente » seulement si c'est le cycle en cours qui est
                # attendu : un secteur qui a déjà sauté des cycles reste en retard.
                st = "EN ATTENTE"
        r["STATUT"] = st

        ce = centres.get(s, {})
        se = secteurs.get(c, {})
        r["CENTRE"] = ce.get("CENTRE")
        r["ZONE"] = ce.get("ZONE")
        r["ZONE_ID"] = _json(ce.get("ZONE_ID"))
        r["SECTEUR"] = se.get("SECTEUR")
        r["LIBELLE"] = se.get("LIBELLE")

        hist = []
        for k in cycles_h:
            ak = i_agg.get((s, c, k), {})
            rk = i_rel.get((s, c, k)) or {}
            ck = i_clo.get((s, c, k))
            hist.append({
                "cycle": k,
                "relevees": int(_num((ak.get(0) or {}).get("NB"))),
                "estimees": int(_num((ak.get(1) or {}).get("NB"))),
                "forfaits": int(_num((ak.get(2) or {}).get("NB"))),
                "volume": round(sum(_num(v["VOL"]) for v in ak.values())),
                "montant": round(sum(_num(v["MNT"]) for v in ak.values())),
                "date_fact": _json((ak.get(0) or {}).get("D1")),
                "saisis": int(_num(rk.get("SAISIS"))),
                "prepares": int(_num(rk.get("PREPARES"))),
                "debut_saisie": _json(rk.get("S1")),
                "fin_saisie": _json(rk.get("S2")),
                "ouvert": ck is not None,
                "parc": _json((ck or {}).get("PARC")),
                "pct_declare": _json((ck or {}).get("PCT_DECL")),
                "cloture": _json((ck or {}).get("CLOTURE")),
            })
        r["historique"] = hist
        r["COMMENTAIRE"], r["EXPLICATION"] = expliquer(r, n, a_venir)
        lignes.append({k: _json(v) if k != "historique" else v for k, v in r.items()})

    # Secteurs avec des abonnés actifs équipés mais aucune facture relevée
    # sur toute la fenêtre (ex. TEVRAGHZEINA-NORD 3 57 : 638 abonnés).
    avec_rel = set(map(tuple, rel_nb[["STR_ID", "SECT_ID"]].drop_duplicates()
                       .astype(int).values)) if len(rel_nb) else set()
    for (s, c), ra in i_act.items():
        s, c = int(s), int(c)
        act = int(_num(ra.get("ACTIFS_EQUIPES")))
        if act < MIN_JAMAIS or (s, c) in sig or (s, c) in avec_rel or s not in centres:
            continue
        hist = []
        estim = 0
        for k in cycles_h:
            ak = i_agg.get((s, c, k), {})
            rk = i_rel.get((s, c, k)) or {}
            ck = i_clo.get((s, c, k))
            estim += int(sum(_num((ak.get(tf) or {}).get("NB")) for tf in (1, 2)))
            hist.append({
                "cycle": k, "relevees": 0,
                "estimees": int(_num((ak.get(1) or {}).get("NB"))),
                "forfaits": int(_num((ak.get(2) or {}).get("NB"))),
                "volume": round(sum(_num(v["VOL"]) for v in ak.values())),
                "montant": round(sum(_num(v["MNT"]) for v in ak.values())),
                "date_fact": None, "saisis": int(_num(rk.get("SAISIS"))),
                "prepares": int(_num(rk.get("PREPARES"))),
                "debut_saisie": _json(rk.get("S1")), "fin_saisie": _json(rk.get("S2")),
                "ouvert": ck is not None, "parc": _json((ck or {}).get("PARC")),
                "pct_declare": _json((ck or {}).get("PCT_DECL")),
                "cloture": _json((ck or {}).get("CLOTURE")),
            })
        clo_n = i_clo.get((s, c, n))
        ce, se = centres.get(s, {}), secteurs.get(c, {})
        arr = arrivees.get((s, c), 0)
        saisis = sum(h_["saisis"] for h_ in hist)
        depuis = lib(max(cycles_h[0], int(_num(t.get("donnees_depuis"), 0) or 0)))
        expl = (f"Aucune facture relevée depuis {depuis} alors que le secteur compte "
                f"{_fmt(act)} abonnés actifs équipés d'un compteur. "
                + (f"{_fmt(estim)} factures estimées/forfaits sur la période. " if estim else
                   "Aucune facture estimée non plus. ")
                + (f"{_fmt(saisis)} compteurs saisis sur la période. " if saisis else
                   "Aucun compteur saisi. ")
                + (f"{_fmt(arr)} abonnés y ont été déplacés depuis un autre secteur. " if arr else "")
                + "Conclusion : secteur jamais relevé ni facturé — nouveau secteur pas encore "
                  "mis en tournée, ou abonnés rattachés à un secteur sans relève. À vérifier.")
        r = {"STR_ID": s, "SECT_ID": c, "HISTORIQUE_MOIS": "", "DERNIER_CYCLE": None,
             "ACTIFS_EQUIPES": act, "RYTHME": "—", "CYCLE_REF": None, "CYCLE_ATTENDU": None,
             "VOLUME_REF_M3": 0, "MONTANT_REF_MRU": 0, "DATE_FACT_REF": None,
             "RELEVES_N": 0, "ESTIMES_N": hist[-2]["estimees"] + hist[-2]["forfaits"],
             "VOLUME_N_M3": hist[-2]["volume"], "SAISIS_N": hist[-2]["saisis"],
             "SAISIS_N1": hist[-1]["saisis"], "OUVERT_N": clo_n is not None,
             "PARC_N": _json((clo_n or {}).get("PARC")),
             "PCT_DECLARE_N": _json((clo_n or {}).get("PCT_DECL")),
             "CLOTURE_N": _json((clo_n or {}).get("CLOTURE")),
             "DATE_PREVUE_N": _json((i_pla.get((s, c)) or {}).get("DATE_PREVUE")),
             "ABONNES_REF": act, "FACT_ICI": 0, "FACT_AILLEURS": 0, "DONT_RELEVES": 0,
             "PCT_FACTURES": 0, "PCT_RELEVES": 0, "RESILIES": 0, "DEPLACES": 0,
             "DESTINATIONS": "", "ARRIVEES": arr, "STATUT": "JAMAIS FACTURÉ",
             "CENTRE": ce.get("CENTRE"), "ZONE": ce.get("ZONE"),
             "ZONE_ID": _json(ce.get("ZONE_ID")), "SECTEUR": se.get("SECTEUR"),
             "LIBELLE": se.get("LIBELLE"), "historique": hist,
             "COMMENTAIRE": f"{_fmt(act)} abonnés équipés, aucune facture relevée depuis {depuis}"
                            + (f" ({_fmt(arr)} déplacés ici)" if arr else ""),
             "EXPLICATION": expl}
        saisie_en_cours(r, s, c)
        lignes.append({k: _json(v) if k != "historique" else v for k, v in r.items()})

    lignes.sort(key=lambda r: (ORDRE.get(r["STATUT"], 9), -(r["VOLUME_REF_M3"] or 0),
                               -(r["ACTIFS_EQUIPES"] or 0)))
    return lignes


def expliquer(r: dict, n: int, a_venir: bool) -> tuple[str, str]:
    """Commentaire court + explication détaillée, en clair."""
    st = r["STATUT"]
    ref, att, der = r["CYCLE_REF"], r["CYCLE_ATTENDU"], r["DERNIER_CYCLE"]
    mois_rel = ", ".join(r["HISTORIQUE_MOIS"].split())
    nb, fact = r["ABONNES_REF"], r["FACT_ICI"] + r["FACT_AILLEURS"]
    manquants = max(nb - fact, 0)
    vol, mnt = _fmt(r["VOLUME_REF_M3"]), _fmt(r["MONTANT_REF_MRU"])
    p = []

    if r["RYTHME"] == "Mensuel":
        p.append(f"Secteur relevé tous les mois (mois relevés sur 12 mois : {mois_rel}).")
    elif r["RYTHME"] == "Bimestriel":
        par = "impairs" if att % 2 else "pairs"
        p.append(f"Secteur bimestriel, relevé les mois {par} (mois relevés sur 12 mois : {mois_rel}).")
    else:
        p.append(f"Mois relevés sur 12 mois : {mois_rel}. Aucune relève sur les 6 derniers mois.")
    p.append(f"Cycle de référence {lib(ref)} : {_fmt(nb)} abonnés facturés (dont {_fmt(r.get('RELEVES_REF'))} relevés), {vol} m³ et {mnt} MRU "
             f"facturés (facturation du {_jour(r.get('DATE_FACT_REF'))}).")
    if st not in ("ABANDONNÉ", "VIDÉ"):
        if att < n:
            sautes = []
            k = att
            while k < n:
                sautes.append(lib(k))
                k = decaler(k, 1 if r["RYTHME"] == "Mensuel" else 2)
            p.append(f"Dernière relève en {lib(der)} : la relève suivante était attendue en "
                     f"{lib(att)}, elle n'a pas eu lieu (cycle(s) sauté(s) : {', '.join(sautes)}).")
        else:
            p.append(f"La relève suivante était attendue sur le cycle {lib(att)}.")
    ouvert = ("ouvert dans CLOTURE_SECTEUR"
              + (f" (parc {_fmt(r['PARC_N'])}, {_fmt(r['PCT_DECLARE_N'])} % déclarés, "
                 f"{'clôturé' if _num(r['CLOTURE_N']) == 1 else 'non clôturé'})")
              if r["OUVERT_N"] else "NON OUVERT pour la relève (aucune ligne CLOTURE_SECTEUR)")
    p.append(f"Sur le cycle {lib(n)} : {_fmt(fact)} abonnés facturés sur {_fmt(nb)} "
             f"({_fmt(r['DONT_RELEVES'])} relevés"
             + (f", {_fmt(r['FACT_AILLEURS'])} dans un autre secteur" if r["FACT_AILLEURS"] else "")
             + f"), {_fmt(r['SAISIS_N'])} compteurs saisis, secteur {ouvert}"
             + (f", date prévue {_jour(r['DATE_PREVUE_N'])}" if r.get("DATE_PREVUE_N") else
                ", pas de date prévue au planning") + ".")
    if r.get("A_SAISIR"):
        p.append(f"Saisie en cours sur le cycle {lib(r['CYCLE_SAISIE'])} : "
                 f"{_fmt(r['SAISIS_EN_COURS'])} compteurs saisis sur {_fmt(r['A_SAISIR'])} "
                 f"({_fmt(r['PCT_SAISIE'])} %).")
    if r.get("RESILIES") or r.get("DEPLACES"):
        p.append(f"Parmi les {_fmt(manquants)} abonnés non facturés : "
                 f"{_fmt(r.get('RESILIES'))} résiliés, {_fmt(r.get('DEPLACES'))} rattachés "
                 f"aujourd'hui à un autre secteur"
                 + (f" — {r['DESTINATIONS']} —" if r.get("DESTINATIONS") else "")
                 + f", {_fmt(max(manquants - r.get('RESILIES', 0) - r.get('DEPLACES', 0), 0))} "
                   f"restent dans ce secteur.")
    if r.get("ACTIFS_EQUIPES") is not None:
        p.append(f"Abonnés actifs équipés d'un compteur aujourd'hui : {_fmt(r['ACTIFS_EQUIPES'])}.")

    if st == "NON FACTURÉ":
        court = "Non relevé et non facturé" + (" — secteur non ouvert" if not r["OUVERT_N"] else "")
        p.append(f"Conclusion : la relève n'a pas été faite. Environ {vol} m³ ({mnt} MRU) ne sont "
                 f"pas facturés par rapport au cycle de référence.")
    elif st == "ABANDONNÉ":
        mois_sans = (n // 100 * 12 + n % 100) - (der // 100 * 12 + der % 100)
        court = f"Plus relevé depuis {lib(der)} ({mois_sans} mois)"
        p.append(f"Conclusion : secteur abandonné. Plus aucune relève depuis {lib(der)}, soit "
                 f"{mois_sans} mois, alors qu'il reste {_fmt(r['ACTIFS_EQUIPES'])} abonnés équipés. "
                 f"Chaque cycle sauté représente environ {vol} m³ ({mnt} MRU).")
    elif st == "PARTIEL":
        court = f"{_fmt(manquants)} abonnés non facturés sur {_fmt(nb)}"
        p.append(f"Conclusion : relève incomplète. {_fmt(manquants)} abonnés relevés en {lib(ref)} "
                 f"n'ont pas été facturés en {lib(n)}.")
    elif st == "REDÉCOUPÉ":
        reste = max(manquants - r.get("RESILIES", 0) - r.get("DEPLACES", 0), 0)
        court = (f"{_fmt(r['DEPLACES'])} abonnés déplacés → {r.get('DESTINATIONS') or 'autre secteur'}"
                 + (f" ; {_fmt(reste)} réellement non facturés" if reste else ""))
        p.append(f"Conclusion : redécoupage, pas un oubli de relève. {_fmt(r['DEPLACES'])} abonnés "
                 f"relevés en {lib(ref)} ont été rattachés à un autre secteur et seront facturés "
                 f"avec lui (au cycle suivant si ce secteur est sur l'autre parité). "
                 f"À vérifier : que le secteur de destination est bien relevé et facturé"
                 + (f" ; {_fmt(reste)} abonnés restés ici ne sont pas facturés." if reste else "."))
    elif st == "FACTURÉ EN ESTIMÉ":
        court = f"Facturé, mais seulement {_fmt(r['DONT_RELEVES'])} relevés sur {_fmt(nb)}"
        p.append("Conclusion : le secteur a été facturé, mais surtout en estimé. La relève des "
                 "compteurs n'a pas été faite pour la majorité des abonnés.")
    elif st == "DÉCALÉ":
        court = f"Relève rattachée au cycle {lib(decaler(n, 1))} ({_fmt(r['SAISIS_N1'])} saisis)"
        p.append(f"Conclusion : la relève a été faite, mais enregistrée sur le cycle "
                 f"{lib(decaler(n, 1))} ({_fmt(r['SAISIS_N1'])} compteurs saisis). Aucune facture "
                 f"en {lib(n)} : la prochaine facture couvrira une période plus longue.")
    elif st == "EN ATTENTE":
        court = (f"Échéance {_jour(r['DATE_PREVUE_N'])} pas encore atteinte"
                 f" — {_fmt(r['SAISIS_N'])} saisis")
        p.append(f"Conclusion : pas encore en retard, la date prévue ({_jour(r['DATE_PREVUE_N'])}) "
                 f"n'est pas atteinte. À surveiller.")
    elif st == "VIDÉ":
        court = "Secteur vidé (plus d'abonnés équipés)"
        p.append("Conclusion : le secteur n'a presque plus d'abonnés équipés : redécoupage ou "
                 "abonnements déplacés, pas un oubli de relève.")
    elif st == "PARITÉ CHANGÉE":
        ks = sorted(int(x) for x in r["HISTORIQUE_MOIS"].split())
        avant = ks[-2] if len(ks) >= 2 else None
        par = "pairs" if att % 2 == 0 else "impairs"
        court = (f"Relevé en {avant:02d} puis {der % 100:02d} : passé aux mois {par}, "
                 f"attendu en {lib(att)}") if avant else f"Parité changée, attendu en {lib(att)}"
        p.append(f"Conclusion : secteur bimestriel relevé deux mois de suite "
                 f"({avant:02d} et {der % 100:02d}) : il est passé aux mois {par}. "
                 f"Il n'est pas en retard sur {lib(n)}, sa prochaine relève est attendue en "
                 f"{lib(att)}. À surveiller : vérifier qu'il est bien relevé et facturé en "
                 f"{lib(att)}." if avant else "Conclusion : parité changée, à surveiller.")
    elif st in ("Facturé", "Facturé (autre secteur)") and nb and r["DONT_RELEVES"] / nb < SEUIL_RELEVE:
        court = (f"Facturé — relève faible mais habituelle ({_fmt(r['DONT_RELEVES'])} relevés "
                 f"sur {_fmt(nb)}, {_fmt(r.get('RELEVES_REF'))} au cycle de réf.)")
        petit = nb < MIN_ESTIME_ABONNES or (r["VOLUME_REF_M3"] or 0) < MIN_ESTIME_M3
        if petit:
            court = (f"Facturé — petit secteur, {_fmt(r['DONT_RELEVES'])} relevés sur {_fmt(nb)} "
                     f"(non signalé)")
            p.append(f"Conclusion : secteur facturé. Beaucoup d'abonnés sont facturés en estimé "
                     f"({_fmt(r['DONT_RELEVES'])} relevés sur {_fmt(nb)}, "
                     f"{_fmt(r.get('RELEVES_REF'))} en {lib(ref)}), mais le secteur est trop petit "
                     f"pour être signalé (moins de {MIN_ESTIME_ABONNES} abonnés ou "
                     f"{MIN_ESTIME_M3} m³).")
        else:
            p.append(f"Conclusion : secteur facturé normalement. Beaucoup d'abonnés sont facturés "
                     f"en estimé ({_fmt(r['DONT_RELEVES'])} relevés sur {_fmt(nb)}), mais c'était "
                     f"déjà le cas en {lib(ref)} ({_fmt(r.get('RELEVES_REF'))} relevés) : pas un "
                     f"nouveau problème.")
    elif st == "Pas encore dû":
        court = f"Attendu en {lib(att)}"
    else:
        court = ""
    return court, " ".join(p)


# ============================================================
# Lancement, état, fichier
# ============================================================

ETAT: dict = {"en_cours": False}
_verrou = threading.Lock()


def executer(n: int, zones=None, noms=None, progression=None, source: str = "local") -> dict:
    """source « local » : base DuckDB (rapide, défaut) ; « oracle » : centre par centre."""
    t0 = time.time()
    t = (extraire(n, zones, noms, progression) if source == "oracle"
         else extraire_local(n, zones, noms, progression))
    lignes = analyser(t, n)
    resume = {}
    for r in lignes:
        resume[r["STATUT"]] = resume.get(r["STATUT"], 0) + 1
    perim = (", ".join(noms) if noms else
             ", ".join(config.zone_libelle(z) for z in zones) if zones else "Toute la Mauritanie")
    return {
        "cycle": n, "cycle_lib": lib(n), "perimetre": perim,
        "genere_le": datetime.now().isoformat(timespec="seconds"),
        "duree_s": round(time.time() - t0), "nb_centres": len(t["centres"]),
        "source": "Oracle" if source == "oracle" else "base locale DuckDB",
        "echecs": t["echecs"], "resume": resume, "secteurs": lignes,
        "zones": list(zones) if zones else None,
        "donnees_depuis": t.get("donnees_depuis"),
        "historique_requis": decaler(n, -NB_LONG),
        "auto": n == _cycle_courant() and not zones and not noms,
    }


AGE_MAX_S = 600            # résultat recalculé automatiquement au-delà de 10 min


def _cycle_courant() -> int:
    return date.today().year * 100 + date.today().month


def _age_s(res: dict) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(res["genere_le"])).total_seconds()
    except Exception:  # noqa: BLE001
        return 1e9


def resultat_a_jour() -> dict | None:
    """Résultat enregistré, recalculé automatiquement (base locale, quelques
    secondes) s'il manque, s'il a plus de 10 minutes, ou si le mois a changé.
    Un cycle ou une zone choisis à la main sont conservés."""
    res = charger()
    auto = res is None or res.get("auto", True)
    besoin = (res is None or res.get("source") != "base locale DuckDB"
              or _age_s(res) > AGE_MAX_S
              or (auto and res.get("cycle") != _cycle_courant()))
    if not besoin or ETAT.get("en_cours"):
        return res
    if not _verrou.acquire(blocking=False):
        return res
    try:
        n = _cycle_courant() if auto else int(res["cycle"])
        zs = None if res is None else res.get("zones")
        nouveau = executer(n, zs, None, None, "local")
        sauver(nouveau)
        return nouveau
    except Exception as exc:  # noqa: BLE001
        log.exception("contrôle facturation automatique")
        if res is not None:
            res["erreur_auto"] = str(exc).splitlines()[0][:300]
        return res
    finally:
        _verrou.release()


def sauver(res: dict) -> None:
    FICHIER.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER.with_suffix(".tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False, default=_json), encoding="utf-8")
    tmp.replace(FICHIER)


def charger() -> dict | None:
    if not FICHIER.exists():
        return None
    return json.loads(FICHIER.read_text(encoding="utf-8"))


def _tache(n, zones):
    def prog(i, total, nom):
        ETAT.update(centre_i=i, nb_centres=total, centre=nom)
    try:
        with _verrou:
            res = executer(n, zones, None, prog)
        sauver(res)
        ETAT.update(en_cours=False, fin=datetime.now().isoformat(timespec="seconds"),
                    erreur=None)
    except Exception as exc:  # noqa: BLE001
        log.exception("contrôle facturation")
        ETAT.update(en_cours=False, erreur=str(exc).splitlines()[0][:300],
                    fin=datetime.now().isoformat(timespec="seconds"))


# ============================================================
# Excel
# ============================================================

COLONNES = [
    ("ZONE", "Zone"), ("CENTRE", "Centre"), ("SECTEUR", "N° secteur"), ("LIBELLE", "Secteur"),
    ("STATUT", "Statut"), ("COMMENTAIRE", "Commentaire"), ("RYTHME", "Rythme"),
    ("HISTORIQUE_MOIS", "Mois relevés (12 mois)"), ("DERNIER_CYCLE", "Dernier cycle relevé"),
    ("CYCLE_REF", "Cycle de référence"), ("CYCLE_ATTENDU", "Cycle attendu"),
    ("ABONNES_REF", "Abonnés facturés (réf.)"), ("RELEVES_REF", "dont relevés (réf.)"), ("FACT_ICI", "Facturés N (ce secteur)"),
    ("FACT_AILLEURS", "Facturés N (autre secteur)"), ("DONT_RELEVES", "dont relevés"),
    ("PCT_FACTURES", "% facturés"), ("VOLUME_REF_M3", "Volume réf. (m³)"),
    ("MONTANT_REF_MRU", "Montant réf. (MRU)"), ("VOLUME_N_M3", "Volume N (m³)"),
    ("SAISIS_N", "Compteurs saisis N"), ("SAISIS_N1", "Compteurs saisis N+1"),
    ("CYCLE_SAISIE", "Cycle en saisie"), ("SAISIS_EN_COURS", "Saisis (en cours)"),
    ("A_SAISIR", "Compteurs à relever"), ("PCT_SAISIE", "% saisi"),
    ("OUVERT_N", "Ouvert CLOTURE N"), ("PARC_N", "Parc N"), ("PCT_DECLARE_N", "% déclaré N"),
    ("DATE_PREVUE_N", "Date prévue N"), ("ACTIFS_EQUIPES", "Abonnés actifs équipés"),
    ("RESILIES", "Non facturés résiliés"), ("DEPLACES", "Non facturés déplacés"),
    ("DESTINATIONS", "Secteurs de destination"), ("ARRIVEES", "Abonnés déplacés ici"),
    ("EXPLICATION", "Explication"),
]


def excel(res: dict) -> bytes:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    df = pd.DataFrame([{k: v for k, v in r.items() if k != "historique"} for r in res["secteurs"]])
    if df.empty:
        df = pd.DataFrame(columns=[k for k, _ in COLONNES])
    for c in ("DERNIER_CYCLE", "CYCLE_REF", "CYCLE_ATTENDU", "CYCLE_SAISIE"):
        if c in df:
            df[c] = df[c].map(lib)
    for c in ("DATE_PREVUE_N",):
        if c in df:
            df[c] = df[c].map(_jour)
    present = [(k, v) for k, v in COLONNES if k in df.columns]

    def mise(d):
        return d[[k for k, _ in present]].rename(columns=dict(present))
    sus = df[df["STATUT"].isin(SUSPECTS)] if len(df) else df
    d2 = df.copy()
    d2["_S"] = d2["STATUT"].isin(SUSPECTS) & (d2["STATUT"] != "REDÉCOUPÉ")
    d2["VS"] = d2["VOLUME_REF_M3"].where(d2["_S"], 0)
    d2["MS"] = d2["MONTANT_REF_MRU"].where(d2["_S"], 0)
    resume = (d2.groupby(["ZONE", "CENTRE"])
                .agg(Non_factures=("STATUT", lambda s: (s == "NON FACTURÉ").sum()),
                     Abandonnes=("STATUT", lambda s: (s == "ABANDONNÉ").sum()),
                     Partiels=("STATUT", lambda s: (s == "PARTIEL").sum()),
                     En_estime=("STATUT", lambda s: (s == "FACTURÉ EN ESTIMÉ").sum()),
                     Decales=("STATUT", lambda s: (s == "DÉCALÉ").sum()),
                     Parite_changee=("STATUT", lambda s: (s == "PARITÉ CHANGÉE").sum()),
                     Jamais_factures=("STATUT", lambda s: (s == "JAMAIS FACTURÉ").sum()),
                     Redecoupes=("STATUT", lambda s: (s == "REDÉCOUPÉ").sum()),
                     Volume_ref_suspects_m3=("VS", "sum"), Montant_ref_suspects_MRU=("MS", "sum"))
                .reset_index().sort_values("Volume_ref_suspects_m3", ascending=False)) \
        if len(d2) else pd.DataFrame()
    titre = (f"Contrôle de facturation — cycle {res['cycle_lib']} — {res['perimetre']} — "
             f"généré le {res['genere_le'].replace('T', ' ')}")
    couleurs = {"NON FACTURÉ": "FDE2E1", "ABANDONNÉ": "F8CBAD", "PARTIEL": "FFF2CC",
                "FACTURÉ EN ESTIMÉ": "FCE4D6", "DÉCALÉ": "FFF9DB", "EN ATTENTE": "EEF3FA",
                "PARITÉ CHANGÉE": "EDE7F6", "JAMAIS FACTURÉ": "F8CBAD",
                "REDÉCOUPÉ": "E0F2F1"}
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for nom, d in (("Suspects", mise(sus)), ("Par centre", resume), ("Tous les secteurs", mise(df))):
            d.to_excel(xw, sheet_name=nom, index=False, startrow=2)
            ws = xw.sheets[nom]
            ws["A1"] = titre
            ws["A1"].font = Font(bold=True, size=12, color="1F3864")
            for c in ws[3]:
                c.font = Font(bold=True, color="FFFFFF")
                c.fill = PatternFill("solid", fgColor="1F3864")
                c.alignment = Alignment(wrap_text=True, vertical="center")
            ws.freeze_panes = "A4"
            for i, col in enumerate(d.columns, start=1):
                large = max([len(str(col))] + [len(str(x)) for x in d[col].head(300)])
                ws.column_dimensions[get_column_letter(i)].width = min(max(10, large + 2), 60)
            if "Statut" in d.columns:
                j = list(d.columns).index("Statut")
                for row in ws.iter_rows(min_row=4):
                    coul = couleurs.get(row[j].value)
                    if coul:
                        for c in row:
                            c.fill = PatternFill("solid", fgColor=coul)
    return buf.getvalue()


# ============================================================
# Routes
# ============================================================

@router.get("/api/controle-facturation")
def api_resultat() -> dict:
    res = resultat_a_jour()
    return res or {"vide": True}


@router.get("/api/controle-facturation/etat")
def api_etat() -> dict:
    return dict(ETAT)


@router.post("/api/controle-facturation/lancer")
def api_lancer(cycle: int | None = Query(None, description="AAAAMM, défaut : mois en cours"),
               zones: str | None = Query(None, description="sous-zones, ex. 11,12,13")) -> dict:
    if True:
        if ETAT.get("en_cours"):
            return {"ok": False, "message": "Un contrôle est déjà en cours.", **ETAT}
        n = int(cycle) if cycle else date.today().year * 100 + date.today().month
        zs = [int(z) for z in zones.split(",") if z.strip()] if zones else None
        ETAT.clear()
        ETAT.update(en_cours=True, debut=datetime.now().isoformat(timespec="seconds"),
                    cycle=n, zones=zs, centre_i=0, nb_centres=0, centre="", erreur=None)
        threading.Thread(target=_tache, args=(n, zs), daemon=True).start()
    return {"ok": True, **ETAT}


@router.get("/api/controle-facturation/export")
def api_export() -> Response:
    res = charger()
    if not res:
        raise HTTPException(404, "Aucun contrôle enregistré : lancez-le d'abord.")
    nom = f"controle_facturation_{res['cycle']}.xlsx"
    return Response(excel(res),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nom}"'})
