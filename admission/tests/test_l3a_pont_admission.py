"""L3-a (MANDAT-17, lot 3) — le pont de l'admission sous les deux valeurs du réglage
`identity_emitter_enabled` (plan §2.3 ; VERDICT-MANDAT-17-PC1 Q5, Q-M-5 ; contrat
`L3A/CONTRAT-PONT-INSCRIPTION.md`).

- **Éteint** (défaut, la production d'aujourd'hui) : le pont part comme avant ; tout statut de
  succès l'acquitte ; le courriel de félicitations part à l'INS (`staff.enroll`), sans numéro ;
  ni badge ni courriel à l'accusé. Un matricule reçu est gardé.
- **Allumé** : rien ne part sans `person_id` ; sans matricule dans l'accusé (cascade du campus
  rejetée), le dossier reste « matricule en attente » ; avec lui : accusé, matricule gardé,
  courriel avec le matricule, puis badge `student` dans la même tâche — **une seule fois**, même
  si deux tâches du même dossier se croisent.
- Dans les deux modes : `event_id` = `admission:inscription:<dossier>` dans le contenu.

Le campus est simulé au niveau de `requests.post` (aucun appel réseau). Le commit du flux est
neutralisé côté harnais, sauf dans le test des deux tâches, qui valide et nettoie lui-même.
"""

import itertools
import threading
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from admission.api import bridge
from admission.api import identity_emitter as em

BRIDGE = "admission.api.bridge"
STAFF = "admission.api.staff"
CFG = {"url": "https://campus.test.invalid", "token": "test-jeton"}
MAT = "E261100424"   # matricule fictif (exemple de clé de Luhn du mandat)


