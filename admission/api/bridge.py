"""Pont admission→education + double-check admission→UF — ADM-UF-5a.

At INS transition, admission sends the FULL financial context to:
1. Campus/education (pont): triggers Student Applicant INS → cascade → Student Fee
2. UF (double-check): same context for reconciliation

Both are non-blocking (enqueued, un seul essai par tâche ; les échecs sont tracés en Error Log natif).
L3-a (D-ADM-ENQUEUE-RETRY-01) : `frappe.enqueue` n'a pas de paramètre `retry` ; passé, il arrivait
à la tâche, que le worker tuait en TypeError avant tout marquage. Le réessai est désormais porté
par le dossier (bridge_attempts, bridge_last_error) et par la reprise planifiée : chaque heure
sans alerte, chaque jour avec l'alerte System Manager sur reliquat.
LOT P4 (AUDIT-MANAGEMENT-BACK #1) : le pont est désormais MARQUÉ sur le dossier
(bridge_notified / bridge_notified_at / bridge_last_error) et RE-DRIVÉ
(redrive_bridge_notifications) avec alerte System Manager sur reliquat —
un INS raté n'est plus un silence. Les notifications de PAIEMENT→UF gardent leur propre
re-drive (notify_uf.redrive_uf_notifications).

Financial context transported:
  { person_id, academic_year, program, academic_level,
    bourses_validees: [mirror_keys],
    promotion: {code, rate, captured_date},
    acompte: {present, montant_xof, encaisse: true} }
Le pont y ajoute `event_id` = `admission:inscription:<dossier>` (L3-a, contrat
`L3A/CONTRAT-PONT-INSCRIPTION.md` §1 : la clé d'idempotence du campus est le dossier).

L3-a (E3, plan §2.3) — selon le réglage `identity_emitter_enabled` :
  - **éteint** (défaut, la production d'aujourd'hui) : le pont part à l'INS comme avant ; tout
    statut de succès l'acquitte ; le courriel de félicitations est parti à l'INS, sans numéro
    (`staff.enroll`) ;
  - **allumé** : le pont attend `person_id` (sans lui, la reprise horaire le renverra) ; il n'est
    acquitté qu'à la réception du matricule (`message.student`) — sans matricule (cascade du
    campus rejetée ou en reprise, Q5), le dossier reste « matricule en attente » et la reprise
    renvoie le même contenu ; à l'accusé, **une seule fois** : le matricule est gardé
    (`student_matricule`), le courriel de félicitations part avec lui (Q-M-5), puis le badge
    `student` (ADM-2) est affirmé **dans la même tâche**.
Dans les deux modes, un matricule reçu est gardé.

Ref: ADM-UF-5a, DEC-221 (UF calculates), §3bis-PROMO (locked rate).
"""

from __future__ import annotations

import json
import time

import requests

import frappe

from admission.api._config import (  # HELPERS-DEDUP + DAT-2 garde transport + réglage L3-a
    _get_campus_config,
    _get_uf_config,
    _pii_transport_allowed,
    identity_emitter_enabled,
)
from admission.api._log import log_event  # OBS-2 : log structuré + corrélation dossier_id


CAMPUS_INSCRIPTION_ENDPOINT = (
    "/api/method/portal_app.api.admission_bridge.receive_inscription"
)
UF_RECONCILIATION_ENDPOINT = (
    "/api/method/university_finance.api.admission_reconciliation"
    ".receive_financial_context"
)

# C3-ENROLL (ADM-DEBT-58, contrat DEC-260) : le statut MÉTIER est dans message.status —
# un HTTP 200 portant not_found/error est un ÉCHEC (avant : loggé succès, rien créé, silencieux).
BRIDGE_SUCCESS_STATUSES = {"ok", "already_ins", "created_and_ins"}
UF_RECONCILIATION_SUCCESS_STATUSES = {"reconciled", "stored_pending"}


