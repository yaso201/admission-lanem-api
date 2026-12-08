"""L3-a (MANDAT-17) — D-ADM-ANONYMISATION-DOB-01 : le pont et l'assertion d'identité
transportent la date de naissance ; l'anonymisation d'un dossier l'efface (`user_data_fields`,
champ Date → NULL par la redaction typée de `retention.anonymize_applicant`)."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase


class TestL3AAnonymisationDateDeNaissance(FrappeTestCase):
    def test_la_date_de_naissance_est_declaree_et_effacee(self):
        from admission.api.retention import _pii_fields, anonymize_applicant
        self.assertIn("date_of_birth", _pii_fields("Admission Applicant"))
        doc = frappe.get_doc({
            "doctype": "Admission Applicant", "status": "BRO", "first_name": "Ama", "last_name": "Koffi",
            "email": f"l3a-{frappe.generate_hash(length=8)}@test.invalid", "date_of_birth": "2004-05-06",
        })
        doc.insert(ignore_permissions=True, ignore_mandatory=True,
                   set_name=f"L3A-ANO-{frappe.generate_hash(length=8)}")
        with patch.object(frappe.db, "commit"):
            anonymize_applicant(doc.name)
        apres = frappe.db.get_value("Admission Applicant", doc.name,
                                    ["date_of_birth", "first_name", "anonymized"], as_dict=True)
        self.assertIsNone(apres.date_of_birth)
        self.assertEqual(apres.first_name, "[REDACTED]")
        self.assertEqual(apres.anonymized, 1)
