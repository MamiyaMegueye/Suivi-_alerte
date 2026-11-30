"""Suivi des cas suspects de consommation nulle (onglet Mutation GC).

Chaque anomalie « conso nulle » peut être enregistrée comme cas suspect, puis
suivre les étapes disciplinaires dans l'ordre :
    1. Avertissement  ->  2. Demande d'explication  ->  3. Mise à pied
Un cas peut aussi être clos (justifié / classé) à n'importe quelle étape.
Le registre est un fichier JSON : data/suivi_cas_mgc.json (rien dans Oracle).
"""
from __future__ import annotations

import io
import json
import logging
import threading
from datetime import datetime

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import StreamingResponse

from src import config

log = logging.getLogger("suivi_cas")
router = APIRouter(tags=["mutation-gc"])

FICHIER = config.BASE_DIR / "data" / "suivi_cas_mgc.json"
_VERROU = threading.Lock()

ETAPES = ["AVERTISSEMENT", "DEMANDE_EXPLICATION", "MISE_A_PIED"]
LIBELLES = {"AVERTISSEMENT": "Avertissement", "DEMANDE_EXPLICATION": "Demande d'explication",
            "MISE_A_PIED": "Mise à pied", "CLOS": "Clos"}
# Champs repris de la ligne « conso nulle »
CHAMPS = ["NUM_DEMANDE", "TYPE_DEMANDE", "DATE_DEMANDE", "REF_ABONNEMENT", "CLIENT", "CENTRE",
          "STR_ID", "ZONE_ID", "SECTEUR", "NUM_COMPTEUR", "CALIBRE", "CALIBRE_ANCIEN",
          "MATRICULE_AGENT", "NUM_FACTURE", "DATE_FACTURE", "CONSOMMATION", "MONTANT"]