class BridgeRejected(Exception):
    """Le récepteur a répondu HTTP 200 mais avec un statut métier d'échec.

    Levée pour marquer la tâche en échec (Error Log natif, OBS-1) — exactement comme un échec
    HTTP ; le dossier garde l'erreur et la reprise planifiée le renvoie."""


def _business_status(result):
    """Extrait message.status d'une réponse Frappe ({"message": {...}}) — None si absent."""
    message = result.get("message") if isinstance(result, dict) else None
    if isinstance(message, dict):
        return message.get("status")
    return None


def _check_business_status(result, success_statuses, *, step, dossier_id):
    """ADM-DEBT-58 : statut métier hors succès → log failed + raise (Error Log, reprise planifiée)."""
    status = _business_status(result)
    if status in success_statuses:
        return status
    log_event(step, "failed", dossier_id=dossier_id, error=f"business_status={status!r}", level="error",
              alert_type=step)  # OBS-2 HIGH : step ∈ {bridge_inscription, uf_double_check} = types curés
    raise BridgeRejected(f"{step}: statut métier d'échec reçu du récepteur: {status!r}")


def _build_financial_context(applicant):
    """Build the financial context payload from an Admission Applicant."""
    session = None
    if applicant.session:
        session = frappe.get_doc("Admission Session", applicant.session)

    from admission.api.legal import _get_consent_proof

    consent_proof = _get_consent_proof(applicant.name, "DATA_TRANSFER")

    return {
        "person_id": applicant.person_id or "",
        "dossier_id": applicant.name,  # C3-ENROLL : corrélation pont/logs campus
        "academic_year": session.academic_year if session else "",
        "program": applicant.programme_code or "",
        "academic_level": getattr(applicant, "level_code", "") or "",
        # C3-ENROLL (T4) : identité minimale pour la création headless du Student Applicant
        # campus (A1/DEC-260). PII — l'envoi reste gardé par _pii_transport_allowed (DAT-2).
        "identite": {
            "prenom": applicant.first_name or "",
            "nom": applicant.last_name or "",
            "email": applicant.email or "",
            "tel": applicant.phone or "",
            "date_naissance": str(applicant.date_of_birth or "") if getattr(applicant, "date_of_birth", None) else "",
        },
        "bourses_validees": json.loads(applicant.validated_scholarships or "[]"),
        "promotion": {
            "code": applicant.promo_code or "",
            "rate": float(applicant.promo_rate or 0),
            "captured_date": str(applicant.promo_captured_date or ""),
        },
        "acompte": {
            "present": bool(applicant.acompte_xof and float(applicant.acompte_xof) > 0),
            "montant_xof": float(applicant.acompte_xof or 0),
            "encaisse": True,
        },
        "consent_data_transfer": consent_proof,
    }


def enqueue_bridge_notification(applicant_name):
    """Enqueue the pont POST to campus (non-blocking).

    Called from admission_applicant.py on INS transition. Un seul essai : le réessai est
    porté par le dossier et la reprise planifiée (L3-a, D-ADM-ENQUEUE-RETRY-01).
    """
    frappe.enqueue(
        _send_bridge_notification,
        queue="default",
        applicant_name=applicant_name,
        is_async=True,
    )


def _mark_bridge(applicant_name, *, ok, error=None, matricule=None):
    """LOT P4 — marque l'état d'émission du pont sur le dossier (update_modified=False :
    les fenêtres de rétention reposent sur modified). Trace lisible par le redrive et le staff.
    L3-a : chaque marquage suit un envoi réel au campus ; il compte l'essai (bridge_attempts) ;
    un matricule reçu est gardé (`student_matricule`)."""
    from frappe.utils import now_datetime
    values = {"bridge_notified": 1 if ok else 0,
              "bridge_last_error": (str(error)[:500] if error else None)}
    if ok:
        values["bridge_notified_at"] = now_datetime()
    if matricule:
        values["student_matricule"] = matricule
    frappe.db.set_value("Admission Applicant", applicant_name, values, update_modified=False)
    frappe.db.sql(
        "UPDATE `tabAdmission Applicant` SET bridge_attempts = COALESCE(bridge_attempts, 0) + 1 WHERE name = %s",
        (applicant_name,),
    )


