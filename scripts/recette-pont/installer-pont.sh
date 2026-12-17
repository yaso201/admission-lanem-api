#!/usr/bin/env bash
# installer-pont.sh — le bench de test d'E8 sous le compte admission-rec (MANDAT-19, X-S ; plan § R.2 du rapport).
#
# Sur le serveur, SOUS LE COMPTE admission-rec SEULEMENT (garde), depuis le clone ~/emela-dev/admission-api à un SHA
# poussé (DEC-355), de préférence en unité transitoire du compte, la sentinelle à côté (mode d'emploi, § E8) :
#   systemd-run --user --unit=admission-rec-installer --collect -p CPUQuota=150% -p MemoryMax=2200M \
#     bash ~/emela-dev/admission-api/scripts/recette-pont/installer-pont.sh bench
#
#   installer-pont.sh bench          bench init (Frappe au tag de la production relevé en R2 : v15.118.0) + l'app
#                                    admission au SHA ADMISSION_REF (défaut 09d4f4c, le SHA de production de R2)
#   installer-pont.sh site           crée (ou recrée, de zéro) le site admission-pont, à la posture de la production
#                                    d'avant la bascule (forge locale posée, une adresse historique sans jeton : C25)
#   installer-pont.sh monter <sha>   l'app passe au SHA donné (poussé), puis migrate : la répétition de G-19-3
#   installer-pont.sh etat           SHA, apps, posture, comptes — jamais une valeur secrète
#
# Préalables, sous le même compte (scripts de L2 généralisés par X-W) : installer-outillage.sh ;
#   RACINE=/home/admission-rec instance-mariadb.sh                      (socket seule, aucun port)
#   RACINE=/home/admission-rec PORT_cache=18423 PORT_queue=18421 instance-redis.sh cache|queue
#   (18413/18411 sont à campus-rec, sur le même serveur).
#
# JAMAIS 127.0.0.1:3306 : c'est la MariaDB de PRODUCTION de l'admission (E-3.19). Le bench ne connaît que la socket du
# compte, et le contrôle le prouve par la base elle-même (@@skip_networking, @@socket), pas par la configuration.
# Aucun mot de passe en argument (Q11 du PC1) : new-site en Python ; root MariaDB lu, Administrator tiré et rangé en 600,
# Redis écrit dans la configuration par le processus — rien n'est affiché (E-3.15, E-3.16, D-PROVISION-SECRET-ARGV-01).
# Posture : mute_emails = 1 (aucun courriel ne part), ordonnanceur coupé (les reprises se jouent à la main, comme au
# mode d'emploi), PAS de developer_mode (le pont parle https au nom public de campus-rec, comme la production le fera),
# aucun port web servi (le jeu se joue par bench execute et le worker en rafale).
set -euo pipefail
export LC_ALL=C
umask 077

die()  { printf 'ARRÊT : %s\n' "$*" >&2; exit 1; }
[ "$(id -un)" = admission-rec ] || die "sous le compte admission-rec seulement (jamais frappe, jamais root)"

ROOT="$HOME/emela-dev"
[ -r "$ROOT/outils/env.sh" ] || die "outillage absent (installer-outillage.sh d'abord)"
# shellcheck disable=SC1091
. "$ROOT/outils/env.sh"
SECRETS="$HOME/.emela-dev-secrets"
BENCH="$ROOT/admission"
SITE=admission-pont
DB=admission_pont
SOCK="$HOME/srv/mariadb/run/mysqld.sock"
FRAPPE_REF=v15.118.0                                    # relevé R2 du 11/12 : Frappe de la production
FRAPPE_COMMIT=9b8d265b27a1dfb11c7aef21a533a127e14a0a5a  # le commit de ce tag (tag léger, relu le 17/12)
ADMISSION_REPO=https://github.com/yaso201/admission-lanem-api.git
PORT_CACHE="${PORT_cache:-18423}"
PORT_QUEUE="${PORT_queue:-18421}"
WEB_PORT=18450                                          # écrit à la configuration (bench l'exige), jamais servi
PYTHON=python3.11
TIME_ZONE=Africa/Porto-Novo
HISTORIQUE=https://campus-historique.invalid            # l'adresse « d'avant » (C25) : ne résout jamais
JOURNAUX="$HOME/journaux"
mkdir -p "$JOURNAUX"

