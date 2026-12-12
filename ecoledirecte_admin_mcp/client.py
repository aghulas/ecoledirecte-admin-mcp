"""Client HTTP vers l'API admin EcoleDirecte (v3/admin), en LECTURE SEULE.

Protocole (confirmé le 15/09/2026, voir docs/cartographie-api-admin.md §2) :
  POST https://api.ecoledirecte.com/v3/admin/<chemin>.awp?verbe=get&<query>
  headers : Content-Type: application/x-www-form-urlencoded, x-token: <token>
  corps   : data={"token": "<token>", ...paramètres...}
  réponse : {"code": 200, "token": "<nouveau token>", "host": "HTTPxxx", "data": {...}}

Garde-fous appliqués AU NIVEAU DU CLIENT (pas seulement par absence d'outil) :
  1. Par défaut, seul `verbe=get` est autorisé (check_allowed) — aucune écriture
     possible pour toutes les méthodes de lecture (session_info, classes,
     utilisateurs, stats, synchros, connecteurs, activites, etc.).
  2. Liste d'endpoints interdits même en GET, car ils renvoient des secrets
     d'authentification d'autres utilisateurs ou ouvrent une session à leur place :
       - compteOrigineED/<type>/<id>  → identifiant + mot de passe de 1re connexion
       - supervisionmobile             → identifiant + mot de passe « supervision mobile »
       - supervision                   → ouvre l'espace ED d'une famille/élève (usurpation)
       - loginsED, blockingState, logins/, loginCreation, reinitLogin → gestion des comptes
       - banques                       → coordonnées bancaires de l'établissement
       - televersement, telechargement → fichiers
  3. EXCEPTION UNIQUE ET EXPLICITE (16/09/2026) : `set_parametre()` peut écrire
     UN paramètre établissement (`POST parametres.awp?verbe=post`, même endpoint
     que le front admin lui-même — service Angular ParametresService). C'est la
     SEULE méthode d'écriture de tout le client ; elle ne passe jamais par
     check_allowed et vit dans son propre chemin de code, bien identifié.
     Refuse d'office les paramètres secrets (is_secret_param) et ceux que
     l'interface admin exclut elle-même de l'édition générique (bancaire,
     connecteurs, délais réglementaires — voir _FRONT_EXCLUDED_PARAM_MARKERS).
     Sans confirm=True, ne fait qu'un aperçu (rien n'est écrit).
  4. GESTION DES COMPTES DE CONNEXION (17/10/2026) : `compteOrigineED/<type>/<id>`
     et `blockingState/<type>/<id>` restent bloqués par check_allowed, mais sont
     atteints par des méthodes dédiées (lire / régénérer les codes de 1re
     connexion, débloquer, forcer le changement de mot de passe) via
     `_appel_compte_raw`, leur propre chemin de code. Voir la section dédiée plus
     bas et le module `codes_connexion`. Les codes ne sont jamais renvoyés en clair.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import urlencode

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .auth import AUTH_EXPIRED_CODES, AdminAuth, AuthError, encode_form_data
from .config import SETTINGS

_FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = (
    "compteorigineed",
    "supervisionmobile",
    "supervision",
    "loginsed",
    "blockingstate",
    "logins",
    "logincreation",
    "reinitlogin",
    "login",
    "banques",
    "televersement",
    "telechargement",
    "purgerent",
    "migrationpaiement",
)

_ALLOWED_TYPES_UTILISATEURS = ("familles", "eleves", "professeurs", "personnels", "entreprises")


class ForbiddenEndpointError(ToolError):
    """Levée si du code tente d'atteindre un endpoint explicitement exclu."""


class EcoleDirecteApiError(ToolError):
    """Erreur renvoyée par l'API admin."""


class ServerProgramError(EcoleDirecteApiError):
    """Code 550 : le programme a planté côté EcoleDirecte (« Une erreur est survenue
    lors de l'exécution du programme »). Vu le 09/10/2026 sur l'annuaire complet des
    familles et sur toute recherche « x » à « xxxxxxxxxx ». Réponse d'Aplim du
    13/10/2026 : blocage volontaire qui protège les fiches anonymisées (comptes
    « XXXXXXXXXX », option « Ne pas transmettre » de la rubrique « Mot de passe
    EcoleDirecte » de la fiche famille Charlemagne) ; pas d'annuaire complet possible."""


