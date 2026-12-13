"""Pré-inscriptions : construction du dossier (forme relevée sur le front le
11/12/2026), refus de ce qui n'a pas été relevé, simulation, garde-fous d'envoi et
journal sans nom. Données synthétiques, réseau mocké (respx)."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from ecoledirecte_admin_mcp import preinscription as m

from ._helpers import decode_body

RNE = "0000000A"
RACINE = "https://api.ecoledirecte.com/"
QUESTION = {"id": 1, "libelle": "Déjà un enfant à l'école ?", "type": "Texte", "source": "preins", "texteAide": "",
            "obligatoire": True, "valeurs": [{"id": 2, "libelle": "", "valeur": "non"}, {"id": 1, "libelle": "", "valeur": "oui"}]}
PIECE = {"id": 19, "libelle": "Livret de famille", "obligatoire": False, "texteAide": "Toutes les pages.", "urlModele": ""}


def filiere(id_, libelle, **plus):
    return {"id": id_, "idEtab": 1, "libelle": libelle, "isChoixOptionsActif": False, "isTelEleveObligatoire": False,
            "isEmailEleveObligatoire": False, "regimesActifs": [1], "piecesDossier": [], "optionsInternes": [],
            "infosComplementaires": [], **plus}


INFOS = {
    "siteActif": True, "nbVoeux": "1", "anneesScolaires": ["2026/2027", "2027/2028"],
    "civilites": [{"code": "M.", "libelle": "Monsieur"}, {"code": "Mme", "libelle": "Madame"}],
    "choixSexeEleves": [{"code": "M", "libelle": "Garçon"}, {"code": "F", "libelle": "Fille"}],
    "liensParente": [{"code": "AU", "libelle": "Autre"}, {"code": "MS", "libelle": "Mère"}, {"code": "PS", "libelle": "Père"}],
    "filieres": [filiere(1, "05-CP"), filiere(3, "06-CE1", piecesDossier=[PIECE], infosComplementaires=[QUESTION])],
    "formations": [{"code": "CE1", "codeMefInterne": "", "idFiliere": 3, "libelle": "Cycle 2 - CE1", "specialite": "",
                    "codeMatiereInterne": "O", "premierDegre": True, "idEtab": 1}],
    "formationsAnneesPrecedentes": [{"id": 42, "code": "GS", "libelle": "Cycle 1 - GRANDE SECTION"},
                                    {"id": 41, "code": "CP", "libelle": "Cycle 2 - COURS PREPARATOIRE"}],
    "champsObligatoires": {"regime": False, "csp": True}, "champsAAficher": {"particule": False},
}
CSP = [{"id": "31", "libelle": "PROFESSION LIBERALE"}, {"id": "99", "libelle": "NON RENSEIGNEE (INCONNUE OU SANS OBJET)"}]
SITUATIONS = [{"id": 1, "situation": "Marié"}]
VILLES = [{"codeInsee": "00001", "libelle": "VILLE TEST", "libelleAcheminement": "VILLE TEST"},
          {"codeInsee": "00002", "libelle": "AUTRE VILLE", "libelleAcheminement": "AUTRE VILLE"}]
ETABS = {"00001": [{"code": "0000001B", "libelle": "ECOLE MATERNELLE TEST", "statut": "0", "adresse": "1 rue", "codeCommune": "00001"}]}


def dossier(**eleve_plus):
    return {
        "responsables": [
            {"civilite": "Mme", "nom": "DURAND", "prenom": "Alice", "adresse": "À compléter", "code_postal": "00100",
             "ville": "Ville Test", "mobile": "0600000000", "email": "alice@example.org", "csp": "99"},
            {"civilite": "M.", "nom": "DURAND", "prenom": "Bob", "email": "alice@example.org", "csp": "99"},
        ],
        "eleves": [{"nom": "DURAND", "prenom": "Zoé", "sexe": "F", "date_naissance": "31/01/2021",
                    "ville_naissance": "À compléter", "lien_responsable1": "MS", "lien_responsable2": "PS",
                    "etablissement_actuel": {"code_commune": "00001", "code": "0000001b"},
                    "formation_actuelle": "GS", "annee_scolaire": "2027/2028", "classe": "05-CP", **eleve_plus}],
    }


def construire(d=None):
    return m.construire_inscriptions(d or dossier(), INFOS, CSP, SITUATIONS, VILLES, ETABS)


def test_dossier_comme_le_front_classe_sans_question():
    ins = construire()
    r1, r2 = ins["responsables"]
    assert r1 == {
        "idFamille": "01", "civilite": "Mme", "particule": "", "nom": "DURAND", "prenom": "Alice", "nomJeuneFille": "",
        "memeAdresse": False, "adresse1": "À compléter", "adresse2": "", "adresse3": "", "codePostal": "00100",
        "ville": {"codeInsee": "00001", "libelle": "VILLE TEST", "libelleAcheminement": "VILLE TEST"},
        "villeSaisieLibre": "", "codeCommune": "00001", "pays": "FRANCE", "codePays": "100", "tel": "",
        "portable": "0600000000", "email": "alice@example.org", "emailConfirmation": "alice@example.org",
        "profession": "", "societe": "", "telPro": "", "situationFamiliale": "", "categSocioProf": "99",
        "libelleCategSocioProf": "NON RENSEIGNEE (INCONNUE OU SANS OBJET)"}
    assert r2["idFamille"] == "02" and r2["memeAdresse"] is True and r2["civilite"] == "M."
    assert (r2["adresse1"], r2["codePostal"], r2["codeCommune"], r2["codePays"], r2["pays"]) == ("", "", "", "", "")
    assert r2["ville"] == {"codeInsee": "", "libelle": "", "libelleAcheminement": ""}
    e = ins["eleves"][0]
    assert (e["dateNaissance"], e["dateJourEleve"], e["dateMoisEleve"], e["dateAnneeEleve"]) == ("31/01/2021", "31", "1", "2021")
    assert (e["villeNaissance"], e["codeCommuneNaissance"], e["departementNaissance"]) == ("À compléter", "999", "ETRANGER")
    assert (e["paysNaissance"], e["codePaysNaissance"], e["nationalite"], e["codeNationalite"]) == ("FRANCE", "100", "Française", "100")
    assert (e["codeParente"], e["libelleParente"], e["codeParente2"], e["libelleParente2"]) == ("MS", "Mère", "PS", "Père")
    assert (e["etabScolaire"], e["codeEtab"], e["aucunEtabPrecedent"]) == ("ECOLE MATERNELLE TEST", "0000001B", False)
    assert e["formationActuelle"] == {"id": 42, "libelle": "Cycle 1 - GRANDE SECTION", "code": "GS"}
    voeu = e["voeuxFilieres"][0]
    assert (voeu["classeSouhaitee"], voeu["libelleClasse"], voeu["formationsFiltred"]) == ("1", "05-CP", [])
    assert voeu["formationClasse"]["idFiliere"] == 0 and voeu["formationClasse"]["code"] == ""
    assert e["piecesDossier"] == [] and e["infosComplementaires"] == [] and e["piecesDossierTemporaires"] == []
    assert ins["nePasEnvoyer"] == "" and "_" in e["id"]


def test_classe_avec_question_pieces_et_formation_et_eleve_non_scolarise():
    d = dossier(classe="06-CE1", formation_actuelle="autre", etablissement_actuel=None, reponses={"1": "NON"})
    e = construire(d)["eleves"][0]
    assert (e["etabScolaire"], e["codeEtab"], e["aucunEtabPrecedent"]) == ("Aucun", "", True)
    assert e["formationActuelle"] == {"id": 0, "libelle": ""}
    voeu = e["voeuxFilieres"][0]
    assert voeu["classeSouhaitee"] == "3" and voeu["formationClasse"] == voeu["formationsFiltred"][0]
    assert voeu["formationClasse"] == {"code": "CE1", "libelle": "Cycle 2 - CE1", "idFiliere": 3, "codeMatiereInterne": "O",
                                       "codeMefInterne": "", "premierDegre": True, "specialite": ""}
    q = e["infosComplementaires"][0]
    assert (q["valeur"], q["valeurSelected"], q["idFiliere"], q["obligatoire"]) == ("non", "non", 3, True)
    assert [v["valeur"] for v in q["valeurs"]] == ["Veuillez sélectionner une option", "non", "oui"]
    assert e["piecesDossier"] == [{"libelle": "Livret de famille", "id": 19, "idFiliere": 3, "obligatoire": False,
                                   "texteAide": "Toutes les pages.", "etat": "", "urlModele": ""}]


def test_un_seul_responsable():
    d = dossier()
    d["responsables"].pop()
    del d["eleves"][0]["lien_responsable2"]
    ins = construire(d)
    assert len(ins["responsables"]) == 1 and ins["eleves"][0]["codeParente2"] == ""


@pytest.mark.parametrize("modif, attendu", [
    (lambda d: d["eleves"][0].update(classe="06-CE1"), "réponse obligatoire"),
    (lambda d: d["eleves"][0].update(classe="06-CE1", reponses={"1": "peut-être"}), "refusée"),
    (lambda d: d["eleves"][0].update(reponses={"9": "non"}), "questions absentes"),
    (lambda d: d["eleves"][0].update(classe="12-6e"), "inconnu"),
    (lambda d: d["eleves"][0].update(annee_scolaire="2030/2031"), "non proposée"),
    (lambda d: d["eleves"][0].update(date_naissance="2021-01-31"), "JJ/MM/AAAA"),
    (lambda d: d["eleves"][0].update(date_naissance="31/01/2999"), "futur"),
    (lambda d: d["eleves"][0].update(nationalite="Belge"), "nationalité"),
    (lambda d: d["eleves"][0].update(commune_naissance_insee="77186"), "commune de naissance"),
    (lambda d: d["eleves"][0].update(regime="D"), "régime"),
    (lambda d: d["eleves"][0].update(ville_naissance=""), "ville_naissance"),
    (lambda d: d["eleves"][0].update(etablissement_actuel={"code_commune": "00001", "code": "9999999Z"}), "introuvable"),
    (lambda d: d["eleves"][0].pop("lien_responsable2"), "lien_responsable2"),
    (lambda d: d["responsables"][0].update(ville="Ailleurs"), "Communes proposées"),
    (lambda d: d["responsables"][0].update(email="pas-un-mail"), "e-mail"),
    (lambda d: d["responsables"][0].update(csp=""), "csp"),
    (lambda d: d["responsables"][0].update(csp="12"), "inconnue"),
    (lambda d: d["responsables"][0].update(mobile=""), "mobile"),
    (lambda d: d["responsables"][0].update(pays="BELGIQUE"), "France"),
    (lambda d: d["responsables"][1].update(adresse="2 rue", code_postal="00100", ville="Ville Test"), "autre adresse"),
    (lambda d: d["responsables"].append(dict(d["responsables"][1])), "Un ou deux responsables"),
    (lambda d: d["eleves"].append(dict(d["eleves"][0])), "deux fois"),
    (lambda d: d.update(divers=1), "inconnue"),
])
def test_refus(modif, attendu):
    d = dossier()
    modif(d)
    with pytest.raises(m.PreinscriptionError, match=attendu):
        construire(d)


def test_classes_non_gerees_et_site_inactif():
    obligatoire = filiere(5, "X", piecesDossier=[{**PIECE, "obligatoire": True}])
    assert "pièce obligatoire" in m._motif_refus_filiere(obligatoire, [])
    assert "options" in m._motif_refus_filiere(filiere(5, "X", isChoixOptionsActif=True), [])
    assert "type" in m._motif_refus_filiere(filiere(5, "X", infosComplementaires=[{**QUESTION, "type": "Date"}]), [])
    assert "plusieurs formations" in m._motif_refus_filiere(filiere(5, "X"), [{"idFiliere": 5}, {"idFiliere": 5}])
    with pytest.raises(m.PreinscriptionError, match="pas actif"):
        m.construire_inscriptions(dossier(), {**INFOS, "siteActif": False}, CSP, SITUATIONS, VILLES, ETABS)
    with pytest.raises(m.PreinscriptionError, match="régime"):
        m.construire_inscriptions(dossier(), {**INFOS, "champsObligatoires": {"regime": True}}, CSP, SITUATIONS, VILLES, ETABS)
    resume = m.resume_referentiel(INFOS)
    assert [c["envoi_possible"] for c in resume["classes"]] == [True, True]
    assert resume["classes"][1]["questions"][0]["reponses"] == ["non", "oui"] and "AUTRE" in resume["formations_actuelles"]


def test_chemins_fermes_et_rne():
    assert {v for v in m._CHEMINS.values()} == {"get", "post"}
    assert [c for c, v in m._CHEMINS.items() if v == "post"] == ["v3/preinscription/envoiDossier", "v3/televersement"]
    with pytest.raises(m.PreinscriptionError, match="RNE invalide"):
        m.verifier_rne("abc")


def _ok(data=None):
    corps = {"code": 200, "token": "", "host": "HTTP1"}
    if data is not None:
        corps["data"] = data
    return httpx.Response(200, json=corps)


def _mock(existe=False):
    routes = {
        "infos": respx.post(f"{RACINE}v3/preinscription/infoscommunes.awp").mock(return_value=_ok(INFOS)),
        "villes": respx.post(f"{RACINE}v3/villes.awp").mock(return_value=_ok({"villes": VILLES})),
        "etabs": respx.post(f"{RACINE}v3/preinscription/etablissements.awp").mock(return_value=_ok({"etablissements": ETABS["00001"]})),
        "csp": respx.post(f"{RACINE}v3/codesSocioP.awp").mock(return_value=_ok(CSP)),
        "situations": respx.post(f"{RACINE}v3/situationsFamiliale.awp").mock(return_value=_ok(SITUATIONS)),
        "existe": respx.post(f"{RACINE}v3/preinscription/eleveExiste.awp").mock(return_value=_ok({"existe": existe})),
        "envoi": respx.post(f"{RACINE}v3/preinscription/envoiDossier.awp").mock(return_value=_ok()),
    }
    return routes


@pytest.fixture
def journal(tmp_path, monkeypatch):
    chemin = tmp_path / "journal.json"
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_JOURNAL", str(chemin))
    monkeypatch.delenv("ED_ADMIN_PREINSCRIPTION_ACTIF", raising=False)
    return chemin


@respx.mock
async def test_simulation_n_envoie_rien(journal):
    routes = _mock()
    r = await m.envoyer_dossier(m.PreinscriptionClient(), RNE, dossier())
    assert r["simulation"] is True and r["deja_pre_inscrits"] == []
    assert r["recapitulatif"]["eleves"][0]["classe"] == "05-CP"
    assert r["recapitulatif"]["responsables"][1]["adresse"] == "(même adresse)"
    assert not routes["envoi"].called and not journal.exists()
    req = routes["villes"].calls[0].request
    assert req.url.params["verbe"] == "get" and req.url.params["codePostal"] == "00100" and req.url.params["v"] == m.VERSION_FRONT
    assert decode_body(routes["infos"].calls[0].request) == {"codeOgec": RNE, "codeEtab": ""}
    assert decode_body(routes["existe"].calls[0].request)["eleve"]["voeuxFilieres"][0]["libelleClasse"] == "05-CP"


@respx.mock
async def test_confirm_sans_activation_refuse(journal):
    routes = _mock()
    with pytest.raises(m.PreinscriptionError, match="ED_ADMIN_PREINSCRIPTION_ACTIF"):
        await m.envoyer_dossier(m.PreinscriptionClient(), RNE, dossier(), confirm=True)
    assert not routes["envoi"].called


@respx.mock
async def test_envoi_puis_refus_du_doublon_par_le_journal(journal, monkeypatch):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    routes = _mock()
    client = m.PreinscriptionClient()
    r = await m.envoyer_dossier(client, RNE, dossier(), confirm=True, repere="site 1")
    assert r["envoye"] is True and routes["envoi"].call_count == 1
    req = routes["envoi"].calls[0].request
    corps = decode_body(req)
    assert req.url.params["verbe"] == "post" and corps["codeOgec"] == RNE
    assert set(corps["inscriptions"]) == {"responsables", "eleves", "nePasEnvoyer"}
    contenu = journal.read_text(encoding="utf-8")
    assert "DURAND" not in contenu and "Zoé" not in contenu and "example.org" not in contenu
    entree = next(iter(json.loads(contenu).values()))
    assert entree["classe"] == "05-CP" and entree["repere"] == "site 1"
    assert oct(journal.stat().st_mode & 0o777) == "0o600"

    with pytest.raises(m.PreinscriptionError, match="déjà envoyé par ce connecteur"):
        await m.envoyer_dossier(client, RNE, dossier(), confirm=True)
    assert routes["envoi"].call_count == 1
    simulation = await m.envoyer_dossier(client, RNE, dossier())
    assert simulation["deja_pre_inscrits"] and simulation["simulation"] is True


@respx.mock
async def test_refus_si_ecoledirecte_connait_deja_l_eleve(journal, monkeypatch):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    routes = _mock(existe=True)
    with pytest.raises(m.PreinscriptionError, match="déjà pré-inscrit selon EcoleDirecte"):
        await m.envoyer_dossier(m.PreinscriptionClient(), RNE, dossier(), confirm=True)
    assert not routes["envoi"].called
    await m.envoyer_dossier(m.PreinscriptionClient(), RNE, dossier(), confirm=True, forcer_doublon=True)
    assert routes["envoi"].call_count == 1


@respx.mock
async def test_erreur_api_sans_donnee_de_famille(journal, monkeypatch):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    routes = _mock()
    routes["envoi"].mock(return_value=httpx.Response(200, json={"code": 550, "token": "", "message": "Une erreur est survenue"}))
    with pytest.raises(m.PreinscriptionError, match="550") as exc:
        await m.envoyer_dossier(m.PreinscriptionClient(), RNE, dossier(), confirm=True)
    assert "DURAND" not in str(exc.value) and not journal.exists()


@respx.mock
async def test_referentiel_et_lieux(journal):
    _mock()
    client = m.PreinscriptionClient()
    ref = await m.referentiel(client, RNE)
    assert ref["categories_socio_pro"]["99"].startswith("NON RENSEIGNEE") and ref["situations_familiales"] == ["Marié"]
    assert (await m.lieux(client, RNE, code_postal="00100"))["communes"] == VILLES
    etabs = (await m.lieux(client, RNE, code_commune="00001"))["etablissements"]
    assert etabs == [{"code": "0000001B", "libelle": "ECOLE MATERNELLE TEST", "adresse": "1 rue", "secteur": "public"}]
    assert (await m.lieux(client, RNE, departement="00", ville="autre"))["communes"] == [VILLES[1]]
    with pytest.raises(m.PreinscriptionError, match="Donner"):
        await m.lieux(client, RNE)


# ------------------------------------------------------------------ dépôt de pièces
def _avec_pieces(tmp_path, monkeypatch, noms):
    monkeypatch.setenv("ED_PREINS_PIECES_RACINES", str(tmp_path))
    fichiers = []
    for n in noms:
        f = tmp_path / n
        f.write_bytes(b"%PDF-1.4 contenu fictif")
        fichiers.append(str(f))
    return dossier(classe="06-CE1", reponses={"1": "non"}, pieces=[{"piece": "livret de famille", "fichiers": fichiers}])


@respx.mock
async def test_simulation_avec_pieces_ne_depose_rien(journal, tmp_path, monkeypatch):
    routes = _mock()
    depot = respx.post(f"{RACINE}v3/televersement.awp").mock(return_value=_ok({"unc": "x"}))
    r = await m.envoyer_dossier(m.PreinscriptionClient(), RNE, _avec_pieces(tmp_path, monkeypatch, ["livret.pdf"]))
    fiche = r["recapitulatif"]["eleves"][0]
    assert fiche["pieces_a_deposer"] == {"Livret de famille": ["livret.pdf"]} and fiche["pieces_non_deposees"] == []
    assert not depot.called and not routes["envoi"].called


@respx.mock
async def test_envoi_depose_les_pieces_comme_le_front(journal, tmp_path, monkeypatch):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    routes = _mock()
    depot = respx.post(f"{RACINE}v3/televersement.awp").mock(
        side_effect=[_ok({"unc": "unc-1"}), _ok({"unc": "unc-2"})])
    d = _avec_pieces(tmp_path, monkeypatch, ["page1.pdf", "page2.pdf"])
    r = await m.envoyer_dossier(m.PreinscriptionClient(), RNE, d, confirm=True)
    assert r["envoye"] is True and depot.call_count == 2
    premier, second = (c.request for c in depot.calls)
    assert premier.url.params["verbe"] == "post" and premier.url.params["mode"] == "PREINS"
    assert b'name="file"; filename="page1.pdf"' in premier.content and b"fichierPrecedent" not in premier.content
    assert b'"fichierPrecedent": {"unc": "unc-1"}' in second.content
    eleve = decode_body(routes["envoi"].calls[0].request)["inscriptions"]["eleves"][0]
    assert eleve["piecesDossier"][0]["etat"] == "accepte"
    assert eleve["piecesDossierTemporaires"] == [
        {"idGenerique": 19, "nomGenerique": "Livret de famille", "nom": "2 pages", "unc": "unc-2"}]
    assert "pieces" not in eleve


@pytest.mark.parametrize("pieces, attendu", [
    ([{"piece": "Bulletin", "fichiers": ["x.pdf"]}], "absente de la classe"),
    ([{"piece": "Livret de famille", "fichiers": ["absent.pdf"]}], "introuvable"),
    ([{"piece": "Livret de famille", "fichiers": ["/etc/hosts"]}], "hors des dossiers autorisés"),
    ([{"piece": "Livret de famille", "fichiers": []}], "aucun fichier"),
    ("livret.pdf", "attend une liste"),
])
@respx.mock
async def test_pieces_refusees_avant_tout_depot(journal, tmp_path, monkeypatch, pieces, attendu):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    monkeypatch.setenv("ED_PREINS_PIECES_RACINES", str(tmp_path))
    routes = _mock()
    depot = respx.post(f"{RACINE}v3/televersement.awp").mock(return_value=_ok({"unc": "x"}))
    if isinstance(pieces, list):
        pieces = [{**p, "fichiers": [f if f.startswith("/") else str(tmp_path / f) for f in p["fichiers"]]} for p in pieces]
    d = dossier(classe="06-CE1", reponses={"1": "non"}, pieces=pieces)
    with pytest.raises(m.PreinscriptionError, match=attendu):
        await m.envoyer_dossier(m.PreinscriptionClient(), RNE, d, confirm=True)
    assert not depot.called and not routes["envoi"].called


@respx.mock
async def test_depot_refuse_par_l_api_n_envoie_pas_le_dossier(journal, tmp_path, monkeypatch):
    monkeypatch.setenv("ED_ADMIN_PREINSCRIPTION_ACTIF", "1")
    routes = _mock()
    respx.post(f"{RACINE}v3/televersement.awp").mock(return_value=httpx.Response(200, json={"code": 550}))
    with pytest.raises(m.PreinscriptionError, match="Dépôt de pièce refusé"):
        await m.envoyer_dossier(m.PreinscriptionClient(), RNE, _avec_pieces(tmp_path, monkeypatch, ["a.pdf"]), confirm=True)
    assert not routes["envoi"].called and not journal.exists()