ACTION="${1:-usage}"
case "$ACTION" in bench|site|monter|etat) ;; *) ACTION=usage ;; esac
LOG="$JOURNAUX/installer-pont-$ACTION-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1

step() { printf '== %s — %s\n' "$(date +%H:%M:%S)" "$*"; }

py() {  # du Python du bench, depuis sites/ ; arguments : $SITE puis les siens
  (cd "$BENCH/sites" && "$BENCH/env/bin/python" - "$SITE" "$@")
}

prealables() {
  # Le bouchon supervisorctl de L2 (installer-recette.sh, L2/BENCH-SITES.md ligne 1) : bench 5.31 appelle TOUJOURS
  # « supervisorctl status » après l'installation d'une app (bench.reload), puis « sudo supervisorctl status » si le
  # premier échoue autrement que par « introuvable » (127). Le supervisorctl de l'admission de PRODUCTION existe sur
  # ce serveur : sans bouchon, bench le toucherait puis tenterait sudo (vu le 17/12, premier bench init d'E8 : sudo
  # refusé au compte, sans effet). Le bouchon, premier du PATH du compte, rend 127 : bench le croit absent et passe.
  local bouchon="$ROOT/outils/bin/supervisorctl"
  if [ -e "$bouchon" ]; then
    grep -q 'exit 127' "$bouchon" || die "$bouchon existe et n'est pas le bouchon attendu"
  else
    printf '#!/bin/sh\n# Bouchon (L2, repris par MANDAT-19 pour E8) : aucun supervisor dans ce compte ; bench doit le croire\n# absent (127) et ne jamais toucher le supervisorctl de l'"'"'admission de production.\nexit 127\n' \
      >"$bouchon.neuf"
    chmod 755 "$bouchon.neuf"
    mv "$bouchon.neuf" "$bouchon"
    step "posé : le bouchon supervisorctl (code 127), premier du PATH du compte"
  fi
  command -v supervisorctl | grep -qx "$bouchon" || die "le bouchon supervisorctl n'est pas premier du PATH"
  [ "$(supervisorctl status >/dev/null 2>&1; echo $?)" = 127 ] || die "le bouchon supervisorctl ne rend pas 127"
  command -v bench >/dev/null || die "bench absent de l'outillage"
  command -v "$PYTHON" >/dev/null || die "$PYTHON absent de l'outillage"
  command -v redis-cli >/dev/null || die "redis-cli absent de l'outillage"
  [ -S "$SOCK" ] || die "MariaDB du compte absente ($SOCK : instance-mariadb.sh)"
  mariadb --no-defaults --socket="$SOCK" -u "$(id -un)" -N -e 'SELECT 1' >/dev/null 2>&1 \
    || die "MariaDB du compte muette sur sa socket"
  [ "$PORT_CACHE" != "$PORT_QUEUE" ] || die "cache et queue sur le même port"
  local p
  for p in "$PORT_CACHE" "$PORT_QUEUE"; do
    case "$p" in 6379|11000|13000|3306|8000|9000|18411|18413) die "port $p interdit (admission de production ou campus-rec)" ;; esac
    case "$(redis-cli -h 127.0.0.1 -p "$p" ping 2>&1 || true)" in
      *NOAUTH*) ;;
      *) die "Redis $p muet, ou sans mot de passe (instance-redis.sh, PORT_cache/PORT_queue)" ;;
    esac
  done
  [ -r "$SECRETS/redis-cache" ] && [ -r "$SECRETS/redis-queue" ] || die "mots de passe Redis absents de $SECRETS"
  [ -r "$SECRETS/mariadb-root" ] || die "secret absent : mariadb-root"
}

