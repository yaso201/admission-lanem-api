"""L3-b (MANDAT-19) — les trois gestes de la bascule du pont, côté admission.

Trois commandes `bench execute`, jouées sur l'admission de production **par la MOA**
(`MODE-EMPLOI-BASCULE.md` § 4), dans l'ordre de G-19-5/G-19-6 ; l'essai à blanc est le
défaut (`a_blanc=1`), le geste réel se demande explicitement (`--kwargs "{\"a_blanc\": 0}"`).

1. **`poser_canal(url, fichier_jeton)`** (G-19-5) : pose la nouvelle `campus_base_url`
   puis `campus_api_token` au `site_config` — l'adresse d'abord (un canal sans jeton est
   inerte, C25), le jeton ensuite, lu d'un fichier du serveur qui est détruit après la
   pose. **Q8 (PC1) : l'adresse historique est remplacée sans être lue** — rien ici ne la
   lit ni ne l'affiche. La sortie ne porte que la longueur du jeton.

2. **`migrer_identites_forgees(a_blanc=1)`** (E3) : migre les dossiers à `person_id`
   forgé (`PERS-REC-…`, nés sous `allow_local_person_resolution`) vers le registre réel.
   Groupés par adresse normalisée (les anonymisés à part, chacun seul : leur adresse est
   brouillée, C6) ; pour chaque groupe, **le vidage d'abord, du groupe entier, en une
   transaction** (`person_id`, `person_resolved`, et le `person_id` de chaque frais — C4 :
   jamais un dossier vidé et ses frais non vidés), **puis** les assertions d'identité,
   dans l'ordre de création, jamais en parallèle (C5 : la première crée la personne, les
   suivantes la retrouvent par l'indice DEC-323).

   Pourquoi le groupe entier avant toute assertion : `_correlate_person_id` (DEC-323)
   prend *n'importe quel* dossier au même email dont `person_id` est non vide — dossier
   par dossier, la première assertion d'un groupe partirait avec un indice
   `custom_person_id` encore **forgé** (celui du dossier suivant). Groupe vidé d'abord :
   le premier envoi part sans indice, les suivants avec l'identifiant **réel** qu'il a
   obtenu.

   Débit ≤ 30 envois/minute (`_PAS_S` = 2 s, la moitié du plafond du client, C3).
   **Arrêt net** à la première issue qui n'est pas une résolution : erreur permanente du
   récepteur (4xx), `review_queued`, person_id hors format, canal absent, transport
   refusé, réseau/5xx — les comptes faits jusque-là sont rendus, rien d'autre n'est
   touché. Cas du 429 (débit) : la marque `identity_last_error` posée par l'envoi est
   effacée (sinon la reprise horaire tiendrait le dossier pour une erreur permanente).
   **Rejouable** : seuls les `person_id` en `PERS-REC-…` sont relevés — un dossier déjà
   vidé (la reprise horaire porte son assertion) ou déjà résolu n'est pas retouché.
   Ne journalise et ne rend que des comptes — jamais un nom, une adresse ni un
   identifiant de dossier.

3. **`reprendre_ins_sans_accuse(a_blanc=1)`** (E4) : relève les INS jamais acquittés
   (`bridge_notified ≠ 1`, non anonymisés) et les remet à zéro un à un
   (`bridge_notified=0`, `bridge_last_error` effacé) ; la reprise horaire du pont fait le
   reste (renvoi, `created`/`already_ins`, accusé). `ins_deferred_to_ack` n'est **pas**
   posé (C7, Q5 : pas de second courriel aux inscrits d'avant la bascule). Au relevé R2
   du 11/12, ce compte vaut 0.

Les workers et le serveur web lisent `site_config.json` à leur démarrage : la pose du
canal précède le redémarrage ordonné par le mode d'emploi ; `bench execute` lit la
configuration fraîche à chaque commande.

Ref : RAPPORT-MANDAT-19.md § 2.2 ; VERDICT-MANDAT-19-PC1.md (Q8, C15/C24, X-R) ;
C1-C7, C25 ; DEC-323 ; identity_emitter.py (le corps d'envoi réutilisé tel quel).
"""

from __future__ import annotations

import os
import time

import frappe
import requests
from frappe.utils import cint

from admission.api import identity_emitter
from admission.api._config import _get_campus_config, identity_emitter_enabled

# Débit de la migration : un envoi toutes les 2 s = 30/min, la moitié du plafond du
# client côté campus (60/min, C3). Les tests le mettent à 0.
_PAS_S = 2.0

# Préfixe des identités forgées de la recette (public.py, `allow_local_person_resolution`).
PREFIXE_FORGE = "PERS-REC-"


# ---------------------------------------------------------------------------
# G-19-5 — le canal
# ---------------------------------------------------------------------------


