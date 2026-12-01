"""
API + interface — Alerte Baisse de Facturation (SNDE).

Application autonome : sa propre connexion Oracle, sa propre base DuckDB,
son propre watcher temps réel. Elle ne lit ni n'écrit rien du dashboard.

Lancement, depuis le dossier de l'application :
    python -m uvicorn src.api:app --host 0.0.0.0 --port 8020

L'interface est servie par cette même application sur
http://localhost:8020 — il n'y a pas de second serveur à démarrer.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import (
    FileResponse, JSONResponse, Response, StreamingResponse,
)

from src import (
    alerts, config, cycles, db, etl, excel, oracle_client, queries, sse,
    watcher,
)
from src import mutation_gc  # onglet Mutation GC (module indépendant)
from src import suivi_cas  # sous-onglet Suivi des cas (Mutation GC)
from src import releveurs_convoques  # liste des releveurs convoqués (alertes)
from src import controle_facturation  # onglet Contrôle facturation
from src import planification  # onglet Planification (module indépendant)
from src import perf  # mesure + cache + compression des réponses

STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Le schéma doit exister avant le premier appel de l'interface.
    try:
        db.initialiser()
    except Exception:  # noqa: BLE001
        pass
    await watcher.demarrer()
    yield
    await watcher.arreter()
    db.fermer()


app = FastAPI(
    title="SNDE — Alerte Baisse de Facturation",
    version="2.0.0",
    description=(
        "Détection des secteurs dont le volume facturé baisse par rapport "
        "au cycle N-2 (même parité de relève), puis identification des "
        "références responsables de la baisse. Application autonome."
    ),
    lifespan=lifespan,
)
app.include_router(releveurs_convoques.router)
app.include_router(suivi_cas.router)  # avant mutation_gc : routes /api/mutation-gc/suivi
app.include_router(mutation_gc.router)  # onglet Mutation GC
app.include_router(controle_facturation.router)  # onglet Contrôle facturation
app.include_router(planification.router)  # onglet Planification
perf.installer(app)  # accélération (cache vidé à chaque passage du watcher)


# ============================================================
# Garde-fous
# ============================================================

def _garde(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except db.BaseIndisponible as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _cycle(cycle: int | None, annee: int | None, mois: int | None):
    """Accepte ?cycle=202609 ou ?annee=2026&mois=9."""
    if cycle is not None:
        return cycles.depuis_key(int(cycle))
    if annee is not None and mois is not None:
        return int(annee), int(mois)
    defaut = _garde(queries.liste_cycles)["defaut"]
    if defaut is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Aucun cycle dans la base locale. Lance d'abord le "
                "chargement : python -m src.etl"
            ),
        )
    return cycles.depuis_key(int(defaut))


# ============================================================
# Interface
# ============================================================

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/healthz", tags=["meta"])
def healthz() -> dict:
    return {"status": "ok", "version": app.version}


@app.get("/api/etat", tags=["meta"])
def etat() -> dict:
    """Fraîcheur des données, état du watcher, état d'Oracle."""
    info: dict[str, Any] = {"base": None, "erreur": None}
    try:
        info["base"] = db.info_source()
    except Exception as exc:  # noqa: BLE001
        info["erreur"] = str(exc)[:300]

    info["watcher"] = dict(watcher.etat)
    info["oracle"] = {
        "configure": config.oracle_configure(),
        "dsn": config.ORACLE_DSN if config.oracle_configure() else None,
    }
    info["clients_sse"] = sse.diffuseur.nb_clients
    return info


@app.get("/api/oracle/test", tags=["meta"])
def oracle_test() -> dict:
    """Diagnostic de connexion. Ne renvoie jamais les identifiants."""
    return oracle_client.tester()


# ============================================================
# Données
# ============================================================

@app.get("/api/cycles", tags=["données"])
def api_cycles() -> dict:
    d = _garde(queries.liste_cycles)
    # Années disponibles, pour le sélecteur « cycle de cette année ».
    d["annees"] = sorted(
        {int(c["annee"]) for c in d["cycles"]}, reverse=True
    )
    return d


@app.get("/api/synthese", tags=["données"])
def api_synthese(
    cycle: int | None = Query(None, description="clé 202609"),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    population: str = Query(
        "bimestriel", pattern="^(bimestriel|mensuel)$",
        description="bimestriel (N-2) ou mensuel (gros consommateurs, N-1)",
    ),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
) -> dict:
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.synthese, a, m, population, zone)


def _fusion_centres(bim: list[dict], gc: list[dict]) -> list[dict]:
    """Centres : secteurs bimestriels (N vs N-2) + gros consommateurs
    (secteurs mensuels, N vs N-1) additionnés — volumes, écart, nombre de
    secteurs et d'alertes. nb_en_baisse_gc garde le détail des GC."""
    def _f(x):
        try:
            return float(x or 0)
        except (TypeError, ValueError):
            return 0.0
    out = {str(r.get("centre_code")): dict(r) for r in bim}
    for r in out.values():
        r["nb_en_baisse_gc"] = 0
        r["nb_secteurs_gc"] = 0
    for g in gc:
        k = str(g.get("centre_code"))
        r = out.get(k)
        if r is None:
            r = {kk: g.get(kk) for kk in ("centre_code", "centre_libelle", "zone_id", "zone_lib")}
            r.update(nb_secteurs=0, nb_en_baisse=0, vol_p=0, vol_n=0,
                     nb_en_baisse_gc=0, nb_secteurs_gc=0)
            out[k] = r
        r["nb_secteurs"] = int(_f(r.get("nb_secteurs"))) + int(_f(g.get("nb_secteurs")))
        r["nb_secteurs_gc"] = int(_f(g.get("nb_secteurs")))
        r["nb_en_baisse_gc"] = int(_f(g.get("nb_en_baisse")))
        r["nb_en_baisse"] = int(_f(r.get("nb_en_baisse"))) + r["nb_en_baisse_gc"]
        r["vol_p"] = _f(r.get("vol_p")) + _f(g.get("vol_p"))
        r["vol_n"] = _f(r.get("vol_n")) + _f(g.get("vol_n"))
    for r in out.values():
        vp, vn = _f(r.get("vol_p")), _f(r.get("vol_n"))
        r["vol_p"], r["vol_n"] = round(vp), round(vn)
        r["ecart"] = round(vn - vp)
        r["ecart_pct"] = round(100 * (vn - vp) / vp, 1) if vp else None
        r["nb_en_baisse_total"] = r["nb_en_baisse"]
        p_ = r["ecart_pct"]
        r["gravite"] = ("VIDE" if not vp and not vn else "NOUVEAU" if not vp
                        else "DISPARU" if not vn
                        else "FORTE" if p_ <= -config.GRAVITE_FORTE_PCT
                        else "MOYENNE" if p_ <= -config.GRAVITE_MOYENNE_PCT
                        else "LEGERE" if p_ < 0 else "STABLE" if p_ == 0 else "HAUSSE")
        if r.get("zone_lib") is None:
            config.appliquer_sous_zone(r)
    return sorted(out.values(), key=lambda r: _f(r.get("ecart")))


@app.get("/api/centres", tags=["données"])
def api_centres(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    population: str = Query(
        "bimestriel", pattern="^(bimestriel|mensuel)$",
        description="bimestriel (N-2) ou mensuel (gros consommateurs, N-1)",
    ),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
) -> list[dict]:
    a, m = _cycle(cycle, annee, mois)
    rows = _garde(queries.centres, a, m, population, zone)
    if population == "bimestriel":
        # Tous les secteurs du centre : bimestriels (N-2) + gros
        # consommateurs (mensuels, N-1) — écart, volumes et alertes.
        try:
            gc = queries.centres(a, m, "mensuel", zone)
        except Exception:  # noqa: BLE001
            gc = []
        rows = _fusion_centres(rows, gc)
    return rows


@app.get("/api/secteurs", tags=["données"])
def api_secteurs(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None, description="filtre centre"),
    baisse_min_pct: float = Query(
        config.BAISSE_MIN_PCT_DEFAUT, ge=0, le=100,
        description="0 = toutes les baisses",
    ),
    toutes: bool = Query(
        False, description="true = inclure aussi hausses et stables",
    ),
    population: str = Query(
        "bimestriel", pattern="^(bimestriel|mensuel)$",
        description="bimestriel (N-2) ou mensuel (gros consommateurs, N-1)",
    ),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
) -> list[dict]:
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.secteurs, a, m, str_id, baisse_min_pct, not toutes,
                  population, zone)


@app.get("/api/references", tags=["données"], deprecated=True)
def api_references(
    str_id: int = Query(...),
    sect_id: int = Query(...),
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
) -> dict:
    """Conservé comme alias de /api/abonnes, qui est plus complet."""
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.abonnes, a, m, str_id, sect_id)


@app.get("/api/centres-list", tags=["données"])
def api_centres_list(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
) -> list[dict]:
    """Centres du cycle — alimente le filtre par centre."""
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.centres_list, a, m)


@app.get("/api/secteurs-list", tags=["données"])
def api_secteurs_list(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None, description="restreint à un centre"),
) -> list[dict]:
    """Secteurs du cycle — alimente le filtre par secteur."""
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.secteurs_list, a, m, str_id)


# ============================================================
# Avancement de la saisie
# ============================================================

@app.get("/api/avancement", tags=["avancement"])
def api_avancement(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None, description="filtre centre"),
    sect_id: int | None = Query(None, description="filtre secteur"),
    statut: str | None = Query(
        None,
        description="NON_COMMENCE, EN_COURS, SAISIE_FINIE, CLOTURE, FACTURE",
    ),
) -> list[dict]:
    """Avancement secteur par secteur, du premier relevé à la clôture."""
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.avancement, a, m, str_id, sect_id, statut)


@app.get("/api/avancement/jours", tags=["avancement"])
def api_avancement_jours(
    str_id: int = Query(...),
    sect_id: int = Query(...),
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
) -> dict:
    """Progression quotidienne de la saisie d'un secteur."""
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.avancement_jours, a, m, str_id, sect_id)


# ============================================================
# Détail par abonné
# ============================================================

