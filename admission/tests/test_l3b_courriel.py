"""MANDAT-19, X-Q5 (Q5, PC1B) — le courriel de félicitations ne porte JAMAIS le matricule.

Q5, tranchée à PC1B : le matricule parvient à l'étudiant avec ses accès, à L7 — pas par le
courriel de l'accusé du pont. X-Q5 (verdict du 15/12) retire la ligne « N° étudiant » de
`send_enrolled` ; `format_matricule` reste pour le back-office ; `bridge.py` n'est pas touché
(il continue de passer `student_id`, désormais ignoré à l'affichage).

La morsure : si la ligne revient dans `send_enrolled`, `test_le_matricule_n_apparait_nulle_part`
rougit (le matricule, brut ou par groupes, retrouvé dans le gabarit).
"""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

MATRICULE = "E261100424"
MATRICULE_GROUPES = "E26 11 0042 4"


def _dossier():
    return frappe._dict(name="L3B-Q5-TEST", first_name="Jeu", last_name="DuPont",
                        programme_label="LIC-MI", email="q5@pont-e8.invalid")


class TestXQ5CourrielSansMatricule(FrappeTestCase):
    def _capture(self, student_id):
        from admission.api import notifications
        with patch("admission.api.notifications.render_candidate_email",
                   return_value="<html>") as gabarit, \
             patch("admission.api.notifications._send_candidate_mail") as envoi:
            notifications.send_enrolled(_dossier(), student_id=student_id)
        self.assertEqual(gabarit.call_count, 1)
        self.assertEqual(envoi.call_count, 1)
        return gabarit.call_args.kwargs

    def test_le_matricule_n_apparait_nulle_part(self):
        """Allumé (l'accusé passe le matricule) : rien de lui ne sort — la morsure X-Q5."""
        contenu = self._capture(MATRICULE)
        tout = repr(contenu)
        self.assertNotIn(MATRICULE, tout)
        self.assertNotIn(MATRICULE_GROUPES, tout)
        self.assertNotIn("N° étudiant", tout)

    def test_les_meta_restent_l_etudiant_et_le_programme(self):
        contenu = self._capture(MATRICULE)
        etiquettes = [m[0] for m in contenu["meta"]]
        self.assertEqual(etiquettes, ["Étudiant", "Programme"])

    def test_sans_matricule_rien_ne_change(self):
        """Éteint (INS directe) : même courriel, mêmes meta."""
        contenu = self._capture(None)
        etiquettes = [m[0] for m in contenu["meta"]]
        self.assertEqual(etiquettes, ["Étudiant", "Programme"])

    def test_format_matricule_reste_pour_le_back_office(self):
        from admission.api.notifications import format_matricule
        self.assertEqual(format_matricule(MATRICULE), MATRICULE_GROUPES)


if __name__ == "__main__":
    unittest.main()