# Statuts rendus par `_send_bridge_notification` quand le dossier n'est PAS répliqué (mode
# allumé) : la reprise ne les compte pas comme renvoyés, l'alerte quotidienne les voit.
EN_ATTENTE_STATUSES = {"waiting_person_id", "waiting_identity_review", "matricule_pending"}

# L'identité du dossier attend une décision humaine au campus (`review_queued`, D-ADM-REVIEW-01) :
# le pont ne partira qu'après elle. Écrit sur le dossier (`bridge_last_error`), lisible au staff.
ATTENTE_REVUE = ("identité en revue au campus (person_review_queued) : le pont attend la "
                 "décision humaine qui posera person_id")

# La reprise du pont tourne sur la file `default`, que RQ coupe vers 300 s (tâches planifiées
# horaire et quotidienne) : au-delà de ce budget, elle rend la main ; les dossiers non vus restent
# comptés et la reprise suivante les reprend (revue de code L3-a, A7). Un envoi dure au plus 30 s
# (pont) et 15 s (badge), d'où la marge.
DUREE_MAX_S = 200
_horloge = time.monotonic


def inscription_event_id(dossier_id):
    """La clé d'idempotence du pont, côté campus (contrat §1) : déterministe par dossier."""
    return f"admission:inscription:{dossier_id}"


def _matricule(result):
    """Le matricule que porte l'accusé (`message.student`, le nom du Student au campus), ou None."""
    message = result.get("message") if isinstance(result, dict) else None
    student = message.get("student") if isinstance(message, dict) else None
    if isinstance(student, str) and student.strip():
        return student.strip()[:140]
    return None


def _cascade_status(result):
    message = result.get("message") if isinstance(result, dict) else None
    cascade = message.get("cascade") if isinstance(message, dict) else None
    return cascade.get("status") if isinstance(cascade, dict) else None