@app.get("/api/abonnes", tags=["données"])
def api_abonnes(
    str_id: int = Query(..., description="code centre (STR_ID)"),
    sect_id: int = Query(..., description="code secteur (SECT_ID)"),
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
) -> dict:
    """Ligne par abonné du secteur : relevé, facture, volumes, écart.

    Assis sur le parc du secteur, donc exploitable dès le début de la
    saisie — avant toute facturation.
    """
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.abonnes, a, m, str_id, sect_id)


# ============================================================
# Alertes — bandeau rouge persistant
# ============================================================

@app.get("/api/alertes", tags=["alertes"])
def api_alertes(
    only_unack: bool = Query(False),
    cycle: int | None = Query(None),
    str_id: int | None = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    actifs: bool = Query(False, description="cycle choisi parmi les cycles surveillés : "
                                            "toutes les alertes de ces cycles (comme le bandeau)"),
) -> list[dict]:
    if actifs:
        cles = [cycles.cycle_key(a, m) for a, m in _garde(alerts._cycles_a_surveiller)]
        if cycle is None or int(cycle) in cles:
            return _garde(alerts.lister, only_unack, None, str_id, limit, cles)
    return _garde(alerts.lister, only_unack, cycle, str_id, limit)


@app.get("/api/alertes/count", tags=["alertes"])
def api_alertes_count(
    only_unack: bool = Query(True),
    cycle: int | None = Query(None),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
    str_id: int | None = Query(None),
    actifs: bool = Query(False, description="tous les cycles surveillés"),
) -> dict:
    if actifs:
        cles = [cycles.cycle_key(a, m) for a, m in _garde(alerts._cycles_a_surveiller)]
        d = _garde(alerts.compter, only_unack, None, zone, str_id, cles)
        d["cycles"] = sorted(cles)
        d["cycles_lib"] = ", ".join(cycles.libelle_key(k) for k in sorted(cles))
        return d
    return _garde(alerts.compter, only_unack, cycle, zone, str_id)


@app.post("/api/alertes/acknowledge", tags=["alertes"])
def api_ack(alert_id: int = Query(...)) -> dict:
    _garde(alerts.acquitter, alert_id)
    return {"ok": True, "restant": _garde(alerts.compter, True)["n"]}


@app.post("/api/alertes/acknowledge-all", tags=["alertes"])
def api_ack_all(cycle: int | None = Query(None)) -> dict:
    """Consulter les alertes les fait disparaître du bandeau rouge."""
    n = _garde(alerts.acquitter_tout, cycle)
    return {
        "ok": True,
        "acquittees": n,
        "restant": _garde(alerts.compter, True)["n"],
    }


@app.get("/api/alertes/archive", tags=["alertes"])
def api_alertes_archive(
    cycle: int | None = Query(None),
    str_id: int | None = Query(None),
    limit: int = Query(5000, ge=1, le=20000),
) -> list[dict]:
    """Onglet Archive : alertes archivées, telles qu'au moment de l'archivage."""
    return _garde(alerts.lister_archive, cycle, str_id, limit)


@app.post("/api/alertes/archiver", tags=["alertes"])
def api_alertes_archiver() -> dict:
    """Archive tout le journal : le bandeau rouge disparaît jusqu'à la
    prochaine nouvelle alerte."""
    n = _garde(alerts.archiver)
    return {"ok": True, "archivees": n,
            "restant": _garde(alerts.compter, True)["n"]}


# ============================================================
# Retard de facturation — bandeau jaune
# ============================================================

@app.get("/api/retards", tags=["retards"])
def api_retards(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    sect_id: int | None = Query(None),
    urgence: str | None = Query(
        None,
        description="A_TEMPS, DEADLINE_PROCHE, EN_RETARD, FACTURE, "
                    "FACTURE_EN_RETARD, PAS_DE_PLANNING",
    ),
    seulement_retards: bool = Query(False),
    actifs: bool = Query(False, description="temps réel : tous les cycles actifs"),
) -> list[dict]:
    """Dates prévues de facturation et retards, secteur par secteur."""
    if actifs:
        return _garde(queries.retards_actifs, str_id, sect_id, urgence,
                      seulement_retards)
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.retards, a, m, str_id, sect_id, urgence,
                  seulement_retards)


@app.get("/api/retards/synthese", tags=["retards"])
def api_retards_synthese(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    actifs: bool = Query(False, description="temps réel : tous les cycles actifs"),
) -> dict:
    if actifs:
        return _garde(queries.retards_synthese_actifs, str_id)
    a, m = _cycle(cycle, annee, mois)
    return _garde(queries.retards_synthese, a, m, str_id)


@app.get("/api/alertes-retard", tags=["retards"])
def api_alertes_retard(
    only_unack: bool = Query(False),
    cycle: int | None = Query(None),
    str_id: int | None = Query(None),
    limit: int = Query(500, ge=1, le=2000),
) -> list[dict]:
    return _garde(alerts.lister_retards, only_unack, cycle, str_id, limit)


@app.get("/api/alertes-retard/count", tags=["retards"])
def api_alertes_retard_count(
    only_unack: bool = Query(True),
    cycle: int | None = Query(None),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
    actifs: bool = Query(False, description="temps réel : tous les cycles actifs"),
) -> dict:
    if actifs:
        return _garde(alerts.compter_retards_actifs, only_unack, zone)
    return _garde(alerts.compter_retards, only_unack, cycle, zone)


@app.post("/api/alertes-retard/acknowledge", tags=["retards"])
def api_ack_retard(alert_id: int = Query(...)) -> dict:
    _garde(alerts.acquitter_retard, alert_id)
    return {"ok": True, "restant": _garde(alerts.compter_retards, True)["n"]}


@app.post("/api/alertes-retard/acknowledge-all", tags=["retards"])
def api_ack_all_retard(cycle: int | None = Query(None)) -> dict:
    n = _garde(alerts.acquitter_tout_retard, cycle)
    return {
        "ok": True,
        "acquittees": n,
        "restant": _garde(alerts.compter_retards, True)["n"],
    }


@app.get("/api/stream/alertes", tags=["alertes"])
async def stream_alertes() -> StreamingResponse:
    """Flux SSE : « connecte », « nouvelle_baisse », « nouveau_retard »,
    « maj », « erreur »."""
    file = sse.diffuseur.connecter()
    return StreamingResponse(
        sse.diffuseur.flux(file),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # Évite la mise en tampon par un proxy intermédiaire.
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================
# Rafraîchissement manuel
# ============================================================

@app.post("/api/refresh", tags=["données"])
async def refresh(
    complet: bool = Query(
        False, description="true = recharge aussi factures et relevés",
    ),
) -> dict:
    """Déclenche un chargement Oracle immédiat, sans attendre le watcher."""
    if not config.oracle_configure():
        raise HTTPException(
            status_code=503,
            detail=(
                "Identifiants Oracle absents du .env — impossible de "
                "rafraîchir. L'interface continue de fonctionner sur les "
                "données déjà chargées."
            ),
        )
    try:
        r = await asyncio.to_thread(etl.rafraichir, complet)
    except etl.ChargementEnCours as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=(
                "Échec du chargement Oracle : "
                f"{str(exc).splitlines()[0][:200]}"
            ),
        ) from exc

    if r.get("nouvelles_alertes"):
        c = alerts.compter(True)
        await sse.diffuseur.publier("nouvelle_baisse", {
            "nouvelles": r["nouvelles_alertes"],
            "total_non_lues": c["n"],
            "volume_perdu": c["volume_perdu"],
            "baisse_totale": c["baisse_totale"],
            "nb_centres": c["nb_centres"],
        })
    if r.get("nouvelles_alertes_retard"):
        cr = alerts.compter_retards(True)
        await sse.diffuseur.publier("nouveau_retard", {
            "nouvelles": r["nouvelles_alertes_retard"],
            "total_non_lues": cr["n"],
            "retard_max": cr["retard_max"],
            "nb_centres": cr["nb_centres"],
        })
    return r


# ============================================================
# Exports Excel
# ============================================================

_COLS_SECTEUR = {
    "zone_lib": "Zone",
    "centre_code": "Code centre",
    "centre_libelle": "Centre",
    "secteur_num": "N° secteur",
    "secteur_libelle": "Secteur",
    "etat": "État cycle",
    "fiabilite": "Comparaison",
    "parc_n": "Parc",
    "saisis_n": "Saisis",
    "pct_saisie_n": "% saisie",
    "nb_factures_n": "Factures N",
    "nb_factures_p": "Factures N-2",
    "nb_abonnes_compares": "Abonnés comparés",
    "nb_perdus": "Abonnés perdus",
    "nb_ajoutes": "Abonnés ajoutés",
    "vol_perdus": "Volume des perdus (m3)",
    "vol_total_p": "Volume total N-2 (m3)",
    "vol_total_n": "Volume total N (m3)",
    "vol_total_hors_grp_p": "Volume total N-2 sans groupés (m3)",
    "vol_total_hors_grp_n": "Volume total N sans groupés (m3)",
    "ecart_total": "Écart volume total (m3)",
    "ecart_total_pct": "Écart volume total (%)",
    "cause": "Cause principale",
    "gravite": "Gravité",
}

_COLS_AVANCEMENT = {
    "zone_lib": "Zone",
    "centre_code": "Code centre",
    "centre_libelle": "Centre",
    "secteur_num": "N° secteur",
    "secteur_libelle": "Secteur",
    "matricule_releveur": "Releveur",
    "etat": "État",
    "parc": "Parc",
    "saisis_declare": "Saisis déclarés",
    "saisis_reel": "Saisis réels",
    "restant": "Restant",
    "pct_declare": "% saisie déclaré",
    "pct_reel": "% saisie réel",
    "saisis_estimes": "Dont estimés",
    "nb_jours_actifs": "Jours de relève",
    "premier_releve": "1er relevé",
    "dernier_releve": "Dernier relevé",
    "cloture": "Clôturé",
    "date_cloture": "Date clôture",
    "nb_factures": "Factures",
    "vol_total_p": "Volume total N-2 (m3)",
    "vol_total_n": "Volume total N (m3)",
    "vol_p": "Volume comparé N-2 (m3)",
    "vol_n": "Volume comparé N (m3)",
    "ecart": "Écart (m3)",
    "ecart_pct": "Écart (%)",
}

