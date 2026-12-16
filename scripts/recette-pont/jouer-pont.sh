#!/usr/bin/env bash
# jouer-pont.sh — le jeu du pont (MANDAT-19, E8 / X-S) : LE MÊME JEU sur le banc et sur le serveur,
# seule l'adresse du campus change (elle vit dans le site_config, posée par poser_canal / G-19-5).
#
#   jouer-pont.sh semer        le jeu d'essai (seme-pont.py : un dossier par état et par issue, préfixe E8-)
#   jouer-pont.sh identites    la reprise d'identité (redrive), la file drainée, les comptes
#   jouer-pont.sh inscrire     staff.enroll sur les dossiers prêts, la file drainée, les comptes par cas
#   jouer-pont.sh rejouer      l'idempotence : enroll rejoué + reprise du pont — les comptes ne bougent pas
#   jouer-pont.sh retour       le retour arrière : réglage à 0, les comptes
#   jouer-pont.sh etat         les comptes seuls
#   jouer-pont.sh purger       retire les dossiers E8-, leurs pièces et la session SES-PONT-E8
#                              (sites du jeu seulement : admission-l3b et admission-pont*, serveur compris)
#   jouer-pont.sh tout         tout, dans l'ordre, au journal
#
# Préconditions : le site est allumé (identity_emitter_enabled, adresse et jeton posés par poser_canal),
# le campus visé porte le client du pont (approvisionner-pont.sh) et ses référentiels. Sur le serveur :
# compte admission-rec (jamais frappe), site admission-pont, adresse = le nom public de campus-rec à
# travers Access. Sur le banc : site admission-l3b, adresse http://127.0.0.1:8012 (developer_mode).
# AUCUNE donnée personnelle : tout vient de seme-pont.py ; seuls des comptes et des codes d'erreur sortent.
set -euo pipefail
umask 077

ROOT="${EMELA_DEV_ROOT:-$HOME/emela-dev}"
[ -r "$ROOT/outils/env.sh" ] && . "$ROOT/outils/env.sh"
BENCH="${PONT_BENCH:-$ROOT/admission}"
SITE="${PONT_SITE:-admission-l3b}"
ICI="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
JOURNAUX="${PONT_JOURNAUX:-$ROOT/journaux/l3b}"
mkdir -p "$JOURNAUX"