def _reponse(message, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = {"message": message}
    r.raise_for_status.return_value = None
    return r


def _accuse(nom, student=MAT, cascade="created", status="created_and_ins"):
    return {"status": status, "dossier_id": nom, "event_id": bridge.inscription_event_id(nom),
            "student_applicant": "EDU-APP-L3A-1", "student": student,
            "cascade": {"status": cascade, "integration_log": "ILOG-L3A-1", "errors": []},
            "program_enrollment": "EDU-ENR-L3A-1" if student else None}


class Campus:
    """Le campus simulé : répond au pont et au récepteur d'identité ; garde les appels."""

    def __init__(self, accuse=None, badge_exc=None, rendez_vous=None):
        self.accuse, self.badge_exc, self.rendez_vous = accuse, badge_exc, rendez_vous
        self.pont, self.badges = [], []

    def __call__(self, url, json=None, headers=None, timeout=None):
        if url.endswith(bridge.CAMPUS_INSCRIPTION_ENDPOINT):
            self.pont.append(json)
            if self.rendez_vous:
                self.rendez_vous.wait(timeout=30)   # les deux tâches ont posté avant tout accusé
            return _reponse(self.accuse(json["dossier_id"]))
        if url.endswith(em.IDENTITY_ROUTE):
            self.badges.append(json)
            if self.badge_exc:
                raise self.badge_exc
            return _reponse({"name": "PA-STU-L3A", "affiliation_type": "student", "source": "campus",
                             "is_copy": 0, "status": "active"})
        raise AssertionError(f"appel inattendu : {url}")


def _dossier(person_id="PERS-00042", differe=None, **kw):
    """Un dossier INS (posé en base, sans passer la transition : le pont est appelé directement).
    `differe` : l'INS a différé courriel et double contrôle à l'accusé (`ins_deferred_to_ack`) ;
    par défaut, comme le contrôleur, selon le réglage du moment."""
    if differe is None:
        from admission.api._config import identity_emitter_enabled
        differe = identity_emitter_enabled()
    doc = frappe.get_doc({
        "doctype": "Admission Applicant", "status": "BRO",
        "first_name": "Ama", "last_name": "Koffi",
        "email": kw.get("email", f"l3a-{frappe.generate_hash(length=8)}@test.invalid"),
        "phone": "+22990000000", "date_of_birth": "2005-01-01",
        "person_id": person_id,
    })
    doc.insert(ignore_permissions=True, ignore_mandatory=True,
               set_name=f"L3A-ADM-{frappe.generate_hash(length=8)}")
    frappe.db.set_value("Admission Applicant", doc.name,
                        {"status": "INS", "ins_deferred_to_ack": 1 if differe else 0},
                        update_modified=False)
    return doc.name


def _champ(nom, champ):
    return frappe.db.get_value("Admission Applicant", nom, champ)


class _Base(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for cible in (patch.object(frappe.db, "commit"),
                      patch(f"{BRIDGE}._get_campus_config", return_value=CFG),
                      patch("admission.api.identity_emitter._get_campus_config", return_value=CFG)):
            cible.start()
            self.addCleanup(cible.stop)
        # Le double contrôle UF n'est pas mis en file réelle ; le test voit s'il est demandé.
        double = patch(f"{BRIDGE}.enqueue_double_check")
        self.double_controle = double.start()
        self.addCleanup(double.stop)

    def _mode(self, allume):
        """Le réglage réel du site, posé le temps du test."""
        conf = patch.dict(frappe.local.conf, {})
        conf.start()
        self.addCleanup(conf.stop)
        frappe.local.conf.pop("identity_emitter_enabled", None)
        if allume:
            frappe.local.conf["identity_emitter_enabled"] = 1

    def _envoyer(self, nom, campus):
        with patch("requests.post", new=campus), patch("frappe.sendmail") as courriel:
            resultat = bridge._send_bridge_notification(nom)
        return resultat, courriel


class TestL3APontEteint(_Base):
    def setUp(self):
        super().setUp()
        self._mode(allume=False)

    def test_eteint_le_pont_part_comme_avant_avec_event_id(self):
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d, student=None, cascade="rejected"))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat["message"]["status"], "created_and_ins")
        self.assertEqual(len(campus.pont), 1)
        self.assertEqual(campus.pont[0]["event_id"], f"admission:inscription:{nom}")
        self.assertEqual(campus.pont[0]["dossier_id"], nom)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)       # tout succès acquitte (inchangé)
        self.assertFalse(_champ(nom, "student_matricule"))
        self.assertEqual(campus.badges, [])                        # ni badge
        courriel.assert_not_called()                               # ni courriel à l'accusé
        self.double_controle.assert_not_called()                   # il est parti à l'INS

    def test_eteint_une_ins_faite_allume_recoit_a_l_accuse_ce_qu_elle_a_differe(self):
        """Revue de code (A3, A5) : INS faite réglage allumé, réglage éteint depuis — l'accusé
        envoie le courriel différé (sans porter le matricule, X-Q5 ; le matricule reçu va au
        dossier) et le double contrôle, pas de badge."""
        nom = _dossier(differe=True)
        campus = Campus(accuse=lambda d: _accuse(d))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat["message"]["student"], MAT)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        self.assertEqual(_champ(nom, "student_matricule"), MAT)
        courriel.assert_called_once()
        # X-T : le courriel différé confirme aussi sans le matricule (X-Q5) ; le matricule reçu
        # reste au dossier (student_matricule, affirmé ci-dessus).
        self.assertNotIn("E26 11 0042 4", courriel.call_args.kwargs["message"])
        self.double_controle.assert_called_once_with(nom)
        self.assertEqual(campus.badges, [])

    def test_eteint_un_matricule_recu_est_garde(self):
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d))
        _, courriel = self._envoyer(nom, campus)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        self.assertEqual(_champ(nom, "student_matricule"), MAT)
        self.assertEqual(campus.badges, [])
        courriel.assert_not_called()


