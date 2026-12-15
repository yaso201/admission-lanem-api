#!/usr/bin/env bash
# banc-l3b.sh — le site de la répétition E1 côté admission : admission-l3b (MANDAT-19, extension X-B).
#
#   scripts/banc-l3b.sh creer    crée (ou recrée, de zéro) le site admission-l3b, app admission installée, réglé
#   scripts/banc-l3b.sh servir   le sert sur http://127.0.0.1:8011 (premier plan ; Ctrl-C pour rendre la main)
#   scripts/banc-l3b.sh etat     imprime l'état du site — des comptes et des réglages, jamais une valeur secrète
#
# UN seul site, jamais un autre : une garde sur le nom et la base protège admission-dev et admission-test.
# AUCUN mot de passe en argument (Q11 du PC1 de MANDAT-19) : new-site est appelé en Python, le mot de passe root
# MariaDB est lu DANS le processus ($MARIADB_ROOT_PASSWORD, sinon $SECRETS/mariadb-root) ; le mot de passe
# Administrator est tiré dans le processus et rangé en 600 dans $SECRETS/admin.admission-l3b, jamais affiché.
# Patrons repris de scripts/etat-connu-campus.sh (emela-campus-back) : masque des journaux DDL (E-3.15 : frappe
# journalise CREATE USER … IDENTIFIED BY '<mot de passe>' dans logs/database.log), MYSQL_PWD à la place de
# --password dans les arguments des clients mariadb (E-3.16), garde Redis (une file muette ferait imprimer au
# vendor l'URL de la file).
#
# `developer_mode` est posé : le pont du banc parle en HTTP sur la boucle locale (ADM-DEBT-55) — différence avec
# la production, à dire au journal de chaque répétition. L'ordonnanceur est coupé : les reprises horaires du pont
# et de l'identité se jouent à la main (bench execute), comme le mode d'emploi les écrit.
set -euo pipefail
umask 077

ROOT="${EMELA_DEV_ROOT:-$HOME/emela-dev}"
[ -r "$ROOT/outils/env.sh" ] && . "$ROOT/outils/env.sh"
SECRETS="${EMELA_DEV_SECRETS:-$HOME/.emela-dev-secrets}"
BENCH="${ADMISSION_BENCH:-$ROOT/admission}"
SITE="${L3B_ADMISSION_SITE:-admission-l3b}"
DB="$(printf '%s' "$SITE" | tr '-' '_')"
WEB_PORT="${L3B_ADMISSION_PORT:-8011}"
TIME_ZONE=Africa/Porto-Novo
APP=admission
JOURNAUX="$ROOT/journaux/l3b"
mkdir -p "$JOURNAUX"
# Revue du 15/12 : l'action est assainie AVANT de composer le nom du journal — un argument portant « / »
# ferait échouer le tee ou écrirait sous un sous-chemin de JOURNAUX.
ACTION="${1:-usage}"
case "$ACTION" in creer|servir|etat) ;; *) ACTION=usage ;; esac
LOG="$JOURNAUX/banc-l3b-$ACTION-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1

step() { printf '== %s — %s\n' "$(date +%H:%M:%S)" "$*"; }
die()  { printf 'ARRÊT : %s\n' "$*" >&2; exit 1; }

# Garde du site de la répétition : seul un site « admission-l3b… » est accepté, jamais un nom qui désignerait un
# autre site ou un autre dossier, ni une base du banc en service.
case "$SITE" in
  admission-l3b|admission-l3b-[a-z0-9]*) ;;
  *) die "refus : « $SITE » n'est pas un site de répétition (admission-l3b…)" ;;