step() { printf '== %s — %s\n' "$(date +%H:%M:%S)" "$*"; }
die()  { printf 'ARRÊT : %s\n' "$*" >&2; exit 1; }
[ "$(id -un)" != frappe ] || die "jamais sous le compte frappe (PC1D)"
# Revue du 15/12 : dans un case, admission-pont* matche aussi « / » — la garde de chemin d'abord.
case "$SITE" in */*|*..*|*' '*) die "nom de site invalide : $SITE" ;; esac
case "$SITE" in admission-l3b|admission-pont*) : ;; *) die "site refusé : $SITE (admission-l3b ou admission-pont*)";; esac
[ -d "$BENCH/sites/$SITE" ] || die "site $SITE absent sous $BENCH"

py_site() { (cd "$BENCH/sites" && "$BENCH/env/bin/python" - "$SITE" "$@"); }
bench_site() { (cd "$BENCH" && bench --site "$SITE" "$@"); }
drainer() {  # le pont et l'identité ENFILENT (file default) ; ni ordonnanceur ni worker ici : rafale.
  step "la file default drainée (rafale ; fork-safety pour macOS)"
  (cd "$BENCH" && OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES bench worker --queue default --burst) \
    >>"$JOURNAUX/jouer-pont-worker.log" 2>&1 || die "le worker en rafale a échoué (jouer-pont-worker.log)"
}

comptes() {
  py_site <<'PY'
import sys

import frappe

frappe.init(site=sys.argv[1], sites_path=".")
frappe.connect()
lignes = frappe.get_all("Admission Applicant", filters={"name": ["like", "E8-%"]},
                        fields=["name", "status", "person_resolved", "person_review_queued",
                                "bridge_notified", "ins_deferred_to_ack", "student_matricule",
                                "identity_last_error", "bridge_last_error"],
                        order_by="name asc")
def code(err):   # jamais le texte entier : le premier mot-code seulement
    if not err:
        return "-"
    for mot in ("level_unknown", "program_unknown", "academic_year_unknown", "conflict",
                "invalid_api_key", "invalid_payload", "waiting_person_id", "waiting_matricule"):
        if mot in err:
            return mot
    return "autre"
print("   cas | statut | personne | revue | accusé | différé | matricule | err.identité | err.pont")
for l in lignes:
    print(f"   {l.name} | {l.status} | {l.person_resolved} | {l.person_review_queued}"
          f" | {l.bridge_notified} | {l.ins_deferred_to_ack or 0}"
          f" | {'posé' if l.student_matricule else '-'} | {code(l.identity_last_error)} | {code(l.bridge_last_error)}")
n = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"]})
res = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"], "person_resolved": 1})
ins = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"], "status": "INS"})
acc = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"], "bridge_notified": 1})
mat = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"], "student_matricule": ["is", "set"]})
print(f"   totaux : {n} dossiers, {res} résolus, {ins} INS, {acc} accusés, {mat} matricules")
frappe.destroy()
PY
}

semer() {
  step "semis du jeu (seme-pont.py — PONT_REGISTRE=${PONT_REGISTRE:-0})"
  (cd "$BENCH/sites" && "$BENCH/env/bin/python" "$ICI/seme-pont.py" "$SITE")
}

identites() {
  step "la reprise d'identité (redrive) : les OTP vérifiés non résolus partent au campus"
  bench_site execute admission.api.identity_emitter.redrive_identity_assertions </dev/null
  drainer
  comptes
}

inscrire() {
  step "l'inscription réelle (staff.enroll) sur les dossiers prêts"
  py_site <<'PY'
import json
import sys

import frappe

frappe.init(site=sys.argv[1], sites_path=".")
frappe.connect()
frappe.set_user("Administrator")
prets = frappe.get_all("Applicant Fee",
                       filters={"applicant": ["like", "E8-%"], "fee_type": "enrollment", "status": "Paid"},
                       pluck="applicant", order_by="applicant asc")
from admission.api import staff
for nom in sorted(set(prets)):
    reponse = staff.enroll(dossier_id=nom)
    frappe.db.commit()
    ok = (reponse or {}).get("ok", (reponse or {}).get("success"))
    print(f"   enroll {nom} : {json.dumps({k: v for k, v in (reponse or {}).items() if k in ('ok', 'success', 'error', 'status', 'idempotent', 'dossier_id', 'code')}, ensure_ascii=False)}")
frappe.destroy()
PY
  drainer
  comptes
}

rejouer() {
  step "l'idempotence : enroll rejoué sur les mêmes dossiers, puis la reprise horaire du pont"
  py_site <<'PY'
import json
import sys

import frappe

frappe.init(site=sys.argv[1], sites_path=".")
frappe.connect()
frappe.set_user("Administrator")
prets = frappe.get_all("Applicant Fee",
                       filters={"applicant": ["like", "E8-%"], "fee_type": "enrollment", "status": "Paid"},
                       pluck="applicant", order_by="applicant asc")
from admission.api import staff
for nom in sorted(set(prets)):
    reponse = staff.enroll(dossier_id=nom)
    frappe.db.commit()
    print(f"   enroll (rejeu) {nom} : {json.dumps({k: v for k, v in (reponse or {}).items() if k in ('ok', 'success', 'error', 'status', 'idempotent', 'dossier_id', 'code')}, ensure_ascii=False)}")
frappe.destroy()
PY
  bench_site execute admission.api.bridge.redrive_bridge_notifications --kwargs '{"alert": 0}' </dev/null
  drainer
  comptes
}

retour() {
  step "retour arrière : le réglage à 0 (plus rien ne part ; rien ne se « démigre »)"
  bench_site execute frappe.installer.update_site_config --args "['identity_emitter_enabled', 0]" </dev/null
  comptes
}

purger() {
  case "$SITE" in admission-l3b|admission-pont*) : ;; *) die "purge refusée sur $SITE";; esac
  step "purge des dossiers E8- et de leurs pièces"
  py_site <<'PY'
import sys

import frappe

frappe.init(site=sys.argv[1], sites_path=".")
frappe.connect()
avant = frappe.db.count("Admission Applicant", {"name": ["like", "E8-%"]})
frappe.db.sql("delete p from `tabApplicant Fee Payment` p where p.applicant like 'E8-%'")
frappe.db.sql("delete c from `tabAdmission Consent Record` c where c.applicant like 'E8-%'")
frappe.db.sql("delete f from `tabApplicant Fee` f where f.applicant like 'E8-%'")
frappe.db.sql("delete from `tabAdmission Applicant` where name like 'E8-%'")
# Revue du 15/12 : la session du jeu part avec ses dossiers — rien du jeu ne reste sur le site.
session = frappe.db.exists("Admission Session", "SES-PONT-E8")
if session:
    frappe.delete_doc("Admission Session", "SES-PONT-E8", ignore_permissions=True, force=True)
frappe.db.commit()
print(f"   purgé : {avant} dossiers E8- (frais, paiements, consentements) ; "
      f"session SES-PONT-E8 : {'retirée' if session else 'absente'} ; "
      f"restants : {frappe.db.count('Admission Applicant', {'name': ['like', 'E8-%']})}")
frappe.destroy()
PY
}

tout() {
  local log="$JOURNAUX/jouer-pont-$(date +%Y%m%d-%H%M%S).log"
  step "le jeu complet — journal $log"
  {
    semer
    identites
    inscrire
    rejouer
    retour
  } 2>&1 | tee "$log"
}

case "${1:-}" in
  semer) semer ;;
  identites) identites ;;
  inscrire) inscrire ;;
  rejouer) rejouer ;;
  retour) retour ;;
  etat) comptes ;;
  purger) purger ;;
  tout) tout ;;
  *) sed -n '2,19p' "$0"; exit 2 ;;
esac