class TestL3APontAllume(_Base):
    def setUp(self):
        super().setUp()
        self._mode(allume=True)

    def test_allume_sans_person_id_rien_ne_part(self):
        nom = _dossier(person_id=None)
        campus = Campus(accuse=lambda d: _accuse(d))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat, {"status": "waiting_person_id"})
        self.assertEqual(campus.pont, [])
        self.assertEqual(_champ(nom, "bridge_notified"), 0)
        self.assertEqual(_champ(nom, "bridge_attempts"), 0)        # aucun envoi compté
        courriel.assert_not_called()

    def test_allume_accuse_sans_matricule_le_dossier_attend(self):
        """Q5 : le campus a pris l'inscription, sa cascade a été rejetée : pas d'accusé, pas de
        courriel, pas de badge ; la reprise renverra le même contenu."""
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d, student=None, cascade="rejected"))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat["status"], "matricule_pending")
        self.assertEqual(_champ(nom, "bridge_notified"), 0)
        self.assertTrue(_champ(nom, "bridge_last_error").startswith("matricule en attente"))
        self.assertIn("rejected", _champ(nom, "bridge_last_error"))
        self.assertFalse(_champ(nom, "student_matricule"))
        self.assertEqual(_champ(nom, "bridge_attempts"), 1)
        self.assertEqual(campus.badges, [])
        courriel.assert_not_called()

    def test_allume_l_accuse_porte_le_matricule_le_courriel_et_le_badge(self):
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat["message"]["student"], MAT)
        self.assertEqual(campus.pont[0]["event_id"], f"admission:inscription:{nom}")
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        self.assertIsNone(_champ(nom, "bridge_last_error"))
        self.assertEqual(_champ(nom, "student_matricule"), MAT)
        # Le courriel de félicitations, une fois — sans le matricule (X-Q5, X-T) : le matricule
        # reste à l'accusé (resultat["message"]["student"]) et au dossier, affirmés ci-dessus.
        courriel.assert_called_once()
        envoi = courriel.call_args.kwargs
        self.assertEqual(envoi["subject"], "Votre inscription à LaNEM est confirmée")
        self.assertNotIn("E26 11 0042 4", envoi["message"])       # X-T : ni par groupes (D-MATRICULE-04)
        # Puis le badge student, dans la même tâche, après l'accusé (ADM-2).
        self.assertEqual(len(campus.badges), 1)
        self.assertIn(f"admission:add_student:{nom}", campus.badges[0]["payload"])
        self.assertEqual(_champ(nom, "student_badge_asserted"), 1)
        # Et le double contrôle UF, différé de l'INS à l'accusé (revue de code, A5).
        self.double_controle.assert_called_once_with(nom)

    def test_allume_une_ins_faite_eteint_n_a_ni_second_courriel_ni_second_double_controle(self):
        """Revue de code (A3) : INS faite réglage éteint (courriel et double contrôle partis à
        l'INS), réglage allumé depuis — l'accusé pose le matricule et le badge, rien d'autre."""
        nom = _dossier(differe=False)
        campus = Campus(accuse=lambda d: _accuse(d))
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat["message"]["student"], MAT)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        courriel.assert_not_called()
        self.double_controle.assert_not_called()
        self.assertEqual(len(campus.badges), 1)

    def test_allume_le_rejeu_ne_renvoie_ni_courriel_ni_badge(self):
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d))
        self._envoyer(nom, campus)
        resultat, courriel = self._envoyer(nom, campus)
        self.assertEqual(resultat, {"status": "already_notified"})
        self.assertEqual(len(campus.pont), 1)
        self.assertEqual(len(campus.badges), 1)
        courriel.assert_not_called()

    def test_allume_l_accuse_ne_se_pose_qu_une_fois(self):
        nom = _dossier()
        with patch("admission.api.notifications.send_enrolled") as courriel:
            self.assertTrue(bridge._accuser(nom, MAT))
            self.assertFalse(bridge._accuser(nom, MAT))
        courriel.assert_called_once()
        self.assertEqual(courriel.call_args.kwargs["student_id"], MAT)
        self.assertEqual(_champ(nom, "bridge_attempts"), 1)

    def test_allume_badge_en_panne_l_accuse_tient(self):
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d), badge_exc=requests.ConnectionError("registre coupé"))
        resultat, courriel = self._envoyer(nom, campus)           # ne lève pas
        self.assertEqual(resultat["message"]["student"], MAT)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        courriel.assert_called_once()
        self.assertEqual(_champ(nom, "student_badge_asserted"), 0)
        self.assertTrue(_champ(nom, "student_badge_error").startswith("réseau"))
        # La reprise horaire des badges le reprend (matricule reçu).
        with patch(f"{em.__name__}.enqueue_student_badge_assertion") as file_:
            em.redrive_student_badge_assertions()
        self.assertIn(nom, {c.args[0] for c in file_.call_args_list})

    def test_allume_identite_en_revue_le_pont_le_dit_et_alerte_une_fois(self):
        """Revue de code (A2) : l'identité en revue humaine au campus n'est pas une attente
        ordinaire — le dossier le dit (`bridge_last_error`), l'alerte part une fois ; rien ne
        part, aucun essai n'est compté, la reprise ne le compte pas comme répliqué."""
        nom = _dossier(person_id=None)
        frappe.db.set_value("Admission Applicant", nom, "person_review_queued", 1, update_modified=False)
        campus = Campus(accuse=lambda d: _accuse(d))
        with patch(f"{BRIDGE}.log_event") as journal:
            premier, courriel = self._envoyer(nom, campus)
            second, _ = self._envoyer(nom, campus)
        self.assertEqual(premier, {"status": "waiting_identity_review"})
        self.assertEqual(second, {"status": "waiting_identity_review"})
        self.assertEqual(campus.pont, [])
        courriel.assert_not_called()
        self.assertTrue(_champ(nom, "bridge_last_error").startswith("identité en revue au campus"))
        self.assertEqual(_champ(nom, "bridge_attempts"), 0)
        self.assertEqual(_champ(nom, "bridge_notified"), 0)
        alertes = [c for c in journal.call_args_list if c.kwargs.get("alert_type") == "bridge_inscription"]
        self.assertEqual(len(alertes), 1, journal.call_args_list)
        self.assertIn("waiting_identity_review", bridge.EN_ATTENTE_STATUSES)

    def test_allume_une_erreur_imprevue_du_badge_ne_defait_pas_l_accuse(self):
        """Revue de code (A6) : après l'accusé, une erreur du badge autre que réseau ne remonte
        pas (l'accusé est validé) ; elle est tracée en Error Log."""
        nom = _dossier()
        campus = Campus(accuse=lambda d: _accuse(d))
        with patch(f"{em.__name__}._send_student_badge_assertion", side_effect=KeyError("imprévu")), \
             patch.object(frappe.db, "rollback"), patch("frappe.log_error") as trace:
            try:
                resultat, courriel = self._envoyer(nom, campus)
            except KeyError:
                self.fail("l'erreur imprévue du badge remonte après l'accusé")
        self.assertEqual(resultat["message"]["student"], MAT)
        self.assertEqual(_champ(nom, "bridge_notified"), 1)
        self.assertEqual(_champ(nom, "student_matricule"), MAT)
        courriel.assert_called_once()
        trace.assert_called_once()
        self.assertIn(nom, trace.call_args.kwargs["title"])


