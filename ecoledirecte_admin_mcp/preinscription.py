"""Pré-inscriptions en ligne (preinscriptions.ecoledirecte.com) : référentiel,
recherche de communes et d'établissements, envoi d'un dossier.

Relevé du 11/12/2026 sur le front public v4.3.3 (Angular, `main-*.js`) et sur les
appels réels d'un envoi (voir docs/cartographie-api-preinscription.md) :

  POST https://api.ecoledirecte.com/v3/preinscription/<chemin>.awp?verbe=<get|post>&v=4.3.3
  POST https://api.ecoledirecte.com/v3/<villes|departements|codesSocioP|situationsFamiliale>.awp?verbe=get&…
  Content-Type: application/x-www-form-urlencoded ; corps : data=<JSON>
  réponse : {"code": 200, "token": "", "host": "HTTPxxx", "data": …}

L'API est PUBLIQUE : ni login ni jeton (le front n'en reçoit pas), pas de captcha.
Elle est identifiée par le `codeOgec` de l'établissement, qui est ici son RNE.

Ce module n'utilise donc pas le client admin : il a son propre client HTTP, qui
ne sait appeler que les chemins listés dans `_CHEMINS`. Une seule écriture :
`envoiDossier` (verbe=post), jamais appelée sans `confirm=True`, sans
ED_ADMIN_PREINSCRIPTION_ACTIF=1, ni pour un élève déjà pré-inscrit.

Périmètre de l'envoi = ce qui a été relevé, rien d'autre. Sont REFUSÉS, faute de
relevé (ne pas deviner un format que le serveur accepterait de travers) :
  - un responsable à une autre adresse (seul le conjoint à la même adresse est géré) ;
  - une naissance dans une commune française choisie dans la liste (seule la
    saisie libre « département 999 - ÉTRANGER » est gérée) ;
  - une nationalité autre que française ;
  - le régime scolaire, les options, plusieurs vœux, plusieurs formations par classe ;
  - le dépôt de pièces (une classe dont une pièce est obligatoire est refusée) ;
  - une question complémentaire d'un autre type que la liste de choix.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .auth import encode_form_data
from .config import SETTINGS

API_RACINE = os.environ.get("ED_PREINS_API_BASE", "https://api.ecoledirecte.com/")
VERSION_FRONT = os.environ.get("ED_PREINS_VERSION_FRONT", "4.3.3")

# chemin -> verbe autorisé. Rien d'autre ne peut partir de ce module.
_CHEMINS: dict[str, str] = {
    "v3/preinscription/infoscommunes": "get",
    "v3/preinscription/etablissements": "get",
    "v3/preinscription/eleveExiste": "get",
    "v3/preinscription/envoiDossier": "post",
    "v3/televersement": "post",   # dépôt d'un fichier de pièce (mode=PREINS), avant envoiDossier
    "v3/villes": "get",
    "v3/departements": "get",
    "v3/codesSocioP": "get",
    "v3/situationsFamiliale": "get",
}

CODE_FRANCE = "100"
DEPARTEMENT_ETRANGER = "999"
_OPTION_VIDE = "Veuillez sélectionner une option"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RNE = re.compile(r"^\d{7}[A-Za-z]$")


# Types acceptés par le formulaire public (images, pdf, odt, doc, docx). Seuls les PDF
# et les images se fusionnent en un document de plusieurs pages.
_TYPES_PIECE = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".odt": "application/vnd.oasis.opendocument.text", ".doc": "application/msword",
                ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
_TYPES_FUSIONNABLES = {".pdf", ".jpg", ".jpeg", ".png"}
PIECE_TAILLE_MAX = int(os.environ.get("ED_PREINS_PIECE_MAX_MO", "20")) * 1024 * 1024


def racines_pieces() -> list[Path]:
    """Dossiers d'où un fichier de pièce peut être lu (défaut : ~/Charlemagne)."""
    brut = os.environ.get("ED_PREINS_PIECES_RACINES") or str(Path.home() / "Charlemagne")
    return [Path(x).expanduser().resolve() for x in brut.split(os.pathsep) if x.strip()]


class PreinscriptionError(ToolError):
    """Dossier refusé avant envoi, ou erreur renvoyée par l'API de pré-inscription."""


def exiger_actif() -> None:
    """Garde-fou d'activation de l'envoi, jamais posé sur Azure."""
    if os.environ.get("ED_ADMIN_PREINSCRIPTION_ACTIF", "") != "1":
        raise PreinscriptionError(
            "Envoi de dossiers de pré-inscription désactivé (ED_ADMIN_PREINSCRIPTION_ACTIF≠1) — "
            "jamais activé sur Azure."
        )


