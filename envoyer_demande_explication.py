"""Envoie une demande d'explication à un chef de centre par WhatsApp.

Modèle Meta choisi selon l'heure : « demande_explication_bonjour » avant 18 h,
« demande_explication_bonsoir » ensuite. {{1}} = nom du chef de centre,
{{2}} = nom du centre, {{3}} = numéro du centre ; en-tête = le
fichier joint (PDF, Word ou Excel). Réutilise les réglages WA_… du .env.

Exemple :
  .\\.venv\\Scripts\\python.exe envoyer_demande_explication.py --tel 4XXXXXXX --chef "Ahmed" --centre KSAR --num-centre 96 --fichier "C:\\...\\demande_KSAR.pdf"
"""
from __future__ import annotations

import argparse
import mimetypes
import uuid
from datetime import datetime
from pathlib import Path
import json
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from src import whatsapp_mgc as wa  # noqa: E402

# Un seul modèle validé pour l'instant ; mettre un autre nom dans MODELE_SOIR
# le jour où le modèle « Bonsoir » existe.
MODELE_JOUR = "demande_explication_chef_centre"
MODELE_SOIR = "demande_explication_chef_centre"
HEURE_SOIR = 18


def televerser(r: dict, chemin: Path) -> str:
    mime = mimetypes.guess_type(chemin.name)[0] or "application/octet-stream"
    limite = uuid.uuid4().hex
    corps = b"".join([
        f'--{limite}\r\nContent-Disposition: form-data; name="messaging_product"\r\n\r\nwhatsapp\r\n'.encode(),
        f'--{limite}\r\nContent-Disposition: form-data; name="type"\r\n\r\n{mime}\r\n'.encode(),
        f'--{limite}\r\nContent-Disposition: form-data; name="file"; filename="{chemin.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode() + chemin.read_bytes() + b"\r\n",
        f"--{limite}--\r\n".encode(),
    ])
    req = urllib.request.Request(wa._url(r, f"{r['WA_PHONE_NUMBER_ID']}/media"), data=corps, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={limite}")
    return wa._requete(r, req)["id"]


def envoyer(tel: str, chef: str, centre: str, num_centre: str, fichier: Path,
            modele: str | None = None, langue: str = "fr") -> str:
    r = wa._reglages()
    if not r.get("WA_TOKEN") or not r.get("WA_PHONE_NUMBER_ID"):
        raise SystemExit("WA_TOKEN ou WA_PHONE_NUMBER_ID manquant dans le .env")
    modele = modele or (MODELE_SOIR if datetime.now().hour >= HEURE_SOIR else MODELE_JOUR)
    numero = wa._numero(tel)
    media_id = televerser(r, fichier)
    corps = {
        "messaging_product": "whatsapp",
        "to": numero,
        "type": "template",
        "template": {
            "name": modele,
            "language": {"code": langue},
            "components": [
                {"type": "header", "parameters": [
                    {"type": "document", "document": {"id": media_id, "filename": fichier.name}}]},
                {"type": "body", "parameters": [{"type": "text", "text": v}
                                                 for v in (chef, centre, str(num_centre))]},
            ],
        },
    }
    req = urllib.request.Request(wa._url(r, f"{r['WA_PHONE_NUMBER_ID']}/messages"),
                                 data=json.dumps(corps).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    wamid = wa._requete(r, req)["messages"][0]["id"]
    wa._noter_envoi(r, numero, wamid, modele, f"{chef} · {centre} ({num_centre})", fichier.name)   # visible dans snde-bot
    return f"envoyé à {numero} ({modele}) — id {wamid}"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Demande d'explication WhatsApp à un chef de centre")
    p.add_argument("--tel", required=True, help="numéro du chef de centre (8 chiffres ou avec 222)")
    p.add_argument("--chef", required=True, help="nom du chef de centre ({{1}})")
    p.add_argument("--centre", required=True, help="nom du centre, ex. KSAR ({{2}})")
    p.add_argument("--num-centre", required=True, help="numéro du centre, ex. 96 ({{3}})")
    p.add_argument("--fichier", required=True, help="fichier joint (PDF, Word, Excel)")
    p.add_argument("--modele", help="forcer le modèle (sinon choisi selon l'heure)")
    p.add_argument("--langue", default="fr", help="code langue du modèle : fr (défaut) ou fr_FR")
    a = p.parse_args()
    f = Path(a.fichier)
    if not f.is_file():
        raise SystemExit(f"Fichier introuvable : {f}")
    try:
        print(envoyer(a.tel, a.chef, a.centre, a.num_centre, f, a.modele, a.langue))
    except wa.ErreurWhatsApp as exc:
        raise SystemExit(str(exc))
