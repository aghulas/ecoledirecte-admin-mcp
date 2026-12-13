# Cartographie — API de pré-inscription EcoleDirecte (preinscriptions.ecoledirecte.com)

Relevé du 11/12/2026 sur le formulaire public d'un établissement du premier degré, front v4.3.3
(Angular, `main-*.js`). Méthode : lecture du JavaScript public du formulaire, puis enregistrement des
appels réels pendant la saisie et l'envoi d'un dossier, faits à la demande de la personne responsable
du connecteur. Le format d'une classe avec questions et pièces a été relevé sur un envoi **bloqué dans le
navigateur avant de partir** (fiche fictive). Aucune donnée de famille dans ce document.

## 1. Protocole

- Base : `https://api.ecoledirecte.com/`, chemins `v3/preinscription/<chemin>.awp` et quelques `v3/<chemin>.awp`.
- `POST …awp?verbe=<get|post>&<query>&v=4.3.3`, `Content-Type: application/x-www-form-urlencoded`,
  corps `data=<JSON>`.
- Réponse : `{"code": 200, "token": "", "host": "HTTPxxx", "data": …}`. `code` 550 = le programme a planté
  côté serveur (forme de données inattendue).
- **API publique** : pas de login, pas de jeton (le `token` renvoyé est vide ; le front renvoie
  `X-Token` s'il en a un en `sessionStorage`, ce qui n'arrive pas ici), pas de captcha.
- L'établissement est désigné par `codeOgec`, égal à son RNE (celui du lien `?RNE=…`).

## 2. Appels

| Chemin | Verbe | Query | Corps | Réponse `data` |
|---|---|---|---|---|
| `v3/preinscription/infoscommunes` | get | — | `{codeOgec, codeEtab: ""}` | référentiel (§3) |
| `v3/villes` | get | `source=preins&codePostal=` | `{codeOgec}` | `{villes: [{codeInsee, libelle, libelleAcheminement}]}` |
| `v3/villes` | get | `source=preins&codeDepartement=&villeNaissance=1` | `{}` | `{villes: [{codeInsee, libelle}]}` |
| `v3/departements` | get | — | `{}` | `{departements: [{code, libelle}]}` (dont `999` ÉTRANGER) |
| `v3/codesSocioP` | get | — | `{}` | `[{id, libelle}]` (`99` = non renseignée) |
| `v3/situationsFamiliale` | get | — | `{codeOgec}` | `[{id, situation}]` |
| `v3/preinscription/etablissements` | get | `codeCommune=<INSEE>` | `{}` | `{etablissements: [{code, libelle, statut, adresse, codeCommune}]}` (`statut` "0" = public) |
| `v3/preinscription/eleveExiste` | get | — | `{codeOgec, eleve}` | `{existe: bool}` |
| `v3/preinscription/envoiDossier` | **post** | — | `{inscriptions, codeOgec}` | (aucune) |
| `v3/televersement` | post | `mode=PREINS` | multipart `data` + `file` | dépôt d'un fichier de pièce (relevé le 13/12/2026, voir §4 bis) |
| `v3/<…>/options` | get | — | `{rangOption, codeOgec, idFiliere}` | options d'une formation — **non relevé** |

`eleveExiste` plante (550) si `eleve` n'a pas la forme complète d'un élève du dossier : lui passer
l'élève tel qu'il sera envoyé. Vérifié : `true` pour un élève déjà envoyé, `false` sinon.

## 3. Référentiel (`infoscommunes`)

`siteActif`, `titre` / `entete` / `contenuValidation` (base64), `nbVoeux`, `anneesScolaires`, `civilites`
(`M.`, `Mme`), `choixSexeEleves` (`M`, `F`), `pays` (`code`, `libelle` ; France = `100`), `liensParente`
(`AU`, `ELE`, `MS` mère, `PS` père), `regimesScolaire`, `champsObligatoires` (`regime`, `csp`),
`champsAAficher` (`particule`), `piecesDossierFamille`, et :

- `filieres` = les **classes** proposées : `id`, `libelle`, `regimesActifs`, `isChoixOptionsActif`,
  `piecesDossier` (`id`, `libelle`, `obligatoire`, `texteAide`, `urlModele`), `infosComplementaires`
  (questions : `id`, `libelle`, `type`, `obligatoire`, `valeurs` [`id`, `libelle`, `valeur`]) ;
