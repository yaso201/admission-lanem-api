# seme-pont.py — le jeu d'essai du pont (MANDAT-19, E8 / X-S) : un dossier par état et par issue.
#
# Usage : cd <bench>/sites && <bench>/env/bin/python <app>/scripts/recette-pont/seme-pont.py <site>
#         (PONT_REGISTRE=1 ajoute E8-07, l'admis déjà au registre synthétique du campus — E5-bis)
#
# Après la bascule, un dossier naît SANS person_id : l'assertion d'identité le résout (rien n'est forgé ici).
# Sept cas, préfixe E8-, adresses fictives @pont-e8.invalid, AUCUNE donnée personnelle :
#   E8-01  BRO, OTP vérifié            → l'assertion d'identité doit le résoudre
#   E8-02  BRO, OTP non vérifié        → rien ne doit partir
#   E8-03  BRO, anonymisé              → rien ne doit partir
#   E8-04  ACC, OTP vérifié            → l'identité seule (pas d'inscription)
#   E8-05  ACC prêt à l'inscription (frais 2 payé, consentement DATA_TRANSFER), niveau RÉEL
#          → INS : cascade complète (personne, étudiant, matricule, accusé)
#   E8-06  ACC prêt, niveau INCONNU du campus (LIC-MI-L9) → le campus refuse `level_unknown`,
#          le dossier reste « matricule en attente », pas d'accusé
#   E8-07  (PONT_REGISTRE=1) ACC prêt, niveau réel, personne déjà au registre du campus
#          → E5-bis : le matricule du registre est repris, JAMAIS un second tirage
# Rejouable : refuse si des dossiers E8- existent déjà (jouer-pont.sh purger d'abord).
import os
import sys

import frappe

SITE = sys.argv[1]
# Revue du 15/12 : garde PROPRE au semeur — lancé hors jouer-pont.sh avec un autre site (la production,
# un banc gelé), il n'écrit rien. Seuls les sites du jeu sont acceptés.
if "/" in SITE or ".." in SITE or " " in SITE or not (SITE == "admission-l3b" or SITE.startswith("admission-pont")
                                                      or SITE.startswith("admission-l3b-")):
    sys.exit(f"ARRÊT : site refusé pour le semeur : {SITE} (admission-l3b ou admission-pont*)")
frappe.init(site=SITE)
frappe.connect()
frappe.set_user("Administrator")

if frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"]}):
    sys.exit("ARRÊT : des dossiers E8- existent déjà — « jouer-pont.sh purger » d'abord")

SESSION = "SES-PONT-E8"
if not frappe.db.exists("Admission Session", SESSION):
    frappe.get_doc({
        "doctype": "Admission Session", "session_code": SESSION, "label": "Session du jeu du pont (E8)",
        "programme_code": "LIC-MI", "programme_label": "Licence Mathématiques-Informatique",
        "academic_year": "2026-2027", "opens_on": "2026-09-01", "closes_on": "2027-01-31",
        "bac_results_date": "2026-07-15", "application_fee_xof": 25000,
    }).insert(ignore_permissions=True, ignore_mandatory=True)

LEGAL = frappe.db.get_value("Admission Legal Document",
                            {"document_type": "DATA_TRANSFER_CONSENT", "is_active": 1}, "name")
if not LEGAL:
    sys.exit("ARRÊT : aucun texte légal DATA_TRANSFER_CONSENT actif sur ce site (les graines du site le posent)")

CAS = [
    # (suffixe, statut, otp, anonymise, niveau, pret_a_inscrire)
    ("01", "BRO", 1, 0, "LIC-MI-L1", False),
    ("02", "BRO", 0, 0, "LIC-MI-L1", False),
    ("03", "BRO", 0, 1, "LIC-MI-L1", False),
    ("04", "ACC", 1, 0, "LIC-MI-L1", False),
    ("05", "ACC", 1, 0, "LIC-MI-L1", True),
    ("06", "ACC", 1, 0, "LIC-MI-L9", True),   # niveau inconnu du campus, programme connu
]
if os.environ.get("PONT_REGISTRE") == "1":
    CAS.append(("07", "ACC", 1, 0, "LIC-MI-L1", True))

for suffixe, statut, otp, anonyme, niveau, pret in CAS:
    nom = f"E8-{suffixe}"
    doc = frappe.get_doc({
        "doctype": "Admission Applicant", "status": "BRO",
        "first_name": "Jeu", "last_name": f"DuPont-{suffixe}",
        "email": f"e8-cas-{suffixe}@pont-e8.invalid", "phone": "+22990000000",
        "date_of_birth": "2005-01-01",
    })
    doc.insert(ignore_permissions=True, ignore_mandatory=True, set_name=nom)
    frappe.db.set_value("Admission Applicant", nom,
                        {"status": statut, "session": SESSION,
                         "programme_code": "LIC-MI", "programme_label": "LIC-MI",
                         "level_code": niveau, "anonymized": anonyme,
                         "otp_verified": otp, "person_id": "",
                         "person_resolved": 0, "bridge_notified": 0},
                        update_modified=False)
    if pret:  # les deux gates de l'inscription : frais 2 payé, consentement DATA_TRANSFER
        fee = frappe.get_doc({"doctype": "Applicant Fee", "applicant": nom, "session": SESSION,
                              "fee_type": "enrollment", "amount_xof": 150000,
                              "status": "Paid"}).insert(ignore_permissions=True, ignore_mandatory=True)
        frappe.get_doc({"doctype": "Applicant Fee Payment", "applicant_fee": fee.name,
                        "applicant": nom, "payment_mode": "Online", "amount_xof": 150000,
                        "payment_status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True)
        frappe.get_doc({"doctype": "Admission Consent Record", "applicant": nom,
                        "consent_type": "DATA_TRANSFER", "legal_document": LEGAL,
                        "version_hash": "jeu-du-pont", "accepted_at": frappe.utils.now(),
                        }).insert(ignore_permissions=True, ignore_mandatory=True)

frappe.db.commit()
n = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"]})
otp_n = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"], "otp_verified": 1})
prets = frappe.db.count("Applicant Fee",
                        {"applicant": ["like", "E8-%"], "fee_type": "enrollment", "status": "Paid"})
print(f"semé : {n} dossiers E8- ({otp_n} OTP vérifiés, {prets} prêts à l'inscription), session {SESSION}, "
      f"personne jamais forgée (person_id vide partout)")
frappe.destroy()
