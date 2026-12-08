"""L3-a (E3) — le réglage de bascule `identity_emitter_enabled`, sous ses deux valeurs.

Éteint (absent, le défaut) = l'admission d'aujourd'hui : le dépôt résout la personne au campus
(503 sinon), aucune assertion d'identité ni de badge ne part. Allumé (geste de L3-b) : le dépôt
n'appelle plus le campus et naît sans `person_id` ; l'identité est affirmée après l'OTP, le badge
student à l'INS (ADM-1, ADM-2).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

PUBLIC = "admission.api.public"
LEGAL = "admission.api.legal"
EM = "admission.api.identity_emitter"


def _depot(allume, personne="PERS-00001"):
    """Le même dépôt, sous la valeur `allume` du réglage. Rend (résultat, résolveur, dict du dossier)."""
    from admission.api.public import create_dossier

    with patch(f"{PUBLIC}.identity_emitter_enabled", return_value=allume), \
            patch(f"{PUBLIC}._resolve_person_from_campus", return_value=personne) as resoudre, \
            patch(f"{PUBLIC}._ensure_fee"), \
            patch(f"{PUBLIC}._generate_token", return_value="tok123"), \
            patch(f"{PUBLIC}._hash", return_value="hashed"), \
            patch(f"{PUBLIC}.now_datetime", return_value="2026-06-09 15:00:00"), \
            patch(f"{LEGAL}._record_consent", return_value="CONS-001"), \
            patch(f"{LEGAL}._get_active_legal_document", return_value=MagicMock(name="LEGAL")), \
            patch(f"{PUBLIC}._session_doc") as session_doc, \
            patch(f"{PUBLIC}.frappe") as mf:
        session = MagicMock()
        session.programme_code, session.programme_label = "LIS", "Licence Sciences"
        session.name, session.is_open, session.closes_on = "SES-001", 1, None
        session_doc.return_value = session
        mf.db.exists.return_value = True
        mf.db.get_value.return_value = "LIS"
        mf.request = None
        mf.form_dict = {
            "session": "SES-001", "level_code": "LIS-L1",
            "consent_data_processing": True, "consent_cgv": True,
            "identite": {"prenom": "Test", "nom": "User", "email": "t@t.com", "tel": "+22990112233",
                         "date_of_birth": "2000-01-01"},
        }
        dossier = MagicMock()
        dossier.name, dossier.status, dossier.bac_date, dossier.pieces = "CAN-L3A-1", "BRO", None, []
        mf.get_doc.return_value = dossier
        mf.get_all.return_value = []
        resultat = create_dossier()
        cree = [c.args[0] for c in mf.get_doc.call_args_list
                if c.args and isinstance(c.args[0], dict) and c.args[0].get("doctype") == "Admission Applicant"]
    return resultat, resoudre, (cree[0] if cree else None)


class TestL3ABasculeDepot(FrappeTestCase):
    def test_eteint_le_depot_resout_la_personne_au_campus(self):
        resultat, resoudre, cree = _depot(allume=False)
        self.assertTrue(resultat["ok"], resultat)
        resoudre.assert_called_once()
        self.assertEqual(cree["person_id"], "PERS-00001")

    def test_eteint_campus_injoignable_503(self):
        resultat, resoudre, cree = _depot(allume=False, personne=None)
        self.assertFalse(resultat["ok"])
        self.assertEqual(resultat["error"]["code"], "PERSON_RESOLUTION_FAILED")
        self.assertIsNone(cree, "aucun dossier créé sans personne, réglage éteint")

    def test_allume_le_depot_n_appelle_pas_le_campus(self):
        resultat, resoudre, cree = _depot(allume=True, personne=None)
        self.assertTrue(resultat["ok"], resultat)
        resoudre.assert_not_called()
        self.assertIsNone(cree["person_id"])


class TestL3ABasculeEmetteur(FrappeTestCase):
    def test_le_defaut_est_eteint(self):
        from admission.api._config import identity_emitter_enabled
        with patch.dict(frappe.local.conf, {}, clear=False):
            frappe.local.conf.pop("identity_emitter_enabled", None)
            self.assertFalse(identity_emitter_enabled())
        with patch.dict(frappe.local.conf, {"identity_emitter_enabled": 1}):
            self.assertTrue(identity_emitter_enabled())

    def test_eteint_rien_n_est_emis(self):
        from admission.api import identity_emitter as em
        with patch(f"{EM}.identity_emitter_enabled", return_value=False), \
                patch("frappe.enqueue") as file_, patch.object(em.frappe, "get_all") as lire:
            em.enqueue_identity_assertion("CAN-L3A-1")
            em.enqueue_student_badge_assertion("CAN-L3A-1")
            self.assertEqual(em.redrive_identity_assertions(), {"redriven": 0, "disabled": True})
            self.assertEqual(em.redrive_student_badge_assertions(), {"redriven": 0, "disabled": True})
            file_.assert_not_called()
            lire.assert_not_called()

    def test_allume_l_identite_et_le_badge_partent(self):
        from admission.api import identity_emitter as em
        with patch(f"{EM}.identity_emitter_enabled", return_value=True), patch("frappe.enqueue") as file_:
            em.enqueue_identity_assertion("CAN-L3A-1")
            em.enqueue_student_badge_assertion("CAN-L3A-1")
            taches = [c.args[0] for c in file_.call_args_list]
            self.assertEqual(taches, [em._send_identity_assertion, em._send_student_badge_assertion])


class TestL3ABasculeSonde(FrappeTestCase):
    def test_la_sonde_dit_le_mode(self):
        from admission.api import recette_check as rc
        with patch("admission.api._config.identity_emitter_enabled", return_value=False):
            statut, detail = rc._check_identity_emitter_mode()
            self.assertEqual(statut, rc.PASS)
            self.assertIn("éteint", detail)
        with patch("admission.api._config.identity_emitter_enabled", return_value=True):
            self.assertIn("allumé", rc._check_identity_emitter_mode()[1])
        self.assertIn("MODE-identity-emitter", [c[0] for c in rc.CHECKS])

    def test_la_forge_locale_juge_selon_le_mode(self):
        from admission.api import recette_check as rc
        with patch.dict(frappe.local.conf, {"allow_local_person_resolution": 1}):
            with patch("admission.api._config.identity_emitter_enabled", return_value=False):
                self.assertEqual(rc._check_local_person()[0], rc.FAIL)  # comme aujourd'hui
            with patch("admission.api._config.identity_emitter_enabled", return_value=True):
                self.assertEqual(rc._check_local_person()[0], rc.WARN)  # inerte, allumé