def _norm(texte: Any) -> str:
    t = unicodedata.normalize("NFKD", str(texte or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def verifier_rne(rne: str) -> str:
    rne = (rne or "").strip().upper()
    if not _RNE.match(rne):
        raise PreinscriptionError(f"RNE invalide : {rne!r} (7 chiffres et une lettre attendus).")
    return rne


# --------------------------------------------------------------------------- HTTP


class PreinscriptionClient:
    """Client de l'API publique de pré-inscription. Aucun jeton, aucune session."""

    def __init__(self, http: httpx.AsyncClient | None = None):
        self._http = http or httpx.AsyncClient(
            timeout=SETTINGS.timeout_seconds, headers={"User-Agent": SETTINGS.user_agent})

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _appel(self, chemin: str, verbe: str, query: dict[str, Any] | None,
                     data: dict[str, Any]) -> Any:
        if _CHEMINS.get(chemin) != verbe:
            raise PreinscriptionError(f"Appel non autorisé par ce module : {verbe} {chemin}.")
        params = {"verbe": verbe, **(query or {}), "v": VERSION_FRONT}
        try:
            rep = await self._http.post(
                f"{API_RACINE}{chemin}.awp", params=params, content=encode_form_data(data),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
        except httpx.HTTPError as exc:
            raise PreinscriptionError(f"API de pré-inscription injoignable ({type(exc).__name__}).") from None
        try:
            corps = rep.json()
        except ValueError:
            raise PreinscriptionError(f"Réponse illisible de l'API de pré-inscription (HTTP {rep.status_code}).") from None
        code = corps.get("code") if isinstance(corps, dict) else None
        if code != 200:
            message = corps.get("message") if isinstance(corps, dict) else ""
            raise PreinscriptionError(f"L'API de pré-inscription a répondu {code} sur {chemin} : {message or 'sans message'}")
        return corps.get("data")

    async def infos(self, rne: str) -> dict[str, Any]:
        data = await self._appel("v3/preinscription/infoscommunes", "get", None, {"codeOgec": rne, "codeEtab": ""})
        if not isinstance(data, dict) or "filieres" not in data:
            raise PreinscriptionError("Référentiel de pré-inscription inattendu (pas de classes).")
        return data

    async def villes_code_postal(self, rne: str, code_postal: str) -> list[dict[str, Any]]:
        data = await self._appel("v3/villes", "get", {"source": "preins", "codePostal": code_postal}, {"codeOgec": rne})
        return list((data or {}).get("villes") or [])

    async def villes_departement(self, departement: str) -> list[dict[str, Any]]:
        data = await self._appel("v3/villes", "get",
                                 {"source": "preins", "codeDepartement": departement, "villeNaissance": "1"}, {})
        return list((data or {}).get("villes") or [])

    async def etablissements(self, code_commune: str) -> list[dict[str, Any]]:
        data = await self._appel("v3/preinscription/etablissements", "get", {"codeCommune": code_commune}, {})
        return list((data or {}).get("etablissements") or [])

    async def categories_socio_pro(self) -> list[dict[str, Any]]:
        return list(await self._appel("v3/codesSocioP", "get", None, {}) or [])

    async def situations_familiales(self, rne: str) -> list[dict[str, Any]]:
        return list(await self._appel("v3/situationsFamiliale", "get", None, {"codeOgec": rne}) or [])

    async def eleve_existe(self, rne: str, eleve: dict[str, Any]) -> bool:
        """Contrôle du front avant envoi. L'API plante (550) si l'élève n'a pas la
        forme complète du dossier : on lui passe l'élève tel qu'il sera envoyé."""
        data = await self._appel("v3/preinscription/eleveExiste", "get", None, {"codeOgec": rne, "eleve": eleve})
        return bool((data or {}).get("existe"))

    async def televerser(self, fichier: Path, precedent: str | None = None) -> str:
        """Dépose un fichier de pièce comme le fait le front (`uploadFile`) : multipart
        `data` = {"fichierPrecedent": {"unc": …}} (absent pour la première page) + `file`.
        Renvoie l'`unc` du fichier déposé — pour une pièce en plusieurs fichiers, l'`unc`
        du document fusionné par le serveur. Ne crée aucun dossier : seul envoiDossier le fait."""
        chemin, verbe = "v3/televersement", "post"
        if _CHEMINS.get(chemin) != verbe:
            raise PreinscriptionError(f"Appel non autorisé par ce module : {verbe} {chemin}.")
        data = {"fichierPrecedent": {"unc": precedent}} if precedent else {}
        try:
            rep = await self._http.post(
                f"{API_RACINE}{chemin}.awp", params={"verbe": verbe, "mode": "PREINS", "v": VERSION_FRONT},
                data={"data": json.dumps(data)},
                files={"file": (fichier.name, fichier.read_bytes(), _TYPES_PIECE[fichier.suffix.lower()])})
        except httpx.HTTPError as exc:
            raise PreinscriptionError(f"Dépôt de pièce : API injoignable ({type(exc).__name__}).") from None
        try:
            corps = rep.json()
        except ValueError:
            raise PreinscriptionError(f"Dépôt de pièce : réponse illisible (HTTP {rep.status_code}).") from None
        unc = (corps.get("data") or {}).get("unc") if isinstance(corps, dict) and corps.get("code") == 200 else None
        if not unc:
            code = corps.get("code") if isinstance(corps, dict) else None
            raise PreinscriptionError(f"Dépôt de pièce refusé par l'API (code {code}).")
        return str(unc)

    async def envoyer(self, rne: str, inscriptions: dict[str, Any]) -> None:
        """SEULE écriture du module : dépose le dossier dans les pré-inscriptions de l'établissement."""
        await self._appel("v3/preinscription/envoiDossier", "post", None, {"inscriptions": inscriptions, "codeOgec": rne})


# --------------------------------------------------------------------- référentiel


def resume_referentiel(infos: dict[str, Any]) -> dict[str, Any]:
    """Ce que le formulaire propose, sous une forme lisible (sans les 240 pays)."""
    formations = infos.get("formations") or []
    classes = []
    for f in infos.get("filieres") or []:
        pieces = f.get("piecesDossier") or []
        classes.append({
            "classe": f.get("libelle"),
            "formations": [x.get("libelle") for x in formations if x.get("idFiliere") == f.get("id")],
            "questions": [{"id": q.get("id"), "question": q.get("libelle"), "obligatoire": bool(q.get("obligatoire")),
                           "type": q.get("type"), "reponses": [v.get("valeur") for v in q.get("valeurs") or []]}
                          for q in f.get("infosComplementaires") or []],
            "pieces": [{"libelle": p.get("libelle"), "obligatoire": bool(p.get("obligatoire"))} for p in pieces],
            "envoi_possible": _motif_refus_filiere(f, formations) is None,
            "motif_refus": _motif_refus_filiere(f, formations),
        })
    return {
        "site_actif": bool(infos.get("siteActif")),
        "annees_scolaires": infos.get("anneesScolaires") or [],
        "classes": classes,
        "formations_actuelles": [x.get("code") for x in infos.get("formationsAnneesPrecedentes") or []] + ["AUTRE"],
        "civilites": [c.get("code") for c in infos.get("civilites") or []],
        "sexes": [c.get("code") for c in infos.get("choixSexeEleves") or []],
        "liens_parente": {c.get("code"): c.get("libelle") for c in infos.get("liensParente") or []},
        "champs_obligatoires": infos.get("champsObligatoires") or {},
        "nombre_voeux": infos.get("nbVoeux"),
    }


def _motif_refus_filiere(filiere: dict[str, Any], formations: list[dict[str, Any]]) -> str | None:
    if filiere.get("isChoixOptionsActif") or filiere.get("optionsInternes"):
        return "options à choisir (format non relevé)"
    if any(p.get("obligatoire") for p in filiere.get("piecesDossier") or []):
        return "pièce obligatoire (le dépôt de pièces n'est pas géré)"
    if filiere.get("isTelEleveObligatoire") or filiere.get("isEmailEleveObligatoire"):
        return "contact de l'élève obligatoire (non géré)"
    if sum(1 for x in formations if x.get("idFiliere") == filiere.get("id")) > 1:
        return "plusieurs formations possibles (choix non relevé)"
    for q in filiere.get("infosComplementaires") or []:
        if q.get("type") != "Texte" or not q.get("valeurs"):
            return f"question complémentaire de type {q.get('type')!r} (format non relevé)"
    return None


# ------------------------------------------------------------- construction du dossier


def _requis(source: dict[str, Any], cle: str, ou: str) -> str:
    valeur = str(source.get(cle) or "").strip()
    if not valeur:
        raise PreinscriptionError(f"{ou} : « {cle} » est obligatoire.")
    return valeur


def _un_parmi(valeur: str, choix: list[dict[str, Any]], cle: str, quoi: str) -> dict[str, Any]:
    trouve = [c for c in choix if _norm(c.get(cle)) == _norm(valeur)]
    if len(trouve) != 1:
        proposes = ", ".join(str(c.get(cle)) for c in choix[:40])
        raise PreinscriptionError(f"{quoi} inconnu(e) : {valeur!r}. Valeurs possibles : {proposes}")
    return trouve[0]


def _ville(villes: list[dict[str, Any]], voulue: str, code_postal: str) -> dict[str, Any]:
    if not villes:
        raise PreinscriptionError(f"Aucune commune pour le code postal {code_postal}.")
    trouve = [v for v in villes if _norm(voulue) in (_norm(v.get("libelle")), _norm(v.get("libelleAcheminement")))]
    if len(trouve) != 1:
        raise PreinscriptionError(
            f"Commune {voulue!r} introuvable pour le code postal {code_postal}. "
            f"Communes proposées : {', '.join(str(v.get('libelle')) for v in villes)}")
    v = trouve[0]
    return {"codeInsee": v.get("codeInsee"), "libelle": v.get("libelle"),
            "libelleAcheminement": v.get("libelleAcheminement", v.get("libelle"))}


def _responsable(r: dict[str, Any], rang: int, infos: dict[str, Any], csp: list[dict[str, Any]],
                 situations: list[dict[str, Any]], villes: list[dict[str, Any]] | None) -> dict[str, Any]:
    ou = f"Responsable {rang}"
    civilite = _un_parmi(_requis(r, "civilite", ou), infos.get("civilites") or [], "code", f"{ou} : civilité")["code"]
    email = _requis(r, "email", ou)
    if not _EMAIL.match(email):
        raise PreinscriptionError(f"{ou} : adresse e-mail invalide.")
    code_csp = str(r.get("csp") or "").strip()
    if not code_csp and (infos.get("champsObligatoires") or {}).get("csp"):
        raise PreinscriptionError(f"{ou} : « csp » est obligatoire pour cet établissement (99 = non renseignée).")
    libelle_csp = ""
    if code_csp:
        trouve = [c for c in csp if str(c.get("id")) == code_csp]
        if not trouve:
            raise PreinscriptionError(f"{ou} : catégorie socio-professionnelle inconnue : {code_csp!r}.")
        libelle_csp = trouve[0].get("libelle") or ""
    situation = str(r.get("situation_familiale") or "").strip()
    if situation:
        situation = _un_parmi(situation, situations, "situation", f"{ou} : situation familiale")["situation"]
    commun = {
        "idFamille": f"{rang:02d}", "civilite": civilite, "particule": "",
        "nom": _requis(r, "nom", ou), "prenom": _requis(r, "prenom", ou),
        "nomJeuneFille": str(r.get("nom_naissance") or "").strip(),
        "adresse2": "", "adresse3": "", "villeSaisieLibre": "",
        "tel": str(r.get("telephone") or "").strip(), "portable": str(r.get("mobile") or "").strip(),
        "email": email, "emailConfirmation": email,
        "profession": str(r.get("profession") or "").strip(), "societe": str(r.get("societe") or "").strip(),
        "telPro": "", "situationFamiliale": situation,
        "categSocioProf": code_csp, "libelleCategSocioProf": libelle_csp,
    }
    if rang == 1:
        if not commun["portable"]:
            raise PreinscriptionError(f"{ou} : « mobile » est obligatoire.")
        pays = str(r.get("pays") or "FRANCE").strip()
        if _norm(pays) != "france":
            raise PreinscriptionError(f"{ou} : seule une adresse en France est gérée (format étranger non relevé).")
        code_postal = _requis(r, "code_postal", ou)
        ville = _ville(villes or [], _requis(r, "ville", ou), code_postal)
        return {**commun, "memeAdresse": False, "adresse1": _requis(r, "adresse", ou),
                "adresse2": str(r.get("complement1") or "").strip(), "adresse3": str(r.get("complement2") or "").strip(),
                "codePostal": code_postal, "ville": ville, "codeCommune": ville["codeInsee"],
                "pays": "FRANCE", "codePays": CODE_FRANCE}
    if any(r.get(k) for k in ("adresse", "code_postal", "ville")):
        raise PreinscriptionError(
            f"{ou} : un responsable à une autre adresse n'est pas géré (format non relevé). "
            "Ne donner que le conjoint vivant à la même adresse, sans adresse.")
    return {**commun, "memeAdresse": True, "adresse1": "", "codePostal": "", "codeCommune": "", "codePays": "",
            "ville": {"codeInsee": "", "libelle": "", "libelleAcheminement": ""}, "pays": ""}


def _date_naissance(texte: str, ou: str) -> tuple[str, str, str, str]:
    try:
        d = datetime.strptime(texte.strip(), "%d/%m/%Y").date()
    except ValueError:
        raise PreinscriptionError(f"{ou} : date de naissance attendue au format JJ/MM/AAAA.") from None
    if d > date.today():
        raise PreinscriptionError(f"{ou} : date de naissance dans le futur ({texte}).")
    return d.strftime("%d/%m/%Y"), str(d.day), str(d.month), str(d.year)


def _question(q: dict[str, Any], id_filiere: int, reponses: dict[str, Any], ou: str) -> dict[str, Any]:
    valeurs = [str(v.get("valeur")) for v in q.get("valeurs") or []]
    reponse = reponses.get(str(q.get("id")))
    if reponse is None or str(reponse).strip() == "":
        if q.get("obligatoire"):
            raise PreinscriptionError(
                f"{ou} : réponse obligatoire à la question {q.get('id')} « {q.get('libelle')} » "
                f"({' / '.join(valeurs)}), à donner dans « reponses ».")
        reponse = ""
    else:
        trouve = [v for v in valeurs if _norm(v) == _norm(reponse)]
        if len(trouve) != 1:
            raise PreinscriptionError(
                f"{ou} : réponse {reponse!r} refusée à la question {q.get('id')} ({' / '.join(valeurs)}).")
        reponse = trouve[0]
    return {
        "id": q.get("id"), "libelle": q.get("libelle"), "type": q.get("type"), "idFiliere": id_filiere,
        "valeurSelected": reponse, "obligatoire": bool(q.get("obligatoire")),
        "jour": "", "mois": "", "annee": "", "heure": "", "minute": "",
        "source": q.get("source", "preins"), "texteAide": q.get("texteAide", ""),
        "valeurs": [{"valeur": _OPTION_VIDE, "libelle": _OPTION_VIDE, "valeurSelected": _OPTION_VIDE}]
                   + [{"valeur": v.get("valeur"), "libelle": v.get("libelle", ""), "valeurSelected": ""}
                      for v in q.get("valeurs") or []],
        "valeur": reponse,
    }


def _eleve(e: dict[str, Any], rang: int, infos: dict[str, Any], deux_responsables: bool,
           etablissements: list[dict[str, Any]] | None) -> dict[str, Any]:
    ou = f"Élève {rang}"
    sexe = _un_parmi(_requis(e, "sexe", ou), infos.get("choixSexeEleves") or [], "code", f"{ou} : sexe")["code"]
    naissance, jour, mois, annee = _date_naissance(_requis(e, "date_naissance", ou), ou)
    liens = infos.get("liensParente") or []
    lien1 = _un_parmi(_requis(e, "lien_responsable1", ou), liens, "code", f"{ou} : lien de parenté")
    lien2 = {"code": "", "libelle": ""}
    if deux_responsables:
        lien2 = _un_parmi(_requis(e, "lien_responsable2", ou), liens, "code", f"{ou} : lien de parenté du responsable 2")

    if _norm(e.get("pays_naissance") or "FRANCE") != "france" or _norm(e.get("nationalite") or "FRANCE") not in ("france", "francaise"):
        raise PreinscriptionError(f"{ou} : seuls « pays de naissance France » et « nationalité française » sont gérés (autres formats non relevés).")
    if e.get("commune_naissance_insee"):
        raise PreinscriptionError(f"{ou} : le choix d'une commune de naissance dans la liste n'est pas géré (format non relevé) ; donner « ville_naissance » en texte libre.")

    annee_scolaire = _requis(e, "annee_scolaire", ou)
    if annee_scolaire not in (infos.get("anneesScolaires") or []):
        raise PreinscriptionError(f"{ou} : année scolaire {annee_scolaire!r} non proposée ({', '.join(infos.get('anneesScolaires') or [])}).")
    filiere = _un_parmi(_requis(e, "classe", ou), infos.get("filieres") or [], "libelle", f"{ou} : classe")
    formations = infos.get("formations") or []
    refus = _motif_refus_filiere(filiere, formations)
    if refus:
        raise PreinscriptionError(f"{ou} : la classe {filiere.get('libelle')} ne peut pas être envoyée par cet outil — {refus}.")
    if (infos.get("champsObligatoires") or {}).get("regime") or e.get("regime"):
        raise PreinscriptionError(f"{ou} : le régime scolaire n'est pas géré (format non relevé).")

    formation_classe = {"code": "", "codeMefInterne": "", "codeMatiereInterne": "", "libelle": "",
                        "idFiliere": 0, "specialite": "", "premierDegre": False}
    formations_filtrees: list[dict[str, Any]] = []
    de_la_classe = [x for x in formations if x.get("idFiliere") == filiere.get("id")]
    if de_la_classe:
        x = de_la_classe[0]
        formation_classe = {"code": x.get("code", ""), "libelle": x.get("libelle", ""), "idFiliere": x.get("idFiliere"),
                            "codeMatiereInterne": x.get("codeMatiereInterne", ""), "codeMefInterne": x.get("codeMefInterne", ""),
                            "premierDegre": bool(x.get("premierDegre")), "specialite": x.get("specialite", "")}
        formations_filtrees = [dict(formation_classe)]

    code_formation = _requis(e, "formation_actuelle", ou)
    if _norm(code_formation) == "autre":
        formation_actuelle: dict[str, Any] = {"id": 0, "libelle": ""}
    else:
        x = _un_parmi(code_formation, infos.get("formationsAnneesPrecedentes") or [], "code", f"{ou} : formation actuelle")
        formation_actuelle = {"id": x.get("id"), "libelle": x.get("libelle"), "code": x.get("code")}

    etab = e.get("etablissement_actuel")
    if etab:
        code_etab = str(etab.get("code") or "").strip().upper()
        trouve = [x for x in etablissements or [] if str(x.get("code")).upper() == code_etab]
        if len(trouve) != 1:
            raise PreinscriptionError(
                f"{ou} : établissement {code_etab!r} introuvable dans la commune {etab.get('code_commune')!r} "
                "(chercher avec l'outil des lieux).")
        etab_libelle, aucun = trouve[0].get("libelle"), False
    else:
        code_etab, etab_libelle, aucun = "", "Aucun", True

    reponses = {str(k): v for k, v in (e.get("reponses") or {}).items()}
    questions = filiere.get("infosComplementaires") or []
    inconnues = set(reponses) - {str(q.get("id")) for q in questions}
    if inconnues:
        raise PreinscriptionError(f"{ou} : réponse(s) à des questions absentes de la classe {filiere.get('libelle')} : {sorted(inconnues)}.")

    return {
        "id": f"{int(time.time() * 1000)}_{random.random() * 10}",
        "particule": "", "nom": _requis(e, "nom", ou), "prenom": _requis(e, "prenom", ou),
        "autresPrenoms": str(e.get("autres_prenoms") or "").strip(), "sexe": sexe,
        "dateNaissance": naissance, "dateJourEleve": jour, "dateMoisEleve": mois, "dateAnneeEleve": annee,
        "villeNaissance": _requis(e, "ville_naissance", ou), "codeCommuneNaissance": DEPARTEMENT_ETRANGER,
        "departementNaissance": "ETRANGER", "paysNaissance": "FRANCE", "codePaysNaissance": CODE_FRANCE,
        "nationalite": "Française", "codeNationalite": CODE_FRANCE,
        "etabScolaire": etab_libelle, "codeEtab": code_etab, "anneeInscription": annee_scolaire,
        "codeParente": lien1["code"], "libelleParente": lien1["libelle"],
        "codeParente2": lien2["code"], "libelleParente2": lien2["libelle"],
        "email": "", "portable": "", "formationActuelle": formation_actuelle,
        "voeuxFilieres": [{
            "idVoeux": 0, "classeSouhaitee": str(filiere.get("id")), "displayFormation": True, "displayOptions": False,
            "formationClasse": formation_classe, "formationsFiltred": formations_filtrees,
            "libelleClasse": filiere.get("libelle"), "libelleRegimeScolaire": "",
            "nombreMaxOptionsAcademiques": 0, "nombreMinOptionsAcademiques": 0,
            "optionsFormation": [], "optionsInternes": [],
            "texteAideOptionsAcademiques": "", "texteAideOptionsInternes": "",
        }],
        "piecesDossier": [{"libelle": p.get("libelle"), "id": p.get("id"), "idFiliere": filiere.get("id"),
                           "obligatoire": bool(p.get("obligatoire")), "texteAide": p.get("texteAide", ""),
                           "etat": "", "urlModele": p.get("urlModele", "")} for p in filiere.get("piecesDossier") or []],
        "piecesDossierTemporaires": [],
        "infosComplementaires": [_question(q, filiere.get("id"), reponses, ou) for q in questions],
        "aucunEtabPrecedent": aucun,
    }


def controler_saisie(dossier: dict[str, Any]) -> None:
    if not isinstance(dossier, dict):
        raise PreinscriptionError("Dossier attendu : {\"responsables\": [...], \"eleves\": [...]}.")
    responsables, eleves = dossier.get("responsables"), dossier.get("eleves")
    if not isinstance(responsables, list) or not 1 <= len(responsables) <= 2:
        raise PreinscriptionError("Un ou deux responsables attendus (le second = conjoint à la même adresse).")
    if not isinstance(eleves, list) or not eleves:
        raise PreinscriptionError("Au moins un élève attendu.")
    if len(eleves) > 6:
        raise PreinscriptionError("Six élèves au plus par dossier.")
    inconnus = set(dossier) - {"responsables", "eleves"}
    if inconnus:
        raise PreinscriptionError(f"Clé(s) inconnue(s) dans le dossier : {sorted(inconnus)}.")


def construire_inscriptions(dossier: dict[str, Any], infos: dict[str, Any], csp: list[dict[str, Any]],
                            situations: list[dict[str, Any]], villes: list[dict[str, Any]],
                            etablissements: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Corps `inscriptions` d'envoiDossier, tel que le front le produit (relevé du 11/12/2026).
    `etablissements` : code commune -> établissements de cette commune."""
    controler_saisie(dossier)
    if not infos.get("siteActif"):
        raise PreinscriptionError("Le site de pré-inscription de l'établissement n'est pas actif.")
    if str(infos.get("nbVoeux")) not in ("1", "None", ""):
        raise PreinscriptionError("Plusieurs vœux par élève : format non relevé.")
    saisis = dossier["responsables"]
    responsables = [_responsable(r, i + 1, infos, csp, situations, villes if i == 0 else None)
                    for i, r in enumerate(saisis)]
    eleves = []
    for i, e in enumerate(dossier["eleves"]):
        etab = e.get("etablissement_actuel") or {}
        eleves.append(_eleve(e, i + 1, infos, len(saisis) == 2, etablissements.get(str(etab.get("code_commune") or ""))))
    cles = {(_norm(x["nom"]), _norm(x["prenom"]), x["dateNaissance"]) for x in eleves}
    if len(cles) != len(eleves):
        raise PreinscriptionError("Le même élève figure deux fois dans le dossier.")
    return {"responsables": responsables, "eleves": eleves, "nePasEnvoyer": ""}


def recapitulatif(inscriptions: dict[str, Any]) -> dict[str, Any]:
    """Ce qui partira, à faire relire avant tout confirm=True."""
    def resp(r: dict[str, Any]) -> dict[str, Any]:
        adresse = "(même adresse)" if r.get("memeAdresse") else \
            f"{r.get('adresse1')}, {r.get('codePostal')} {(r.get('ville') or {}).get('libelle')}, {r.get('pays')}"
        return {"identite": f"{r.get('civilite')} {r.get('nom')} {r.get('prenom')}", "adresse": adresse,
                "mobile": r.get("portable"), "email": r.get("email"), "csp": r.get("libelleCategSocioProf")}

    def eleve(e: dict[str, Any]) -> dict[str, Any]:
        voeu = e["voeuxFilieres"][0]
        return {
            "identite": f"{e.get('nom')} {e.get('prenom')} ({e.get('sexe')})",
            "naissance": f"{e.get('dateNaissance')} à {e.get('villeNaissance')} ({e.get('departementNaissance')}), {e.get('paysNaissance')}",
            "nationalite": e.get("nationalite"),
            "liens": [x for x in (e.get("libelleParente"), e.get("libelleParente2")) if x],
            "etablissement_actuel": e.get("etabScolaire"),
            "formation_actuelle": (e.get("formationActuelle") or {}).get("libelle") or "Autre formation",
            "annee_scolaire": e.get("anneeInscription"), "classe": voeu.get("libelleClasse"),
            "reponses": {q.get("libelle"): q.get("valeur") for q in e.get("infosComplementaires") or []},
            "pieces_non_deposees": [p.get("libelle") for p in e.get("piecesDossier") or []],
        }

    return {"responsables": [resp(r) for r in inscriptions["responsables"]],
            "eleves": [eleve(e) for e in inscriptions["eleves"]]}


# --------------------------------------------------------------------------- pièces
def plan_pieces(saisie: Any, eleve: dict[str, Any], ou: str) -> list[dict[str, Any]]:
    """Contrôle les pièces demandées pour un élève — `[{"piece": "<libellé>", "fichiers": [chemins]}]` —
    contre les pièces de sa classe et les fichiers locaux. Rien n'est lu ni déposé ici."""
    if saisie in (None, [], ()):
        return []
    if not isinstance(saisie, list):
        raise PreinscriptionError(f"{ou} : « pieces » attend une liste de {{\"piece\", \"fichiers\"}}.")
    connues = {_norm(p.get("libelle")): p for p in eleve.get("piecesDossier") or []}
    racines, plan, vues = racines_pieces(), [], set()
    for item in saisie:
        if not isinstance(item, dict) or set(item) - {"piece", "fichiers"}:
            raise PreinscriptionError(f"{ou} : une pièce s'écrit {{\"piece\": \"<libellé>\", \"fichiers\": [\"<chemin>\"]}}.")
        piece = connues.get(_norm(item.get("piece")))
        if piece is None:
            raise PreinscriptionError(f"{ou} : pièce {item.get('piece')!r} absente de la classe demandée "
                                      f"({' / '.join(str(p.get('libelle')) for p in connues.values()) or 'aucune pièce'}).")
        if piece.get("id") in vues:
            raise PreinscriptionError(f"{ou} : la pièce {piece.get('libelle')!r} est citée deux fois (regrouper ses fichiers).")
        vues.add(piece.get("id"))
        fichiers = item.get("fichiers")
        if not isinstance(fichiers, list) or not fichiers:
            raise PreinscriptionError(f"{ou} : aucun fichier pour la pièce {piece.get('libelle')!r}.")
        chemins = []
        for f in fichiers:
            c = Path(str(f)).expanduser().resolve()
            if not any(c == r or r in c.parents for r in racines):
                raise PreinscriptionError(f"{ou} : fichier hors des dossiers autorisés (ED_PREINS_PIECES_RACINES) : {c.name}.")
            if not c.is_file():
                raise PreinscriptionError(f"{ou} : fichier introuvable : {c.name}.")
            if c.suffix.lower() not in _TYPES_PIECE:
                raise PreinscriptionError(f"{ou} : type de fichier refusé par le formulaire : {c.name} (images, pdf, odt, doc, docx).")
            if not 0 < c.stat().st_size <= PIECE_TAILLE_MAX:
                raise PreinscriptionError(f"{ou} : fichier vide ou trop lourd : {c.name}.")
            chemins.append(c)
        if len(chemins) > 1 and any(c.suffix.lower() not in _TYPES_FUSIONNABLES for c in chemins):
            raise PreinscriptionError(f"{ou} : la pièce {piece.get('libelle')!r} a plusieurs fichiers : seuls les PDF et les images se fusionnent.")
        plan.append({"id": piece.get("id"), "libelle": piece.get("libelle"), "fichiers": chemins})
    return plan


async def deposer_pieces(client: "PreinscriptionClient", eleve: dict[str, Any], plan: list[dict[str, Any]]) -> None:
    """Dépose les fichiers puis complète l'élève comme le front : `etat` « accepte » sur la pièce,
    une entrée `piecesDossierTemporaires` par pièce (`idGenerique`, `nomGenerique`, `nom`, `unc`)."""
    for piece in plan:
        unc = None
        for fichier in piece["fichiers"]:
            unc = await client.televerser(fichier, unc)
        nom = piece["fichiers"][0].name if len(piece["fichiers"]) == 1 else f"{len(piece['fichiers'])} pages"
        for p in eleve["piecesDossier"]:
            if p.get("id") == piece["id"]:
                p["etat"] = "accepte"
        eleve["piecesDossierTemporaires"].append(
            {"idGenerique": piece["id"], "nomGenerique": piece["libelle"], "nom": nom, "unc": unc})


# -------------------------------------------------------------------------- journal


def empreinte(rne: str, eleve: dict[str, Any]) -> str:
    """Identité de l'élève réduite à une empreinte : le journal ne contient aucun nom."""
    cle = "|".join((rne, _norm(eleve.get("nom")), _norm(eleve.get("prenom")), str(eleve.get("dateNaissance"))))
    return hashlib.sha256(cle.encode()).hexdigest()


def chemin_journal() -> Path:
    return Path(os.environ.get("ED_ADMIN_PREINSCRIPTION_JOURNAL", str(SETTINGS.home_dir / "preinscriptions-envoyees.json")))


def lire_journal() -> dict[str, Any]:
    p = chemin_journal()
    if not p.exists():
        return {}
    try:
        contenu = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PreinscriptionError(f"Journal des envois illisible ({p}) : le corriger ou le renommer avant tout envoi.") from None
    return contenu if isinstance(contenu, dict) else {}


def noter_envoi(rne: str, inscriptions: dict[str, Any], repere: str) -> None:
    journal = lire_journal()
    quand = datetime.now().isoformat(timespec="seconds")
    for e in inscriptions["eleves"]:
        journal[empreinte(rne, e)] = {"envoye_le": quand, "classe": e["voeuxFilieres"][0].get("libelleClasse"),
                                      "annee_scolaire": e.get("anneeInscription"), "repere": repere}
    p = chemin_journal()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(journal, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)


# ---------------------------------------------------------------------------- outils


async def referentiel(client: PreinscriptionClient, rne: str) -> dict[str, Any]:
    rne = verifier_rne(rne)
    resume = resume_referentiel(await client.infos(rne))
    resume["rne"] = rne
    resume["categories_socio_pro"] = {str(c.get("id")): c.get("libelle") for c in await client.categories_socio_pro()}
    resume["situations_familiales"] = [s.get("situation") for s in await client.situations_familiales(rne)]
    resume["limites_de_l_envoi"] = (
        "Géré : 1 responsable ou 2 (conjoint à la même adresse), adresse en France, naissance en texte libre "
        "(département 999), nationalité française, un vœu, questions à liste de choix. Pièces : fichiers locaux déposés avec le dossier (« pieces » de l'élève). Refusé : autre adresse, "
        "régime, options, classe à pièce obligatoire.")
    return resume


async def lieux(client: PreinscriptionClient, rne: str, code_postal: str | None = None,
                departement: str | None = None, ville: str | None = None,
                code_commune: str | None = None) -> dict[str, Any]:
    rne = verifier_rne(rne)
    if code_commune:
        return {"code_commune": code_commune, "etablissements": [
            {"code": e.get("code"), "libelle": e.get("libelle"), "adresse": e.get("adresse"),
             "secteur": {"0": "public", "1": "privé"}.get(str(e.get("statut")), str(e.get("statut")))}
            for e in await client.etablissements(str(code_commune).strip())]}
    if code_postal:
        return {"code_postal": code_postal, "communes": await client.villes_code_postal(rne, str(code_postal).strip())}
    if departement:
        communes = await client.villes_departement(str(departement).strip())
        if ville:
            communes = [c for c in communes if _norm(ville) in _norm(c.get("libelle"))]
        elif len(communes) > 60:
            return {"departement": departement, "nombre": len(communes),
                    "message": "Préciser « ville » (début ou partie du nom) pour filtrer."}
        return {"departement": departement, "communes": communes[:60], "nombre": len(communes)}
    raise PreinscriptionError("Donner code_postal (commune d'un responsable), departement (+ ville) ou code_commune (établissements).")


async def envoyer_dossier(client: PreinscriptionClient, rne: str, dossier: dict[str, Any],
                          confirm: bool = False, repere: str = "", forcer_doublon: bool = False) -> dict[str, Any]:
    rne = verifier_rne(rne)
    controler_saisie(dossier)
    # Les pièces se traitent à part : le reste du dossier garde la forme relevée le 11/12/2026.
    pieces_saisies = [e.get("pieces") if isinstance(e, dict) else None for e in dossier["eleves"]]
    dossier = {**dossier, "eleves": [{k: v for k, v in e.items() if k != "pieces"} if isinstance(e, dict) else e
                                     for e in dossier["eleves"]]}
    infos = await client.infos(rne)
    premier = dossier["responsables"][0] if isinstance(dossier["responsables"][0], dict) else {}
    code_postal = str(premier.get("code_postal") or "").strip()
    villes = await client.villes_code_postal(rne, code_postal) if code_postal else []
    communes = {str((e.get("etablissement_actuel") or {}).get("code_commune") or "").strip()
                for e in dossier["eleves"] if isinstance(e, dict) and e.get("etablissement_actuel")}
    etablissements = {c: await client.etablissements(c) for c in sorted(communes) if c}
    inscriptions = construire_inscriptions(dossier, infos, await client.categories_socio_pro(),
                                           await client.situations_familiales(rne), villes, etablissements)

    journal = lire_journal()
    deja = []
    for e in inscriptions["eleves"]:
        qui = f"{e['nom']} {e['prenom']}"
        if empreinte(rne, e) in journal:
            deja.append(f"{qui} : déjà envoyé par ce connecteur le {journal[empreinte(rne, e)].get('envoye_le')}")
        elif await client.eleve_existe(rne, e):
            deja.append(f"{qui} : déjà pré-inscrit selon EcoleDirecte")
    plans = [plan_pieces(pieces_saisies[i], e, f"Élève {i + 1}") for i, e in enumerate(inscriptions["eleves"])]
    recap = recapitulatif(inscriptions)
    for fiche, plan in zip(recap["eleves"], plans):
        prevues = {p["libelle"] for p in plan}
        fiche["pieces_a_deposer"] = {p["libelle"]: [f.name for f in p["fichiers"]] for p in plan}
        fiche["pieces_non_deposees"] = [x for x in fiche["pieces_non_deposees"] if x not in prevues]
    apercu = {"rne": rne, "recapitulatif": recap, "deja_pre_inscrits": deja}

    if not confirm:
        return {**apercu, "simulation": True,
                "message": "Simulation, rien n'a été envoyé — rappeler avec confirm=True après accord explicite "
                           "de l'utilisateur sur ce récapitulatif. Un envoi ne peut pas être annulé par cet outil."}
    exiger_actif()
    if deja and not forcer_doublon:
        raise PreinscriptionError("Envoi refusé, élève(s) déjà pré-inscrit(s) : " + " ; ".join(deja)
                                  + ". (forcer_doublon=True seulement sur demande explicite.)")
    for e, plan in zip(inscriptions["eleves"], plans):
        await deposer_pieces(client, e, plan)
    await client.envoyer(rne, inscriptions)
    noter_envoi(rne, inscriptions, repere)
    return {**apercu, "simulation": False, "envoye": True,
            "message": "Dossier envoyé à l'établissement et noté au journal local des envois."}
