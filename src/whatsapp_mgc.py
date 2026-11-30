"""Envoi par WhatsApp (API Cloud de Meta) de la synthèse DG « Conso nulle »
de l'onglet Mutation GC.

Le fichier Excel est téléversé chez Meta, puis envoyé dans l'en-tête
« Document » du modèle approuvé, avec les variables du texte :
{{1}} date de début, {{2}} date de fin, {{3}} nombre d'anomalies.

Réglages lus dans le .env à la racine d'alerte-baisse :
    WA_TOKEN, WA_PHONE_NUMBER_ID        (mêmes valeurs que controle-versements)
    WA_API_VERSION                      (défaut v21.0)
    WA_MODELE_CONSO_NULLE               (défaut synthese_conso_nulle_gc_dg)
    WA_LANGUE_CONSO_NULLE               (défaut fr)
    WA_DESTINATAIRES_DG                 numéros séparés par des virgules (envoi réel)

Bibliothèque standard uniquement (rien à installer).
"""
from __future__ import annotations

import csv
import json
import logging
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger("whatsapp_mgc")

RACINE = Path(__file__).resolve().parents[1]
ENV_FILE = RACINE / ".env"
JOURNAL = RACINE / "data" / "envois_whatsapp_conso_nulle.csv"
_MIME_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DEFAUTS = {
    "WA_API_VERSION": "v21.0",
    "WA_MODELE_CONSO_NULLE": "synthese_conso_nulle_gc_dg",
    "WA_LANGUE_CONSO_NULLE": "fr",
}


class ErreurWhatsApp(RuntimeError):
    pass


def _reglages() -> dict:
    """Lignes WA_…=valeur du .env (relu à chaque envoi : pas besoin de redémarrer)."""
    v = dict(_DEFAUTS)
    if ENV_FILE.exists():
        for ligne in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            ligne = ligne.strip()
            if not ligne.startswith("WA_") or "=" not in ligne:
                continue
            cle, val = ligne.split("=", 1)
            val = val.split(" #", 1)[0].strip().strip('"').strip("'")
            if val:
                v[cle.strip()] = val
    return v


def _url(r: dict, chemin: str) -> str:
    return f"https://graph.facebook.com/{r['WA_API_VERSION']}/{chemin}"