- `formations` : formation souhaitée attachée à une classe par `idFiliere` (une classe peut n'en avoir aucune) ;
- `formationsAnneesPrecedentes` : formation actuelle (`id`, `code`, `libelle`).

Questions, pièces et formation se règlent **classe par classe** dans le paramétrage de l'établissement :
deux classes du même formulaire peuvent demander des choses différentes.

## 4. Dossier envoyé (`inscriptions`)

```
{"responsables": [R1, R2?], "eleves": [E…], "nePasEnvoyer": ""}
```

**Responsable 1** : `idFamille` "01", `civilite`, `particule` "", `nom`, `prenom`, `nomJeuneFille`,
`memeAdresse` false, `adresse1..3`, `codePostal`, `ville` {`codeInsee`, `libelle`, `libelleAcheminement`},
`villeSaisieLibre` "", `codeCommune` (= INSEE), `pays` "FRANCE", `codePays` "100", `tel`, `portable`, `email`,
`emailConfirmation`, `profession`, `societe`, `telPro`, `situationFamiliale`, `categSocioProf` (code),
`libelleCategSocioProf`.

**Conjoint à la même adresse** : `idFamille` "02", `memeAdresse` true, mêmes champs d'identité ; `adresse1`,
`codePostal`, `codeCommune`, `codePays`, `pays` vides et `ville` à trois champs vides. L'e-mail reste obligatoire.

**Élève** : `id` (`<horodatage ms>_<aléa>`), `particule`, `nom`, `prenom`, `autresPrenoms`, `sexe`,
`dateNaissance` JJ/MM/AAAA + `dateJourEleve` / `dateMoisEleve` / `dateAnneeEleve` (sans zéro initial),
`villeNaissance`, `codeCommuneNaissance`, `departementNaissance`, `paysNaissance`, `codePaysNaissance`,
`nationalite`, `codeNationalite`, `etabScolaire`, `codeEtab`, `aucunEtabPrecedent`, `anneeInscription`,
`codeParente` / `libelleParente`, `codeParente2` / `libelleParente2` (vides sans second responsable), `email`,
`portable`, `formationActuelle`, `voeuxFilieres`, `piecesDossier`, `piecesDossierTemporaires`,
`infosComplementaires`.

- Naissance saisie librement : département `999` → `codeCommuneNaissance` "999", `departementNaissance`
  "ETRANGER", `villeNaissance` = texte libre ; le pays reste choisi à part.
- Élève non scolarisé : `etabScolaire` "Aucun", `codeEtab` "", `aucunEtabPrecedent` true ; la formation
  actuelle reste obligatoire dans le formulaire (« Autre formation » → `{"id": 0, "libelle": ""}`).
- `formationActuelle` : `{id, libelle, code}` du référentiel.
- `voeuxFilieres[0]` : `idVoeux` 0, `classeSouhaitee` (= `id` de la classe, en chaîne), `libelleClasse`,
  `displayFormation` true, `displayOptions` false, `formationClasse` (la formation de la classe, ou un objet
  à champs vides et `idFiliere` 0 s'il n'y en a pas), `formationsFiltred` (liste de cette formation, ou vide),
  `libelleRegimeScolaire` "", `optionsFormation` [], `optionsInternes` [], compteurs d'options à 0.
- `piecesDossier` : les pièces de la classe recopiées avec `idFiliere` et `etat` "" (rien de déposé).
- `infosComplementaires` : chaque question recopiée avec `idFiliere`, `valeurSelected` et `valeur` = réponse,
  `jour` / `mois` / `annee` / `heure` / `minute` vides, et `valeurs` précédé de l'option vide
  « Veuillez sélectionner une option ».

## 4 bis. Dépôt de pièces (relevé le 13/12/2026 dans `main-*.js`, validé en réel par deux dépôts fictifs)

`uploadFile` du front : `POST v3/televersement.awp?verbe=post&mode=PREINS&v=<version>`, multipart : `data` =
JSON `{"fichierPrecedent": {"unc": "<unc précédent>"}}` (objet vide pour le premier fichier) et `file`. Réponse :
`data.unc` (chemin temporaire côté serveur). Pour une pièce en plusieurs pages (PDF ou images seulement), chaque
fichier suivant passe l'`unc` renvoyé par le précédent ; le serveur renvoie alors l'`unc` d'un PDF fusionné.
Types acceptés par le front : images, pdf, odt, doc, docx. Le dépôt ne crée aucun dossier.

Dans l'élève envoyé : la pièce de `piecesDossier` passe à `etat: "accepte"` et `piecesDossierTemporaires` reçoit
une entrée par pièce : `{idGenerique: <id de la pièce>, nomGenerique: <libellé>, nom: <nom du fichier, ou
« N pages »>, unc: <dernier unc>}`.

## 5. Non relevé (refusé par le connecteur)

Responsable à une autre adresse ; commune de naissance choisie dans la liste ; nationalité autre que
française ; régime scolaire ; options ; plusieurs vœux ; plusieurs formations pour une classe ; question complémentaire qui n'est pas une liste de choix ; rôle de `nePasEnvoyer`.

## 6. Ce que le formulaire ne fait pas

Il n'existe ni lecture des dossiers reçus ni retrait d'un dossier envoyé : ils se consultent et se traitent
dans Charlemagne. L'e-mail de confirmation éventuel est du ressort du serveur ; aucun n'a été constaté
lors du relevé.