def _send_bridge_notification(applicant_name):
    """POST financial context to campus → Student Applicant INS.

    LOT P5 — idempotence d'émission : déjà acquitté (bridge_notified=1) → skip (un rejeu
    manuel/redrive ne double-POSTe pas ; le récepteur reste idempotent par dossier en
    défense en profondeur). Échec → marquage bridge_last_error puis raise (Error Log ; la
    reprise planifiée renvoie le dossier). Mode allumé (L3-a) : voir la docstring du module."""
    applicant = frappe.get_doc("Admission Applicant", applicant_name)
    if getattr(applicant, "bridge_notified", 0):
        log_event("bridge_inscription", "skipped_already_notified", dossier_id=applicant_name)
        return {"status": "already_notified"}
    allume = identity_emitter_enabled()
    if allume and not applicant.person_id:
        if getattr(applicant, "person_review_queued", 0):
            return _attendre_revue(applicant)
        # L'identité n'est pas encore résolue (assertion après l'OTP en retard) : rien ne part
        # sans elle ; la reprise horaire renverra le dossier dès qu'elle l'est.
        log_event("bridge_inscription", "waiting_person_id", dossier_id=applicant_name, level="warning")
        return {"status": "waiting_person_id"}
    config = _get_campus_config()
    if not config:
        log_event("bridge_inscription", "skipped_no_config", dossier_id=applicant_name, level="warning")
        return None

    if not _pii_transport_allowed(config["url"], context="bridge→campus"):
        return None

    payload = _build_financial_context(applicant)
    payload["event_id"] = inscription_event_id(applicant.name)

    try:
        resp = requests.post(
            config["url"].rstrip("/") + CAMPUS_INSCRIPTION_ENDPOINT,
            json=payload,
            headers={"Content-Type": "application/json", "X-API-Key": config["token"]},
            timeout=30,
        )
        resp.raise_for_status()
        result = resp.json()
        # ADM-DEBT-58 : not_found/error dans le corps = ÉCHEC (raise → Error Log ; reprise planifiée)
        try:
            status = _check_business_status(
                result, BRIDGE_SUCCESS_STATUSES, step="bridge_inscription", dossier_id=applicant_name
            )
        except BridgeRejected as exc:
            _mark_bridge(applicant_name, ok=False, error=exc)
            frappe.db.commit()
            raise
    except requests.RequestException as exc:
        log_event("bridge_inscription", "failed", dossier_id=applicant_name, error=str(exc), level="error",
                  alert_type="bridge_inscription")  # OBS-2 HIGH : étudiant pas créé côté campus
        _mark_bridge(applicant_name, ok=False, error=exc)
        frappe.db.commit()
        raise

    matricule = _matricule(result)
    if not allume:
        log_event("bridge_inscription", "success", dossier_id=applicant_name, business_status=status)
        if getattr(applicant, "ins_deferred_to_ack", 0) == 1:
            # INS faite réglage allumé, réglage éteint depuis (revue de code, A3) : l'accusé fait
            # ce que l'INS a différé — courriel et double contrôle ; pas de badge (éteint).
            if _accuser(applicant_name, matricule):
                _apres_accuse(applicant_name, badge=False)
            return result
        _mark_bridge(applicant_name, ok=True, matricule=matricule)
        frappe.db.commit()
        return result

    if not matricule:
        # Q5 : le campus a pris l'inscription mais sa cascade n'a pas créé l'étudiant (rejetée,
        # en reprise au guichet S-16). Pas d'accusé : la reprise renvoie le même contenu jusqu'au
        # matricule (le récepteur rend alors `already_ins` avec lui).
        cascade = _cascade_status(result)
        log_event("bridge_inscription", "matricule_pending", dossier_id=applicant_name,
                  business_status=status, cascade=cascade, level="warning")
        _mark_bridge(applicant_name, ok=False,
                     error=f"matricule en attente : campus {status}, cascade {cascade!r}")
        frappe.db.commit()
        return {"status": "matricule_pending", "campus": result}

    if not _accuser(applicant_name, matricule):
        # Une autre tâche du même dossier a posé l'accusé entre-temps (le campus lui a rendu le
        # même matricule) : courriel et badge sont les siens.
        log_event("bridge_inscription", "skipped_already_notified", dossier_id=applicant_name)
        return {"status": "already_notified"}
    log_event("bridge_inscription", "success", dossier_id=applicant_name, business_status=status)
    _apres_accuse(applicant_name)
    return result


def _attendre_revue(applicant):
    """Mode allumé : l'identité du dossier est en revue humaine au campus (`review_queued`) —
    l'étudiant inscrit n'existera pas au campus avant cette décision. Ce n'est pas une attente
    ordinaire (revue de code L3-a, A2) : la première fois, l'erreur est écrite sur le dossier
    (`bridge_last_error`) et l'alerte `bridge_inscription` part ; ensuite, la reprise horaire la
    revoit sans réalerter. Aucun envoi, aucun essai compté ; l'alerte quotidienne compte le
    dossier parmi les non répliqués."""
    premiere = applicant.bridge_last_error != ATTENTE_REVUE
    if premiere:
        frappe.db.set_value("Admission Applicant", applicant.name, "bridge_last_error",
                            ATTENTE_REVUE, update_modified=False)
        frappe.db.commit()
    log_event("bridge_inscription", "waiting_identity_review", dossier_id=applicant.name,
              level="error" if premiere else "warning",
              alert_type="bridge_inscription" if premiere else None)
    return {"status": "waiting_identity_review"}


def _accuser(applicant_name, matricule):
    """Pose l'accusé **une seule fois**, dans une seule transaction, avec le courriel de
    félicitations si l'INS l'a différé (`ins_deferred_to_ack`, revue de code A3 : une INS faite
    réglage éteint a déjà eu le sien). Le verrou de ligne (`for_update`) sérialise deux tâches
    du même dossier : la seconde attend la validation de la première, puis lit l'accusé déjà
    posé (lecture verrouillante : la dernière version validée, pas l'instantané de la tâche).
    Rend True si cet appel l'a posé."""
    notifie, differe = frappe.db.get_value("Admission Applicant", applicant_name,
                                           ["bridge_notified", "ins_deferred_to_ack"], for_update=True)
    if notifie:
        return False
    _mark_bridge(applicant_name, ok=True, matricule=matricule)
    if differe == 1:
        from admission.api.notifications import send_enrolled
        send_enrolled(frappe.get_doc("Admission Applicant", applicant_name), student_id=matricule)
    frappe.db.commit()
    return True