_COLS_REF = {
    "reference": "Référence",
    "ancienne_reference": "Ancienne réf.",
    "adresse": "Adresse",
    "complement_adresse": "Complément adresse",
    "quartier": "Quartier",
    "num_compteur": "N° compteur",
    "ref_compteur": "Réf. compteur",
    "statut_saisie": "Statut saisie",
    "date_releve": "Date relevé N",
    "matricule_releveur": "Releveur (matricule)",
    "index_debut": "Index début N",
    "index_fin": "Index fin N",
    "index_fin_p": "Index fin N-2",
    "conso_relevee": "Conso relevée N (m3)",
    "etat_compteur": "État compteur N",
    "releve_valide": "Relevé validé",
    "releve_estimatif": "Relevé estimatif",
    "type_facture": "Type facture N",
    "num_facture": "N° facture N",
    "date_facture": "Date facture N",
    "vol_p_cycle": "Volume N-2 (m3)",
    "vol_n": "Volume N (m3)",
    "ecart": "Écart (m3)",
    "ecart_pct": "Écart (%)",
    "part_baisse": "Part de la baisse (%)",
    "gravite": "Situation",
    "montant": "Montant N",
}

# Export des références d'un secteur : colonnes réduites, à la demande
# du service (12/11/2026).
_COLS_REF_EXPORT = {
    "centre_libelle": "Centre",
    "secteur_num": "Secteur",
    "reference": "Référence",
    "adresse": "Adresse",
    "num_compteur": "N° compteur",
    "matricule_releveur": "Releveur (matricule)",
    "index_debut": "Index début",
    "index_fin": "Index fin",
    "vol_p": "Volume avant (m3)",
    "vol_n": "Volume après (m3)",
    "ecart": "Écart (m3)",
}

_COLS_CENTRE = {
    "zone_lib": "Zone",
    "centre_code": "Code centre",
    "centre_libelle": "Centre",
    "nb_secteurs": "Secteurs",
    "nb_en_baisse": "Secteurs en baisse",
    "nb_disparus": "Secteurs disparus",
    "nb_perdus": "Abonnés perdus",
    "vol_perdus": "Volume des perdus (m3)",
    "vol_p": "Volume N-2 (m3)",
    "vol_n": "Volume N (m3)",
    "ecart": "Écart (m3)",
    "ecart_pct": "Écart (%)",
    "volume_perdu": "Volume perdu abonnés constants (m3)",
    "baisse_totale": "Baisse du volume total (m3)",
    "gravite": "Gravité",
}

_COLS_RETARD = {
    "cycle": "Cycle",
    "zone_lib": "Zone",
    "centre_code": "Code centre",
    "centre_libelle": "Centre",
    "secteur_num": "N° secteur",
    "secteur_libelle": "Secteur",
    "matricule_releveur": "Releveur",
    "urgence": "Situation",
    "etat": "État cycle",
    "parc": "Parc",
    "saisis": "Saisis",
    "restant": "Restant",
    "pct_saisie": "% avancement saisie",
    "deadline": "Date prevue facturation",
    "jours_retard": "Jours de retard",
    "marge_adjoint": "Marge adjoint (j)",
    "deadline_releveur": "Deadline releveur",
    "jours_restants": "Jours restants releveur",
    "date_debut_semaine": "DATEDEBUTSEMAINE",
    "date_debut_fact": "DATEDEBUTFACT",
    "cloture": "Cloture",
    "date_cloture": "Date cloture",
    "nb_factures": "Factures emises",
    "premiere_facture": "1re facture",
}

_COLS_ALERTE_RETARD = {
    "zone_lib": "Zone",
    "centre_libelle": "Centre",
    "secteur_num": "N° secteur",
    "secteur_libelle": "Secteur",
    "cycle": "Cycle",
    "urgence": "Situation",
    "etat": "État cycle",
    "parc": "Parc",
    "pct_saisie": "% avancement saisie",
    "deadline": "Date prevue",
    "jours_retard": "Jours de retard",
    "nb_factures": "Factures emises",
    "detected_at": "Détectée le",
    "acknowledged": "Consultée",
    "acknowledged_at": "Consultée le",
}

_COLS_ALERTE = {
    "zone_lib": "Zone",
    "centre_libelle": "Centre",
    "secteur_num": "N° secteur",
    "secteur_libelle": "Secteur",
    "matricule_releveur": "Releveur (matricule)",
    "cycle": "Cycle",
    "cycle_precedent": "Comparé à",
    "comparaison": "Comparaison",
    "etat": "État",
    "type_facture": "Type de facture (N)",
    "vol_total_p": "Volume total N-2 (m3)",
    "vol_total_n": "Volume total N (m3)",
    "ecart_total": "Écart total (m3)",
    "ecart_total_pct": "Écart total (%)",
    "vol_p": "Volume comparé N-2 (m3)",
    "vol_n": "Volume comparé N (m3)",
    "ecart": "Écart comparé (m3)",
    "ecart_pct": "Écart comparé (%)",
    "gravite": "Gravité",
    "detected_at": "Détectée le",
    "acknowledged": "Consultée",
    "acknowledged_at": "Consultée le",
}