class TestL3APontDeuxTaches(FrappeTestCase):
    """Deux tâches du même dossier (la mise en file de l'INS et la reprise horaire) qui se
    croisent, sur deux connexions : le campus leur rend le même matricule ; un seul accusé, un
    seul courriel, un seul badge."""

    def test_deux_taches_un_seul_courriel_un_seul_badge(self):
        nom = _dossier(differe=True)   # INS faite réglage allumé
        frappe.db.commit()
        site, sites_path = frappe.local.site, frappe.local.sites_path
        depart, resultats, erreurs, courriels = threading.Barrier(2), [], [], []
        campus = Campus(accuse=lambda d: _accuse(d), rendez_vous=threading.Barrier(2))

        def tache():
            frappe.init(site=site, sites_path=sites_path)
            frappe.connect()
            try:
                depart.wait(timeout=30)
                resultats.append(bridge._send_bridge_notification(nom))
            except Exception as exc:   # rendu au fil principal
                erreurs.append(repr(exc))
            finally:
                frappe.destroy()

        try:
            with patch(f"{BRIDGE}.identity_emitter_enabled", return_value=True), \
                 patch(f"{BRIDGE}.enqueue_double_check") as double_controle, \
                 patch(f"{BRIDGE}._get_campus_config", return_value=CFG), \
                 patch("admission.api.identity_emitter._get_campus_config", return_value=CFG), \
                 patch("requests.post", new=campus), \
                 patch("admission.api.notifications.send_enrolled",
                       side_effect=lambda app, student_id=None: courriels.append(student_id)):
                fils = [threading.Thread(target=tache) for _ in range(2)]
                for f in fils:
                    f.start()
                for f in fils:
                    f.join(timeout=120)
            frappe.db.commit()   # un instantané neuf : ce que les deux tâches ont validé
            self.assertEqual(erreurs, [])
            self.assertEqual(len(campus.pont), 2)                  # les deux ont posté
            self.assertEqual(sorted(r.get("status", "accuse") for r in resultats),
                             ["accuse", "already_notified"], resultats)
            self.assertEqual(courriels, [MAT])                     # un seul courriel
            self.assertEqual(len(campus.badges), 1)                # un seul badge
            double_controle.assert_called_once_with(nom)           # un seul double contrôle
            self.assertEqual(_champ(nom, "bridge_notified"), 1)
            self.assertEqual(_champ(nom, "bridge_attempts"), 1)
            self.assertEqual(_champ(nom, "student_matricule"), MAT)
            self.assertEqual(_champ(nom, "student_badge_asserted"), 1)
        finally:
            for doctype, filtre in (("Version", {"ref_doctype": "Admission Applicant", "docname": nom}),
                                    ("Comment", {"reference_doctype": "Admission Applicant",
                                                 "reference_name": nom})):
                frappe.db.delete(doctype, filtre)
            frappe.delete_doc("Admission Applicant", nom, force=True, ignore_permissions=True)
            frappe.db.commit()