# Les deux Redis doivent répondre avant toute commande bench qui touche la file (le vendor imprimerait l'URL de la
# file, mot de passe compris, sur la sortie). Et ce doivent être CEUX DU COMPTE : bench init écrit par défaut
# 13000/11000, les Redis de l'admission de PRODUCTION (sans mot de passe, ils répondraient au ping) — le port et la
# présence d'un mot de passe sont vérifiés dans l'URL avant tout usage.
redis_pret() {
  py "$PORT_CACHE" "$PORT_QUEUE" <<'PY' || die "Redis du bench muet ou étranger : aucune commande bench"
import sys
from urllib.parse import urlsplit

import frappe
import redis

frappe.init(site=sys.argv[1], new_site=True)
attendu = {"redis_cache": int(sys.argv[2]), "redis_queue": int(sys.argv[3]), "redis_socketio": int(sys.argv[2])}
for cle, port in attendu.items():
    url = frappe.conf.get(cle)
    if not url:
        sys.exit(f"{cle} absent de la configuration")
    u = urlsplit(url)
    if u.hostname != "127.0.0.1" or u.port != port or not u.password:
        sys.exit(f"{cle} : pas le Redis du compte (port {u.port}, mot de passe {'présent' if u.password else 'absent'})")
for cle in ("redis_queue", "redis_cache"):
    url = frappe.conf.get(cle)
    try:
        redis.Redis.from_url(url, socket_timeout=3).ping()
    except Exception as e:
        sys.exit(f"{cle} muet ({type(e).__name__})")
PY
}

app_au() {  # l'app admission au SHA donné : poussé (DEC-355), détaché, sans modification locale
  local ref="$1" sha
  case "$ref" in ''|*[!0-9a-f]*) die "référence refusée : « $ref » (un SHA hexadécimal)" ;; esac
  cd "$BENCH"
  if [ ! -d apps/admission/.git ]; then
    [ -e apps/admission ] && die "apps/admission existe sans dépôt : à examiner (rien n'est supprimé)"
    step "clone de l'app admission ($ADMISSION_REPO, public)"
    git clone -q "$ADMISSION_REPO" apps/admission
  fi
  git -C apps/admission fetch -q origin
  sha="$(git -C apps/admission rev-parse --verify --quiet "$ref^{commit}")" || die "SHA inconnu : $ref"
  [ -n "$(git -C apps/admission branch -r --contains "$sha")" ] || die "$sha n'est sur aucune branche poussée (DEC-355)"
  [ -z "$(git -C apps/admission status --porcelain)" ] || die "modifications locales dans apps/admission"
  git -C apps/admission checkout -q --detach "$sha"
  ./env/bin/python -m pip install -q -e apps/admission </dev/null
  if ! grep -qx admission sites/apps.txt; then
    [ -z "$(tail -c1 sites/apps.txt)" ] || printf '\n' >>sites/apps.txt
    printf 'admission\n' >>sites/apps.txt
  fi
  step "app admission au SHA $(git -C apps/admission rev-parse --short=12 HEAD) ($(git -C apps/admission describe --tags --always))"
}

