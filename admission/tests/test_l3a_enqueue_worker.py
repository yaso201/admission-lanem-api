"""L3-a, C-1.1 (D-ADM-ENQUEUE-RETRY-01) — chaque tâche mise en file s'exécute comme le worker l'exécute.

`frappe.enqueue` consomme ses propres paramètres et passe **tout le reste** à la tâche ; le worker
appelle ensuite `method(**kwargs)` (`frappe/utils/background_jobs.py`, `execute_job`). Un paramètre
inconnu d'`enqueue` — `retry=3` — arrive donc à la tâche, qui meurt en `TypeError` avant tout
marquage du dossier. `enqueue(now=True)` ne le montre pas : il passe par `frappe.call`, qui filtre
les arguments selon la signature. Ces tests rejouent donc l'appel comme le worker, avec la
signature réelle d'`enqueue`.

Avant la correction, les quatre premiers échouent sur « unexpected keyword argument 'retry' ».
"""

from __future__ import annotations

import inspect
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import background_jobs

_ENQUEUE = inspect.signature(background_jobs.enqueue)
_INCONNU = "L3A-ENQ-INEXISTANT"


def _mises_en_file(declencheur, *args):
    """Appelle `declencheur(*args)` avec un `frappe.enqueue` qui ne fait que noter : pour chaque
    mise en file, la tâche et les arguments qu'elle recevra du worker."""
    notees = []

    def noter(*a, **kw):
        lie = _ENQUEUE.bind(*a, **kw)
        notees.append((lie.arguments["method"], dict(lie.arguments.get("kwargs", {}))))

    with patch("frappe.enqueue", side_effect=noter):
        declencheur(*args)
    return notees


def _jouer_comme_le_worker(method, kwargs):
    """`execute_job` : `method(**kwargs)`, sans filtre. Un dossier inconnu peut lever
    `DoesNotExistError` : la tâche est alors entrée dans son corps, ce que l'on vérifie."""
    try:
        return method(**kwargs)
    except frappe.DoesNotExistError:
        return "corps atteint"


class TestL3AEnqueueCommeLeWorker(FrappeTestCase):
    def _verifier(self, declencheur):
        notees = _mises_en_file(declencheur, _INCONNU)
        self.assertEqual(len(notees), 1, "une mise en file attendue")
        method, kwargs = notees[0]
        self.assertNotIn("retry", kwargs, "paramètre inconnu de frappe.enqueue, passé à la tâche")
        inspect.signature(method).bind(**kwargs)  # TypeError si la tâche ne l'accepte pas
        _jouer_comme_le_worker(method, kwargs)

    def test_pont_inscription(self):
        from admission.api.bridge import enqueue_bridge_notification
        self._verifier(enqueue_bridge_notification)

    def test_controle_croise_uf(self):
        from admission.api.bridge import enqueue_double_check
        self._verifier(enqueue_double_check)

    def test_assertion_identite(self):
        from admission.api.identity_emitter import enqueue_identity_assertion
        with patch("admission.api.identity_emitter.identity_emitter_enabled", return_value=True):
            self._verifier(enqueue_identity_assertion)

    def test_badge_student(self):
        from admission.api.identity_emitter import enqueue_student_badge_assertion
        with patch("admission.api.identity_emitter.identity_emitter_enabled", return_value=True):
            self._verifier(enqueue_student_badge_assertion)

    def test_reprise_horaire_cablee_alerte_quotidienne(self):
        """Le réessai est la reprise : horaire pour le pont et l'émetteur ; l'alerte reste quotidienne."""
        hooks = frappe.get_hooks("scheduler_events") or {}
        horaire, quotidien = hooks.get("hourly") or [], hooks.get("daily") or []
        for job in ("admission.api.bridge.redrive_bridge_notifications_hourly",
                    "admission.api.identity_emitter.redrive_identity_assertions",
                    "admission.api.identity_emitter.redrive_student_badge_assertions"):
            self.assertIn(job, horaire)
        self.assertIn("admission.api.bridge.redrive_bridge_notifications", quotidien)

    def test_reprise_horaire_sans_alerte(self):
        from admission.api import bridge
        with patch.object(bridge, "_alert_unbridged_inscriptions") as alerte, \
                patch.object(bridge, "_send_bridge_notification", side_effect=Exception("campus coupé")), \
                patch.object(bridge.frappe, "get_all", return_value=["CAN-L3A-1"]):
            self.assertEqual(bridge.redrive_bridge_notifications_hourly()["remaining"], 1)
            alerte.assert_not_called()
            self.assertEqual(bridge.redrive_bridge_notifications()["remaining"], 1)
            alerte.assert_called_once_with(1)

    def test_chaque_envoi_compte_un_essai(self):
        """`bridge_attempts` compte chaque envoi réel, réussi ou non ; l'erreur reste sur le dossier."""
        from admission.api.bridge import _mark_bridge
        with patch.object(frappe.db, "commit"):
            doc = frappe.get_doc({"doctype": "Admission Applicant", "status": "BRO",
                                  "first_name": "Essai", "last_name": "Pont", "email": "l3a-essai@x.bj"})
            doc.insert(ignore_permissions=True, ignore_mandatory=True)
            _mark_bridge(doc.name, ok=False, error="campus coupé")
            _mark_bridge(doc.name, ok=False, error="campus coupé")
            essais, erreur = frappe.db.get_value("Admission Applicant", doc.name,
                                                 ["bridge_attempts", "bridge_last_error"])
            self.assertEqual((essais, erreur), (2, "campus coupé"))
            _mark_bridge(doc.name, ok=True)
            essais, notifie, erreur = frappe.db.get_value(
                "Admission Applicant", doc.name, ["bridge_attempts", "bridge_notified", "bridge_last_error"])
            self.assertEqual((essais, notifie, erreur), (3, 1, None))

    def test_aucune_mise_en_file_de_l_admission_ne_porte_retry(self):
        """Garde large : aucun `retry=` dans un appel `frappe.enqueue` du code de l'admission."""
        import ast
        import os

        import admission

        racine = os.path.dirname(admission.__file__)
        fautifs = []
        for dossier, _, fichiers in os.walk(racine):
            if os.sep + "tests" in dossier:
                continue
            for nom in fichiers:
                if not nom.endswith(".py"):
                    continue
                chemin = os.path.join(dossier, nom)
                with open(chemin, encoding="utf-8") as f:
                    arbre = ast.parse(f.read(), chemin)
                for noeud in ast.walk(arbre):
                    if (isinstance(noeud, ast.Call) and isinstance(noeud.func, ast.Attribute)
                            and noeud.func.attr == "enqueue"
                            and any(k.arg == "retry" for k in noeud.keywords)):
                        fautifs.append(f"{os.path.relpath(chemin, racine)}:{noeud.lineno}")
        self.assertEqual(fautifs, [])