def poser_canal(url, fichier_jeton):
    """Pose le canal admission → campus de recette : `campus_base_url` puis
    `campus_api_token`, dans cet ordre (à tout instant intermédiaire, l'état reste
    inerte : une adresse sans jeton ne réveille rien, C25/C1). Le jeton est lu du
    fichier du serveur (né en G-19-4, mode 600), jamais d'un argument ; le fichier est
    détruit après la pose. N'affiche que la longueur du jeton ; ne lit ni n'affiche
    jamais l'adresse remplacée (Q8).

    `http://` n'est accepté que sous `developer_mode` (le banc E1 parle en HTTP sur la
    boucle locale, ADM-DEBT-55 — même règle que la gate PII DAT-2, que developer_mode
    neutralise) ; partout ailleurs, https est exigé."""
    if not isinstance(url, str):
        raise frappe.ValidationError("poser_canal : l'adresse du campus doit commencer par https://.")
    adresse = url.lower()
    if not adresse.startswith("https://"):
        if not (adresse.startswith("http://") and frappe.conf.get("developer_mode")):
            raise frappe.ValidationError("poser_canal : l'adresse du campus doit commencer par https:// "
                                         "(http:// n'est accepté que sous developer_mode, sur le banc).")
    url = url.rstrip("/")

    chemin = os.path.expanduser(fichier_jeton)
    if not os.path.isfile(chemin):
        raise frappe.ValidationError("poser_canal : le fichier du jeton n'existe pas.")
    with open(chemin) as fh:
        jeton = fh.read().strip()
    if len(jeton) < 32:
        raise frappe.ValidationError("poser_canal : jeton absent ou trop court dans le fichier.")

    from frappe.installer import update_site_config

    update_site_config("campus_base_url", url)
    update_site_config("campus_api_token", jeton)
    os.remove(chemin)
    return {"campus_base_url": "posée", "jeton_longueur": len(jeton), "fichier_jeton_supprime": True}


# ---------------------------------------------------------------------------
# E3 — la migration des identités forgées
# ---------------------------------------------------------------------------


def _groupes_forges():
    """Les dossiers à `person_id` forgé, groupés : les anonymisés chacun seul (C6),
    les autres par adresse normalisée. Les groupes viennent dans l'ordre de création de
    leur premier dossier ; dedans, l'ordre de création (C5)."""
    dossiers = frappe.get_all(
        "Admission Applicant",
        filters={"person_id": ["like", PREFIXE_FORGE + "%"]},
        fields=["name", "email", "person_id", "status", "otp_verified", "anonymized", "creation"],
        order_by="creation asc",
    )
    groupes = {}
    for d in dossiers:
        if cint(d.anonymized):
            cle = ("anonyme", d.name)
        else:
            cle = ("email", (d.email or "").strip().lower() or d.name)
        groupes.setdefault(cle, []).append(d)
    return list(groupes.values())


def _frais_du_groupe(groupe):
    """Les frais de chaque dossier du groupe : {nom du dossier: [(frais, person_id)]}.
    Un frais « divergent » porte un person_id non vide différent de celui de son
    dossier — R2 n'en a pas (84 frais, 0 divergent), le code le refuse proprement."""
    frais, divergents = {}, 0
    for d in groupe:
        lignes = frappe.get_all("Applicant Fee", filters={"applicant": d.name},
                                fields=["name", "person_id"])
        frais[d.name] = lignes
        divergents += sum(1 for f in lignes if f.person_id and f.person_id != d.person_id)
    return frais, divergents