esac
case "$SITE$DB" in */*|*..*|*' '*) die "refus : nom de site invalide" ;; esac
case "$DB" in admission_dev|admission_test) die "refus : base $DB du banc en service" ;; esac

[ -n "${MARIADB_ROOT_PASSWORD:-}" ] || [ -r "$SECRETS/mariadb-root" ] || die "secret absent : mariadb-root"

py() {  # exécute du Python du bench depuis sites/ ; arguments : $SITE puis les siens
  (cd "$BENCH/sites" && "$BENCH/env/bin/python" - "$SITE" "$@")
}

# new-site comme la commande bench du même nom, mais en Python : les mots de passe sont lus ou tirés DANS le
# processus et n'apparaissent ni sur une ligne de commande, ni dans logs/bench.log, ni dans ps (E-3.15, E-3.16).
creer_site() {
  (cd "$BENCH/sites" && L3B_SECRETS="$SECRETS" "$BENCH/env/bin/python" - "$SITE" "$DB" <<'PY'
import logging
import os
import re
import secrets
import sys

import frappe

# E-3.15 : tout enregistrement de journal portant un mot de passe DDL est masqué à sa naissance.
MASQUE = re.compile(r"(?i)((?:identified\s+by|password\s*\()\s*)'(?:[^'\\]|\\.)*'")
fabrique = logging.getLogRecordFactory()


def fabrique_masquee(*a, **k):
    r = fabrique(*a, **k)
    try:
        texte = r.getMessage()
    except Exception:
        return r
    if MASQUE.search(texte):
        r.msg, r.args = MASQUE.sub(r"\1'***'", texte), None
    return r


logging.setLogRecordFactory(fabrique_masquee)

# E-3.16 : --password sort des ARGUMENTS des clients mariadb ; il passe par MYSQL_PWD (environnement des enfants).
import inspect

import frappe.database as fdb

get_command_vendor = fdb.get_command
SIGNATURE = inspect.signature(get_command_vendor)


def get_command_sans_argv(*a, **k):
    lie = SIGNATURE.bind(*a, **k)
    mdp = lie.arguments.get("password")
    if mdp:
        os.environ["MYSQL_PWD"] = mdp
        lie.arguments["password"] = None
    return get_command_vendor(*lie.args, **lie.kwargs)


fdb.get_command = get_command_sans_argv

site, db = sys.argv[1:3]
racine = os.environ.get("MARIADB_ROOT_PASSWORD") or open(
    os.path.join(os.environ["L3B_SECRETS"], "mariadb-root")).read().strip()
if not racine:
    sys.exit("secret vide : mariadb-root")
# Le mot de passe Administrator : repris s'il existe, sinon tiré et rangé en 600 — jamais affiché.
chemin_admin = os.path.join(os.environ["L3B_SECRETS"], f"admin.{site}")
if os.path.exists(chemin_admin):
    admin = open(chemin_admin).read().strip()
else:
    admin = secrets.token_urlsafe(24)
    descripteur = os.open(chemin_admin, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descripteur, "w") as f:
        f.write(admin + "\n")
from frappe.installer import _new_site

frappe.init(site=site, new_site=True)
_new_site(db, site, db_root_username="root", db_root_password=racine, admin_password=admin,
          install_apps=(), force=True, db_type="mariadb", mariadb_user_host_login_scope="localhost")
del racine, admin
PY
  )
}

# Les deux Redis du bench doivent répondre avant toute commande bench qui touche la file (le vendor imprimerait
# l'URL de la file, mot de passe compris, sur la sortie).
redis_pret() {
  py <<'PY' || die "Redis du bench muet : aucune commande bench"
import sys

import frappe
import redis

frappe.init(site=sys.argv[1], new_site=True)
for cle in ("redis_queue", "redis_cache"):
    url = frappe.conf.get(cle)
    if not url:
        sys.exit(f"{cle} absent de la configuration")
    try:
        redis.Redis.from_url(url, socket_timeout=3).ping()
    except Exception as e:
        sys.exit(f"{cle} muet ({type(e).__name__})")
PY
}

controle() {  # l'état du site : apps, posture, réglages de la répétition — jamais une valeur secrète
  py "$WEB_PORT" "$TIME_ZONE" <<'PY'
import sys

import frappe
from frappe.utils.scheduler import is_scheduler_disabled

site, port, tz = sys.argv[1], sys.argv[2], sys.argv[3]
frappe.init(site=site, sites_path=".")
frappe.connect()
c = frappe.conf
apps = frappe.get_installed_apps()
print(f"   apps={apps}")
print(f"   ordonnanceur_arrêté={is_scheduler_disabled(verbose=False)} developer_mode={c.get('developer_mode')} "
      f"mute_emails={c.get('mute_emails')} host_name={c.get('host_name')} "
      f"time_zone={frappe.db.get_single_value('System Settings', 'time_zone')}")
print(f"   campus_base_url={'posée' if c.get('campus_base_url') else 'absente'} "
      f"campus_api_token={'posé' if c.get('campus_api_token') else 'absent'} "
      f"identity_emitter_enabled={c.get('identity_emitter_enabled')} "
      f"allow_local_person_resolution={c.get('allow_local_person_resolution')}")
print(f"   dossiers={frappe.db.count('Admission Applicant')} "
      f"forges={frappe.db.count('Admission Applicant', {'person_id': ['like', 'PERS-REC-%']})}")
e = []
if "admission" not in apps:
    e.append("app admission absente")
if not is_scheduler_disabled(verbose=False):
    e.append("ordonnanceur actif (les reprises se jouent à la main sur ce banc)")
if not c.get("developer_mode"):
    e.append("developer_mode absent (le pont du banc parle en HTTP : requis, ADM-DEBT-55)")
if not c.get("mute_emails"):
    e.append("mute_emails absent (rien ne doit partir du banc)")
if c.get("host_name") != f"http://127.0.0.1:{port}":
    e.append("host_name inattendu")
if frappe.db.get_single_value("System Settings", "time_zone") != tz:
    e.append("fuseau inattendu")
frappe.destroy()
for x in e:
    print("ÉCART :", x)
sys.exit(1 if e else 0)
PY
}

creer() {
  local t0 t1
  t0=$(date +%s)
  command -v bench >/dev/null || die "bench absent (charger ~/emela-dev/outils/env.sh)"
  mariadb-admin --no-defaults -h 127.0.0.1 -P 3306 ping >/dev/null 2>&1 || die "MariaDB ne répond pas"
  cd "$BENCH"
  if [ -d "$BENCH/sites/$SITE/locks" ]; then
    step "verrous d'une construction précédente retirés"
    rm -rf "${BENCH:?}/sites/${SITE:?}/locks"
  fi
  step "new-site $SITE (base $DB ; recréée si elle existe)"
  redis_pret
  creer_site </dev/null
  bench --site "$SITE" set-config mute_emails 1   # rien ne part du banc, jamais
  step "install-app $APP"
  bench --site "$SITE" install-app "$APP" </dev/null
  bench --site "$SITE" migrate </dev/null
  step "réglages de la répétition (port $WEB_PORT, developer_mode, ordonnanceur coupé)"
  bench --site "$SITE" set-config host_name "http://127.0.0.1:$WEB_PORT"
  bench --site "$SITE" set-config -p developer_mode 1
  bench --site "$SITE" execute frappe.db.set_single_value --args "['System Settings', 'time_zone', '$TIME_ZONE']" </dev/null
  bench --site "$SITE" disable-scheduler
  bench --site "$SITE" clear-cache
  redis_pret
  bench purge-jobs --site "$SITE" </dev/null   # rien d'une passe précédente ne reste en file
  step "contrôle de sortie"
  controle || die "contrôle de sortie en écart"
  t1=$(date +%s)
  step "site $SITE prêt en $((t1 - t0)) s"
}

case "${1:-}" in
  creer)  creer ;;
  servir)
    cd "$BENCH"
    step "le site $SITE servi sur http://127.0.0.1:$WEB_PORT (Ctrl-C pour rendre la main)"
    exec bench --site "$SITE" serve --port "$WEB_PORT" --noreload
    ;;
  etat)
    cd "$BENCH"
    [ -d "sites/$SITE" ] || die "site absent : lancer « $0 creer »"
    controle
    ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