class RechercheBloqueeError(ServerProgramError):
    """Recherche composée uniquement de « x » : refusée par EcoleDirecte (code 550)
    pour protéger les fiches anonymisées — comportement voulu, pas une panne."""


# Lettres utilisées pour reconstituer un annuaire quand la liste complète plante
# (la recherche ignore accents et casse : « é » renvoie les mêmes comptes que « e »).
LETTRES_RECONSTITUTION = "abcdefghijklmnopqrstuvwxyz"


def check_allowed(path: str, verbe: str) -> None:
    if verbe.lower() != "get":
        raise ForbiddenEndpointError(
            f"Verbe '{verbe}' refusé : ce connecteur est strictement en lecture seule."
        )
    first_segment = path.strip("/").split("/", 1)[0].split("?", 1)[0].lower()
    if first_segment in _FORBIDDEN_PATH_PREFIXES:
        raise ForbiddenEndpointError(
            f"Endpoint explicitement exclu du connecteur : '{path}' "
            "(secrets d'authentification, usurpation de session ou données bancaires)."
        )


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


_SECRET_RE = re.compile(
    r"(?<![a-z])clef?(?![a-z])|(?<![a-z])cle(?=[a-z_])|certificat|secret|password|motdepasse|"
    r"mot de passe|(?<![a-z])mdp|token|apikey|api_key|iban|(?<![a-z])bic(?![a-z])|pspid"
)


def is_secret_param(libelle: str) -> bool:
    return bool(_SECRET_RE.search(_normalize(libelle)))


# Paramètres que l'écran admin "Paramétrages" exclut LUI-MÊME de l'édition
# générique (service ParametresService.listeParametres, front admin, relevé le
# 16/09/2026) — réglages bancaires, clés de connecteurs partenaires, délais
# réglementaires notes/LSU. On applique la même exclusion côté connecteur.
_FRONT_EXCLUDED_PARAM_MARKERS: tuple[str, ...] = (
    "sites/familles/comptabilite/reglementsenligne/banque",
    "sites/familles/comptabilite/reglementsenligne/environnement",
    "sites/familles/comptabilite/reglementsenligne/montantminimum",
    "sites/familles/comptabilite/reglementsenligne/notpe",
    "notes/nbrejoursdecalage",
    "moyennes/nbrejoursapresdateconseil",
    "appreciations/nbrejoursapresdateconseil",
    "sites/inscriptions/nbvoeux",
    "lsun/nbrejoursdecalage",
    "sites/familles/connecteurcater/etablissement_0/iddossieracia",
    "sites/familles/connecteuresidoc/etablissement_0/nombreportailssupplementaires",
    "sites/professeurs/connecteurpearltrees/etablissement_0/rne",
    "sites/eleves/connecteuredumalin/etablissement_0/url",
    "sites/parametrage/nombrepostit",
    "sites/parametrage/nombreagenda",
    "messagerie/apiversion",
    "ent/espacesclasses/droitsmembres",
    "sites/connecteurs/tabuleo/apikey",
    "sites/validitemdp/nbjours",
)


def is_front_excluded_param(libelle: str) -> bool:
    norm = _normalize(libelle)
    return any(marker in norm for marker in _FRONT_EXCLUDED_PARAM_MARKERS)


