"""L3-b (MANDAT-19, lot 1) — les trois gestes de la bascule (`admission/api/bascule_pont.py`).

E3 `migrer_identites_forgees` : un cas par état (forgé OTP vérifié, OTP non vérifié,
anonymisé, déjà réel, frais divergents), le groupe multi-dossiers (ordre de création,
même personne au bout, **jamais d'indice DEC-323 forgé**), la rejouabilité (2 passes),
l'arrêt au milieu (rien de perdu ni doublé), le 429 (arrêt sans marque permanente),
l'essai à blanc (mêmes comptes, aucune écriture), les gardes du geste réel.
E4 `reprendre_ins_sans_accuse` : la sélection, la remise à zéro un à un,
`ins_deferred_to_ack` jamais posé (C7, Q5), l'essai à blanc.
G-19-5 `poser_canal` : l'ordre des deux clés (l'adresse d'abord), le fichier détruit,
la sortie sans jeton ni adresse, les refus (http, jeton court, fichier absent).

Le registre campus est simulé au niveau de `requests.post` (aucun appel réseau) ; le
commit du flux est neutralisé côté harnais (le rollback de FrappeTestCase nettoie).
"""

import hashlib
import itertools
import json as jsonlib
import os
import tempfile
from unittest.mock import MagicMock, call, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from admission.api import bascule_pont as bp
from admission.api import identity_emitter as em

BP = "admission.api.bascule_pont"
CFG = {"url": "https://campus.test.invalid", "token": "test-jeton"}