faire_bench() {
  prealables
  if [ ! -d "$BENCH/env" ]; then
    [ -e "$BENCH" ] && die "$BENCH existe sans env/ : bench incomplet, à examiner (rien n'est supprimé)"
    step "bench init (Frappe $FRAPPE_REF, $PYTHON ; ni assets, ni Procfile, ni configuration Redis du bench)"
    bench init "$BENCH" --frappe-branch "$FRAPPE_REF" --python "$PYTHON" --skip-assets --no-backups --no-procfile \
      --skip-redis-config-generation --verbose </dev/null
    # Témoin d'un init allé au bout : un init qui meurt en route laisse env/ derrière lui (vu le 17/12).
    : >"$BENCH/.init-complet"
  fi
  [ -e "$BENCH/.init-complet" ] || die "$BENCH : bench init n'est pas allé au bout (pas de témoin) — le retirer, puis relancer"
  cd "$BENCH"
  [ "$(git -C apps/frappe rev-parse HEAD)" = "$FRAPPE_COMMIT" ] || die "Frappe n'est pas au commit de $FRAPPE_REF"
  step "configuration : la socket du compte, Redis à mot de passe (écrit par le processus), port web jamais servi"
  bench set-config -g db_socket "$SOCK"
  bench set-config -g -p webserver_port "$WEB_PORT"
  (cd sites && ../env/bin/python -I - "$PORT_CACHE" "$PORT_QUEUE" "$SECRETS/redis-cache" "$SECRETS/redis-queue" <<'PY'
import sys

from frappe.installer import update_site_config

cache_port, queue_port, f_cache, f_queue = sys.argv[1:5]
with open(f_cache) as f:
    mdp_cache = f.read().strip()
with open(f_queue) as f:
    mdp_queue = f.read().strip()
if not (mdp_cache and mdp_queue):
    sys.exit("mot de passe Redis vide")
for cle, url in (("redis_cache", f"redis://:{mdp_cache}@127.0.0.1:{cache_port}"),
                 ("redis_queue", f"redis://:{mdp_queue}@127.0.0.1:{queue_port}"),
                 ("redis_socketio", f"redis://:{mdp_cache}@127.0.0.1:{cache_port}")):
    update_site_config(cle, url, validate=False, site_config_path="common_site_config.json")
print("   Redis : les trois URL écrites dans common_site_config.json (mot de passe non affiché)")
PY
  )
  chmod 600 sites/common_site_config.json
  redis_pret
  app_au "${ADMISSION_REF:-09d4f4c}"
  step "bench prêt"
}

# new-site comme la commande bench du même nom, mais en Python : les mots de passe sont lus ou tirés DANS le processus
# et n'apparaissent ni sur une ligne de commande, ni dans logs/bench.log, ni dans ps (E-3.15, E-3.16).
creer_site() {
  (cd "$BENCH/sites" && PONT_SECRETS="$SECRETS" "$BENCH/env/bin/python" - "$SITE" "$DB" "$SOCK" <<'PY'
import inspect
import logging
import os
import re
import secrets
import sys

import frappe
import frappe.database as fdb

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

site, db, sock = sys.argv[1:4]
racine = open(os.path.join(os.environ["PONT_SECRETS"], "mariadb-root")).read().strip()
if not racine:
    sys.exit("secret vide : mariadb-root")
chemin_admin = os.path.join(os.environ["PONT_SECRETS"], f"admin.{site}")
if os.path.exists(chemin_admin):
    admin = open(chemin_admin).read().strip()
else:
    admin = secrets.token_hex(20)
    descripteur = os.open(chemin_admin, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descripteur, "w") as f:
        f.write(admin + "\n")
from frappe.installer import _new_site

frappe.init(site=site, new_site=True)
_new_site(db, site, db_root_username="root", db_root_password=racine, admin_password=admin,
          install_apps=(), force=True, db_type="mariadb", db_socket=sock,
          mariadb_user_host_login_scope="localhost")
del racine, admin
PY
  )
}