def _lire() -> dict:
    if not FICHIER.exists():
        return {}
    try:
        return json.loads(FICHIER.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("registre des cas illisible (%s) : %s", FICHIER, exc)
        raise HTTPException(500, "Registre des cas illisible : data/suivi_cas_mgc.json")


def _ecrire(cas: dict):
    FICHIER.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER.with_suffix(".tmp")
    tmp.write_text(json.dumps(cas, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(FICHIER)          # écriture atomique


def _maintenant() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _sortie(cas: dict) -> list[dict]:
    """Liste triée (cas en cours d'abord, puis plus récents), avec le nombre de
    cas de chaque agent (récidive)."""
    par_agent: dict[str, int] = {}
    for c in cas.values():
        a = str(c.get("MATRICULE_AGENT") or "")
        if a:
            par_agent[a] = par_agent.get(a, 0) + 1
    lignes = []
    for c in cas.values():
        l = dict(c)
        l["ETAPE_LIBELLE"] = LIBELLES.get(c["ETAPE"], c["ETAPE"])
        l["NB_CAS_AGENT"] = par_agent.get(str(c.get("MATRICULE_AGENT") or ""), 0)
        for e in ETAPES:
            h = next((x for x in c["HISTORIQUE"] if x["etape"] == e), None)
            l["DATE_" + e] = h["date"] if h else None
        l["DERNIER_COMMENTAIRE"] = next((x.get("commentaire") for x in reversed(c["HISTORIQUE"])
                                         if x.get("commentaire")), None)
        lignes.append(l)
    lignes.sort(key=lambda l: l["HISTORIQUE"][-1]["date"], reverse=True)   # plus récents d'abord
    lignes.sort(key=lambda l: l["ETAPE"] == "CLOS")                          # cas clos en bas
    return lignes


@router.get("/api/mutation-gc/suivi")
def liste_cas():
    with _VERROU:
        return {"cas": _sortie(_lire())}


@router.post("/api/mutation-gc/suivi")
def ajouter_cas(ligne: dict = Body(...)):
    """Enregistre une anomalie conso nulle comme cas suspect : étape 1, Avertissement."""
    num = str(ligne.get("NUM_DEMANDE") or "").strip()
    if not num:
        raise HTTPException(400, "NUM_DEMANDE manquant")
    with _VERROU:
        cas = _lire()
        if num in cas:
            raise HTTPException(409, f"La demande {num} est déjà enregistrée ({LIBELLES[cas[num]['ETAPE']]}).")
        c = {k: ligne.get(k) for k in CHAMPS}
        c["NUM_DEMANDE"] = num
        c["ETAPE"] = ETAPES[0]
        c["CREE_LE"] = _maintenant()
        c["HISTORIQUE"] = [{"etape": ETAPES[0], "date": c["CREE_LE"],
                            "commentaire": (ligne.get("COMMENTAIRE") or "").strip() or None}]
        cas[num] = c
        _ecrire(cas)
        log.info("suivi : cas %s enregistré (agent %s) — Avertissement", num, c.get("MATRICULE_AGENT"))
        return {"ok": True, "cas": c}


@router.post("/api/mutation-gc/suivi/{num}/suivante")
def etape_suivante(num: str, corps: dict = Body(default={})):
    """Passe le cas à l'étape suivante : Avertissement -> Demande d'explication -> Mise à pied."""
    with _VERROU:
        cas = _lire()
        c = cas.get(num)
        if not c:
            raise HTTPException(404, f"Cas {num} introuvable")
        if c["ETAPE"] == "CLOS":
            raise HTTPException(400, "Cas clos")
        i = ETAPES.index(c["ETAPE"])
        if i == len(ETAPES) - 1:
            raise HTTPException(400, "Dernière étape (mise à pied) déjà atteinte")
        c["ETAPE"] = ETAPES[i + 1]
        c["HISTORIQUE"].append({"etape": c["ETAPE"], "date": _maintenant(),
                                "commentaire": (corps.get("commentaire") or "").strip() or None})
        _ecrire(cas)
        log.info("suivi : cas %s -> %s", num, c["ETAPE"])
        return {"ok": True, "cas": c}


@router.post("/api/mutation-gc/suivi/{num}/clore")
def clore(num: str, corps: dict = Body(default={})):
    """Clôt le cas (explication acceptée, sanction exécutée, erreur…), avec un motif."""
    motif = (corps.get("commentaire") or "").strip()
    if not motif:
        raise HTTPException(400, "Indique le motif de clôture")
    with _VERROU:
        cas = _lire()
        c = cas.get(num)
        if not c:
            raise HTTPException(404, f"Cas {num} introuvable")
        c["ETAPE_AVANT_CLOTURE"] = c["ETAPE"]
        c["ETAPE"] = "CLOS"
        c["HISTORIQUE"].append({"etape": "CLOS", "date": _maintenant(), "commentaire": motif})
        _ecrire(cas)
        return {"ok": True, "cas": c}


@router.put("/api/mutation-gc/suivi/{num}")
def modifier(num: str, corps: dict = Body(...)):
    """Modification libre d'un cas par l'utilisateur : étape (y compris retour
    en arrière ou réouverture), dates des étapes, agent, commentaire."""
    with _VERROU:
        cas = _lire()
        c = cas.get(num)
        if not c:
            raise HTTPException(404, f"Cas {num} introuvable")
        etape = corps.get("ETAPE") or c["ETAPE"]
        if etape not in ETAPES + ["CLOS"]:
            raise HTTPException(400, f"Étape inconnue : {etape}")
        if "MATRICULE_AGENT" in corps:
            c["MATRICULE_AGENT"] = (str(corps.get("MATRICULE_AGENT") or "").strip() or None)
        # Historique reconstruit : une entrée par étape atteinte, avec sa date
        # (saisie ou conservée) et son commentaire.
        anciens = {h["etape"]: h for h in c["HISTORIQUE"]}
        rang = (ETAPES + ["CLOS"]).index(etape)
        atteintes = ETAPES[:rang + 1] if etape != "CLOS" else \
            [e for e in ETAPES if e in anciens] or [ETAPES[0]]
        if etape == "CLOS":
            atteintes = atteintes + ["CLOS"]
        dates = corps.get("DATES") or {}
        coms = corps.get("COMMENTAIRES") or {}
        histo = []
        for e in atteintes:
            h = dict(anciens.get(e) or {"etape": e, "date": _maintenant(), "commentaire": None})
            if dates.get(e):
                h["date"] = str(dates[e]).replace("T", " ")[:16]
            if e in coms:
                h["commentaire"] = (coms[e] or "").strip() or None
            histo.append(h)
        if etape == "CLOS" and not (histo[-1].get("commentaire")):
            raise HTTPException(400, "Indique le motif de clôture")
        c["ETAPE"] = etape
        c["HISTORIQUE"] = histo
        c["MODIFIE_LE"] = _maintenant()
        _ecrire(cas)
        log.info("suivi : cas %s modifié à la main -> %s", num, etape)
        return {"ok": True, "cas": c}


@router.delete("/api/mutation-gc/suivi/{num}")
def supprimer(num: str):
    """Retire un cas signalé par erreur du registre."""
    with _VERROU:
        cas = _lire()
        if num not in cas:
            raise HTTPException(404, f"Cas {num} introuvable")
        del cas[num]
        _ecrire(cas)
        log.info("suivi : cas %s supprimé", num)
        return {"ok": True}


# ---- Photo fournie (Oui / Non) par anomalie conso nulle, saisie à l'écran ----
FICHIER_PHOTOS = config.BASE_DIR / "data" / "photos_conso_nulle.json"


def lire_photos() -> dict:
    if not FICHIER_PHOTOS.exists():
        return {}
    try:
        return json.loads(FICHIER_PHOTOS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@router.get("/api/mutation-gc/photos")
def photos():
    with _VERROU:
        return lire_photos()


@router.put("/api/mutation-gc/photos/{num}")
def photo(num: str, corps: dict = Body(...)):
    """corps : {"photo": "Oui" | "Non"}."""
    v = str(corps.get("photo") or "").strip().capitalize()
    if v not in ("Oui", "Non"):
        raise HTTPException(400, "Valeur attendue : Oui ou Non")
    with _VERROU:
        d = lire_photos()
        d[str(num)] = v
        FICHIER_PHOTOS.parent.mkdir(parents=True, exist_ok=True)
        tmp = FICHIER_PHOTOS.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(FICHIER_PHOTOS)
    return {"ok": True, "num": num, "photo": v}


@router.get("/api/mutation-gc/suivi/export")
def export_cas():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    with _VERROU:
        lignes = _sortie(_lire())
    cols = [("NUM_DEMANDE", "N° demande", 13), ("TYPE_DEMANDE", "Type", 18), ("CLIENT", "Client", 28),
            ("CENTRE", "Centre", 18), ("SECTEUR", "Secteur", 9), ("REF_ABONNEMENT", "Réf abonnement", 14),
            ("MATRICULE_AGENT", "Agent (matricule)", 12), ("NB_CAS_AGENT", "Cas de l'agent", 10),
            ("NUM_FACTURE", "N° facture", 13), ("CONSOMMATION", "Conso", 8),
            ("ETAPE_LIBELLE", "Étape", 20), ("DATE_AVERTISSEMENT", "Avertissement le", 16),
            ("DATE_DEMANDE_EXPLICATION", "Explication demandée le", 18),
            ("DATE_MISE_A_PIED", "Mise à pied le", 16), ("DERNIER_COMMENTAIRE", "Dernier commentaire", 40)]
    wb = Workbook()
    ws = wb.active
    ws.title = "Suivi des cas"
    ws.sheet_view.showGridLines = False
    fin = Side(style="thin", color="BFDBFE")
    cadre = Border(left=fin, right=fin, top=fin, bottom=fin)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(cols))
    ws["A1"] = f"Suivi des cas suspects — consommation nulle (au {datetime.now():%d/%m/%Y})"
    ws["A1"].font = Font(bold=True, size=14, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor="0C2D5C")
    ws.row_dimensions[1].height = 30
    degrade = ["1E3A8A", "1E4DA8", "2560B5", "2D73C3", "3586D0", "3D99DD", "45A5E5", "4DAFED"]
    for j, (_, lib, larg) in enumerate(cols, 1):
        c = ws.cell(3, j, lib)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=degrade[min(j - 1, len(degrade) - 1)])
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = cadre
        ws.column_dimensions[c.column_letter].width = larg + 3
    couleurs = {"AVERTISSEMENT": "FEF3C7", "DEMANDE_EXPLICATION": "FFEDD5", "MISE_A_PIED": "FEE2E2", "CLOS": "F1F5F9"}
    for i, l in enumerate(lignes, 4):
        for j, (k, _, _) in enumerate(cols, 1):
            v = l.get(k)
            c = ws.cell(i, j, v)
            c.border = cadre
            if k == "ETAPE_LIBELLE":
                c.fill = PatternFill("solid", fgColor=couleurs.get(l["ETAPE"], "FFFFFF"))
                c.font = Font(bold=True)
    ws.freeze_panes = "A4"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    nom = f"suivi_cas_conso_nulle_{datetime.now():%Y-%m-%d}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{nom}"'})
