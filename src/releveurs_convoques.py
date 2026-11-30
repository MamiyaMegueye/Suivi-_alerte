"""Liste des releveurs déjà convoqués (chutes de facturation des secteurs).

Registre simple, modifiable depuis l'écran des alertes (bouton « Releveurs
convoqués ») : centre, secteur, matricule du releveur, sanction (1er
avertissement par défaut), date, commentaire. Fichier data/releveurs_convoques.json
(rien dans Oracle).
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import date

from fastapi import APIRouter, Body, HTTPException

from src import config

router = APIRouter(tags=["releveurs convoqués"])
FICHIER = config.BASE_DIR / "data" / "releveurs_convoques.json"
_VERROU = threading.Lock()
SANCTIONS = ["1er avertissement", "2e avertissement", "Demande d'explication", "Mise à pied"]
CHAMPS = ["centre_code", "centre_libelle", "secteur", "matricule", "sanction", "date", "commentaire"]

# Premiers convoqués (saisis le 26/11/2026) : à corriger à l'écran si besoin.
_INITIAUX = [
    {"centre_code": 91, "centre_libelle": "TEVRAGHZEINA-NORD 1", "secteur": "24", "matricule": "3273"},
    {"centre_code": 91, "centre_libelle": "TEVRAGHZEINA-NORD 1", "secteur": "24", "matricule": "3295"},
    {"centre_code": 89, "centre_libelle": "RIYAD1", "secteur": "50", "matricule": "3352"},
    {"centre_code": 45, "centre_libelle": "MELLAH", "secteur": "03", "matricule": "3286"},
]


def _lire() -> list[dict]:
    if not FICHIER.exists():
        lignes = [{"id": uuid.uuid4().hex[:8], "sanction": SANCTIONS[0], "date": "2026-11-26",
                   "commentaire": "", **l} for l in _INITIAUX]
        _ecrire(lignes)
        return lignes
    try:
        return json.loads(FICHIER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(500, "Fichier data/releveurs_convoques.json illisible")


def _ecrire(lignes: list[dict]):
    FICHIER.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER.with_suffix(".tmp")
    tmp.write_text(json.dumps(lignes, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FICHIER)


def _nettoyer(corps: dict) -> dict:
    l = {k: corps.get(k) for k in CHAMPS if k in corps}
    for k in ("secteur", "matricule", "commentaire", "centre_libelle", "sanction", "date"):
        if k in l:
            l[k] = str(l[k] or "").strip()
    if "centre_code" in l:
        try:
            l["centre_code"] = int(l["centre_code"]) if str(l["centre_code"]).strip() else None
        except ValueError:
            raise HTTPException(400, "Code centre invalide")
    return l


@router.get("/api/releveurs-convoques")
def liste():
    with _VERROU:
        lignes = _lire()
    par_mat: dict[str, int] = {}
    for l in lignes:
        par_mat[l.get("matricule") or ""] = par_mat.get(l.get("matricule") or "", 0) + 1
    for l in lignes:
        l["nb_convocations"] = par_mat.get(l.get("matricule") or "", 0)
    lignes.sort(key=lambda l: (str(l.get("date") or ""), str(l.get("centre_code"))), reverse=True)
    return {"lignes": lignes, "sanctions": SANCTIONS}


@router.post("/api/releveurs-convoques")
def ajouter(corps: dict = Body(...)):
    l = _nettoyer(corps)
    if not l.get("matricule"):
        raise HTTPException(400, "Matricule du releveur obligatoire")
    l.setdefault("sanction", SANCTIONS[0])
    l["sanction"] = l["sanction"] or SANCTIONS[0]
    l["date"] = l.get("date") or date.today().isoformat()
    l["id"] = uuid.uuid4().hex[:8]
    with _VERROU:
        lignes = _lire()
        lignes.append(l)
        _ecrire(lignes)
    return {"ok": True, "ligne": l}


@router.put("/api/releveurs-convoques/{ident}")
def modifier(ident: str, corps: dict = Body(...)):
    with _VERROU:
        lignes = _lire()
        l = next((x for x in lignes if x.get("id") == ident), None)
        if not l:
            raise HTTPException(404, "Ligne introuvable")
        l.update(_nettoyer(corps))
        _ecrire(lignes)
    return {"ok": True, "ligne": l}


@router.delete("/api/releveurs-convoques/{ident}")
def supprimer(ident: str):
    with _VERROU:
        lignes = _lire()
        reste = [x for x in lignes if x.get("id") != ident]
        if len(reste) == len(lignes):
            raise HTTPException(404, "Ligne introuvable")
        _ecrire(reste)
    return {"ok": True}