def migrer_identites_forgees(a_blanc=1):
    """E3 — voir la docstring du module. `a_blanc=1` (défaut) : les mêmes comptes, sans
    une écriture ni un envoi."""
    a_blanc = cint(a_blanc)

    if not a_blanc:
        # Gardes du geste réel : l'ordre de G-19-5 doit être tenu avant G-19-6.
        if not identity_emitter_enabled():
            raise frappe.ValidationError(
                "migration refusée : identity_emitter_enabled est éteint (G-19-5 d'abord).")
        if not _get_campus_config():
            raise frappe.ValidationError(
                "migration refusée : le canal campus n'est pas posé (poser_canal d'abord).")
        if frappe.conf.get("allow_local_person_resolution"):
            raise frappe.ValidationError(
                "migration refusée : allow_local_person_resolution est encore posé — "
                "le retirer d'abord (G-19-5), sinon les dépôts continuent de forger.")
        # Revue du 15/12 : la reprise horaire (redrive_identity_assertions) sélectionne exactement
        # les dossiers que ce geste vide (person_id vide, otp_verified=1, sans erreur) ; ordonnanceur
        # actif, elle réenfilerait chaque dossier en job séparé pendant la migration ou après un arrêt
        # au milieu d'un groupe — deux assertions de la même adresse sans indice DEC-323, double
        # création possible au campus (C5). Le geste exige donc l'ordonnanceur coupé.
        from frappe.utils.scheduler import is_scheduler_disabled
        if not is_scheduler_disabled(verbose=False):
            raise frappe.ValidationError(
                "migration refusée : l'ordonnanceur tourne — le couper le temps du geste "
                "(la reprise horaire réenfilerait les dossiers vidés : double création possible, C5).")

    groupes = _groupes_forges()
    comptes = {
        "a_blanc": bool(a_blanc),
        "dossiers_forges": sum(len(g) for g in groupes),
        "groupes": len(groupes),
        "par_etat": {},
        "otp_verifies": 0,
        "anonymises": 0,
        "vides": 0,
        "frais_vides": 0,
        "assertions": 0,
        "resolus": 0,
        "frais_divergents": 0,
        "arret": None,
    }
    for g in groupes:
        for d in g:
            comptes["par_etat"][d.status] = comptes["par_etat"].get(d.status, 0) + 1
            comptes["otp_verifies"] += 1 if cint(d.otp_verified) else 0
            comptes["anonymises"] += 1 if cint(d.anonymized) else 0

    for groupe in groupes:
        frais, divergents = _frais_du_groupe(groupe)
        if divergents:
            comptes["frais_divergents"] += divergents
            if not a_blanc:
                # Rien de ce groupe n'est touché ; arrêt net, la main à l'humain.
                comptes["arret"] = "frais divergents : un frais porte un autre person_id que son dossier"
                return comptes
            continue  # à blanc : on compte tout, on signale à la fin

        # 1) Le vidage du groupe entier, une transaction (C4 ; indice DEC-323 jamais forgé).
        for d in groupe:
            comptes["vides"] += 1
            comptes["frais_vides"] += sum(1 for f in frais[d.name] if f.person_id)
            if a_blanc:
                continue
            frappe.db.set_value(
                "Admission Applicant", d.name,
                {"person_id": "", "person_resolved": 0, "person_resolved_at": None,
                 "identity_last_error": None},
                update_modified=False)
            for f in frais[d.name]:
                if f.person_id:
                    frappe.db.set_value("Applicant Fee", f.name, "person_id", "",
                                        update_modified=False)
        if not a_blanc:
            frappe.db.commit()

        # 2) Les assertions, dans l'ordre de création (C5). À blanc : le compte seul.
        for d in groupe:
            if cint(d.anonymized) or not cint(d.otp_verified):
                continue  # le vidage seul ; l'assertion partira à l'OTP, ou jamais (C6)
            comptes["assertions"] += 1
            if a_blanc:
                continue
            if comptes["resolus"]:
                time.sleep(_PAS_S)  # ≤ 30/min (C3)
            try:
                issue = identity_emitter._send_identity_assertion(d.name)
            except requests.RequestException:
                comptes["arret"] = "réseau ou 5xx : la reprise horaire reprendra ce dossier"
                return comptes
            statut = (issue or {}).get("status")
            if statut == "resolved":
                comptes["resolus"] += 1
                continue
            if statut == "already_resolved":
                comptes["resolus"] += 1  # résolu entre le vidage et l'envoi (OTP concurrent)
                continue
            if statut == "receiver_error":
                marque = frappe.db.get_value("Admission Applicant", d.name, "identity_last_error")
                if marque and str(marque).startswith("récepteur: 429"):
                    # Un refus de débit n'est pas une erreur permanente : la marque posée
                    # par l'envoi rendrait le dossier invisible à la reprise horaire.
                    frappe.db.set_value("Admission Applicant", d.name,
                                        "identity_last_error", None, update_modified=False)
                    frappe.db.commit()
                    comptes["arret"] = "429 (débit) : marque effacée, la reprise horaire reprendra"
                else:
                    comptes["arret"] = "erreur permanente du récepteur (4xx) : main à l'humain"
                return comptes
            comptes["arret"] = f"issue non résolutive de l'assertion : {statut}"
            return comptes

    if a_blanc and comptes["frais_divergents"]:
        comptes["arret"] = "frais divergents relevés : le geste réel s'arrêterait net"
    return comptes


# ---------------------------------------------------------------------------
# E4 — la reprise des INS sans accusé
# ---------------------------------------------------------------------------


def reprendre_ins_sans_accuse(a_blanc=1):
    """E4 — voir la docstring du module. Remet `bridge_notified` à 0 et efface
    `bridge_last_error`, un dossier à la fois ; n'envoie rien (la reprise horaire du
    pont s'en charge) et ne pose jamais `ins_deferred_to_ack` (C7, Q5)."""
    a_blanc = cint(a_blanc)
    lignes = frappe.get_all(
        "Admission Applicant",
        filters={"status": "INS", "anonymized": ["!=", 1], "bridge_notified": ["!=", 1]},
        fields=["name", "ins_deferred_to_ack"],
    )
    comptes = {
        "a_blanc": bool(a_blanc),
        "ins_sans_accuse": len(lignes),
        "remis_a_zero": 0,
        "differes_a_l_accuse": sum(1 for ligne in lignes if cint(ligne.ins_deferred_to_ack)),
    }
    if a_blanc:
        return comptes
    for ligne in lignes:
        frappe.db.set_value(
            "Admission Applicant", ligne.name,
            {"bridge_notified": 0, "bridge_last_error": None},
            update_modified=False)
        frappe.db.commit()  # un à un : un arrêt au milieu ne perd rien
        comptes["remis_a_zero"] += 1
    return comptes