def _apres_accuse(applicant_name, *, badge=True):
    """Après l'accusé, dans la même tâche : le badge `student` (ADM-2, mode allumé), puis le
    double contrôle UF si l'INS l'a différé (revue de code A5 : person_id est alors résolu).
    Un échec du badge ne défait pas l'accusé : il est marqué sur le dossier
    (`student_badge_error`) et journalisé par l'émetteur ; la reprise horaire des badges le
    renvoie. Toute autre erreur (revue de code L3-a, A6) est annulée, tracée en Error Log, et ne
    remonte pas : l'accusé est déjà validé, la tâche et la reprise du pont le comptent comme
    répliqué."""
    if badge:
        from admission.api.identity_emitter import _send_student_badge_assertion
        try:
            _send_student_badge_assertion(applicant_name)
        except requests.RequestException:
            frappe.logger("bridge").warning(
                f"Badge student différé pour {applicant_name} (reprise horaire) : {frappe.get_traceback()}"
            )
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title=f"Badge student après l'accusé : dossier {applicant_name}")
            log_event("student_badge", "failed_after_ack", dossier_id=applicant_name, level="error",
                      alert_type="student_badge")
            frappe.db.commit()
    if frappe.db.get_value("Admission Applicant", applicant_name, "ins_deferred_to_ack") == 1:
        try:
            enqueue_double_check(applicant_name)
        except Exception:
            frappe.logger("bridge").warning(
                f"Double-check enqueue failed for {applicant_name}: {frappe.get_traceback()}"
            )


def enqueue_double_check(applicant_name):
    """Enqueue the double-check POST to UF (non-blocking).

    Called from admission_applicant.py on INS transition. Un seul essai (L3-a,
    D-ADM-ENQUEUE-RETRY-01 : `retry` n'est pas un paramètre de `frappe.enqueue`).
    """
    frappe.enqueue(
        _send_double_check,
        queue="default",
        applicant_name=applicant_name,
        is_async=True,
    )


def _send_double_check(applicant_name):
    """POST financial context directly to UF for reconciliation."""
    applicant = frappe.get_doc("Admission Applicant", applicant_name)
    config = _get_uf_config()
    if not config:
        log_event("uf_double_check", "skipped_no_config", dossier_id=applicant_name, level="warning")
        return None

    if not _pii_transport_allowed(config["url"], context="double-check→UF"):
        return None

    payload = _build_financial_context(applicant)

    try:
        resp = requests.post(
            config["url"].rstrip("/") + UF_RECONCILIATION_ENDPOINT,
            json=payload,
            headers=_uf_auth_headers(config),
            timeout=15,
        )
        resp.raise_for_status()
        result = resp.json()
        # ADM-DEBT-58 (symétrie) : error dans le corps = ÉCHEC (stored_pending reste un succès :
        # la réconciliation se rejouera quand le Student Fee existera).
        status = _check_business_status(
            result, UF_RECONCILIATION_SUCCESS_STATUSES, step="uf_double_check", dossier_id=applicant_name
        )
        log_event("uf_double_check", "success", dossier_id=applicant_name, business_status=status)
        return result
    except requests.RequestException as exc:
        log_event("uf_double_check", "failed", dossier_id=applicant_name, error=str(exc), level="error",
                  alert_type="uf_double_check")  # OBS-2 HIGH : réconciliation UF cassée
        raise


def _uf_auth_headers(config):
    headers = {"Content-Type": "application/json"}
    if config.get("api_key") and config.get("api_secret"):
        headers["Authorization"] = f"token {config['api_key']}:{config['api_secret']}"
    return headers