def _reponse(message, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = {"message": message}
    r.raise_for_status.return_value = None
    return r


class Registre:
    """Le registre campus simulé : répond aux `ensure_person`, garde chaque enveloppe.
    `incidents` : {n° d'appel (depuis 1) : 403 | 429 | "review" | "panne"}."""

    def __init__(self, incidents=None):
        self.enveloppes = []
        self.incidents = incidents or {}
        self._compteur = itertools.count(10001)
        self._par_email = {}

    def __call__(self, url, json=None, headers=None, timeout=None):
        if not url.endswith(em.IDENTITY_ROUTE):
            raise AssertionError(f"appel inattendu : {url}")
        enveloppe = jsonlib.loads(json["payload"])
        self.enveloppes.append(enveloppe)
        incident = self.incidents.get(len(self.enveloppes))
        if incident in (403, 429):
            return _reponse({"error": "refus simulé"}, status=incident)
        if incident == "review":
            return _reponse({"outcome": "review_queued"})
        if incident == "panne":
            raise requests.ConnectionError("campus injoignable (simulé)")
        email = enveloppe["matching"]["email"].strip().lower()
        indice = enveloppe["matching"].get("custom_person_id")
        person_id = indice or self._par_email.get(email) or f"PERS-{next(self._compteur)}"
        outcome = "matched" if (indice or email in self._par_email) else "created"
        self._par_email[email] = person_id
        return _reponse({"outcome": outcome, "person_id": person_id})


def _pid_forge(email):
    return bp.PREFIXE_FORGE + hashlib.sha1(email.lower().encode()).hexdigest()[:10].upper()


def _dossier(email, otp=1, anonymized=0, person_id=None, frais=()):
    """Un dossier au person_id forgé (défaut : la forge déterministe de public.py).
    `frais` : liste de person_id à poser sur autant d'Applicant Fee."""
    pid = _pid_forge(email) if person_id is None else person_id
    doc = frappe.get_doc({
        "doctype": "Admission Applicant", "status": "BRO",
        "first_name": "Ama", "last_name": "Koffi",
        "email": email, "phone": "+22990000000", "date_of_birth": "2005-01-01",
        "person_id": pid,
    })
    doc.insert(ignore_permissions=True, ignore_mandatory=True,
               set_name=f"L3B-ADM-{frappe.generate_hash(length=8)}")
    frappe.db.set_value("Admission Applicant", doc.name,
                        {"otp_verified": otp, "anonymized": anonymized},
                        update_modified=False)
    # (applicant, fee_type) est unique : chaque frais du dossier prend un type distinct.
    for fee_type, fee_pid in zip(("application", "enrollment", "competition"), frais):
        fee = frappe.get_doc({
            "doctype": "Applicant Fee", "applicant": doc.name,
            "fee_type": fee_type, "amount_xof": 5000, "status": "Paid",
            "person_id": fee_pid,
        })
        fee.insert(ignore_permissions=True, ignore_mandatory=True)
    return doc.name


def _champ(nom, champ):
    return frappe.db.get_value("Admission Applicant", nom, champ)


class _Base(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for cible in (patch.object(frappe.db, "commit"),
                      patch(f"{BP}._get_campus_config", return_value=CFG),
                      patch("admission.api.identity_emitter._get_campus_config", return_value=CFG),
                      patch(f"{BP}._PAS_S", 0),
                      # Revue du 15/12 : la 4e garde du geste réel (ordonnanceur coupé) figée à
                      # « coupé » ici, pour que les tests ne dépendent pas de l'état du site.
                      patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=True)):
            cible.start()
            self.addCleanup(cible.stop)
        conf = patch.dict(frappe.local.conf, {})
        conf.start()
        self.addCleanup(conf.stop)
        frappe.local.conf.pop("allow_local_person_resolution", None)
        frappe.local.conf["identity_emitter_enabled"] = 1
        # Le site de banc peut porter des dossiers forgés ou des INS sans accusé
        # (graines de recette) : mis hors champ DANS la transaction du test — le
        # rollback de FrappeTestCase les restitue tels quels.
        frappe.db.sql("UPDATE `tabAdmission Applicant` SET person_id = CONCAT('HORS-', person_id) "
                      "WHERE person_id LIKE %s", (bp.PREFIXE_FORGE + "%",))
        frappe.db.sql("UPDATE `tabAdmission Applicant` SET bridge_notified = 1 "
                      "WHERE status = 'INS' AND COALESCE(bridge_notified, 0) <> 1")

    def _migrer(self, registre, a_blanc=0):
        with patch("requests.post", new=registre):
            return bp.migrer_identites_forgees(a_blanc=a_blanc)


class TestL3BMigrationEtats(_Base):
    def test_forge_otp_verifie_vide_puis_resolu_frais_compris(self):
        email = f"l3b-{frappe.generate_hash(length=8)}@test.invalid"
        nom = _dossier(email, otp=1, frais=[_pid_forge(email), _pid_forge(email)])
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertIsNone(comptes["arret"])
        self.assertEqual((comptes["vides"], comptes["frais_vides"]), (1, 2))
        self.assertEqual((comptes["assertions"], comptes["resolus"]), (1, 1))
        self.assertEqual(_champ(nom, "person_id"), "PERS-10001")
        self.assertEqual(frappe.db.get_value("Admission Applicant", nom, "person_resolved"), 1)
        # Les frais suivent l'identité résolue (zéro frais orphelin, C4 puis backfill).
        for pid in frappe.get_all("Applicant Fee", filters={"applicant": nom}, pluck="person_id"):
            self.assertEqual(pid, "PERS-10001")

    def test_otp_non_verifie_le_vidage_seul(self):
        nom = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=0)
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertIsNone(comptes["arret"])
        self.assertEqual(comptes["vides"], 1)
        self.assertEqual(comptes["assertions"], 0)
        self.assertEqual(registre.enveloppes, [])
        self.assertEqual(_champ(nom, "person_id"), "")

    def test_anonymise_le_vidage_seul_jamais_d_assertion(self):
        nom = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=1, anonymized=1)
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertIsNone(comptes["arret"])
        self.assertEqual((comptes["anonymises"], comptes["vides"], comptes["assertions"]), (1, 1, 0))
        self.assertEqual(registre.enveloppes, [])
        self.assertEqual(_champ(nom, "person_id"), "")

    def test_deja_reel_ou_vide_pas_touche(self):
        reel = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", person_id="PERS-00042")
        vide = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", person_id="")
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertEqual(comptes["dossiers_forges"], 0)
        self.assertEqual(registre.enveloppes, [])
        self.assertEqual(_champ(reel, "person_id"), "PERS-00042")
        self.assertEqual(_champ(vide, "person_id") or "", "")

    def test_frais_divergent_arret_net_rien_d_ecrit(self):
        email = f"l3b-{frappe.generate_hash(length=8)}@test.invalid"
        nom = _dossier(email, otp=1, frais=["PERS-REC-AUTREDOSS1"])
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertIn("frais divergents", comptes["arret"])
        self.assertEqual(comptes["frais_divergents"], 1)
        self.assertEqual(registre.enveloppes, [])
        self.assertEqual(_champ(nom, "person_id"), _pid_forge(email))  # rien d'écrit