class TestL3ARepriseDuPont(TestCase):
    """La reprise compte les dossiers en attente (person_id, revue, matricule) et ceux que rien
    n'a fait partir comme non répliqués (revue de code, A4) ; sans campus configuré, elle se tait
    comme aujourd'hui ; au-delà de son budget de temps, elle rend la main (A7)."""

    @patch(f"{BRIDGE}._alert_unbridged_inscriptions")
    @patch(f"{BRIDGE}._send_bridge_notification")
    @patch(f"{BRIDGE}._get_campus_config", return_value=CFG)
    @patch(f"{BRIDGE}.frappe")
    def test_les_attentes_restent_a_repliquer(self, mf, _cfg, envoi, alerte):
        mf.get_all.return_value = ["A", "B", "C", "D", "E"]
        envoi.side_effect = [{"status": "waiting_person_id"}, {"status": "matricule_pending"},
                             {"message": {"status": "created_and_ins", "student": MAT}}, None,
                             {"status": "waiting_identity_review"}]
        resultat = bridge.redrive_bridge_notifications()
        # D (None, campus configuré : la garde de transport a bloqué l'envoi) n'est pas parti.
        self.assertEqual(resultat, {"redriven": 1, "candidates": 5, "remaining": 4})
        alerte.assert_called_once_with(4)

    @patch(f"{BRIDGE}._alert_unbridged_inscriptions")
    @patch(f"{BRIDGE}._send_bridge_notification")
    @patch(f"{BRIDGE}._get_campus_config", return_value=None)
    @patch(f"{BRIDGE}.frappe")
    def test_sans_campus_configure_l_alerte_se_tait_comme_aujourd_hui(self, mf, _cfg, envoi, alerte):
        mf.get_all.return_value = ["A", "B", "C"]
        envoi.side_effect = [None, None, Exception("base coupée")]
        resultat = bridge.redrive_bridge_notifications()
        self.assertEqual(envoi.call_count, 3)                     # chaque dossier vu, comme aujourd'hui
        self.assertEqual(resultat, {"redriven": 0, "candidates": 3, "remaining": 3, "no_config": 2})
        alerte.assert_called_once_with(1)                         # seul l'échec réel alerte

    @patch(f"{BRIDGE}._alert_unbridged_inscriptions")
    @patch(f"{BRIDGE}._send_bridge_notification")
    @patch(f"{BRIDGE}._get_campus_config", return_value=CFG)
    @patch(f"{BRIDGE}.frappe")
    def test_au_dela_du_budget_la_reprise_rend_la_main(self, mf, _cfg, envoi, alerte):
        mf.get_all.return_value = ["A", "B", "C"]
        envoi.return_value = {"message": {"status": "created_and_ins", "student": MAT}}
        temps = itertools.chain([0.0, 0.0], itertools.repeat(10_000.0))
        with patch(f"{BRIDGE}._horloge", side_effect=lambda: next(temps), create=True):
            resultat = bridge.redrive_bridge_notifications()
        envoi.assert_called_once_with("A")
        self.assertEqual(resultat, {"redriven": 1, "candidates": 3, "remaining": 2})
        alerte.assert_called_once_with(2)