def redact_parametres(parametres: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for p in parametres:
        if isinstance(p, dict) and is_secret_param(str(p.get("libelle", ""))) and p.get("valeur") not in (None, ""):
            p = {**p, "valeur": "<masqué>"}
        out.append(p)
    return out


def redact_user(user: dict[str, Any], include_sensitive: bool = False) -> dict[str, Any]:
    if include_sensitive:
        return user
    return {k: v for k, v in user.items() if k not in SETTINGS.sensitive_user_fields}


def _meme_texte(relu: str | None, demande: str) -> bool:
    """Compare un texte relu (décodé) au texte demandé, aux fins de ligne près
    (le serveur peut rendre des CRLF et des espaces de fin)."""
    if relu is None:
        return False
    norm = lambda s: "\n".join(l.rstrip() for l in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    return norm(relu) == norm(demande)


class EcoleDirecteAdminClient:
    def __init__(self, auth: AdminAuth | None = None, http: httpx.AsyncClient | None = None):
        self._auth = auth or AdminAuth()
        self._http = http or httpx.AsyncClient(timeout=SETTINGS.timeout_seconds)
        # Dernier annuaire complet reconstitué lettre par lettre (voir list_utilisateurs).
        self.annuaires_reconstitues: dict[str, dict[str, Any]] = {}

    @property
    def auth(self) -> AdminAuth:
        return self._auth

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get(self, path: str, query: dict[str, Any] | None = None,
                  data: dict[str, Any] | None = None) -> Any:
        """Appel GET (verbe=get). Re-login automatique une fois si session expirée."""
        check_allowed(path, "get")
        for attempt in (1, 2):
            session = await self._auth.ensure_session(self._http)
            payload = await self._post_raw(path, query, data, session.token)
            code = payload.get("code")
            self._auth.update_token(payload.get("token"))
            if code in AUTH_EXPIRED_CODES and attempt == 1:
                self._auth.invalidate()
                continue
            if code in AUTH_EXPIRED_CODES:
                raise AuthError(f"Session refusée après re-login (code {code}).")
            if code == 403:
                raise EcoleDirecteApiError(f"GET {path} : accès refusé (403) pour ce compte admin.")
            if code != 200:
                cls = ServerProgramError if code == 550 else EcoleDirecteApiError
                raise cls(
                    f"GET {path} : code {code} — {payload.get('message') or 'pas de message'}"
                )
            return payload.get("data")
        raise AssertionError("unreachable")

    async def _post_raw(self, path: str, query: dict[str, Any] | None,
                        data: dict[str, Any] | None, token: str) -> dict[str, Any]:
        qs = "verbe=get&" + urlencode({k: v for k, v in (query or {}).items() if v is not None})
        url = f"{SETTINGS.api_base}{path.strip('/')}.awp?{qs}"
        body = encode_form_data({**(data or {}), "token": token})
        try:
            resp = await self._http.post(
                url, content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Accept": "application/json, text/plain, */*",
                         "x-token": token, "User-Agent": SETTINGS.user_agent},
            )
        except httpx.HTTPError as exc:
            raise EcoleDirecteApiError(f"GET {path} : erreur réseau {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise EcoleDirecteApiError(f"GET {path} : HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise EcoleDirecteApiError(f"GET {path} : réponse non JSON") from exc
        if not isinstance(payload, dict):
            raise EcoleDirecteApiError(f"GET {path} : enveloppe inattendue ({type(payload).__name__})")
        return payload

    # ------------------------------------------------------------------
    # Méthodes métier (schémas confirmés sur données réelles le 15/09/2026)
    # ------------------------------------------------------------------
    async def session_info(self) -> dict[str, Any]:
        session = await self._auth.ensure_session(self._http)
        user = session.user
        return {
            "codeOgec": user.get("codeOgec"),
            "type": user.get("type"),
            "etablissements": [
                {k: v for k, v in e.items() if not k.startswith("$$")}
                for e in user.get("etablissements", [])
            ],
            "parametragesRNE": user.get("parametragesRNE"),
            "isModeRestreint": user.get("isModeRestreint"),
            "parametrageMultiEtab": user.get("parametrageMultiEtab"),
        }

    async def list_classes(self) -> Any:
        """Arborescence établissement → niveaux → classes {id, code, libelle, idGroupe}."""
        return await self.get("classes")

    async def list_utilisateurs(self, type_utilisateurs: str, filtre: str = "") -> list[dict[str, Any]]:
        """Annuaire des comptes EcoleDirecte d'un type donné.

        familles : {id, civilite, nom, prenom, type (responsable|conjoint), profil,
                    otp, dejaConnecte, dateModifMdp, nbJourDerniereModifMdp,
                    enfants[{nom, prenom, idClasse, libelleClasse}], badge, photo}
        eleves   : mêmes champs + idClasse, libelleClasse (sans enfants)
        professeurs / personnels : sans enfants ni classe.
        Pour familles/eleves/entreprises, le front exige ≥ 2 caractères de filtre.
        """
        if type_utilisateurs not in _ALLOWED_TYPES_UTILISATEURS:
            raise ToolError(f"type_utilisateurs doit être parmi {_ALLOWED_TYPES_UTILISATEURS}")
        if filtre == "" and type_utilisateurs in ("familles", "eleves", "entreprises"):
            try:
                users = await self._list_utilisateurs_once(type_utilisateurs, "")
            except ServerProgramError:
                return await self._reconstituer_annuaire(type_utilisateurs)
            self.annuaires_reconstitues.pop(type_utilisateurs, None)
            return users
        try:
            return await self._list_utilisateurs_once(type_utilisateurs, filtre)
        except ServerProgramError as exc:
            f = filtre.strip().lower()
            if f and set(f) <= {"x"}:
                raise RechercheBloqueeError(
                    f"Recherche « {filtre} » refusée par EcoleDirecte (code 550) : blocage "
                    "volontaire qui protège les fiches anonymisées (comptes « XXXXXXXXXX », "
                    "option « Ne pas transmettre » dans Charlemagne — réponse d'Aplim du "
                    "13/10/2026). Ce n'est pas une panne ; chercher par nom de famille."
                ) from exc
            raise

    async def _reconstituer_annuaire(self, type_utilisateurs: str) -> list[dict[str, Any]]:
        """Contournement (09/10/2026) : la liste complète est refusée (code 550, blocage
        voulu par EcoleDirecte pour les fiches anonymisées), d'où l'union des recherches lettre par lettre, sans
        doublon. Les recherches qui plantent elles aussi sont ignorées et signalées :
        le compte en cause n'y figure pas, tous les autres comptes contenant au moins
        une autre lettre sont retrouvés."""
        par_id: dict[Any, dict[str, Any]] = {}
        en_erreur: list[str] = []
        for lettre in LETTRES_RECONSTITUTION:
            try:
                lot = await self._list_utilisateurs_once(type_utilisateurs, lettre)
            except ServerProgramError:
                en_erreur.append(lettre)
                continue
            for u in lot:
                par_id.setdefault(u.get("id"), u)
        users = list(par_id.values())
        self.annuaires_reconstitues[type_utilisateurs] = {
            "comptes": len(users),
            "lettres_en_erreur": en_erreur,
            "note": ("Annuaire complet refusé par EcoleDirecte (code 550) : reconstitué par "
                     "recherches lettre par lettre. Les comptes dont le nom ne contient que les "
                     f"lettres {', '.join(en_erreur) or '—'} manquent : ce sont les fiches "
                     "anonymisées (« XXXXXXXXXX », option « Ne pas transmettre » dans "
                     "Charlemagne), bloquées volontairement par EcoleDirecte — normal, à ne "
                     "pas supprimer (Aplim, 13/10/2026)."),
        }
        return users

    async def _list_utilisateurs_once(self, type_utilisateurs: str, filtre: str) -> list[dict[str, Any]]:
        data = await self.get(f"utilisateurs/{type_utilisateurs}", {"filterSearch": filtre})
        if not isinstance(data, dict) or not isinstance(data.get("utilisateurs"), list):
            raise EcoleDirecteApiError(
                f"utilisateurs/{type_utilisateurs} : format inattendu — refus de renvoyer "
                "un résultat potentiellement non redacté."
            )
        return data["utilisateurs"]

    async def get_parametres(self, libelles: list[str]) -> list[dict[str, Any]]:
        """Valeurs de paramètres établissement par libellé exact (ex.
        'Sites/Familles/Notes/Etablissement_0/Notes/Actif'). Valeurs secrètes masquées."""
        data = await self.get("parametres", data={"parametres": [{"libelle": l} for l in libelles]})
        params = (data or {}).get("parametres", []) if isinstance(data, dict) else []
        return redact_parametres(params)

    async def stats(self, site: str = "ecoledirecte") -> Any:
        """Statistiques de connexion par profil, mois, jour (écran Statistiques)."""
        return await self.get(f"stats/{site}")

    async def synchros(self) -> Any:
        """État des derniers transferts Charlemagne → EcoleDirecte par module."""
        session = await self._auth.ensure_session(self._http)
        if not session.code_ogec:
            raise EcoleDirecteApiError("codeOgec inconnu dans la session.")
        return await self.get(f"synchrosED/{session.code_ogec}")

    async def list_connecteurs(self) -> Any:
        return await self.get("connecteurs")

    async def list_activites(self, type_user: str = "familles") -> Any:
        """Activités de suivi (cantine, étude…) paramétrées pour un type d'utilisateur."""
        return await self.get(f"activites/{type_user}")

    async def list_portes_monnaie(self, type_user: str = "commun") -> Any:
        return await self.get(f"portesMonnaie/{type_user}")

    async def list_types_sanction(self) -> Any:
        return await self.get("carnetCorrespondance/typesSanction")

    async def list_categories_suivi(self) -> Any:
        return await self.get("carnetCorrespondance/categoriesSuivi")

    async def list_cahier_textes_tags(self) -> Any:
        return await self.get("cahierDeTexte/tags")

    async def list_salles(self) -> Any:
        return await self.get("salles")

    async def list_lsu_competences_numeriques(self) -> Any:
        return await self.get("LSU/CompNumeriques/classes")

    # ------------------------------------------------------------------
    # ÉCRITURE — exception unique et explicite au reste du client (cf. docstring
    # de module). Ne passe jamais par check_allowed().
    # ------------------------------------------------------------------
    async def set_parametre(self, libelle: str, valeur: str, confirm: bool = False) -> dict[str, Any]:
        """Modifie UN paramètre établissement (POST verbe=post sur `parametres`,
        même endpoint que le front admin — ParametresService.saveParams).

        Sans confirm=True : n'écrit RIEN, renvoie juste un aperçu (valeur actuelle
        vs proposée) pour relecture avant d'écrire pour de vrai. Avec confirm=True :
        écrit, puis relit immédiatement le paramètre pour confirmer l'application.

        Refuse d'office (ForbiddenEndpointError, avant tout appel réseau d'écriture)
        les paramètres ressemblant à un secret (is_secret_param) ou faisant partie
        de la liste que l'interface admin elle-même exclut de l'édition générique
        (is_front_excluded_param : bancaire, connecteurs, délais réglementaires)."""
        if is_secret_param(libelle):
            raise ForbiddenEndpointError(
                f"'{libelle}' ressemble à un paramètre secret (clé, mot de passe, "
                "IBAN…) — écriture refusée par ce connecteur."
            )
        if is_front_excluded_param(libelle):
            raise ForbiddenEndpointError(
                f"'{libelle}' fait partie des paramètres que l'interface admin "
                "elle-même exclut de l'édition générique (bancaire, connecteurs, "
                "délais réglementaires…) — écriture refusée par ce connecteur."
            )
        from . import parametres_catalogue as catalogue  # import tardif (évite un cycle)

        fiche = catalogue.entree(libelle)
        if fiche is None:
            # L'API accepte n'importe quel libellé et renvoie « 0 » pour un libellé
            # inexistant : écrire sur une faute de frappe créerait un réglage
            # fantôme sans rien changer au vrai. Refus avant tout appel réseau.
            proposes = ", ".join(catalogue.suggestions(libelle)) or "aucun"
            raise ForbiddenEndpointError(
                f"'{libelle}' est absent du catalogue des paramètres de l'admin — "
                f"écriture refusée. Libellés proches : {proposes}."
            )
        base64_ = bool(fiche.get("base64"))
        current = await self.get_parametres([libelle])
        if not current:
            raise EcoleDirecteApiError(f"Paramètre '{libelle}' introuvable.")
        entry = dict(current[0])
        valeur_actuelle = entry.get("valeur")
        valeur_envoyee = catalogue.encoder_base64(valeur) if base64_ else valeur
        lisible = catalogue.decoder_base64 if base64_ else (lambda v: v)
        if not confirm:
            return {
                "libelle": libelle,
                "intitule": fiche["intitule"],
                "valeur_actuelle": lisible(valeur_actuelle) if valeur_actuelle else valeur_actuelle,
                "valeur_proposee": valeur,
                **({"stockage": "base64 (encodé automatiquement)"} if base64_ else {}),
                "ecriture_effectuee": False,
                "message": "Aperçu seulement, rien n'a été écrit — rappelle avec confirm=True pour appliquer.",
            }
        entry["valeur"] = valeur_envoyee
        if base64_:
            # Le front admin envoie `{libelle, encoded: true, valeur: <base64>}` (dicoParams
            # + filtre base64encode). Renvoyer l'entrée lue telle quelle (`encoded: false`)
            # fait encoder la valeur une seconde fois par le serveur : le site qui la lit
            # affiche alors du base64 (incident du 12/12/2026, en-tête des pré-inscriptions).
            entry["encoded"] = True
        session = await self._auth.ensure_session(self._http)
        payload = await self._post_write_raw("parametres", {"parametres": [entry]}, session.token)
        code = payload.get("code")
        self._auth.update_token(payload.get("token"))
        if code != 200:
            raise EcoleDirecteApiError(
                f"Écriture de '{libelle}' refusée : code {code} — {payload.get('message') or 'sans message'}"
            )
        relu = await self.get_parametres([libelle])
        valeur_apres = relu[0].get("valeur") if relu else None
        return {
            "libelle": libelle,
            "valeur_avant": lisible(valeur_actuelle) if valeur_actuelle else valeur_actuelle,
            "valeur_demandee": valeur,
            "valeur_apres": lisible(valeur_apres) if valeur_apres else valeur_apres,
            "ecriture_effectuee": True,
            "coherent": (_meme_texte(lisible(valeur_apres) if valeur_apres else valeur_apres, valeur)
                         if base64_ else valeur_apres == valeur_envoyee),
        }

    async def ecrire_activation_connecteur(self, valeurs: dict[str, str]) -> dict[str, Any]:
        """Écrit les paramètres d'activation d'une application partenaire
        (« Mes Applis ») en UN POST `parametres`, comme le front admin
        (ConnecteurDetailDirectiveCtrl.saveParams), puis relit.

        Seconde exception d'écriture, volontairement étroite : chaque libellé doit
        désigner une appli partenaire (« Sites/Connecteur/… » ou, format spécifique,
        « Sites/<Public>/Connecteur<Nom>/… ») et finir par « /Actif » (valeur 0/1)
        ou « /RNE » (RNE de l'établissement, pour un connecteur CAS) ; jamais de clé
        d'API, de secret ni de paramètre complémentaire. Les libellés sont calculés
        par connecteurs.plan_activation à partir des formats de clés fournis par
        l'API elle-même (pas de saisie libre)."""
        if not valeurs:
            raise ForbiddenEndpointError("Aucun paramètre à écrire.")
        for libelle, valeur in valeurs.items():
            norm = _normalize(libelle)
            # « Sites/Connecteur/<code>/… » (format générique) ou, pour les applis à
            # format spécifique, « Sites/<Public>/Connecteur<Nom>/Etablissement_<n>/… ».
            ok = re.match(r"sites/(connecteurs?/|[a-z]+/connecteur[^/]+/)", norm) is not None and (
                (norm.endswith("/actif") and valeur in ("0", "1"))
                or (norm.endswith("/rne") and re.fullmatch(r"[0-9]{7}[A-Za-z]", str(valeur)))
            )
            if not ok or is_secret_param(libelle):
                raise ForbiddenEndpointError(
                    f"'{libelle}' = {valeur!r} n'est pas un paramètre d'activation d'application "
                    "partenaire autorisé — écriture refusée."
                )
        actuels = {e.get("libelle"): dict(e) for e in await self.get_parametres(list(valeurs))}
        entrees = []
        for libelle, valeur in valeurs.items():
            e = actuels.get(libelle) or {"libelle": libelle, "encoded": False}
            e["valeur"] = valeur
            entrees.append(e)
        session = await self._auth.ensure_session(self._http)
        payload = await self._post_write_raw("parametres", {"parametres": entrees}, session.token)
        code = payload.get("code")
        self._auth.update_token(payload.get("token"))
        if code != 200:
            raise EcoleDirecteApiError(
                f"Écriture refusée : code {code} — {payload.get('message') or 'sans message'}"
            )
        relus = {e.get("libelle"): e.get("valeur") for e in await self.get_parametres(list(valeurs))}
        return {"valeurs_apres": relus,
                "coherent": all(str(relus.get(k)) == str(v) for k, v in valeurs.items())}

    async def _post_write_raw(self, path: str, data: dict[str, Any], token: str) -> dict[str, Any]:
        """Variante ÉCRITURE de _post_raw (verbe=post) — utilisée UNIQUEMENT par
        set_parametre. Ne passe jamais par check_allowed (qui bloque tout non-GET
        par conception) : c'est le point d'entrée volontaire et unique d'écriture
        de tout le client."""
        url = f"{SETTINGS.api_base}{path.strip('/')}.awp?verbe=post"
        body = encode_form_data({**(data or {}), "token": token})
        try:
            resp = await self._http.post(
                url, content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Accept": "application/json, text/plain, */*",
                         "x-token": token, "User-Agent": SETTINGS.user_agent},
            )
        except httpx.HTTPError as exc:
            raise EcoleDirecteApiError(f"POST {path} : erreur réseau {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise EcoleDirecteApiError(f"POST {path} : HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise EcoleDirecteApiError(f"POST {path} : réponse non JSON") from exc
        if not isinstance(payload, dict):
            raise EcoleDirecteApiError(f"POST {path} : enveloppe inattendue")
        return payload

    # ------------------------------------------------------------------
    # GESTION DES COMPTES DE CONNEXION — seconde famille d'exceptions explicites
    # (17/10/2026). Les endpoints `compteOrigineED/<type>/<id>` et
    # `blockingState/<type>/<id>` restent INTERDITS par la route générique
    # (check_allowed, _FORBIDDEN_PATH_PREFIXES) : ces méthodes dédiées sont le
    # SEUL accès autorisé, calqué sur la console admin (service
    # IdentifiantsUtilisateursService), pour répondre aux familles qui
    # n'arrivent pas à activer leur espace. Aucune ne journalise de secret ;
    # c'est la couche appelante (codes_connexion.py) qui écrit les codes dans un
    # fichier local et ne les renvoie jamais en clair.
    # Verbes : get (lire), delete (régénérer / débloquer), put (forcer le
    # changement de mot de passe), conformément à l'intercepteur du front admin.
    # ------------------------------------------------------------------
    _TYPES_COURTS: tuple[str, ...] = ("E", "1", "2", "A", "P")

    def _verifier_type_court(self, type_court: str) -> str:
        if type_court not in self._TYPES_COURTS:
            raise ToolError(
                f"type court invalide : {type_court!r} — attendu parmi "
                f"{self._TYPES_COURTS} (E=élève, 1=responsable, 2=conjoint, "
                "A=personnel, P=professeur)."
            )
        return type_court

    async def _appel_compte_raw(self, path: str, verbe: str, token: str) -> dict[str, Any]:
        """Appel brut `verbe=<get|put|delete>` réservé à la gestion des comptes de
        connexion. Ne passe JAMAIS par check_allowed : point d'entrée volontaire et
        unique pour compteOrigineED / blockingState (cf. docstring de module)."""
        url = f"{SETTINGS.api_base}{path.strip('/')}.awp?verbe={verbe}"
        body = encode_form_data({"token": token})
        try:
            resp = await self._http.post(
                url, content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Accept": "application/json, text/plain, */*",
                         "x-token": token, "User-Agent": SETTINGS.user_agent},
            )
        except httpx.HTTPError as exc:
            raise EcoleDirecteApiError(f"{verbe} {path} : erreur réseau {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise EcoleDirecteApiError(f"{verbe} {path} : HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise EcoleDirecteApiError(f"{verbe} {path} : réponse non JSON") from exc
        if not isinstance(payload, dict):
            raise EcoleDirecteApiError(f"{verbe} {path} : enveloppe inattendue")
        return payload

    async def _compte_appel(self, path: str, verbe: str) -> Any:
        """Enveloppe avec re-login unique (comme get()) autour de _appel_compte_raw."""
        for attempt in (1, 2):
            session = await self._auth.ensure_session(self._http)
            payload = await self._appel_compte_raw(path, verbe, session.token)
            code = payload.get("code")
            self._auth.update_token(payload.get("token"))
            if code in AUTH_EXPIRED_CODES and attempt == 1:
                self._auth.invalidate()
                continue
            if code in AUTH_EXPIRED_CODES:
                raise AuthError(f"Session refusée après re-login (code {code}).")
            if code == 403:
                raise EcoleDirecteApiError(f"{verbe} {path} : accès refusé (403) pour ce compte admin.")
            if code != 200:
                raise EcoleDirecteApiError(
                    f"{verbe} {path} : code {code} — {payload.get('message') or 'pas de message'}"
                )
            return payload.get("data")
        raise AssertionError("unreachable")

    async def lire_codes_connexion(self, type_court: str, id_user: int) -> dict[str, Any]:
        """Lit (sans rien modifier) l'identifiant et le mot de passe de PREMIÈRE
        CONNEXION d'un compte (GET compteOrigineED). Utile pour un compte jamais
        activé. Renvoie le dict brut de l'API ({edNomUtilisateurOrigine,
        edMotDePasseOrigine, at}) — la couche appelante NE doit jamais le renvoyer
        tel quel à l'utilisateur, seulement l'écrire dans un fichier local."""
        self._verifier_type_court(type_court)
        return await self._compte_appel(f"compteOrigineED/{type_court}/{int(id_user)}", "get")

    async def regenerer_codes_connexion(self, type_court: str, id_user: int) -> dict[str, Any]:
        """Régénère les codes de première connexion (DELETE compteOrigineED =
        reaffecteCompteOrigineED du front), PUIS les relit. ATTENTION : réinitialise
        l'identifiant ET le mot de passe sur EcoleDirecte et SUPPRIME les
        associations de comptes de l'utilisateur. Renvoie le dict brut des nouveaux
        codes (à écrire en fichier local, jamais renvoyé en clair)."""
        self._verifier_type_court(type_court)
        chemin = f"compteOrigineED/{type_court}/{int(id_user)}"
        await self._compte_appel(chemin, "delete")
        return await self._compte_appel(chemin, "get")

    async def etat_blocage_compte(self, type_court: str, id_user: int) -> dict[str, Any]:
        """Indique si le compte est bloqué (GET blockingState → {isBloque: bool})."""
        self._verifier_type_court(type_court)
        data = await self._compte_appel(f"blockingState/{type_court}/{int(id_user)}", "get")
        return data if isinstance(data, dict) else {"isBloque": None, "brut": data}

    async def debloquer_compte(self, type_court: str, id_user: int) -> Any:
        """Débloque un compte verrouillé après trop d'essais (DELETE blockingState).
        N'expose aucun identifiant."""
        self._verifier_type_court(type_court)
        return await self._compte_appel(f"blockingState/{type_court}/{int(id_user)}", "delete")

    async def demander_changement_mdp(self, type_court: str, id_user: int) -> Any:
        """Force l'utilisateur à changer son mot de passe à sa prochaine connexion
        (PUT compteOrigineED = forceUpdateMdpLogin). N'expose aucun identifiant et
        ne casse pas les associations."""
        self._verifier_type_court(type_court)
        return await self._compte_appel(f"compteOrigineED/{type_court}/{int(id_user)}", "put")