class TestL3BMigrationGroupe(_Base):
    def test_groupe_ordre_de_creation_meme_personne_jamais_d_indice_forge(self):
        email = f"l3b-{frappe.generate_hash(length=8)}@test.invalid"
        premier = _dossier(email, otp=1)
        second = _dossier(email.upper(), otp=1)  # même adresse, casse différente
        registre = Registre()
        comptes = self._migrer(registre)
        self.assertIsNone(comptes["arret"])
        self.assertEqual(comptes["groupes"], 1)
        self.assertEqual((comptes["assertions"], comptes["resolus"]), (2, 2))
        # L'ordre de création (C5).
        self.assertEqual([e["event_id"] for e in registre.enveloppes],
                         [f"admission:ensure_person:{premier}",
                          f"admission:ensure_person:{second}"])
        # Le premier part sans indice ; le second avec l'identifiant RÉEL du premier —
        # jamais un indice forgé (le vidage du groupe entier précède toute assertion).
        self.assertNotIn("custom_person_id", registre.enveloppes[0]["matching"])
        indice = registre.enveloppes[1]["matching"].get("custom_person_id")
        self.assertEqual(indice, "PERS-10001")
        self.assertFalse(str(indice).startswith(bp.PREFIXE_FORGE))
        # Même personne au bout.
        self.assertEqual(_champ(premier, "person_id"), "PERS-10001")
        self.assertEqual(_champ(second, "person_id"), "PERS-10001")

    def test_rejouable_la_seconde_passe_ne_retouche_rien(self):
        _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=1)
        registre = Registre()
        premiere = self._migrer(registre)
        self.assertEqual(premiere["resolus"], 1)
        seconde = self._migrer(registre)
        self.assertEqual(seconde["dossiers_forges"], 0)
        self.assertEqual(len(registre.enveloppes), 1)  # aucun renvoi

    def test_arret_au_milieu_rien_de_perdu_ni_double(self):
        noms = [_dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=1)
                for _ in range(3)]
        registre = Registre(incidents={2: 403})
        comptes = self._migrer(registre)
        self.assertIn("permanente", comptes["arret"])
        # Le 1ᵉʳ est résolu, le 2ᵉ vidé et marqué, le 3ᵉ pas touché (toujours forgé).
        self.assertEqual(_champ(noms[0], "person_id"), "PERS-10001")
        self.assertEqual(_champ(noms[1], "person_id"), "")
        self.assertTrue(str(_champ(noms[1], "identity_last_error")).startswith("récepteur: 403"))
        self.assertTrue(str(_champ(noms[2], "person_id")).startswith(bp.PREFIXE_FORGE))
        # La reprise après correction : le 3ᵉ seul est relevé, le 1ᵉʳ n'est pas renvoyé.
        registre.incidents = {}
        seconde = self._migrer(registre)
        self.assertEqual(seconde["dossiers_forges"], 1)
        self.assertIsNone(seconde["arret"])
        self.assertEqual(_champ(noms[2], "person_id"), "PERS-10002")
        self.assertEqual(len(registre.enveloppes), 3)

    def test_429_arret_sans_marque_permanente(self):
        nom = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=1)
        registre = Registre(incidents={1: 429})
        comptes = self._migrer(registre)
        self.assertIn("429", comptes["arret"])
        # La marque est effacée : la reprise horaire reprendra ce dossier (vidé, OTP 1).
        self.assertIsNone(_champ(nom, "identity_last_error"))
        self.assertFalse(em._erreur_permanente(_champ(nom, "identity_last_error"),
                                               ("récepteur:",)))

    def test_panne_reseau_arret_la_reprise_horaire_reprend(self):
        nom = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=1)
        registre = Registre(incidents={1: "panne"})
        comptes = self._migrer(registre)
        self.assertIn("réseau", comptes["arret"])
        self.assertEqual(_champ(nom, "person_id"), "")  # vidé : le redrive le voit