def _mise_en_forme(rows: list[dict], mapping: dict[str, str]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame({k: [] for k in mapping.values()})
    presentes = [c for c in mapping if c in df.columns]
    return df[presentes].rename(columns=mapping)


def _xlsx(contenu: bytes, nom: str) -> Response:
    # Response plutôt que StreamingResponse : avec Content-Length, le
    # navigateur affiche la progression et ne coupe pas le téléchargement.
    return Response(
        content=contenu,
        media_type=(
            "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": f'attachment; filename="{nom}"',
            "Content-Length": str(len(contenu)),
        },
    )


@app.get("/api/export/secteurs", tags=["export"])
def export_secteurs(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    baisse_min_pct: float = Query(config.BAISSE_MIN_PCT_DEFAUT, ge=0, le=100),
    toutes: bool = Query(False),
    population: str = Query(
        "bimestriel", pattern="^(bimestriel|mensuel)$",
        description="bimestriel (N-2) ou mensuel (gros consommateurs, N-1)",
    ),
    zone: int | None = Query(None, ge=1, le=99, description="1-3 zones S_ZONE, 11-18 sous-zones"),
) -> Response:
    a, m = _cycle(cycle, annee, mois)
    syn = _garde(queries.synthese, a, m, population, zone)
    cen = _garde(queries.centres, a, m, population, zone)
    sec = _garde(queries.secteurs, a, m, str_id, baisse_min_pct, not toutes,
                 population, zone)
    alt = _garde(alerts.lister, False, cycles.cycle_key(a, m), str_id, 2000)
    gros = population == "mensuel"
    # Journal : seulement les alertes de cette population.
    alt = [r for r in alt if (r.get("comparaison") == "N-1") == gros]

    base = (
        (f"Gros consommateurs — cycle {syn['cycle']} comparé au mois "
         f"précédent {syn['cycle_precedent']} (facturation mensuelle)"
         if gros else
         f"Baisse de facturation — cycle {syn['cycle']} comparé au cycle "
         f"{syn['cycle_precedent']} (même parité de relève)")
        + f" — généré le {excel.horodatage()}"
    )

    def _n1(cols: dict[str, str]) -> dict[str, str]:
        return ({k: v.replace("N-2", "N-1") for k, v in cols.items()}
                if gros else cols)

    feuilles = [
        ("Par centre", f"Volume facturé par centre — {base}",
         _mise_en_forme(cen, _n1(_COLS_CENTRE))),
        ("Par secteur", f"Secteurs en baisse — {base}",
         _mise_en_forme(sec, _n1(_COLS_SECTEUR))),
    ]
    if alt:
        feuilles.append((
            "Journal des alertes",
            f"Alertes levées sur ce cycle — {base}",
            _mise_en_forme(alt, _COLS_ALERTE),
        ))

    return _xlsx(
        excel.classeur(feuilles),
        (f"gros_consommateurs_{a}_{m:02d}.xlsx" if gros
         else f"baisse_facturation_{a}_{m:02d}.xlsx"),
    )


def _abonnes_en_baisse(a: int, m: int, str_id: int | None,
                       population: str,
                       sects: set[int] | None = None) -> tuple[int, list[dict]]:
    """Abonnés en baisse de chaque secteur en baisse. population :
    bimestriel, mensuel ou tous (les deux, chacun à sa référence)."""
    pops = ("bimestriel", "mensuel") if population == "tous" else (population,)
    secs: list[dict] = []
    for pop in pops:
        # perf : liste des secteurs mémorisée jusqu'au prochain passage du watcher
        secs += perf.memo(("secteurs", a, m, str_id, pop),
                          lambda pop=pop: _garde(queries.secteurs, a, m, str_id,
                                                 0.0, True, pop))
    if sects:
        secs = [x for x in secs if int(x["secteur_code"]) in sects]

    # perf : abonnés de chaque secteur calculés en parallèle (4 à la fois)
    # et mémorisés jusqu'au prochain passage du watcher.
    def _ab(sct):
        c, s = sct["centre_code"], sct["secteur_code"]
        return perf.memo(("abonnes", a, m, c, s),
                         lambda: _garde(queries.abonnes, a, m, c, s))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        resultats = list(pool.map(_ab, secs))

    lignes: list[dict] = []
    for sct, d in zip(secs, resultats):
        for r in d["lignes"]:
            if (r.get("ecart") or 0) < 0:
                r = dict(r)
                r["centre_code"] = sct["centre_code"]
                r["secteur_code"] = sct["secteur_code"]
                r["centre_libelle"] = sct["centre_libelle"]
                r["secteur_num"] = sct["secteur_num"]
                r["ecart_secteur"] = sct.get("ecart")
                r["comparaison"] = sct.get("comparaison")
                lignes.append(r)
    lignes.sort(key=lambda r: (str(r.get("centre_libelle")),
                               str(r.get("secteur_num")), r.get("ecart") or 0))
    return len(secs), lignes


_POP_LISTE = Query("tous", pattern="^(tous|bimestriel|mensuel)$")


def _sects(sect_id: int | None, sects: str | None) -> set[int] | None:
    """sect_id=…  ou  sects=12,34,56 (secteurs du journal des alertes)."""
    if sect_id is not None:
        return {int(sect_id)}
    if sects:
        return {int(x) for x in sects.split(",") if x.strip().isdigit()}
    return None


@app.get("/api/abonnes-baisse", tags=["données"])
def api_abonnes_baisse(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    population: str = _POP_LISTE,
    sect_id: int | None = Query(None),
    sects: str | None = Query(None),
) -> dict:
    """Aperçu à l'écran de la liste des abonnés en baisse."""
    a, m = _cycle(cycle, annee, mois)
    nb, lignes = _abonnes_en_baisse(a, m, str_id, population,
                                    _sects(sect_id, sects))
    return {"cycle": cycles.libelle(a, m), "nb_secteurs": nb,
            "volume_perdu": round(sum(-(r.get("ecart") or 0) for r in lignes), 1),
            "lignes": lignes}


@app.get("/api/export/abonnes-baisse", tags=["export"])
def export_abonnes_baisse(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    population: str = _POP_LISTE,
    sect_id: int | None = Query(None),
    sects: str | None = Query(None),
) -> Response:
    """Pour chaque secteur en baisse, les abonnés qui portent la chute."""
    a, m = _cycle(cycle, annee, mois)
    nb, lignes = _abonnes_en_baisse(a, m, str_id, population,
                                    _sects(sect_id, sects))
    cols = {
        **_COLS_REF_EXPORT,
        "part_baisse": "Part de la baisse du secteur (%)",
        "ecart_secteur": "Écart du secteur (m3)",
    }
    titre = (
        f"Abonnés en baisse — cycle {cycles.libelle(a, m)} — {nb} secteur(s), "
        f"{len(lignes)} abonné(s) — généré le {excel.horodatage()}"
    )
    return _xlsx(
        excel.classeur([("Abonnes en baisse", titre,
                         _mise_en_forme(lignes, cols))]),
        f"abonnes_en_baisse_{a}_{m:02d}.xlsx",
    )


@app.get("/api/export/references", tags=["export"])
def export_references(
    str_id: int = Query(...),
    sect_id: int = Query(...),
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
) -> Response:
    a, m = _cycle(cycle, annee, mois)
    data = _garde(queries.abonnes, a, m, str_id, sect_id)
    ent = data.get("entete") or {}

    centre = ent.get("centre_libelle") or f"Centre {str_id}"
    secteur = ent.get("secteur_libelle") or f"Secteur {sect_id}"
    res = data["resume"]

    titre = (
        f"{centre} · {secteur} — cycle {data['cycle']} comparé au cycle "
        f"{data['cycle_precedent']} — {res['nb_abonnes']} abonnés : "
        f"{res['nb_non_releves']} non relevés, {res['nb_releves']} relevés, "
        f"{res['nb_factures']} facturés — {res['nb_en_baisse']} en baisse, "
        f"{res['nb_disparues']} disparues, {res['nb_volume_nul']} à 0 m3, "
        f"{res['volume_perdu']:.0f} m3 perdus — généré le "
        f"{excel.horodatage()}"
    )

    lignes = data["lignes"]
    for r in lignes:
        r["centre_libelle"] = centre
        r["secteur_num"] = ent.get("secteur_num") or sect_id
    feuilles = [
        ("Tous les abonnes", titre, _mise_en_forme(lignes, _COLS_REF_EXPORT)),
    ]

    non_rel = [r for r in lignes if r.get("statut_saisie") == "NON_RELEVE"]
    if non_rel:
        feuilles.append((
            "Non releves",
            f"Abonnés du parc sans relevé sur ce cycle — {titre}",
            _mise_en_forme(non_rel, _COLS_REF_EXPORT),
        ))

    baisses = [r for r in lignes if (r.get("ecart") or 0) < 0]
    if baisses:
        feuilles.append((
            "References en baisse",
            f"Références en baisse uniquement — {titre}",
            _mise_en_forme(baisses, _COLS_REF_EXPORT),
        ))

    nuls = [r for r in lignes if r.get("gravite") == "VOLUME_NUL"]
    if nuls:
        feuilles.append((
            "Facturees a zero",
            "Références facturées à 0 m³ — compteur bloqué ou index "
            f"recopié d'un cycle à l'autre — {titre}",
            _mise_en_forme(nuls, _COLS_REF_EXPORT),
        ))

    disparues = [r for r in lignes if r.get("gravite") == "DISPARU"]
    if disparues:
        feuilles.append((
            "References disparues",
            "Références facturées au cycle précédent et absentes du cycle "
            f"courant — {titre}",
            _mise_en_forme(disparues, _COLS_REF_EXPORT),
        ))

    nom = (
        f"baisse_{excel.slug(centre)}_{excel.slug(secteur)}"
        f"_{a}_{m:02d}.xlsx"
    )
    return _xlsx(excel.classeur(feuilles), nom)


@app.get("/api/export/avancement", tags=["export"])
def export_avancement(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    sect_id: int | None = Query(None),
    statut: str | None = Query(None),
) -> Response:
    a, m = _cycle(cycle, annee, mois)
    rows = _garde(queries.avancement, a, m, str_id, sect_id, statut)

    fini = sum(1 for r in rows if r.get("etat") in ("CLOTURE", "FACTURE"))
    titre = (
        f"Avancement de la saisie — cycle {cycles.libelle(a, m)} — "
        f"{len(rows)} secteur(s), {fini} clôturé(s) ou facturé(s) — "
        f"généré le {excel.horodatage()}"
    )

    feuilles = [
        ("Avancement", titre, _mise_en_forme(rows, _COLS_AVANCEMENT)),
    ]
    en_retard = [
        r for r in rows
        if r.get("etat") in ("NON_COMMENCE", "EN_COURS")
    ]
    if en_retard:
        feuilles.append((
            "Saisie non terminee",
            f"Secteurs dont la saisie n'est pas finie — {titre}",
            _mise_en_forme(en_retard, _COLS_AVANCEMENT),
        ))

    return _xlsx(
        excel.classeur(feuilles),
        f"avancement_saisie_{a}_{m:02d}.xlsx",
    )


@app.get("/api/export/retards", tags=["export"])
def export_retards(
    cycle: int | None = Query(None),
    annee: int | None = Query(None),
    mois: int | None = Query(None, ge=1, le=12),
    str_id: int | None = Query(None),
    sect_id: int | None = Query(None),
    urgence: str | None = Query(None),
    actifs: bool = Query(False, description="temps réel : tous les cycles actifs"),
) -> Response:
    if actifs:
        rows = _garde(queries.retards_actifs, str_id, sect_id, urgence, False)
        syn = _garde(queries.retards_synthese_actifs, str_id)
        cles = list(syn.get("cycles") or [])
    else:
        a, m = _cycle(cycle, annee, mois)
        rows = _garde(queries.retards, a, m, str_id, sect_id, urgence, False)
        syn = _garde(queries.retards_synthese, a, m, str_id)
        cles = [cycles.cycle_key(a, m)]
    lib_cycle = " + ".join(cycles.libelle_key(k) for k in cles)

    titre = (
        f"Retard de facturation — cycle {lib_cycle} — "
        f"{syn.get('nb_en_retard', 0)} secteur(s) en retard sur "
        f"{syn.get('nb_secteurs', 0)}, retard maximum "
        f"{syn.get('retard_max') or 0} jour(s) — date prévue lue dans "
        f"{syn.get('colonne_deadline')} — généré le {excel.horodatage()}"
    )

    feuilles = [
        ("Suivi des dates prevues", titre,
         _mise_en_forme(rows, _COLS_RETARD)),
    ]

    en_retard = [r for r in rows if r.get("urgence") == "EN_RETARD"]
    if en_retard:
        feuilles.append((
            "Secteurs en retard",
            f"Secteurs ayant dépassé la date prévue sans être facturés "
            f"— {titre}",
            _mise_en_forme(en_retard, _COLS_RETARD),
        ))

    proches = [r for r in rows if r.get("urgence") == "DEADLINE_PROCHE"]
    if proches:
        feuilles.append((
            "Deadline proche",
            "Secteurs dont la date prévue est demain "
            f"— {titre}",
            _mise_en_forme(proches, _COLS_RETARD),
        ))

    sans = [r for r in rows if r.get("urgence") == "PAS_DE_PLANNING"]
    if sans:
        feuilles.append((
            "Sans planning",
            f"Secteurs sans date prévue dans la planification — {titre}",
            _mise_en_forme(sans, _COLS_RETARD),
        ))

    journal = []
    for k in cles:
        journal += _garde(alerts.lister_retards, False, k, str_id, 2000)
    if journal:
        feuilles.append((
            "Journal des alertes",
            f"Alertes de retard levées sur ce cycle — {titre}",
            _mise_en_forme(journal, _COLS_ALERTE_RETARD),
        ))

    # Gabarit beige, comme l'export des retards du dashboard.
    return _xlsx(
        excel.classeur(feuilles, style="beige"),
        "retard_facturation_" + "_".join(str(k) for k in cles) + ".xlsx",
    )


@app.get("/api/export/alertes/archive", tags=["export"])
def export_alertes_archive(
    cycle: int | None = Query(None),
    str_id: int | None = Query(None),
) -> Response:
    rows = _garde(alerts.lister_archive, cycle, str_id, 20000)
    titre = (f"Archive des alertes de baisse — {len(rows)} alerte(s) — "
             f"généré le {excel.horodatage()}")
    cols = {"archived_at": "Archivée le", **_COLS_ALERTE}
    return _xlsx(excel.classeur([("Archive", titre, _mise_en_forme(rows, cols))]),
                 "archive_alertes_baisse.xlsx")


@app.get("/api/export/alertes", tags=["export"])
def export_alertes(
    only_unack: bool = Query(False),
    cycle: int | None = Query(None),
    zone: int | None = Query(None, ge=1, le=99),
    str_id: int | None = Query(None),
) -> Response:
    rows = _garde(alerts.lister, only_unack, cycle, str_id, 2000)
    if zone is not None:
        rows = [r for r in rows if str(r.get("zone_id")) == str(zone)]
    if str_id is not None:
        return _export_alertes_centre(rows, cycle, str_id)
    titre = (
        ("Alertes non consultées — " if only_unack
         else "Journal des alertes — ")
        + f"généré le {excel.horodatage()}"
    )
    # Organisé zone par zone (puis centre, secteur) : une feuille
    # « Toutes zones » triée + une feuille par zone.
    def _cle(r):
        z = str(r.get("zone_lib") or "")
        try:
            zk = int(r.get("zone_id"))
        except (TypeError, ValueError):
            zk = 99
        return (zk, z, str(r.get("centre_libelle") or ""),
                str(r.get("secteur_num") or "").zfill(3))

    rows = sorted(rows, key=_cle)
    feuilles = [("Toutes zones", titre, _mise_en_forme(rows, _COLS_ALERTE))]
    zones = []
    for r in rows:
        z = r.get("zone_lib") or "Sans zone"
        if z not in zones:
            zones.append(z)
    for z in zones:
        sous = [r for r in rows if (r.get("zone_lib") or "Sans zone") == z]
        feuilles.append((
            str(z)[:31],
            f"Alertes — zone {z} ({len(sous)}) — généré le {excel.horodatage()}",
            _mise_en_forme(sous, _COLS_ALERTE),
        ))
    return _xlsx(excel.classeur(feuilles), "alertes_baisse.xlsx")


_COLS_ALERTE_CENTRE = {k: v for k, v in _COLS_ALERTE.items()
                       if k not in ("acknowledged", "acknowledged_at")}


def _export_alertes_centre(rows: list[dict], cycle: int | None,
                           str_id: int) -> Response:
    """Fichier destiné au centre : 1 feuille total par secteur,
    1 feuille détail par abonné (abonnés en baisse des secteurs en alerte)."""
    rows = sorted(rows, key=lambda r: str(r.get("secteur_num") or "").zfill(3))
    nom = rows[0]["centre_libelle"] if rows else f"centre {str_id}"
    lignes: list[dict] = []
    if rows:
        a, m = _cycle(cycle, None, None)
        sects = {int(r["secteur_code"]) for r in rows}
        _, lignes = _abonnes_en_baisse(a, m, int(str_id), "tous", sects)
    cols_ab = {**_COLS_REF_EXPORT,
               "part_baisse": "Part de la baisse du secteur (%)",
               "ecart_secteur": "Écart du secteur (m3)"}
    h = excel.horodatage()
    feuilles = [
        ("Total par secteur",
         f"Alertes de baisse — {nom} — {len(rows)} secteur(s) — généré le {h}",
         _mise_en_forme(rows, _COLS_ALERTE_CENTRE)),
        ("Detail abonnes",
         f"Détail par abonné — {nom} — {len(lignes)} abonné(s) en baisse — généré le {h}",
         _mise_en_forme(lignes, cols_ab)),
    ]
    propre = "".join(ch if ch.isalnum() else "_" for ch in str(nom)).strip("_")
    return _xlsx(excel.classeur(feuilles), f"alertes_{propre}.xlsx")


@app.post("/api/export/retards/dg", tags=["export"])
def export_retards_dg(payload: dict = Body(...)) -> Response:
    """Export DG de l'onglet Retards de planification (01/12/2026) : EXACTEMENT
    les lignes affichées à l'écran (filtres, chip et tri appliqués), envoyées par
    la page. Couleurs bleues de la Synthèse DG. Une copie est enregistrée dans
    exports/retard_planification.xlsx pour l'envoi WhatsApp (envoyer_retards_dg.py --fichier)."""
    import io
    from datetime import datetime as _dt
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    rows = list(payload.get("rows") or [])
    statuts = {"EN_RETARD": ("Deadline dépassée", "C2410C", "FFFFFF"),
               "DEADLINE_PROCHE": ("Deadline proche", "FEF3C7", "92400E"),
               "NON_OUVERT": ("Non ouvert", "7A1D14", "FFFFFF")}
    ENTETE = ["1E3A8A", "1E4DA8", "2560B5", "2D73C3", "3586D0", "3D99DD", "4DAFED", "55BAF5", "60A5FA"]
    f = lambda c: PatternFill("solid", fgColor=c)
    bord = Side(style="thin", color="BFDBFE")
    cadre = Border(left=bord, right=bord, top=bord, bottom=bord)
    noir = "0F172A"
    nb_col = 8

    def _jour(v):
        v = str(v or "")[:10]
        return "/".join(reversed(v.split("-"))) if "-" in v else v

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    wb = Workbook()
    ws = wb.active
    ws.title = "Retards de planification"
    ws.sheet_view.showGridLines = False

    def _fusion(ligne, texte, police, fond, hauteur):
        ws.merge_cells(start_row=ligne, start_column=1, end_row=ligne, end_column=nb_col)
        c = ws.cell(ligne, 1, texte)
        c.font, c.fill = police, f(fond)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for k in range(2, nb_col + 1):
            ws.cell(ligne, k).fill = f(fond)
        ws.row_dimensions[ligne].height = hauteur

    n_dep = sum(1 for r in rows if r.get("urgence") == "EN_RETARD")
    n_pro = sum(1 for r in rows if r.get("urgence") == "DEADLINE_PROCHE")
    n_no = sum(1 for r in rows if r.get("urgence") == "NON_OUVERT")
    cyc = ", ".join(sorted({str(r.get("cycle") or "") for r in rows if r.get("cycle")}))
    _fusion(1, f"Retards de planification — {len(rows)} secteur(s) en retard",
            Font(bold=True, size=14, color="FFFFFF"), "0C2D5C", 28)
    detail = [f"{n_dep} deadline(s) dépassée(s)"] if n_dep else []
    if n_pro:
        detail.append(f"{n_pro} deadline(s) proche(s)")
    if n_no:
        detail.append(f"{n_no} non ouvert(s)")
    _fusion(2, (f"Cycle {cyc} — " if cyc else "") + f"situation au {_dt.now():%d/%m/%Y}"
            + (" — " + ", ".join(detail) if detail else ""),
            Font(italic=True, size=10, color=noir), "DBEAFE", 26)
    ws.row_dimensions[3].height = 6
    ent = ["Statut", "Cycle", "Centre", "Secteur", "Releveur", "Avancement",
           "Saisis / Parc", "Deadline"]
    for k, t in enumerate(ent, start=1):
        c = ws.cell(4, k, t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = f(ENTETE[k - 1])
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = cadre
    ws.row_dimensions[4].height = 28

    for i, r in enumerate(rows):
        lab, fond_s, txt_s = statuts.get(r.get("urgence"), (str(r.get("urgence") or ""), "F1F5F9", noir))
        sn = str(r.get("secteur_num") or "").strip()
        pctv = _num(r.get("pct_saisie"))
        j = _num(r.get("jours_restants"))
        retard = ("—" if j is None else f"dépassé de {int(-j)} j" if j < 0
                  else "aujourd'hui" if j == 0 else f"{int(j)} j restants")
        sais, parc = _num(r.get("saisis")), _num(r.get("parc"))
        ws.append([lab, r.get("cycle"), r.get("centre_libelle"), int(sn) if sn.isdigit() else sn,
                   str(r.get("matricule_releveur") or ""), (pctv / 100.0) if pctv is not None else None,
                   f"{int(sais or 0):,} / {int(parc or 0):,}".replace(",", " "),
                   _jour(r.get("deadline"))])
        n = ws.max_row
        ws.row_dimensions[n].height = 18
        zebre = f("F0F7FF") if i % 2 else None
        for k in range(1, nb_col + 1):
            c = ws.cell(n, k)
            c.border = cadre
            c.font = Font(color=noir)
            c.alignment = Alignment(horizontal="center" if k != 3 else "left", vertical="center")
            if zebre and k > 1:
                c.fill = zebre
        cs = ws.cell(n, 1)
        cs.fill, cs.font = f(fond_s), Font(bold=True, color=txt_s)
        ws.cell(n, 3).font = Font(bold=True, color=noir)
        ws.cell(n, 6).number_format = "0%"
        if sn.isdigit():   # 08 comme dans l'app, sans triangle « nombre en texte »
            ws.cell(n, 4).number_format = "0" * max(2, len(sn))
    if not rows:
        ws.append(["Aucun retard."])
    for col, w in zip("ABCDEFGH", (19, 9, 18, 9, 11, 12, 14, 12)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "4:4"
    buf = io.BytesIO()
    wb.save(buf)
    contenu = buf.getvalue()
    try:   # copie pour l'envoi WhatsApp
        dossier = Path(__file__).resolve().parents[1] / "exports"
        dossier.mkdir(exist_ok=True)
        (dossier / "retard_planification.xlsx").write_bytes(contenu)
    except OSError:
        pass
    return _xlsx(contenu, "retard_planification.xlsx")


@app.get("/api/export/alertes/dg-court", tags=["export"])
def export_alertes_dg_court(
    cycle: int | None = Query(None, description="AAAAMM ; vide = tous les cycles surveillés (comme le bandeau)"),
) -> Response:
    """Synthèse DG (01/12/2026) : secteurs EN ALERTE regroupés par centre
    (sous-total par centre), sans détail des abonnés. Volumes TOTAUX : ce
    sont eux qui déclenchent l'alerte. Couleurs du journal : en-tête en
    dégradé de bleus 1E3A8A → 60A5FA (remplissages unis, lisibles sur
    téléphone), lignes alternées F0F7FF."""
    import io
    from datetime import datetime as _dt
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    cles = [cycles.cycle_key(a, m) for a, m in _garde(alerts._cycles_a_surveiller)]
    if cycle is None or int(cycle) in cles:
        rows = _garde(alerts.lister, False, None, None, 2000, cles)
        if cycle is not None:
            rows = [r for r in rows if int(r.get("cycle_key") or 0) == int(cycle)]
    else:
        rows = _garde(alerts.lister, False, cycle, None, 2000)
    num = lambda v: round(float(v)) if v not in (None, "") else 0
    # Fraction (-0.25) + format pourcentage standard : lisible sur téléphone
    # (le format texte « 0.0 % » était multiplié par 100 sur Excel mobile).
    pct = lambda p, n: round((n - p) / p, 3) if p else None
    cyc_lib = ", ".join(sorted({str(r.get("cycle")) for r in rows})) or (
        cycles.libelle_key(int(cycle)) if cycle else ", ".join(cycles.libelle_key(k) for k in sorted(cles)))

    # Couleurs (gabarit « relevé » de excel.py) — remplissages unis, lisibles sur téléphone
    ENTETE = ["1E3A8A", "1E4DA8", "2560B5", "2D73C3", "3586D0", "3D99DD", "4DAFED", "60A5FA"]
    f = lambda c: PatternFill("solid", fgColor=c)
    bord = Side(style="thin", color="BFDBFE")
    cadre = Border(left=bord, right=bord, top=bord, bottom=bord)
    noir = "0F172A"
    nb_col = 8

    wb = Workbook()
    ws = wb.active
    ws.title = "Synthèse DG"
    ws.sheet_view.showGridLines = False

    def _fusion(ligne, texte, police, fond, hauteur, align="center"):
        ws.merge_cells(start_row=ligne, start_column=1, end_row=ligne, end_column=nb_col)
        c = ws.cell(ligne, 1, texte)
        c.font, c.fill = police, f(fond)
        c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=True, indent=1 if align == "left" else 0)
        for k in range(2, nb_col + 1):
            ws.cell(ligne, k).fill = f(fond)
        ws.row_dimensions[ligne].height = hauteur

    _fusion(1, "Synthèse DG — secteurs en baisse de facturation",
            Font(bold=True, size=14, color="FFFFFF"), "0C2D5C", 28)
    _fusion(2, (f"Cycle {cyc_lib} — situation au {_dt.now():%d/%m/%Y} — "
                f"alerte : volume facturé total en baisse d'au moins "
                f"{int(config.SEUIL_BAISSE_M3):,} m³").replace(",", " "),
            Font(italic=True, size=10, color=noir), "DBEAFE", 30)
    ws.row_dimensions[3].height = 6

    ent = ["Centre", "N°", "Secteur", "Type de facture (N)", "Vol. total réf. (m³)", "Vol. total N (m³)",
           "Écart total (m³)", "Écart total (%)"]
    for k, t in enumerate(ent, start=1):
        c = ws.cell(4, k, t)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = f(ENTETE[k - 1])
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = cadre
    ws.row_dimensions[4].height = 32

    def _zk(r):
        try:
            return int(r.get("zone_id"))
        except (TypeError, ValueError):
            return 99

    zones: dict = {}
    for r in rows:
        zk = (_zk(r), str(r.get("zone_lib") or config.zone_libelle(r.get("zone_id")) or "Sans zone"))
        zones.setdefault(zk, {}).setdefault(str(r.get("centre_libelle") or ""), []).append(r)

    lignes_chiffres = []          # lignes à formater (volumes, %)

    def _ecrire(valeurs, police, fond=None):
        ws.append(valeurs)
        n = ws.max_row
        for k in range(1, nb_col + 1):
            c = ws.cell(n, k)
            c.font = police
            c.border = cadre
            if fond:
                c.fill = f(fond)
        ws.row_dimensions[n].height = 18
        lignes_chiffres.append(n)
        return n

    tp = tn = nb_sect = nb_centres = 0
    for (zk, zlib), centres in sorted(zones.items()):
        # bandeau de zone
        nz = sum(len(v) for v in centres.values())
        _fusion(ws._current_row + 1, f"{zlib.upper()}  —  {len(centres)} centre(s), {nz} secteur(s)",
                Font(bold=True, size=11, color="FFFFFF"), "2560B5", 22, align="left")
        zp = zn = 0
        for clib, lst in sorted(centres.items()):
            lst.sort(key=lambda r: float(r.get("ecart_total") or 0))
            cp = cn = 0
            for k, r in enumerate(lst):
                vp, vn = num(r.get("vol_total_p")), num(r.get("vol_total_n"))
                cp += vp
                cn += vn
                sn = str(r.get("secteur_num") or "").strip()
                _ecrire([clib if k == 0 else None, int(sn) if sn.isdigit() else sn,
                         r.get("secteur_libelle"), r.get("type_facture") or "—",
                         vp, vn, vn - vp, pct(vp, vn)],
                        Font(color=noir), "F0F7FF" if k % 2 else None)
            _ecrire([f"Total {clib}", None, f"{len(lst)} secteur(s)",
                     alerts.texte_types(*(sum(int(x.get(t) or 0) for x in lst)
                                          for t in ("nb_relevees", "nb_estimees", "nb_forfaits"))),
                     cp, cn, cn - cp, pct(cp, cn)],
                    Font(bold=True, color="1E3A8A"), "DBEAFE")
            zp += cp
            zn += cn
        _ecrire([f"TOTAL {zlib.upper()}", None, f"{nz} secteur(s)", None, zp, zn, zn - zp, pct(zp, zn)],
                Font(bold=True, color="FFFFFF"), "3D99DD")
        ws.append([])                          # espace entre les zones
        ws.row_dimensions[ws._current_row].height = 14
        tp += zp
        tn += zn
        nb_sect += nz
        nb_centres += len(centres)

    if rows:
        _ecrire(["TOTAL GÉNÉRAL", None, f"{nb_centres} centre(s), {nb_sect} secteur(s)", None,
                 tp, tn, tn - tp, pct(tp, tn)],
                Font(bold=True, size=12, color="FFFFFF"), "0C2D5C")
        ws.row_dimensions[ws.max_row].height = 22
    else:
        ws.append(["Aucun secteur en alerte."])

    for n in lignes_chiffres:
        for k in (5, 6, 7):
            ws.cell(n, k).number_format = "#,##0"
        ws.cell(n, 8).number_format = "0.0%"
        ws.cell(n, 2).alignment = Alignment(horizontal="center")
        ws.cell(n, 1).alignment = Alignment(vertical="center")
        ws.cell(n, 4).alignment = Alignment(vertical="center", wrap_text=True)
        for k in (7, 8):                       # baisse en rouge foncé (hors lignes sombres)
            c = ws.cell(n, k)
            if isinstance(c.value, (int, float)) and c.value < 0 and c.font.color is not None \
                    and str(c.font.color.rgb).endswith(("0F172A", "1E3A8A")):
                c.font = Font(bold=c.font.bold, color="B91C1C")
    for col, w in zip("ABCDEFGH", (22, 6, 26, 26, 15, 15, 14, 12)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"   # en-tête figé seulement : pas de trait vertical
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "4:4"
    buf = io.BytesIO()
    wb.save(buf)
    return _xlsx(buf.getvalue(), "baisses_facturation.xlsx")


@app.get("/api/export/alertes/synthese-dg", tags=["export"])
def export_alertes_synthese_dg(
    cycle: int | None = Query(None),
    zone: int | None = Query(None, ge=1, le=99),
    str_id: int | None = Query(None),
) -> Response:
    """Synthèse DG : par zone et centre (sous-totaux par zone), puis par
    secteur, centres, secteurs (hausses et baisses) et releveurs.
    Sans zone ni centre : totaux nationaux (bouton « Synthèse DG »).
    Avec zone / centre : rapport limité à ce périmètre (bouton « Rapport DG »)."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, GradientFill, PatternFill, Side
    from datetime import datetime as _dt

    rows = _garde(alerts.lister, False, cycle, str_id, 2000)
    if zone is not None:
        rows = [r for r in rows if str(r.get("zone_id")) == str(zone)]

    def _n(x):
        try:
            return float(x or 0)
        except (TypeError, ValueError):
            return 0.0

    def _zk(r):
        try:
            return int(r.get("zone_id"))
        except (TypeError, ValueError):
            return 99
    rows = sorted(rows, key=lambda r: (_zk(r), str(r.get("centre_libelle") or ""),
                                       str(r.get("secteur_num") or "").zfill(3)))

    def _agg(lst):
        p = sum(_n(r.get("vol_total_p")) for r in lst)
        n = sum(_n(r.get("vol_total_n")) for r in lst)
        return {"nb": len(lst),
                "fortes": sum(1 for r in lst if r.get("gravite") == "FORTE"),
                "p": round(p), "n": round(n), "e": round(n - p),
                "pct": round(100 * (n - p) / p, 1) if p else None}

    # --- style bleu ---
    bleu, bleu_f = "1F3A5F", "17304F"
    # Remplissages UNIS : les dégradés ne s'affichent pas sur téléphone
    # (Excel mobile, aperçu WhatsApp) — l'en-tête apparaissait blanc pour le DG.
    f_ent = PatternFill("solid", fgColor=bleu)
    f_sz = PatternFill("solid", fgColor="D6E6F5")
    f_tot = PatternFill("solid", fgColor="A9CBEA")
    zebre = PatternFill("solid", fgColor="F5F9FD")
    trait = Side(style="hair", color="C3D6EA")
    fort = Side(style="thin", color="6F9CCB")
    nf = "#,##0"

    a_c, m_c = _cycle(cycle, None, None)
    per = rows[0]["cycle"] if rows else cycles.libelle(a_c, m_c)
    zl = config.zone_libelle(zone) if zone is not None else "toutes zones"
    cible = ""
    if zone is not None:
        cible = " — zone " + str(zl)
    h = excel.horodatage()
    wb = Workbook()

    def _feuille(ws, titre, entetes, larg):
        ws.sheet_view.showGridLines = False
        nc = len(entetes)
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=nc)
        ws.cell(1, 1, titre).font = Font(bold=True, size=14, color=bleu)
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=nc)
        ws.cell(2, 1, f"Cycle {per} — généré le {_dt.now():%d/%m/%Y}").font = Font(italic=True, size=10, color="4A6688")
        for j, e in enumerate(entetes, 1):
            c = ws.cell(4, j, e)
            c.fill = f_ent
            c.font = Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = Border(bottom=fort)
        ws.row_dimensions[4].height = 32
        for j, w in enumerate(larg, 1):
            ws.column_dimensions[ws.cell(4, j).column_letter].width = w
        ws.freeze_panes = "A5"

    def _ligne(ws, vals, kind, i=0, num_from=3):
        ws.append(vals)
        rr = ws.max_row
        for j in range(1, len(vals) + 1):
            c = ws.cell(rr, j)
            if kind == "sz":
                c.fill = f_sz; c.font = Font(bold=True, color=bleu)
                c.border = Border(top=fort, bottom=fort)
            elif kind == "tot":
                c.fill = f_tot; c.font = Font(bold=True, color=bleu, size=12)
                c.border = Border(top=Side(style="medium", color="3F6FA3"))
            else:
                if i % 2 == 0:
                    c.fill = zebre
                c.font = Font(color=bleu_f)
                c.border = Border(bottom=trait)
            if j >= num_from:
                c.alignment = Alignment(horizontal="center")
                if isinstance(c.value, (int, float)):
                    c.number_format = nf

    # ---------- Feuille 1 : par zone et centre ----------
    ws = wb.active
    ws.title = "Par zone et centre"
    _feuille(ws, "Synthèse DG — baisses de facturation par zone et centre" + cible,
             ["Zone", "Centre", "Secteurs en alerte", "dont baisses fortes",
              "Volume N-2 (m3)", "Volume N (m3)", "Baisse (m3)", "Variation (%)"],
             [26, 30, 14, 14, 16, 16, 15, 13])
    zones_ord = []
    for r in rows:
        if r.get("zone_lib") not in zones_ord:
            zones_ord.append(r.get("zone_lib"))
    for zlib in zones_ord:
        rz = [r for r in rows if r.get("zone_lib") == zlib]
        centres = []
        for r in rz:
            if r.get("centre_libelle") not in centres:
                centres.append(r.get("centre_libelle"))
        for i, ce in enumerate(centres):
            a = _agg([r for r in rz if r.get("centre_libelle") == ce])
            _ligne(ws, [zlib, ce, a["nb"], a["fortes"], a["p"], a["n"], a["e"], a["pct"]], "", i)
        a = _agg(rz)
        _ligne(ws, [f"TOTAL {zlib}", f"{len(centres)} centre(s)", a["nb"], a["fortes"],
                    a["p"], a["n"], a["e"], a["pct"]], "sz")
    a = _agg(rows)
    nb_c = len({r.get("centre_libelle") for r in rows})
    _ligne(ws, ["TOTAL GÉNÉRAL", f"{nb_c} centre(s)", a["nb"], a["fortes"],
                a["p"], a["n"], a["e"], a["pct"]], "tot")
    if not rows:
        ws.append(["Aucune alerte sur ce cycle."])

    # ---------- Feuille 2 : par secteur ----------
    ws2 = wb.create_sheet("Par secteur")
    _feuille(ws2, "Synthèse DG — détail par secteur" + cible,
             ["Zone", "Centre", "Secteur", "Nom du secteur", "Comparaison",
              "Volume N-2 (m3)", "Volume N (m3)", "Baisse (m3)", "Variation (%)", "Gravité"],
             [26, 26, 10, 28, 13, 16, 16, 15, 13, 12])
    for zlib in zones_ord:
        rz = [r for r in rows if r.get("zone_lib") == zlib]
        for i, r in enumerate(rz):
            _ligne(ws2, [zlib, r.get("centre_libelle"), r.get("secteur_num"),
                         r.get("secteur_libelle"), r.get("comparaison"),
                         round(_n(r.get("vol_total_p"))), round(_n(r.get("vol_total_n"))),
                         round(_n(r.get("ecart_total"))), r.get("ecart_total_pct"),
                         r.get("gravite")], "", i)
        a = _agg(rz)
        _ligne(ws2, [f"TOTAL {zlib}", "", f"{a['nb']} sect.", "", "",
                     a["p"], a["n"], a["e"], a["pct"], ""], "sz")
    a = _agg(rows)
    _ligne(ws2, ["TOTAL GÉNÉRAL", "", f"{a['nb']} sect.", "", "",
                 a["p"], a["n"], a["e"], a["pct"], ""], "tot")

    # ---------- Feuille 3 : centres — hausses et baisses ----------
    # (même calcul que le tableau « Centres » de l'écran : volume comparé,
    #  secteurs facturés, cycle N vs N-2, tous les centres du pays)
    rouge, vert = "B3261E", "1E7B3A"
    try:
        cen = _garde(queries.centres, a_c, m_c, "bimestriel", zone)
    except Exception:  # noqa: BLE001
        cen = []
    # Synthèse centres : secteurs bimestriels seuls (N vs N-2) ; les gros
    # consommateurs (N vs N-1) ont leur propre feuille, pour que chaque
    # comparaison porte sur une même période.
    cen = [dict(r) for r in cen]
    if str_id is not None:
        cen = [r for r in cen if str(r.get("centre_code")) == str(str_id)]
        if cen:
            cible = " — " + str(cen[0].get("centre_libelle"))
    cen = sorted(cen, key=lambda r: (_zk(r), _n(r.get("ecart"))))
    ws3 = wb.create_sheet("Synthese centres" if cible else "Centres hausses-baisses")
    _feuille(ws3, ("Synthèse des centres — évolution" if cible
                   else "Synthèse DG — hausses et baisses par centre") + cible,
             ["Zone", "Centre", "Secteurs facturés", "Secteurs en baisse",
              "Volume N-2 (m3)", "Volume N (m3)", "Écart (m3)", "Écart (%)", "Tendance"],
             [26, 30, 13, 13, 16, 16, 14, 12, 12])

    def _ag_c(lst):
        p = sum(_n(r.get("vol_p")) for r in lst)
        n = sum(_n(r.get("vol_n")) for r in lst)
        return (sum(int(_n(r.get("nb_secteurs"))) for r in lst),
                sum(int(_n(r.get("nb_en_baisse"))) for r in lst),
                round(p), round(n), round(n - p),
                round(100 * (n - p) / p, 1) if p else None)

    def _tend(e):
        return "Hausse" if e > 0 else ("Baisse" if e < 0 else "Stable")

    zc = []
    for r in cen:
        if r.get("zone_lib") not in zc:
            zc.append(r.get("zone_lib"))
    for zlib in zc:
        rz = [r for r in cen if r.get("zone_lib") == zlib]
        for i, r in enumerate(rz):
            e = round(_n(r.get("ecart")))
            _ligne(ws3, [zlib, r.get("centre_libelle"), r.get("nb_secteurs"),
                         r.get("nb_en_baisse"), round(_n(r.get("vol_p"))),
                         round(_n(r.get("vol_n"))), e, r.get("ecart_pct"), _tend(e)], "", i)
        s, b, p, n, e, pc = _ag_c(rz)
        _ligne(ws3, [f"TOTAL {zlib}", f"{len(rz)} centre(s)", s, b, p, n, e, pc, _tend(e)], "sz")
    if cen:
        s, b, p, n, e, pc = _ag_c(cen)
        _ligne(ws3, ["TOTAL GÉNÉRAL", f"{len(cen)} centre(s)", s, b, p, n, e, pc, _tend(e)], "tot")

    # ---------- Feuille 4 : par releveur ----------
    # Chaque secteur facturé est attribué au releveur qui l'a saisi sur le
    # cycle (matricule le plus fréquent dans les relevés), à défaut au
    # releveur titulaire du secteur.
    try:
        secs = _garde(queries.secteurs, a_c, m_c, str_id, 0.0, False, "bimestriel", zone)
    except Exception:  # noqa: BLE001
        secs = []
    try:
        secs_gc = _garde(queries.secteurs, a_c, m_c, str_id, 0.0, False, "mensuel", zone)
    except Exception:  # noqa: BLE001
        secs_gc = []

    def _m(v):
        s_ = str(v).strip() if v is not None else ""
        if s_.endswith(".0"):
            s_ = s_[:-2]
        return s_ or None
    mat_cyc, mat_tit = {}, {}
    try:
        for x in db.lignes("SELECT STR_ID, SECT_ID, MODE(MATRICULE) AS MAT FROM raw_releve "
                           "WHERE REL_ANNEE = ? AND REL_MOIS = ? GROUP BY STR_ID, SECT_ID",
                           [a_c, m_c]):
            mat_cyc[(str(x["STR_ID"]), str(x["SECT_ID"]))] = _m(x.get("MAT"))
        for x in db.lignes("SELECT SECT_ID, MAT_RELEV FROM ref_secteur"):
            mat_tit[str(x["SECT_ID"])] = _m(x.get("MAT_RELEV"))
    except Exception:  # noqa: BLE001
        pass
    par_rel: dict = {}
    for r in secs:
        k = (str(r.get("centre_code")), str(r.get("secteur_code")))
        mat = mat_cyc.get(k) or mat_tit.get(k[1]) or "(non renseigné)"
        d = par_rel.setdefault(mat, {"centres": [], "zones": [], "nb": 0, "baisse": 0,
                                     "hausse": 0, "p": 0.0, "n": 0.0})
        for cle_, v_ in (("centres", r.get("centre_libelle")), ("zones", r.get("zone_lib"))):
            if v_ and v_ not in d[cle_]:
                d[cle_].append(v_)
        d["nb"] += 1
        e_ = _n(r.get("vol_n")) - _n(r.get("vol_p"))
        d["baisse"] += 1 if e_ < 0 else 0
        d["hausse"] += 1 if e_ > 0 else 0
        d["p"] += _n(r.get("vol_p"))
        d["n"] += _n(r.get("vol_n"))
    rels = []
    for mat, d in par_rel.items():
        e_ = d["n"] - d["p"]
        rels.append([mat, ", ".join(map(str, d["zones"])), ", ".join(map(str, d["centres"])),
                     d["nb"], d["baisse"], d["hausse"], round(d["p"]), round(d["n"]),
                     round(e_), round(100 * e_ / d["p"], 1) if d["p"] else None])
    rels.sort(key=lambda x: x[8])          # plus forte baisse en premier
    ws4 = wb.create_sheet("Par releveur")
    _feuille(ws4, "Synthèse DG — évaluation des releveurs" + cible,
             ["Releveur (matricule)", "Zone", "Centre(s)", "Secteurs relevés",
              "Secteurs en baisse", "Secteurs en hausse", "Volume N-2 (m3)",
              "Volume N (m3)", "Écart (m3)", "Écart (%)"],
             [16, 20, 30, 12, 12, 12, 16, 16, 14, 12])
    for i, x in enumerate(rels):
        _ligne(ws4, x, "", i, num_from=4)
    if rels:
        tp = sum(x[6] for x in rels); tn = sum(x[7] for x in rels)
        _ligne(ws4, ["TOTAL", f"{len(rels)} releveur(s)", "", sum(x[3] for x in rels),
                     sum(x[4] for x in rels), sum(x[5] for x in rels), tp, tn, tn - tp,
                     round(100 * (tn - tp) / tp, 1) if tp else None], "tot", num_from=4)

    # ---------- Feuille : secteurs — hausses et baisses ----------
    alertes_set = {(str(r.get("centre_code")), str(r.get("secteur_code"))) for r in rows}
    ws5 = wb.create_sheet("Secteurs en chute" if cible else "Secteurs hausses-baisses")
    _feuille(ws5, ("Secteurs en chute" if cible
                   else "Rapport DG — secteurs en hausse et en baisse") + cible,
             ["Zone", "Centre", "N°", "Secteur", "Releveur",
              "Vol. total N-2 (m3)", "Vol. total N (m3)", "Écart total (m3)", "Écart total (%)",
              "Vol. comparé N-2 (m3)", "Vol. comparé N (m3)", "Écart comparé (m3)", "Écart comparé (%)",
              "Tendance", "En alerte"],
             [18, 24, 6, 26, 12, 14, 14, 14, 11, 14, 14, 14, 11, 10, 9])
    secs_s = sorted(secs, key=lambda r: (_zk(r), str(r.get("centre_libelle") or ""),
                                         _n(r.get("ecart_total"))))
    if cible:   # rapport zone/centre : seulement les secteurs en chute,
        # la plus forte chute en premier
        secs_s = sorted([r for r in secs_s if _n(r.get("ecart_total")) < 0],
                        key=lambda r: _n(r.get("ecart_total")))
    for i, r in enumerate(secs_s):
        k = (str(r.get("centre_code")), str(r.get("secteur_code")))
        et = round(_n(r.get("ecart_total")))
        _ligne(ws5, [r.get("zone_lib"), r.get("centre_libelle"), r.get("secteur_num"),
                     r.get("secteur_libelle"),
                     mat_cyc.get(k) or mat_tit.get(k[1]) or "—",
                     round(_n(r.get("vol_total_p"))), round(_n(r.get("vol_total_n"))), et,
                     r.get("ecart_total_pct"),
                     round(_n(r.get("vol_p"))), round(_n(r.get("vol_n"))),
                     round(_n(r.get("ecart"))), r.get("ecart_pct"),
                     _tend(et), "Oui" if k in alertes_set else "Non"], "", i, num_from=6)
    if secs_s:
        tp = sum(_n(r.get("vol_total_p")) for r in secs_s)
        tn = sum(_n(r.get("vol_total_n")) for r in secs_s)
        cp = sum(_n(r.get("vol_p")) for r in secs_s)
        cn_ = sum(_n(r.get("vol_n")) for r in secs_s)
        _ligne(ws5, ["TOTAL", f"{len(secs_s)} secteur(s)", "", "", "",
                     round(tp), round(tn), round(tn - tp),
                     round(100 * (tn - tp) / tp, 1) if tp else None,
                     round(cp), round(cn_), round(cn_ - cp),
                     round(100 * (cn_ - cp) / cp, 1) if cp else None,
                     _tend(tn - tp),
                     f"{sum(1 for r in secs_s if (str(r.get('centre_code')), str(r.get('secteur_code'))) in alertes_set)} en alerte"],
              "tot", num_from=6)

    wb.move_sheet(ws5.title, offset=-1)   # avant « Par releveur »
    # ---------- Feuille : gros consommateurs (secteurs mensuels, N vs N-1) ----------
    ws6 = wb.create_sheet("Gros consommateurs")
    _feuille(ws6, "Gros consommateurs — secteurs facturés chaque mois (N vs N-1)" + cible,
             ["Zone", "Centre", "N°", "Secteur", "Releveur",
              "Vol. total N-1 (m3)", "Vol. total N (m3)", "Écart total (m3)", "Écart total (%)",
              "Vol. comparé N-1 (m3)", "Vol. comparé N (m3)", "Écart comparé (m3)", "Écart comparé (%)",
              "Tendance", "En alerte"],
             [18, 24, 6, 26, 12, 14, 14, 14, 11, 14, 14, 14, 11, 10, 9])
    gcs = sorted(secs_gc, key=lambda r: (_zk(r), str(r.get("centre_libelle") or ""),
                                         _n(r.get("ecart_total"))))

    def _tot_gc(lst):
        tp = sum(_n(r.get("vol_total_p")) for r in lst); tn = sum(_n(r.get("vol_total_n")) for r in lst)
        cp = sum(_n(r.get("vol_p")) for r in lst); cn_ = sum(_n(r.get("vol_n")) for r in lst)
        return [round(tp), round(tn), round(tn - tp), round(100 * (tn - tp) / tp, 1) if tp else None,
                round(cp), round(cn_), round(cn_ - cp), round(100 * (cn_ - cp) / cp, 1) if cp else None,
                _tend(tn - tp)]
    zg = []
    for r in gcs:
        if r.get("zone_lib") not in zg:
            zg.append(r.get("zone_lib"))
    for zlib in zg:
        rz = [r for r in gcs if r.get("zone_lib") == zlib]
        for i, r in enumerate(rz):
            k = (str(r.get("centre_code")), str(r.get("secteur_code")))
            et = round(_n(r.get("ecart_total")))
            _ligne(ws6, [zlib, r.get("centre_libelle"), r.get("secteur_num"), r.get("secteur_libelle"),
                         mat_cyc.get(k) or mat_tit.get(k[1]) or "—",
                         round(_n(r.get("vol_total_p"))), round(_n(r.get("vol_total_n"))), et,
                         r.get("ecart_total_pct"),
                         round(_n(r.get("vol_p"))), round(_n(r.get("vol_n"))),
                         round(_n(r.get("ecart"))), r.get("ecart_pct"),
                         _tend(et), "Oui" if k in alertes_set else "Non"], "", i, num_from=6)
        nal = sum(1 for r in rz if (str(r.get("centre_code")), str(r.get("secteur_code"))) in alertes_set)
        _ligne(ws6, [f"TOTAL {zlib}", f"{len(rz)} secteur(s)", "", "", ""] + _tot_gc(rz)
               + [f"{nal} en alerte"], "sz", num_from=6)
    if gcs:
        nal = sum(1 for r in gcs if (str(r.get("centre_code")), str(r.get("secteur_code"))) in alertes_set)
        _ligne(ws6, ["TOTAL GÉNÉRAL", f"{len(gcs)} secteur(s)", "", "", ""] + _tot_gc(gcs)
               + [f"{nal} en alerte"], "tot", num_from=6)
    else:
        ws6.append(["Aucun secteur gros consommateur sur ce périmètre."])

    if cible:
        # Rapport DG zone/centre : on garde l'évolution des centres, les
        # secteurs en chute et les releveurs (feuilles d'alertes retirées).
        wb.remove(ws)
        wb.remove(ws2)
    # couleurs : écart rouge (baisse) / vert (hausse)
    for feuille, cols in ((ws3, (7, 8)), (ws4, (9, 10)), (ws5, (8, 9, 12, 13)), (ws6, (8, 9, 12, 13))):
        for rr in range(5, feuille.max_row + 1):
            for col in cols:
                c = feuille.cell(rr, col)
                if isinstance(c.value, (int, float)) and c.value != 0:
                    c.font = Font(bold=c.font.b, size=c.font.sz,
                                  color=rouge if c.value < 0 else vert)

    # Écarts : signe + devant les hausses (ex. +16 512 / +19,2 %)
    for feuille, cols_m3, cols_pct in ((ws3, (7,), (8,)), (ws4, (9,), (10,)),
                                       (ws5, (8, 12), (9, 13)), (ws6, (8, 12), (9, 13))):
        for rr in range(5, feuille.max_row + 1):
            for col in cols_m3:
                c = feuille.cell(rr, col)
                if isinstance(c.value, (int, float)):
                    c.number_format = '+#,##0;-#,##0;0'
            for col in cols_pct:
                c = feuille.cell(rr, col)
                if isinstance(c.value, (int, float)):
                    # vrai pourcentage (valeur / 100) : s'affiche bien aussi
                    # sur téléphone (un « % » littéral y donnait 300 %)
                    c.value = c.value / 100
                    c.number_format = '+0.0%;-0.0%;0.0%'

    # Variation : afficher le signe % à côté du chiffre (ex. -28,0 %)
    for feuille, col in ((ws, 8), (ws2, 9)):
        for rr in range(5, feuille.max_row + 1):
            c = feuille.cell(rr, col)
            if isinstance(c.value, (int, float)):
                c.value = c.value / 100
                c.number_format = '0.0%'

    # ordre : centres, gros consommateurs, secteurs en chute, releveurs
    wb._sheets = [s for s in (ws, ws2, ws3, ws6, ws5, ws4) if s in wb._sheets]
    wb.active = 0

    buf = io.BytesIO()
    wb.save(buf)
    nom_f = "synthese_dg_alertes.xlsx"
    if cible:
        propre = "".join(ch if ch.isalnum() else "_" for ch in cible).strip("_")
        nom_f = f"rapport_dg_{propre}.xlsx"
    return _xlsx(buf.getvalue(), nom_f)


# ============================================================
# Erreurs
# ============================================================

@app.exception_handler(db.BaseIndisponible)
async def _indispo(request, exc: db.BaseIndisponible):  # noqa: ANN001
    return JSONResponse(status_code=503, content={"detail": str(exc)})
