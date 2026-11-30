r"""
Contrôle de facturation des secteurs — version ligne de commande.

Même logique que l'onglet « Contrôle facturation » de l'application
(module src/controle_facturation.py). Le résultat est aussi enregistré pour
l'onglet (data/controle_facturation.json) et exporté en Excel.

Utilisation (dans le dossier alerte-baisse) :
    .\.venv\Scripts\python.exe controle_facturation_secteurs.py
        -> toute la Mauritanie, cycle = mois en cours
    .\.venv\Scripts\python.exe controle_facturation_secteurs.py --cycle 2026-11
    .\.venv\Scripts\python.exe controle_facturation_secteurs.py --zone 11 --zone 12 --zone 13
        (11 NKTT NORD, 12 NKTT OUEST, 13 NKTT SUD, 14 NOUADHIBOU,
         15 INT. EST, 16 INT. SUD, 17 INT. NORD, 18 INT. TRARZA)
    .\.venv\Scripts\python.exe controle_facturation_secteurs.py --centre RIYAD1
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

RACINE = Path(__file__).resolve().parent
sys.path.insert(0, str(RACINE))

from src import controle_facturation as cf                          # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="Contrôle de facturation des secteurs")
    ap.add_argument("--cycle", help="cycle contrôlé, AAAA-MM (défaut : mois en cours)")
    ap.add_argument("--zone", type=int, action="append", help="sous-zone 11 à 18 (répétable)")
    ap.add_argument("--centre", action="append", help="nom de centre (répétable)")
    ap.add_argument("--oracle", action="store_true",
                    help="lire Oracle centre par centre au lieu de la base locale (lent)")
    a = ap.parse_args()
    if a.cycle:
        an, mo = (int(x) for x in a.cycle.split("-"))
    else:
        an, mo = date.today().year, date.today().month
    n = an * 100 + mo

    def prog(i, total, nom):
        print(f"  [{i}/{total}] {nom}", flush=True)

    print(f"Contrôle du cycle {cf.lib(n)}", flush=True)
    res = cf.executer(n, a.zone, a.centre, prog, "oracle" if a.oracle else "local")
    if not a.centre:
        cf.sauver(res)       # visible dans l'onglet de l'application
    dossier = RACINE / "exports"
    dossier.mkdir(exist_ok=True)
    chemin = dossier / f"controle_facturation_{n}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    chemin.write_bytes(cf.excel(res))

    r = res["resume"]
    print(f"\n{len(res['secteurs'])} secteurs analysés en {res['duree_s']} s : "
          + ", ".join(f"{k} {v}" for k, v in sorted(r.items(), key=lambda x: cf.ORDRE.get(x[0], 9))))
    for e in res["echecs"]:
        print(f"  ÉCHEC {e['centre']} : {e['erreur']}")
    for s in [x for x in res["secteurs"] if x["STATUT"] in cf.SUSPECTS][:40]:
        print(f"  {s['STATUT']:<17} {str(s['CENTRE']):<22} {str(s['SECTEUR']):>4}  "
              f"[{s['HISTORIQUE_MOIS']}]  réf. {cf._fmt(s['VOLUME_REF_M3']):>8} m³  {s['COMMENTAIRE']}")
    print(f"\nFichier : {chemin}")


if __name__ == "__main__":
    main()