def _requete(r: dict, req: urllib.request.Request) -> dict:
    req.add_header("Authorization", f"Bearer {r['WA_TOKEN']}")
    try:
        with urllib.request.urlopen(req, timeout=60) as rep:
            return json.loads(rep.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        corps = exc.read().decode("utf-8", "replace")
        try:
            message = json.loads(corps).get("error", {}).get("message", corps)
        except ValueError:
            message = corps
        raise ErreurWhatsApp(f"Meta a refusé la demande ({exc.code}) : {message}") from exc
    except urllib.error.URLError as exc:
        raise ErreurWhatsApp(f"Meta injoignable : {exc.reason}") from exc


def _televerser(r: dict, contenu: bytes, nom: str) -> str:
    limite = uuid.uuid4().hex
    corps = b"".join([
        f'--{limite}\r\nContent-Disposition: form-data; name="messaging_product"\r\n\r\nwhatsapp\r\n'.encode(),
        f'--{limite}\r\nContent-Disposition: form-data; name="type"\r\n\r\n{_MIME_XLSX}\r\n'.encode(),
        f'--{limite}\r\nContent-Disposition: form-data; name="file"; filename="{nom}"\r\n'
        f"Content-Type: {_MIME_XLSX}\r\n\r\n".encode() + contenu + b"\r\n",
        f"--{limite}--\r\n".encode(),
    ])
    req = urllib.request.Request(_url(r, f"{r['WA_PHONE_NUMBER_ID']}/media"), data=corps, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={limite}")
    return _requete(r, req)["id"]


def _noter_envoi(r: dict, telephone: str, wamid: str, modele: str, texte: str = "", fichier: str = ""):
    """Note le message envoyé dans le journal du webhook partagé (snde-bot), pour
    qu'il apparaisse dans « Conversations ». WA_JOURNAL_URL vide : rien n'est noté.
    Une erreur ici n'annule jamais l'envoi WhatsApp."""
    url = r.get("WA_JOURNAL_URL")
    if not url:
        return
    corps = {"telephone": telephone, "wamid": wamid, "modele": modele, "texte": texte,
             "fichier": fichier, "auteur": r.get("WA_JOURNAL_AUTEUR", "mamiye")}
    req = urllib.request.Request(url, data=json.dumps(corps).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Journal-Cle", r.get("WA_JOURNAL_CLE", ""))
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as exc:  # webhook éteint : l'envoi reste valable
        log.info("journal du webhook non mis à jour (%s) : %s", telephone, exc)


def _envoyer_modele(r: dict, telephone: str, media_id: str, nom: str, variables: list[str]) -> str:
    corps = {
        "messaging_product": "whatsapp",
        "to": telephone,
        "type": "template",
        "template": {
            "name": r["WA_MODELE_CONSO_NULLE"],
            "language": {"code": r["WA_LANGUE_CONSO_NULLE"]},
            "components": [
                {"type": "header", "parameters": [
                    {"type": "document", "document": {"id": media_id, "filename": nom}}]},
                {"type": "body", "parameters": [{"type": "text", "text": v} for v in variables]},
            ],
        },
    }
    req = urllib.request.Request(_url(r, f"{r['WA_PHONE_NUMBER_ID']}/messages"),
                                 data=json.dumps(corps).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    wamid = _requete(r, req)["messages"][0]["id"]
    _noter_envoi(r, telephone, wamid, r["WA_MODELE_CONSO_NULLE"], " · ".join(variables), nom)
    return wamid


def _numero(n: str) -> str:
    n = "".join(ch for ch in str(n) if ch.isdigit())
    if len(n) == 8:          # numéro mauritanien sans indicatif
        n = "222" + n
    return n


def _journaliser(d1: date, d2: date, tel: str, nom: str, resultat: str) -> None:
    JOURNAL.parent.mkdir(exist_ok=True)
    nouveau = not JOURNAL.exists()
    with JOURNAL.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        if nouveau:
            w.writerow(["envoye_le", "du", "au", "telephone", "fichier", "resultat"])
        w.writerow([datetime.now().strftime("%d/%m/%Y"), d1.strftime("%d/%m/%Y"),
                    d2.strftime("%d/%m/%Y"), tel, nom, resultat])


def envoyer_synthese(contenu: bytes, nom: str, d1: date, d2: date, total: int,
                     numero_test: str | None = None) -> list[dict]:
    """Envoie la synthèse au seul `numero_test`, sinon à WA_DESTINATAIRES_DG."""
    r = _reglages()
    if not (r.get("WA_TOKEN") and r.get("WA_PHONE_NUMBER_ID")):
        raise ErreurWhatsApp("WA_TOKEN et WA_PHONE_NUMBER_ID manquent dans le .env d'alerte-baisse")
    cibles = [numero_test] if numero_test else [x for x in r.get("WA_DESTINATAIRES_DG", "").split(",") if x.strip()]
    cibles = [_numero(c) for c in cibles]
    if not cibles:
        raise ErreurWhatsApp("Aucun destinataire : renseigner WA_DESTINATAIRES_DG dans le .env")
    media_id = _televerser(r, contenu, nom)
    variables = [d1.strftime("%d/%m/%Y"), d2.strftime("%d/%m/%Y"), str(total)]
    resultats = []
    # Nombre de variables du modèle : WA_VARIABLES_CONSO_NULLE si renseigné ;
    # sinon on essaie 3, 1, 2, 0 (erreur #132000 = mauvais nombre de variables).
    essais = [int(r["WA_VARIABLES_CONSO_NULLE"])] if r.get("WA_VARIABLES_CONSO_NULLE", "").isdigit() else [3, 1, 2, 0]
    for tel in cibles:
        resultat = ""
        for n in essais:
            try:
                ident = _envoyer_modele(r, tel, media_id, nom, variables[:n])
                resultat = f"envoyé ({ident}) avec {n} variable(s)"
                break
            except ErreurWhatsApp as exc:
                resultat = f"échec : {exc}"
                if "132000" not in str(exc):
                    break
        _journaliser(d1, d2, tel, nom, resultat)
        log.info("WhatsApp conso nulle %s : %s", tel, resultat)
        resultats.append({"telephone": tel, "resultat": resultat})
    return resultats