# ── LOT P4 : redrive du pont INS (hooks.py : chaque heure, et chaque jour avec l'alerte) ──


def redrive_bridge_notifications_hourly():
    """L3-a (D-ADM-ENQUEUE-RETRY-01) : la reprise horaire, sans alerte. L'alerte System
    Manager reste quotidienne (redrive_bridge_notifications), pour ne pas écrire chaque heure."""
    return redrive_bridge_notifications(alert=False)


def redrive_bridge_notifications(alert=True):
    """Rattrape les dossiers INS jamais acquittés par le campus (bridge_notified=0).

    Miroir de notify_uf.redrive_uf_notifications : renvoi SYNCHRONE (pas de re-enqueue —
    on veut le résultat), idempotent (skip si acquitté entre-temps), alerte System
    Manager s'il reste des dossiers non répliqués après le passage (si `alert`). Non-bloquant
    par dossier : un échec n'arrête pas la file.

    Revue de code L3-a : n'est compté renvoyé qu'un dossier réellement parti (A4) — un envoi
    bloqué par la garde de transport (DAT-2) reste à répliquer et l'alerte le voit. Sans campus
    configuré (la production d'aujourd'hui), rien ne peut partir : ces dossiers restent comptés
    (`no_config`) mais l'alerte se tait sur eux, comme aujourd'hui. Au-delà de `DUREE_MAX_S`,
    la reprise rend la main ; les dossiers non vus restent à répliquer (A7).
    """
    names = frappe.get_all(
        "Admission Applicant",
        filters={"status": "INS", "anonymized": ("!=", 1), "bridge_notified": ("!=", 1)},
        pluck="name",
    )
    campus_configure = bool(_get_campus_config())
    debut = _horloge()
    redriven = sans_campus = 0
    for vus, name in enumerate(names):
        if _horloge() - debut > DUREE_MAX_S:
            frappe.logger("bridge").warning(
                f"Bridge redrive: time budget {DUREE_MAX_S} s reached, {len(names) - vus} not seen "
                f"(next run)."
            )
            break
        try:
            sent = _send_bridge_notification(name)
            if sent is None:
                # Rien n'est parti : pas de campus configuré, ou garde de transport (DAT-2).
                sans_campus += 0 if campus_configure else 1
                continue
            # Mode allumé : en attente de person_id, de la revue d'identité ou du matricule.
            if isinstance(sent, dict) and sent.get("status") in EN_ATTENTE_STATUSES:
                continue
            redriven += 1
        except Exception:
            frappe.logger("bridge").warning(
                f"Bridge redrive failed for {name}: {frappe.get_traceback()}"
            )
    remaining = len(names) - redriven
    if remaining - sans_campus > 0 and alert:
        _alert_unbridged_inscriptions(remaining - sans_campus)
    frappe.logger("bridge").info(
        f"Bridge redrive: {redriven}/{len(names)} re-sent, {remaining} still pending"
        f"{f' ({sans_campus} without campus configuration)' if sans_campus else ''}."
    )
    bilan = {"redriven": redriven, "candidates": len(names), "remaining": remaining}
    if sans_campus:
        bilan["no_config"] = sans_campus
    return bilan


def _alert_unbridged_inscriptions(count):
    """Alerte native (email System Manager) si des INS restent non répliqués au campus."""
    try:
        from frappe.utils.user import get_system_managers
        recipients = get_system_managers(only_name=False)
        if recipients:
            frappe.sendmail(
                recipients=recipients,
                subject=f"[Admission] {count} inscription(s) non repliquee(s) au campus",
                message=(
                    f"{count} dossier(s) INS n'ont pas pu etre transmis au campus apres "
                    f"re-drive (etudiant NON cree). Voir bridge_last_error et bridge_attempts sur "
                    f"les dossiers et l'Error Log (bridge_inscription failed)."
                ),
            )
    except Exception:
        frappe.logger("bridge").error(
            f"Bridge redrive alert email failed: {frappe.get_traceback()}"
        )