controle() {  # jamais une valeur secrète ; la base prouve elle-même qu'elle est celle du compte
  py "$SOCK" "$TIME_ZONE" <<'PY'
import sys

import frappe
from frappe.utils.scheduler import is_scheduler_disabled

site, sock, tz = sys.argv[1:4]
frappe.init(site=site, sites_path=".")
frappe.connect()
c = frappe.conf
e = []
skip, socket_db, port_db = frappe.db.sql("select @@skip_networking, @@socket, @@port")[0]
print(f"   base : skip_networking={skip} socket={'celle du compte' if socket_db == sock else 'AUTRE'} port={port_db}")
if not (int(skip) == 1 and socket_db == sock):
    e.append("la base n'est pas l'instance du compte (socket seule) : ARRÊT DE TOUT")
apps = frappe.get_installed_apps()
print(f"   apps={apps} frappe={frappe.__version__}")
print(f"   ordonnanceur_arrêté={is_scheduler_disabled(verbose=False)} developer_mode={c.get('developer_mode')} "
      f"mute_emails={c.get('mute_emails')} "
      f"time_zone={frappe.db.get_single_value('System Settings', 'time_zone')}")
url = c.get("campus_base_url") or ""
forme = "absente" if not url else ("historique (.invalid)" if url.endswith(".invalid") else
                                     ("posée, en https" if url.startswith("https://") else "posée, HORS https"))
print(f"   campus_base_url={forme} campus_api_token={'posé' if c.get('campus_api_token') else 'absent'} "
      f"identity_emitter_enabled={c.get('identity_emitter_enabled')} "
      f"allow_local_person_resolution={c.get('allow_local_person_resolution')}")
meta = frappe.get_meta("Admission Applicant")
pont = ("bridge_attempts", "bridge_notified", "bridge_last_error", "person_resolved", "student_matricule")
print(f"   champs du pont présents : {sum(1 for f in pont if meta.has_field(f))}/{len(pont)} (échantillon)")
print(f"   dossiers={frappe.db.count('Admission Applicant')} "
      f"E1={frappe.db.count('Admission Applicant', {'name': ['like', 'E1-%']})} "
      f"E8={frappe.db.count('Admission Applicant', {'name': ['like', 'E8-%']})} "
      f"forgés={frappe.db.count('Admission Applicant', {'person_id': ['like', 'PERS-REC-%']})}")
if "admission" not in apps:
    e.append("app admission absente")
if not is_scheduler_disabled(verbose=False):
    e.append("ordonnanceur actif (les reprises se jouent à la main)")
if c.get("developer_mode"):
    e.append("developer_mode posé (E8 parle https, comme la production)")
if not c.get("mute_emails"):
    e.append("mute_emails absent (rien ne doit partir)")
if url and not url.startswith("https://"):
    e.append("adresse du campus hors https")
if frappe.db.get_single_value("System Settings", "time_zone") != tz:
    e.append("fuseau inattendu")
frappe.destroy()
for x in e:
    print("ÉCART :", x)
sys.exit(1 if e else 0)
PY
}

faire_site() {
  prealables
  cd "$BENCH"
  [ -d apps/admission ] || die "bench absent : « installer-pont.sh bench » d'abord"
  rm -rf "${BENCH:?}/sites/${SITE:?}/locks"
  redis_pret
  step "new-site $SITE (base $DB sur la socket du compte ; recréée si elle existe)"
  creer_site </dev/null
  bench --site "$SITE" set-config mute_emails 1   # rien ne part, jamais
  step "install-app admission ; migrate"
  bench --site "$SITE" install-app admission </dev/null
  bench --site "$SITE" migrate </dev/null
  step "posture de la production d'avant la bascule (R2) : forge locale posée, adresse historique sans jeton (C25)"
  bench --site "$SITE" set-config -p allow_local_person_resolution 1
  bench --site "$SITE" set-config campus_base_url "$HISTORIQUE"
  bench --site "$SITE" execute frappe.db.set_single_value --args "['System Settings', 'time_zone', '$TIME_ZONE']" </dev/null
  bench --site "$SITE" disable-scheduler
  bench --site "$SITE" clear-cache
  redis_pret
  bench purge-jobs --site "$SITE" </dev/null
  step "contrôle de sortie"
  controle || die "contrôle de sortie en écart"
  step "site $SITE prêt"
}

monter() {  # G-19-3 répété : le code passe au SHA livré, puis migrate (les champs du pont naissent, à 0 ou vides)
  prealables
  [ -d "$BENCH/sites/$SITE" ] || die "site absent : « installer-pont.sh site » d'abord"
  cd "$BENCH"
  step "avant : $(git -C apps/admission rev-parse --short=12 HEAD)"
  controle || die "contrôle d'avant en écart"
  redis_pret
  app_au "${1:?monter <sha>}"
  step "migrate"
  bench --site "$SITE" migrate </dev/null
  bench --site "$SITE" clear-cache
  step "après"
  controle || die "contrôle d'après en écart"
}

case "$ACTION" in
  bench)  faire_bench ;;
  site)   faire_site ;;
  monter) monter "${2:-}" ;;
  etat)
    [ -d "$BENCH/sites/$SITE" ] || die "site absent"
    cd "$BENCH"
    step "admission au SHA $(git -C apps/admission rev-parse --short=12 HEAD)"
    controle
    ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