class TestL3BMigrationABlanc(_Base):
    def test_a_blanc_memes_comptes_aucune_ecriture_aucun_envoi(self):
        email = f"l3b-{frappe.generate_hash(length=8)}@test.invalid"
        verifie = _dossier(email, otp=1, frais=[_pid_forge(email)])
        non_verifie = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid", otp=0)
        registre = Registre()
        blanc = self._migrer(registre, a_blanc=1)
        self.assertTrue(blanc["a_blanc"])
        self.assertEqual(registre.enveloppes, [])
        self.assertEqual(_champ(verifie, "person_id"), _pid_forge(email))  # rien d'écrit
        reel = self._migrer(registre, a_blanc=0)
        for cle in ("dossiers_forges", "groupes", "par_etat", "otp_verifies",
                    "anonymises", "vides", "frais_vides", "assertions"):
            self.assertEqual(blanc[cle], reel[cle], f"compte {cle} différent du réel")
        self.assertEqual(_champ(non_verifie, "person_id"), "")

    def test_le_geste_reel_a_quatre_gardes(self):
        with patch.dict(frappe.local.conf, {"identity_emitter_enabled": 0}):
            with self.assertRaises(frappe.ValidationError):
                bp.migrer_identites_forgees(a_blanc=0)
            bp.migrer_identites_forgees(a_blanc=1)  # l'essai à blanc, lui, passe
        with patch.dict(frappe.local.conf, {"allow_local_person_resolution": 1}):
            with self.assertRaises(frappe.ValidationError):
                bp.migrer_identites_forgees(a_blanc=0)
        with patch(f"{BP}._get_campus_config", return_value=None):
            with self.assertRaises(frappe.ValidationError):
                bp.migrer_identites_forgees(a_blanc=0)
        # Revue du 15/12 : ordonnanceur ACTIF → refus (la reprise horaire réenfilerait les
        # dossiers vidés pendant la migration : double création possible au campus, C5).
        with patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False):
            with self.assertRaises(frappe.ValidationError):
                bp.migrer_identites_forgees(a_blanc=0)
            bp.migrer_identites_forgees(a_blanc=1)  # l'essai à blanc, lui, passe


class TestL3BRepriseInsSansAccuse(_Base):
    def _ins(self, bridge_notified=0, differe=0, anonymized=0, erreur=None):
        # `bridge_notified` est un Check NOT NULL (défaut 0) : le cas NULL n'existe pas
        # dans ce schéma — « sans accusé » = 0, constaté par ce harnais le 11/12.
        nom = _dossier(f"l3b-{frappe.generate_hash(length=8)}@test.invalid",
                       otp=1, anonymized=anonymized, person_id="PERS-00042")
        valeurs = {"status": "INS", "ins_deferred_to_ack": differe,
                   "bridge_notified": bridge_notified}
        if erreur:
            valeurs["bridge_last_error"] = erreur
        frappe.db.set_value("Admission Applicant", nom, valeurs, update_modified=False)
        return nom

    def test_selection_et_remise_a_zero_un_a_un(self):
        marque = self._ins(0, erreur="réseau: simulée")
        zero = self._ins(0)
        acquitte = self._ins(1)
        anonyme = self._ins(0, anonymized=1)
        comptes = bp.reprendre_ins_sans_accuse(a_blanc=0)
        self.assertEqual((comptes["ins_sans_accuse"], comptes["remis_a_zero"]), (2, 2))
        for nom in (marque, zero):
            self.assertEqual(frappe.db.get_value("Admission Applicant", nom, "bridge_notified"), 0)
            self.assertIsNone(frappe.db.get_value("Admission Applicant", nom, "bridge_last_error"))
        self.assertEqual(frappe.db.get_value("Admission Applicant", acquitte, "bridge_notified"), 1)
        # C7/Q5 : jamais posé — pas de second courriel à l'accusé de la reprise.
        for nom in (marque, zero, acquitte, anonyme):
            self.assertEqual(frappe.db.get_value("Admission Applicant", nom,
                                                 "ins_deferred_to_ack"), 0)

    def test_a_blanc_compte_sans_ecrire(self):
        nom = self._ins(0, differe=1, erreur="réseau: simulée")
        comptes = bp.reprendre_ins_sans_accuse(a_blanc=1)
        self.assertEqual(comptes["ins_sans_accuse"], 1)
        self.assertEqual(comptes["differes_a_l_accuse"], 1)
        self.assertEqual(comptes["remis_a_zero"], 0)
        self.assertEqual(frappe.db.get_value("Admission Applicant", nom, "bridge_last_error"),
                         "réseau: simulée")