class TestL3AMatriculeAffiche(TestCase):
    """D-MATRICULE-04 : le courriel affiche le matricule par groupes ; toute autre valeur telle quelle."""

    def test_format_du_matricule(self):
        from admission.api.notifications import format_matricule
        self.assertEqual(format_matricule("E261100424"), "E26 11 0042 4")
        for brut in ("E2611000429", "STU-0042", "EDU-STU-2026-00001", "", None):
            self.assertEqual(format_matricule(brut), brut)


class TestL3AEnrollCourriel(TestCase):
    """`staff.enroll` : éteint, le courriel part à l'INS ; allumé, le contrôleur marque l'INS
    différée (`ins_deferred_to_ack`) et le courriel attend l'accusé du pont (revue de code, A3)."""

    def _enroll(self, allume):
        app = MagicMock()
        app.name, app.status, app.ins_deferred_to_ack = "CAN-2026-00001", "ACC", 0

        def enregistrer(**_):   # le contrôleur, à la transition INS
            from admission.admission.doctype.admission_applicant.admission_applicant import (
                AdmissionApplicant,
            )
            ancien = MagicMock()
            ancien.status = "ACC"
            app.get_doc_before_save.return_value = ancien
            app.bac_profile, app.validated_scholarships = "", "[]"
            with patch("admission.api._config.identity_emitter_enabled", return_value=allume):
                AdmissionApplicant.validate(app)

        app.save.side_effect = enregistrer
        with patch(f"{STAFF}.frappe") as mf, \
             patch(f"{STAFF}._ok", side_effect=lambda d: {"ok": True, "data": d}), \
             patch("admission.api.public._check_enrollment_fee_paid"), \
             patch("admission.api.legal._require_consent_record"), \
             patch(f"{STAFF}.send_enrolled") as courriel, patch(f"{STAFF}.log_event"):
            mf.db.exists.return_value = True
            mf.get_doc.return_value = app
            from admission.api.staff import enroll
            res = enroll(dossier_id=app.name)
        self.assertEqual(res["data"]["status"], "INS")
        app.save.assert_called_once_with(ignore_permissions=True)
        self.assertEqual(app.ins_deferred_to_ack, 1 if allume else 0)
        return courriel

    def test_eteint_le_courriel_part_a_l_ins(self):
        self._enroll(allume=False).assert_called_once()

    def test_allume_le_courriel_attend_l_accuse(self):
        self._enroll(allume=True).assert_not_called()


class TestL3ADoubleControleDiffere(TestCase):
    """Revue de code (A5) : une INS différée ne met pas le double contrôle UF en file à l'INS
    (person_id peut manquer) ; il part après l'accusé du pont. INS éteinte : à l'INS, comme
    aujourd'hui."""

    def _declencher(self, differe):
        from admission.admission.doctype.admission_applicant.admission_applicant import (
            AdmissionApplicant,
        )
        doc = MagicMock()
        doc.name, doc.ins_deferred_to_ack = "CAN-2026-00001", differe
        with patch(f"{BRIDGE}.enqueue_double_check") as file_:
            AdmissionApplicant._trigger_double_check(doc)
        return file_

    def test_ins_eteinte_le_double_controle_part_a_l_ins(self):
        self._declencher(0).assert_called_once_with("CAN-2026-00001")

    def test_ins_differee_le_double_controle_attend_l_accuse(self):
        self._declencher(1).assert_not_called()