class TestL3BPoserCanal(FrappeTestCase):
    def _fichier(self, contenu):
        descripteur, chemin = tempfile.mkstemp(prefix="jeton-test-")
        with os.fdopen(descripteur, "w") as fh:
            fh.write(contenu)
        self.addCleanup(lambda: os.path.exists(chemin) and os.remove(chemin))
        return chemin

    def test_pose_adresse_d_abord_fichier_detruit_sortie_muette(self):
        jeton = "j" * 40
        chemin = self._fichier(jeton + "\n")
        with patch("frappe.installer.update_site_config") as pose:
            sortie = bp.poser_canal("https://campus-rec.test.invalid/", chemin)
        self.assertEqual(pose.call_args_list,
                         [call("campus_base_url", "https://campus-rec.test.invalid"),
                          call("campus_api_token", jeton)])
        self.assertFalse(os.path.exists(chemin))
        self.assertEqual(sortie, {"campus_base_url": "posée", "jeton_longueur": 40,
                                  "fichier_jeton_supprime": True})
        self.assertNotIn(jeton, repr(sortie))

    def test_refus_adresse_non_https(self):
        chemin = self._fichier("j" * 40)
        with patch.dict(frappe.conf, {"developer_mode": 0}):
            with patch("frappe.installer.update_site_config") as pose:
                with self.assertRaises(frappe.ValidationError):
                    bp.poser_canal("http://campus-rec.test.invalid", chemin)
        pose.assert_not_called()
        self.assertTrue(os.path.exists(chemin))  # rien posé, rien détruit

    def test_http_accepte_sous_developer_mode_seulement(self):
        # Le banc E1 parle en HTTP sur la boucle locale (ADM-DEBT-55) : http passe
        # sous developer_mode, avec le même ordre des clés ; jamais sans.
        chemin = self._fichier("j" * 40)
        with patch.dict(frappe.conf, {"developer_mode": 1}):
            with patch("frappe.installer.update_site_config") as pose:
                sortie = bp.poser_canal("http://127.0.0.1:8012/", chemin)
        self.assertEqual(pose.call_args_list,
                         [call("campus_base_url", "http://127.0.0.1:8012"),
                          call("campus_api_token", "j" * 40)])
        self.assertFalse(os.path.exists(chemin))
        self.assertEqual(sortie["jeton_longueur"], 40)

    def test_refus_jeton_trop_court_ou_fichier_absent(self):
        chemin = self._fichier("court")
        with patch("frappe.installer.update_site_config") as pose:
            with self.assertRaises(frappe.ValidationError):
                bp.poser_canal("https://campus-rec.test.invalid", chemin)
            with self.assertRaises(frappe.ValidationError):
                bp.poser_canal("https://campus-rec.test.invalid", chemin + ".absent")
        pose.assert_not_called()
        self.assertTrue(os.path.exists(chemin))


class TestL3BQ2TachesEteintes(FrappeTestCase):
    """Q2 (MANDAT-19) : level_sync et catalogue_sync n'ont plus de ligne planifiée.

    Leurs cibles campus n'existent pas (D-ADM-CATALOGUE-SYNC-ABSENT-01) ; elles
    restent des modules exécutables mais aucun scheduler ne doit les porter avant L7.
    """

    ETEINTES = (
        "admission.api.level_sync.sync_levels",
        "admission.api.catalogue_sync.sync_catalogue",
    )

    def test_aucune_entree_scheduler_pour_les_taches_eteintes(self):
        from admission import hooks

        planifiees = [
            job
            for jobs in hooks.scheduler_events.values()
            for job in jobs
        ]
        for tache in self.ETEINTES:
            self.assertNotIn(tache, planifiees)

    def test_gate_recette_ne_les_exige_plus(self):
        from admission.api.recette_check import SCHEDULER_JOBS

        for tache in self.ETEINTES:
            self.assertNotIn(tache, SCHEDULER_JOBS)
