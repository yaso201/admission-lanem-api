"""Endpoints back-office staff (PAY-CONFIRM-AGENT).

Auth = session Frappe authentifiée + rôle (PAS de token candidat ; ce sont des endpoints staff,
donc `@frappe.whitelist()` sans allow_guest → session requise). Réutilise la cascade et les
helpers de paiement existants (pas de duplication de la notif UF : portée par le hook on_payment_update).
"""

import csv
import io
import json
import re
import unicodedata

import frappe
from frappe.utils import now_datetime, add_days, getdate, nowdate

from admission.api._log import log_event
from admission.api.public import (
    _apply_exclusivity_local,
    _ensure_enrollment_fee,
    _ensure_fee,
    _error,
    _ok,
    _assert_fee_unpaid,
    _prepare_fee_channel,
    apply_confirmed_payment_cascade,
    PAYMENT_FORBIDDEN_STATES,
    prepare_enrollment_online_payment,
    prepare_online_payment,
    PIECES_FOURNIE_STATUSES,
    requise_effective,
    pieces_requises_non_verifiees,
    notify_pieces_blocked,
    pieces_recap,
    _record_piece_verdict,
    _validate_piece_file,
    _generate_token,
    _hash,
    TOKEN_TTL_DAYS,
)
from admission.api.notifications import (
    send_decision_notification,
    send_enrolled,
    send_incompletude_notification,
    send_pieces_recap_notification,
    send_prepa_decision_notification,
    send_withdrawal_notification,
)
from admission.api.receipt import send_payment_receipt

from admission.api.permissions import roles_at_or_above
from admission.api._actions import (
    action_context,
    available_actions,
    blocked_actions,
    can_control_pieces,
    can_manage_payments,
    payment_allowed_states,
    payment_state_allowed,
)
from admission.api import exam_grading

# FIX-ROLES-HIERARCHIE — modele B ascendant : chaque action declare son NIVEAU MIN ;
# roles_at_or_above l'expanse vers le haut (+ System Manager). Un superieur couvre l'inferieur.
ADMIN_UP = roles_at_or_above("Admission Administratif")   # {Admin, Resp, Dir, SysMgr}
RESP_UP = roles_at_or_above("Admission Responsable")      # {Resp, Dir, SysMgr}
DIR_UP = roles_at_or_above("Admission Direction")         # {Dir, SysMgr}
# FIX-ROLES-HYBRIDE-WORKFLOW — modèle HYBRIDE : les DÉCISIONS « maker » sont EXACTES (Responsable
# SANS Direction) pour préserver la séparation maker-checker (SoD / ISO 27001 A.5.3) — la Direction
# valide (checker) mais ne décide pas. SysMgr reste break-glass. L'opérationnel reste ascendant.
RESP_EXACT = ("Admission Responsable", "System Manager")  # décisions maker (Direction EXCLUE)
CONFIRM_ROLES = ADMIN_UP                                  # actions confirm = niveau min Administratif
OFFLINE_MODES = {"cash": "Cash", "bank": "Bank"}

# TRANSFERT-SESSION — décisions DEC-V à DEC-AB.
TRANSFER_ELIGIBLE_STATES = ("SOU", "INC", "ETU")
TRANSFER_REASON_CODES = ("maladie", "accident", "urgence familiale", "force majeure", "autre")
ABSENCE_TRANSFER_DAYS = 7


def _guard_write_scope(applicant):
    """FIX-D-CONF-04 — applique le cloisonnement (permissions.has_permission) à l'ÉCRITURE. Les mutations
    font save(ignore_permissions=True) qui court-circuite le hook has_permission → on le CONSULTE
    explicitement, avant la mutation, avec la MÊME règle et la MÊME source que la lecture.

    OFF / bypass (SM, Admin) / in-scope → has_permission renvoie None (défère) → autorisé : le mode OFF
    est strictement préservé (aucune régression). ON + hors périmètre → False → refus 403 typé (jamais
    de 500, jamais de silence). Ne sur-bloque pas : un acteur DANS son périmètre mute normalement."""
    from admission.api import permissions as _perm
    # user NON passé explicitement : has_permission le résout depuis frappe.session (même source réelle).
    # Identique en prod ; évite tout couplage au frappe mocké dans les tests unitaires (défère au vrai
    # utilisateur du runner = Administrator → bypass → None → OFF strictement préservé).
    if _perm.has_permission(doc=applicant, ptype="write") is False:
        return _error("FORBIDDEN_SCOPE",
                      "Action hors de votre périmètre de consultation (cloisonnement activé).", 403)
    return None


def _frais1_confirmed(applicant):
    """Même prédicat que la convocation : un frais 1 réellement confirmé, jamais déduit du statut."""
    from admission.api.convocation import _frais1_confirmed_payment
    return bool(_frais1_confirmed_payment(applicant))


def _capacity_snapshot(session_doc, incoming=1):
    """CAL-AMEL-R / DEC-AA — information uniquement, jamais une garde bloquante."""
    before = int(frappe.db.count("Admission Applicant", {"session": session_doc.name}) or 0)
    raw_capacity = getattr(session_doc, "capacity", None)
    capacity = int(raw_capacity) if raw_capacity not in (None, "") else None
    after = before + int(incoming or 0)
    exceeded = capacity is not None and after > capacity
    return {
        "before": before,
        "after": after,
        "capacity": capacity,
        "exceeded": exceeded,
        "warning": (
            f"{after} / {capacity} places — capacité dépassée, transfert néanmoins autorisé."
            if exceeded else None
        ),
    }


def _transfer_target_row(session_doc):
    cap = _capacity_snapshot(session_doc, incoming=1)
    return {
        "session_id": session_doc.name,
        "label": session_doc.label,
        "academic_year": session_doc.academic_year,
        "exam_date": str(session_doc.exam_date) if session_doc.exam_date else None,
        "applicant_count": cap["before"],
        "capacity": cap["capacity"],
        "would_exceed_capacity": cap["exceeded"],
        "capacity_warning": cap["warning"],
    }


def _available_transfer_targets(applicant):
    """DEC-X/GK9 — même programme, selectable serveur, épreuve strictement future."""
    from admission.api.sessions import is_session_selectable

    today = getdate(nowdate())
    rows = frappe.get_all(
        "Admission Session",
        filters={"programme_code": applicant.programme_code, "name": ["!=", applicant.session]},
        fields=[
            "name", "label", "academic_year", "programme_code", "exam_date", "capacity",
            "lifecycle_state", "is_open", "closes_on",
        ],
        order_by="exam_date asc",
        limit_page_length=500,
    )
    return [
        _transfer_target_row(row) for row in rows
        if row.exam_date and getdate(row.exam_date) > today and is_session_selectable(row)
    ]


def _target_session_or_error(applicant, target_session):
    from admission.api.sessions import is_session_selectable

    if not target_session or not frappe.db.exists("Admission Session", target_session):
        return None, _error("INVALID_TARGET_SESSION", "Session cible inconnue.", 404)
    if target_session == applicant.session:
        return None, _error("SAME_SESSION", "La session cible doit différer de la session actuelle.", 409)
    target = frappe.get_doc("Admission Session", target_session)
    if target.programme_code != applicant.programme_code:
        return None, _error("PROGRAMME_MISMATCH", "La session cible doit porter le même programme.", 409)
    if not getattr(target, "exam_date", None) or getdate(target.exam_date) <= getdate(nowdate()):
        return None, _error("TARGET_NOT_FUTURE", "L'épreuve de la session cible doit être future.", 409)
    if not is_session_selectable(target):
        return None, _error("TARGET_NOT_SELECTABLE", "La session cible n'est pas sélectionnable.", 409)
    return target, None


def _validate_transfer_attachment(file_ref, applicant):
    if not file_ref:
        return None, None
    file_name, err = _validate_piece_file(file_ref, applicant)
    if err:
        return None, err
    return frappe.db.get_value("File", file_name, "file_url"), None


def _record_transfer(applicant, from_session, to_session, transfer_type, *, status_before,
                     reason_code=None, reason_detail=None, justificatif=None, batch_ref=None,
                     capacity=None, convocation_reissued=False):
    return frappe.get_doc({
        "doctype": "Admission Applicant Transfer Log",
        "applicant": applicant.name,
        "transfer_type": transfer_type,
        "from_session": from_session,
        "to_session": to_session,
        "status_before": status_before,
        "status_after": applicant.status,
        "reason_code": reason_code,
        "reason_detail": reason_detail,
        "justificatif": justificatif,
        "transferred_at": now_datetime(),
        "actor": frappe.session.user,
        "batch_ref": batch_ref,
        "capacity_before": (capacity or {}).get("before"),
        "capacity_after": (capacity or {}).get("after"),
        "convocation_reissued": 1 if convocation_reissued else 0,
    }).insert(ignore_permissions=True)


def _move_applicant_session(applicant, target, transfer_type, *, status_after=None,
                            reason_code=None, reason_detail=None, justificatif=None,
                            batch_ref=None, incoming=1):
    """Déplace le dossier et ses frais dans la transaction courante; aucun appel UF (DEC-AB)."""
    origin = frappe.get_doc("Admission Session", applicant.session)
    from_session = applicant.session
    status_before = applicant.status
    capacity = _capacity_snapshot(target, incoming=incoming)

    applicant.session = target.name
    if status_after:
        applicant.status = status_after
    applicant.save(ignore_permissions=True)

    # DEC-W/DEC-AB : le frais suit le dossier, les paiements restent liés au même Applicant Fee.
    # Aucune nouvelle ligne de frais, aucune seconde notification UF.
    fee_names = frappe.get_all("Applicant Fee", filters={"applicant": applicant.name}, pluck="name")
    for fee_name in fee_names:
        frappe.db.set_value("Applicant Fee", fee_name, "session", target.name)

    from admission.api.convocation import reissue_transfer_convocation
    reissued = reissue_transfer_convocation(applicant, target, origin, transfer_type)
    log = _record_transfer(
        applicant, from_session, target.name, transfer_type,
        status_before=status_before, reason_code=reason_code, reason_detail=reason_detail,
        justificatif=justificatif, batch_ref=batch_ref, capacity=capacity,
        convocation_reissued=reissued,
    )
    log_event(
        "transfer_session", "success", dossier_id=applicant.name, ref=log.name,
        transfer_type=transfer_type, from_session=from_session, to_session=target.name,
    )
    return {
        "dossier_id": applicant.name,
        "from_session": from_session,
        "to_session": target.name,
        "status": applicant.status,
        "fee_count": len(fee_names),
        "convocation_reissued": bool(reissued),
        "capacity": capacity,
        "transfer_log": log.name,
    }


def _transfer_action_context(applicant, session_doc):
    if not session_doc or not bool(getattr(session_doc, "is_prepa_session", 0)):
        return {"transfer_ready": False, "absence_mark_ready": False,
                "absence_transfer_ready": False}
    today = getdate(nowdate())
    exam_date = getdate(session_doc.exam_date) if getattr(session_doc, "exam_date", None) else None
    paid = _frais1_confirmed(applicant)
    voluntary_used = frappe.db.count(
        "Admission Applicant Transfer Log",
        {"applicant": applicant.name, "transfer_type": "voluntary"},
    )
    targets = _available_transfer_targets(applicant)
    return {
        "transfer_ready": bool(
            applicant.status in TRANSFER_ELIGIBLE_STATES and paid and not voluntary_used
            and exam_date and today < exam_date and targets
        ),
        "absence_mark_ready": bool(applicant.status == "ETU" and paid and exam_date and today >= exam_date),
        "absence_transfer_ready": bool(
            applicant.status == "ABS" and paid and exam_date
            and exam_date <= today <= getdate(add_days(exam_date, ABSENCE_TRANSFER_DAYS)) and targets
        ),
    }


def _transfer_payload(applicant, session_doc):
    logs = frappe.get_all(
        "Admission Applicant Transfer Log",
        filters={"applicant": applicant.name},
        fields=[
            "name", "transfer_type", "from_session", "to_session", "status_before",
            "status_after", "reason_code", "reason_detail", "justificatif", "transferred_at",
            "actor", "batch_ref", "capacity_before", "capacity_after", "convocation_reissued",
        ],
        order_by="transferred_at desc",
        limit_page_length=50,
    )
    voluntary_used = sum(1 for row in logs if row.transfer_type == "voluntary")
    exam_date = getdate(session_doc.exam_date) if session_doc and session_doc.exam_date else None
    return {
        "eligible_states": list(TRANSFER_ELIGIBLE_STATES),
        "voluntary_used": voluntary_used,
        "voluntary_remaining": max(0, 1 - voluntary_used),
        "absence_deadline": (
            str(add_days(exam_date, ABSENCE_TRANSFER_DAYS)) if applicant.status == "ABS" and exam_date else None
        ),
        "reason_codes": list(TRANSFER_REASON_CODES),
        "targets": _available_transfer_targets(applicant) if bool(getattr(session_doc, "is_prepa_session", 0)) else [],
        "history": logs,
    }


def _resolve_pending_payment(dossier_id, payment_id=None):
    """Retourne l'Applicant Fee Payment à confirmer pour ce dossier, ou None si aucun en attente."""
    if payment_id:
        payment = frappe.get_doc("Applicant Fee Payment", payment_id)
        if payment.applicant != dossier_id:
            frappe.throw("Le paiement indiqué n'appartient pas à ce dossier.")
        return payment
    names = frappe.get_all(
        "Applicant Fee Payment",
        # Confirmation offline = canaux espèce/banque seulement ; on ignore les Pending Online
        # (initiation online candidat/agent), confirmés par le webhook → pas de confusion avec un orphelin.
        filters={"applicant": dossier_id, "payment_status": "Pending", "payment_mode": ["in", ["Cash", "Bank"]]},
        pluck="name",
    )
    if not names:
        return None
    if len(names) > 1:
        frappe.throw("Plusieurs paiements en attente pour ce dossier — préciser payment_id.")
    return frappe.get_doc("Applicant Fee Payment", names[0])


@frappe.whitelist()
def confirm_offline_payment(dossier_id=None, payment_mode=None, justificatif=None, payment_id=None):
    """Confirme un paiement offline (espèce/banque) — scénarios 1 & 2 (corrige le 🔴 dead-end C1).

    Rôle Administratif. Idempotent (rejeu sur un paiement déjà confirmé = no-op). Justificatif
    obligatoire (garde validate, espèce/banque). Au Confirmed : cascade fee Paid + SOP→SOU ; le
    hook on_payment_update notifie UF. Aucun appel direct à notify_uf/promo/consent.
    """
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    # FIX-D-CONF-04 : garde de périmètre AVANT toute confirmation (l'argent est un effet fort).
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err

    payment = _resolve_pending_payment(dossier_id, payment_id)
    if not payment:
        return _error("NO_PENDING_PAYMENT", "Aucun paiement en attente à confirmer.", 404)
    # Un acte déjà acquis reste idempotent, même si le dossier a avancé depuis : ce rejeu ne
    # constitue pas une nouvelle confirmation et ne produit aucun effet.
    if payment.payment_status != "Pending":
        return _ok({"idempotent": True, "payment_id": payment.name, "status": payment.payment_status})
    fee = frappe.get_doc("Applicant Fee", payment.applicant_fee) if payment.applicant_fee else None
    if not fee:
        return _error("INVALID_FEE", "Le paiement n'est relié à aucun frais valide.", 409)
    if not payment_state_allowed(applicant.status, fee.fee_type):
        allowed = "/".join(payment_allowed_states(fee.fee_type)) or "aucun état"
        return _error(
            "INVALID_STATE",
            f"Confirmation du frais {fee.fee_type} possible seulement depuis {allowed}.",
            409,
        )
    if payment_mode:
        norm = OFFLINE_MODES.get(str(payment_mode).strip().lower())
        if not norm:
            return _error("MODE_INVALID", "Mode de paiement invalide (cash ou bank).", 400)
        payment.payment_mode = norm
    if justificatif:
        payment.justificatif = justificatif

    # ADM-DEBT-25 : canal aligné sur le mode FINAL confirmé (corrige aussi un declare
    # banque encaissé en espèces, et renseigne les Pending legacy sans source).
    payment.source = "espece" if payment.payment_mode == "Cash" else "banque"

    # D-MANUAL-ROBUST-25 : aligne la dégradation du manuel sur KkiaPay (l'invariant argent était déjà
    # garanti par l'index unique confirmed_fee, R3 — ici on remplace un 500 par un 409 propre).
    # Pré-check = garde amont B1 RÉUTILISÉE (_assert_fee_unpaid) : fee déjà crédité → 409 « déjà réglé »,
    # le Pending manuel reste INTACT (canal HUMAIN : le staff décide — rejeter/rembourser).
    already = _assert_fee_unpaid(fee)
    if already:
        return already

    payment.payment_status = "Confirmed"
    payment.paid_at = now_datetime()
    payment.confirmed_by = frappe.session.user
    # save() → validate (justificatif obligatoire Cash/Bank) + hook on_payment_update (notif UF)
    try:
        payment.save(ignore_permissions=True)
    except frappe.UniqueValidationError:
        # Course perdue à l'index entre le pré-check et le save (concurrent) → dégradation gracieuse,
        # PAS de 500 ; le Pending survit (le staff traite le doublon). Trace non silencieuse.
        frappe.db.rollback()
        log_event("payment_offline", "already_paid_race", dossier_id=dossier_id, level="warning")
        return _error("ALREADY_PAID", "Ce frais vient d'être réglé par un autre paiement.", 409)

    apply_confirmed_payment_cascade(applicant, fee)
    send_payment_receipt(payment, applicant=applicant, fee=fee)  # reçu PDF mailé (non-bloquant)

    log_event("payment_offline", "confirmed", dossier_id=dossier_id, mode=payment.payment_mode)
    return _ok({"dossier_id": dossier_id, "status": applicant.status, "payment_id": payment.name})


@frappe.whitelist()
def request_complement(dossier_id=None, motif=None):
    """C1-COMPLETUDE — renvoie un dossier en Incomplet (INC) avec motif obligatoire.

    Role-gardé PAR ÉTAT (PO-5) : Administratif depuis SOU, Responsable depuis ETU. INC seulement
    depuis SOU/ETU. Le contrôleur trace la transition (Transition Log) via le save (rôle gardé →
    validate_workflow OK). La notification candidat est posée en phase b.
    """
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    state = applicant.status
    if state == "SOU":
        frappe.only_for(ADMIN_UP)
    elif state == "ETU":
        frappe.only_for(RESP_UP)
    else:
        return _error("INVALID_STATE", "Renvoi en incomplet possible seulement depuis SOU ou ETU.", 409)
    if not motif or not str(motif).strip():
        return _error("MOTIF_REQUIRED", "Le motif d'incomplétude est obligatoire.", 400)
    applicant.motif_incompletude = str(motif).strip()
    applicant.status = "INC"
    # FIX-RETOUR-DOSSIER #5 : rotation du token (pattern récap SOU, cf. notify_pieces_recap) →
    # le mail INC porte un lien /reprise tokenisé (ouvrable sur appareil vierge). Le clair n'est
    # jamais persisté ; l'OTP reste re-exigé à l'arrivée (double barrière). 1 seul save.
    tok = _generate_token()
    applicant.dossier_token_hash = _hash(tok)
    applicant.token_expires_at = add_days(now_datetime(), TOKEN_TTL_DAYS)
    applicant.otp_verified = 0
    applicant.save(ignore_permissions=True)
    send_incompletude_notification(applicant, applicant.motif_incompletude, token=tok)  # non-bloquant
    log_event("request_complement", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "INC"})


@frappe.whitelist()
def start_review(dossier_id=None):
    """C1-ETUDE — met un dossier en étude (SOU→ETU).

    Role-gardé **Administratif** (A1 tranchée : l'Administratif instruit/met en étude, le Responsable
    décide). Trace via Transition Log (save, rôle gardé → validate_workflow OK).
    """
    frappe.only_for(ADMIN_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "SOU":
        return _error("INVALID_STATE", "Mise en étude possible seulement depuis Soumis (SOU).", 409)
    # Lot 3c — garde contrôle documentaire : toutes les requises EFFECTIVES doivent être 'verified'
    # avant l'étude (waived exclu via requise_effective). Le critère est partagé (public.py).
    non_verifiees = pieces_requises_non_verifiees(applicant)
    if non_verifiees:
        labels = ", ".join(p["label"] for p in non_verifiees)
        return _error("PIECES_NON_VERIFIEES",
                      f"Contrôle documentaire incomplet — pièces non vérifiées : {labels}.", 409)
    applicant.status = "ETU"
    applicant.save(ignore_permissions=True)
    log_event("start_review", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ETU"})


def _stamp_decision(applicant):
    """Pose decided_by (compte staff réel) + decision_date (now) — trace de la dernière décision,
    dans le MÊME save que la transition (decided_by read-only = trace non falsifiable)."""
    applicant.decided_by = frappe.session.user
    applicant.decision_date = now_datetime()


@frappe.whitelist()
def mark_admissible(dossier_id=None):
    """C1-ETUDE — décision Admissible (ETU/ATT→ADM). Responsable (maker EXACT, SoD). decided_by/date posés."""
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status not in ("ETU", "ATT"):
        return _error("INVALID_STATE", "Décision admissible possible depuis En étude (ETU) ou Liste d'attente (ATT).", 409)
    notes_gate = _require_validated_notes_if_prepa(applicant)
    if notes_gate:
        return notes_gate
    _stamp_decision(applicant)
    applicant.status = "ADM"
    applicant.save(ignore_permissions=True)
    if _is_prepa(applicant):
        send_prepa_decision_notification(applicant, "admis")  # mail Prépa avec notes (DEC-197)
    else:
        send_decision_notification(applicant, "admissible")  # mail générique (Licence) — jamais les deux
    log_event("mark_admissible", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ADM"})


@frappe.whitelist()
def waitlist(dossier_id=None, rang=None):
    """C1-ETUDE — mise en liste d'attente (ETU→ATT). Responsable (maker EXACT, SoD). Rang optionnel."""
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ETU":
        return _error("INVALID_STATE", "Mise en liste d'attente possible seulement depuis En étude (ETU).", 409)
    notes_gate = _require_validated_notes_if_prepa(applicant)
    if notes_gate:
        return notes_gate
    if rang is not None:
        try:
            applicant.rang_liste_attente = int(rang)
        except (ValueError, TypeError):
            return _error("RANG_INVALID", "Rang de liste d'attente invalide.", 400)
    _stamp_decision(applicant)
    applicant.status = "ATT"
    applicant.save(ignore_permissions=True)
    if _is_prepa(applicant):
        send_prepa_decision_notification(applicant, "liste d'attente")
    else:
        send_decision_notification(applicant, "liste d'attente")
    log_event("waitlist", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ATT"})


@frappe.whitelist()
def refuse(dossier_id=None, motif=None):
    """C1-ETUDE + W2 (B0.2) — refus (ETU→REF par le Responsable ; ADM→REF par la DIRECTION,
    calé sur le Workflow : revenir sur une admissibilité = niveau supérieur). Motif OBLIGATOIRE.
    Role-gardé PAR ÉTAT (même pattern que request_complement)."""
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status == "ETU":
        frappe.only_for(RESP_EXACT)   # maker EXACT (décision de refus en étude)
    elif applicant.status == "ADM":
        frappe.only_for(DIR_UP)       # checker EXACT (revenir sur une admissibilité = Direction)
    else:
        return _error("INVALID_STATE", "Refus possible depuis En étude (ETU, Responsable) ou Admissible (ADM, Direction).", 409)
    notes_gate = _require_validated_notes_if_prepa(applicant)
    if notes_gate:
        return notes_gate
    if not motif or not str(motif).strip():
        return _error("MOTIF_REQUIRED", "Le motif de refus est obligatoire.", 400)
    applicant.motif_refus = str(motif).strip()
    _stamp_decision(applicant)
    applicant.status = "REF"
    applicant.save(ignore_permissions=True)
    if _is_prepa(applicant):
        send_prepa_decision_notification(applicant, "refusé")
    else:
        send_decision_notification(applicant, "refusé", motif=applicant.motif_refus)  # motif inclus
    log_event("refuse", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "REF"})


@frappe.whitelist()
def accept_admission(dossier_id=None, bourses_validees=None):
    """C1-ETUDE — acceptation finale de l'admission (ADM→ACC). Role-gardé Direction.

    IMPÉRATIF : passe par save() (le contrôleur) pour DÉCLENCHER _on_accepted → création du frais 2
    d'inscription (_ensure_enrollment_fee). NE PAS court-circuiter (db.set_value sauterait le frais 2).
    L'acceptation est tracée par le Transition Log (acteur Direction).

    C2-BOURSES (ruling R2) : `bourses_validees` OPTIONNEL (liste de mirror_keys) — la Direction
    valide les bourses DANS LE MÊME GESTE que l'acceptation (D11 §6.3 : validées à l'ACC,
    notifiées AVEC la décision). Omis → comportement inchangé (rétro-compatible). Gardes :
    ⊆ requested, existence miroir, exclusivité (R3). Bourses + ACC partent dans le MÊME save.
    """
    frappe.only_for(DIR_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ADM":
        return _error("INVALID_STATE", "Acceptation possible seulement depuis Admissible (ADM).", 409)
    notes_gate = _require_validated_notes_if_prepa(applicant)
    if notes_gate:
        return notes_gate
    if bourses_validees is not None:
        bourses_err = _apply_validated_scholarships(applicant, bourses_validees)
        if bourses_err:
            return bourses_err  # gardes AVANT toute transition : un refus de bourse ne change rien
    applicant.status = "ACC"
    # Rotation du token (même patron que request_complement / notify_pieces_recap) → le mail
    # d'acceptation porte un lien /reprise TOKENISÉ. Sans lui, le CTA « Confirmer ma place »
    # pointait sur /suivi NU : page qui n'identifie le candidat que par l'ancrage navigateur
    # (30 min), donc cul-de-sac dès que le mail est ouvert ailleurs ou plus tard — aucun accès
    # au paiement des frais 2 (constat 2026-09-22). Le clair n'est jamais persisté ; l'OTP reste
    # re-exigé à l'arrivée (double barrière). 1 seul save.
    tok = _generate_token()
    applicant.dossier_token_hash = _hash(tok)
    applicant.token_expires_at = add_days(now_datetime(), TOKEN_TTL_DAYS)
    applicant.otp_verified = 0
    applicant.save(ignore_permissions=True)  # → _on_accepted (frais 2) ; ne pas court-circuiter
    # Bourse notifiée AVEC la décision (D11 §6.3) — taux indicatifs, jamais de montants (R4).
    send_decision_notification(applicant, "admission acceptée",
                               bourses=_validated_scholarship_details(applicant),
                               token=tok)  # générique (Prépa+Licence ; notes déjà envoyées à l'admissibilité)
    log_event("accept_admission", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ACC",
                "validated_scholarships": json.loads(applicant.validated_scholarships or "[]")})


# ── TRANSFERT-SESSION : transfert individuel, ABS et annulation institutionnelle ─────────────

@frappe.whitelist()
def transfer_session(dossier_id=None, target_session=None):
    """Transfert anticipé volontaire, au plus une fois, jusqu'à J-1 inclus."""
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "Le transfert de session est réservé aux dossiers à concours.", 409)
    if applicant.status not in TRANSFER_ELIGIBLE_STATES:
        return _error(
            "INVALID_STATE",
            f"Transfert possible seulement depuis {', '.join(TRANSFER_ELIGIBLE_STATES)}.", 409,
        )
    if not _frais1_confirmed(applicant):
        return _error("FEE_NOT_PAID", "Le frais de candidature doit être confirmé.", 409)
    origin = frappe.get_doc("Admission Session", applicant.session)
    if not origin.exam_date or getdate(nowdate()) >= getdate(origin.exam_date):
        return _error(
            "VOLUNTARY_WINDOW_CLOSED",
            "Le transfert anticipé ferme le jour de l'épreuve (autorisé jusqu'à J-1 inclus).", 409,
        )
    if frappe.db.count(
        "Admission Applicant Transfer Log",
        {"applicant": applicant.name, "transfer_type": "voluntary"},
    ):
        return _error("VOLUNTARY_QUOTA_USED", "Le transfert volontaire unique a déjà été utilisé.", 409)
    target, err = _target_session_or_error(applicant, target_session)
    if err:
        return err
    return _ok(_move_applicant_session(applicant, target, "voluntary"))


@frappe.whitelist()
def mark_absent(dossier_id=None):
    """DEC-Z/INV-HUMAN — décision manuelle Responsable ETU→ABS, après l'épreuve seulement."""
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "L'absence au concours ne concerne que les dossiers Prépa.", 409)
    if applicant.status != "ETU":
        return _error("INVALID_STATE", "L'absence se décide seulement depuis En étude (ETU).", 409)
    if not _frais1_confirmed(applicant):
        return _error("NOT_CONVOKED", "Le dossier ne porte pas de frais 1 confirmé.", 409)
    session = frappe.get_doc("Admission Session", applicant.session)
    if not session.exam_date or getdate(nowdate()) < getdate(session.exam_date):
        return _error("ABS_TOO_EARLY", "L'absence ne peut être décidée qu'après l'épreuve.", 409)
    applicant.status = "ABS"
    applicant.save(ignore_permissions=True)
    log_event("mark_absent", "success", dossier_id=applicant.name, session=applicant.session)
    return _ok({
        "dossier_id": applicant.name,
        "status": "ABS",
        "transfer_deadline": str(add_days(getdate(session.exam_date), ABSENCE_TRANSFER_DAYS)),
    })


@frappe.whitelist()
def transfer_justified_absence(dossier_id=None, target_session=None, reason_code=None,
                               reason_detail=None, justificatif=None):
    """ABS→ETU dans les 7 jours suivant l'épreuve, avec motif écrit et pièce facultative."""
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ABS":
        return _error("INVALID_STATE", "Le transfert justifié exige un dossier Absent (ABS).", 409)
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "Le transfert d'absence concerne les dossiers Prépa.", 409)
    if not _frais1_confirmed(applicant):
        return _error("NOT_CONVOKED", "Le dossier ne porte pas de frais 1 confirmé.", 409)
    session = frappe.get_doc("Admission Session", applicant.session)
    if not session.exam_date:
        return _error("NO_EXAM", "La session d'origine ne porte pas de date d'épreuve.", 409)
    exam_date, today = getdate(session.exam_date), getdate(nowdate())
    deadline = getdate(add_days(exam_date, ABSENCE_TRANSFER_DAYS))
    if today < exam_date or today > deadline:
        return _error(
            "ABSENCE_WINDOW_CLOSED",
            f"Le transfert pour absence justifiée était possible jusqu'au {deadline} inclus.", 409,
        )
    reason_code = str(reason_code or "").strip().lower()
    reason_detail = str(reason_detail or "").strip()
    if reason_code not in TRANSFER_REASON_CODES:
        return _error("REASON_INVALID", "Catégorie de motif invalide.", 400)
    if not reason_detail:
        return _error("REASON_REQUIRED", "Le commentaire du motif est obligatoire.", 400)
    file_url, file_err = _validate_transfer_attachment(justificatif, applicant)
    if file_err:
        return file_err
    target, err = _target_session_or_error(applicant, target_session)
    if err:
        return err

    # DEC-J : invalide explicitement une éventuelle validation puis journalise la disparition
    # de la sentinelle d'absence avant le retour ABS→ETU. Aucun contournement du verrou notes.
    _clear_absence_note_for_transfer(applicant)
    return _ok(_move_applicant_session(
        applicant, target, "justified_absence", status_after="ETU",
        reason_code=reason_code, reason_detail=reason_detail, justificatif=file_url,
    ))


def _institutional_candidates(source_session):
    rows = frappe.get_list(
        "Admission Applicant",
        filters={
            "session": source_session,
            "status": ["in", list(TRANSFER_ELIGIBLE_STATES)],
            "anonymized": ["!=", 1],
        },
        fields=["name"],
        limit_page_length=5000,
    )
    out = []
    for row in rows:
        applicant = frappe.get_doc("Admission Applicant", row.name)
        if _frais1_confirmed(applicant):
            out.append(applicant)
    return out


def _institutional_context(source_session, target_session):
    if not source_session or not frappe.db.exists("Admission Session", source_session):
        return None, None, None, _error("INVALID_SESSION", "Session d'origine inconnue.", 404)
    from admission.api import permissions as _perm
    if not _perm.value_in_scope(source_session, axis_required="session"):
        return None, None, None, _error(
            "FORBIDDEN_SCOPE",
            "Session d'origine hors de votre périmètre (cloisonnement activé).",
            403,
        )
    source = frappe.get_doc("Admission Session", source_session)
    if not bool(source.is_prepa_session):
        return None, None, None, _error("NOT_PREPA", "La session d'origine n'est pas à concours.", 409)
    probe = frappe._dict(session=source.name, programme_code=source.programme_code)
    target, err = _target_session_or_error(probe, target_session)
    if err:
        return None, None, None, err
    candidates = _institutional_candidates(source.name)
    return source, target, candidates, None


@frappe.whitelist(methods=["GET"])
def institutional_transfer_targets(source_session=None):
    """Cibles institutionnelles : même règle serveur que le transfert individuel."""
    frappe.only_for(RESP_EXACT)
    if not source_session or not frappe.db.exists("Admission Session", source_session):
        return _error("INVALID_SESSION", "Session d'origine inconnue.", 404)
    from admission.api import permissions as _perm
    if not _perm.value_in_scope(source_session, axis_required="session"):
        return _error(
            "FORBIDDEN_SCOPE",
            "Session d'origine hors de votre périmètre (cloisonnement activé).",
            403,
        )
    source = frappe.get_doc("Admission Session", source_session)
    if not bool(source.is_prepa_session):
        return _error("NOT_PREPA", "La session d'origine n'est pas à concours.", 409)
    probe = frappe._dict(session=source.name, programme_code=source.programme_code)
    return _ok({"source_session": source.name, "targets": _available_transfer_targets(probe)})


@frappe.whitelist(methods=["GET"])
def institutional_transfer_preview(source_session=None, target_session=None):
    """Aperçu sans écriture du lot d'annulation institutionnelle."""
    frappe.only_for(RESP_EXACT)
    source, target, candidates, err = _institutional_context(source_session, target_session)
    if err:
        return err
    capacity = _capacity_snapshot(target, incoming=len(candidates))
    return _ok({
        "source_session": source.name,
        "target_session": target.name,
        "eligible": len(candidates),
        "dossiers": [a.name for a in candidates],
        "capacity": capacity,
    })


@frappe.whitelist()
def institutional_transfer(source_session=None, target_session=None):
    """Transfère en lot les dossiers actifs payés; ne ferme pas la session calendrier."""
    frappe.only_for(RESP_EXACT)
    source, target, candidates, err = _institutional_context(source_session, target_session)
    if err:
        return err
    batch_ref = frappe.generate_hash(length=12)
    results = []
    for applicant in candidates:
        scope_err = _guard_write_scope(applicant)
        if scope_err:
            return scope_err
        results.append(_move_applicant_session(
            applicant, target, "institutional", reason_code="autre",
            reason_detail=f"Annulation institutionnelle de la session {source.name}.",
            batch_ref=batch_ref,
        ))
    reissued = sum(1 for row in results if row["convocation_reissued"])
    log_event(
        "institutional_transfer", "success", ref=batch_ref,
        from_session=source.name, to_session=target.name, transferred=len(results),
    )
    return _ok({
        "batch_ref": batch_ref,
        "source_session": source.name,
        "target_session": target.name,
        "transferred": len(results),
        "convocations_reissued": reissued,
        "logs": len(results),
        "capacity": _capacity_snapshot(target, incoming=0),
        "results": results,
    })


# ── C4-FRONT : endpoints d'appoint (lecture role-gardée pour le front management) ──
# Le front REFLÈTE la sécurité serveur (UX role-aware) — il ne la porte pas : chaque
# endpoint reste role-gardé ici. Les LISTES passent par frappe.get_list → respectent les
# DocPerms ET le cloisonnement DEC-262 (permission_query_conditions) s'il est activé.

STAFF_ROLES = ("Admission Administratif", "Admission Responsable", "Admission Direction", "Admission SM", "System Manager")


def _bourse_state(applicant_row):
    """État bourse agrégé pour l'UI : validee > proposee > demandee > aucune."""
    if json.loads(getattr(applicant_row, "validated_scholarships", None) or "[]"):
        return "validee"
    if json.loads(getattr(applicant_row, "proposed_scholarships", None) or "[]"):
        return "proposee"
    if json.loads(getattr(applicant_row, "requested_scholarships", None) or "[]"):
        return "demandee"
    return "aucune"


def _notes_state(applicant_row):
    """État notes concours pour l'UI : validees / saisies / absentes."""
    if getattr(applicant_row, "notes_validated", 0):
        return "validees"
    if getattr(applicant_row, "notes_concours", None):
        return "saisies"
    return "absentes"


def _notes_payload(applicant, session_doc):
    """NOTES-CONCOURS — bloc notes pour le front : valeurs + moyenne + signal éliminatoire (calculés
    À LA LECTURE via exam_grading, jamais stockés, jamais décidés) + validées + coefficients de la
    session. Absent → moyenne None (jamais 0). Le front reste un pur renderer."""
    coefs = exam_grading.coefficients_of(session_doc) if session_doc else {}
    return {**exam_grading.summary(getattr(applicant, "notes_concours", None), coefs),
            "validees": bool(getattr(applicant, "notes_validated", 0)),
            "coefficients": coefs}


@frappe.whitelist(methods=["GET"])
def whoami():
    """C4-FRONT (DEC-264) — identité de session pour le front management.

    Renvoie l'utilisateur connecté, ses rôles admission (pour l'UX role-aware) et le
    csrf_token de session (requis pour les POST cross-origin en cookie de session).
    AUCUNE donnée métier. La gate localStorage de la maquette est remplacée par CECI.
    """
    frappe.only_for(STAFF_ROLES)
    user = frappe.session.user
    roles = [r for r in frappe.get_roles(user) if r in STAFF_ROLES]
    return _ok({
        "user": user,
        "full_name": frappe.db.get_value("User", user, "full_name") or user,
        "roles": roles,
        "csrf_token": frappe.sessions.get_csrf_token(),
    })


_LIST_FIELDS = [
    "name", "applicant_name", "programme_code", "programme_label", "level_code",
    "session", "person_id", "status", "conditionnel", "bac_verified", "resoumis",
    "email", "phone", "date_of_birth",
    "requested_scholarships", "proposed_scholarships", "validated_scholarships",
    "notes_concours", "notes_validated", "rang_liste_attente", "creation", "modified",
]


def _prepa_session_names():
    return [s.name for s in frappe.get_all("Admission Session",
            filters={"is_prepa_session": 1}, fields=["name"])]


def _offline_pending_names():
    """Dossiers avec un paiement offline (Cash/Bank) en attente de confirmation."""
    return {p.applicant for p in frappe.get_all(
        "Applicant Fee Payment",
        filters={"payment_status": "Pending", "payment_mode": ["in", ["Cash", "Bank"]]},
        fields=["applicant"])}


# PERF-1 (DEC-D) — files de travail ENRICHIES non exprimables en filtre SQL (indicateurs dérivés).
# Prédicats appliqués en Python sur le jeu PRÉ-BORNÉ (statuts + prepa/offline), avec la logique
# EXACTE de _notes_state / _bourse_state → aucune divergence avec l'affichage (DEC-C).
_QUEUE_PREDICATES = {
    "paiement_a_confirmer": lambda r, c: r.name in c["offline"],
    "notes_absentes": lambda r, c: bool(c["prepa"].get(r.session)) and _notes_state(r) == "absentes",
    "notes_saisies": lambda r, c: bool(c["prepa"].get(r.session)) and _notes_state(r) == "saisies",
    "bourse_demandee": lambda r, c: _bourse_state(r) == "demandee",
}


_LIST_ORDER = {"recent": "modified desc", "ancien": "creation asc", "nom": "applicant_name asc"}


@frappe.whitelist(methods=["GET"])
def list_dossiers(q=None, programme=None, session=None, statuts=None, queue=None,
                  order="recent", limit=50, offset=0):
    """C4-FRONT — liste PAGINÉE (serveur) des dossiers pour les files de travail du front.

    PERF-1 (faille 15) : filtrage + recherche + pagination CÔTÉ SERVEUR (plus en mémoire). Renvoie
    le VRAI total (COUNT), les `facets` (dropdowns) et les `counts` (badges de preset). La recherche
    `q` est un LIKE DB (collation insensible accents/casse) — trouve AU-DELÀ de la page. Lecture via
    frappe.get_list : DocPerms + cloisonnement DEC-262 respectés. Enrichissement (bourse, notes,
    pièces, offline) calculé sur la PAGE seulement.
    """
    frappe.only_for(STAFF_ROLES)
    limit = min(max(int(limit or 50), 1), 200)
    offset = max(int(offset or 0), 0)

    filters = {"anonymized": ("!=", 1)}
    if programme:
        filters["programme_code"] = programme
    if session:
        filters["session"] = session
    if statuts:
        statuts = json.loads(statuts) if isinstance(statuts, str) else statuts
        filters["status"] = ["in", statuts]
    # PERF-1 DEC-A/C : recherche DB (LIKE) sur les 4 champs — au-delà de la page, sans post-limit.
    or_filters = None
    ql = (q or "").strip()
    if ql:
        like = "%" + ql + "%"
        or_filters = [["applicant_name", "like", like], ["name", "like", like],
                      ["email", "like", like], ["phone", "like", like]]

    order_by = _LIST_ORDER.get(order, "modified desc")
    offline = _offline_pending_names()
    prepa = {s: True for s in _prepa_session_names()}
    queue_source = None

    if queue in _QUEUE_PREDICATES:
        # File enrichie : pré-borner (DB) puis filtrer Python (logique exacte) — jeux courts.
        if queue in ("notes_absentes", "notes_saisies") and "session" not in filters:
            filters["session"] = ["in", list(prepa.keys()) or [""]]
        if queue == "paiement_a_confirmer":
            filters["name"] = ["in", list(offline) or [""]]
        base = frappe.get_list("Admission Applicant", filters=filters, or_filters=or_filters,
                               fields=_LIST_FIELDS, order_by=order_by, limit_page_length=0)
        ctx = {"offline": offline, "prepa": prepa}
        matched = [r for r in base if _QUEUE_PREDICATES[queue](r, ctx)]
        total = len(matched)
        rows = matched[offset:offset + limit]
        queue_source = matched
    else:
        all_names = frappe.get_list("Admission Applicant", filters=filters, or_filters=or_filters,
                                    pluck="name", order_by=order_by, limit_page_length=0)
        total = len(all_names)
        page_names = all_names[offset:offset + limit]
        rows = frappe.get_list("Admission Applicant", filters={"name": ["in", page_names or [""]]},
                               fields=_LIST_FIELDS, order_by=order_by,
                               limit_page_length=(len(page_names) or 1)) if page_names else []

    names = [r.name for r in rows]
    # `offline` (déjà chargé) sert d'indicateur paiement de la page — pas de re-requête.
    pending_offline = offline
    fees_by_app, missing_pieces = {}, {}
    if names:
        for f in frappe.get_all("Applicant Fee", filters={"applicant": ["in", names]},
                                fields=["applicant", "fee_type", "status"]):
            fees_by_app.setdefault(f.applicant, {})[f.fee_type] = f.status
        for pc in frappe.get_all("Applicant Piece",
                                 filters={"parent": ["in", names], "status": ["not in", PIECES_FOURNIE_STATUSES], "required": 1},
                                 fields=["parent"]):
            missing_pieces[pc.parent] = missing_pieces.get(pc.parent, 0) + 1

    # DOUBLONS-VUE (DEC-S) — seuls les AUTRES dossiers visibles avec le même person_id
    # comptent. get_list conserve les DocPerms et le cloisonnement staff ; aucun compteur
    # n'indique l'existence d'un dossier que l'agent n'a pas le droit de consulter.
    visible_dossiers_by_person = {}
    person_ids = sorted({
        row.person_id.strip() for row in rows
        if isinstance(getattr(row, "person_id", None), str) and row.person_id.strip()
    })
    if person_ids:
        for linked in frappe.get_list(
            "Admission Applicant",
            filters={"anonymized": ("!=", 1), "person_id": ["in", person_ids]},
            fields=["name", "person_id"],
            limit_page_length=5000,
        ):
            person_id = linked.person_id.strip() if isinstance(linked.person_id, str) else ""
            if person_id:
                visible_dossiers_by_person.setdefault(person_id, set()).add(linked.name)

    def _related_count(row):
        person_id = getattr(row, "person_id", None)
        if not isinstance(person_id, str) or not person_id.strip():
            return 0
        return len(visible_dossiers_by_person.get(person_id.strip(), set()) - {row.name})

    is_prepa_by_session = {}
    for s in {r.session for r in rows if r.session}:
        is_prepa_by_session[s] = bool(frappe.db.get_value("Admission Session", s, "is_prepa_session"))

    dossiers = [{
        "dossier_id": r.name,
        "nom": r.applicant_name or "",
        "email": getattr(r, "email", None) or "",
        "tel": getattr(r, "phone", None) or "",
        "date_naissance": str(getattr(r, "date_of_birth", None))
            if getattr(r, "date_of_birth", None) else None,
        "programme": {"code": r.programme_code, "label": r.programme_label},
        "session": r.session,
        "level_code": r.level_code,
        "statut": r.status,
        "conditionnel": bool(r.conditionnel),
        "bac_verified": bool(r.bac_verified),
        "resoumis": bool(getattr(r, "resoumis", 0)),  # 3c-3c : badge « Re-soumis » (R11bis teste la SORTIE ; getattr = idiome _bourse_state)
        "is_prepa": is_prepa_by_session.get(r.session, False),
        "bourse": _bourse_state(r),
        "notes": _notes_state(r) if is_prepa_by_session.get(r.session) else "na",
        "rang": r.rang_liste_attente,
        "paiement_a_confirmer": r.name in pending_offline,
        "pieces_manquantes": missing_pieces.get(r.name, 0),
        "related_dossier_count": _related_count(r),
        "frais": fees_by_app.get(r.name, {}),
        "soumis_le": str(r.creation),
        "modifie_le": str(r.modified),
    } for r in rows]

    # PERF-1 (DEC-C) — facets des dropdowns : distinct sur le JEU FILTRÉ PAR LA RECHERCHE (+ preset
    # si file active), jamais sur toute la base ni sur la seule page. Le dropdown reste peuplé.
    if queue_source is not None:
        facet_rows = queue_source
    else:
        facet_rows = frappe.get_list("Admission Applicant", filters={"anonymized": ("!=", 1)},
                                     or_filters=or_filters,
                                     fields=["programme_code", "programme_label", "session", "status"],
                                     limit_page_length=0)
    _progs, _sess, _stats = {}, set(), set()
    for fr in facet_rows:
        _pc = getattr(fr, "programme_code", None)
        if _pc:
            _progs[_pc] = getattr(fr, "programme_label", None) or _pc
        if getattr(fr, "session", None):
            _sess.add(fr.session)
        if getattr(fr, "status", None):
            _stats.add(fr.status)
    facets = {
        "programmes": [{"code": c, "label": l} for c, l in sorted(_progs.items(), key=lambda kv: (kv[1] or ""))],
        "sessions": sorted(_sess),
        "statuts": sorted(_stats),
    }

    # PERF-1 (DEC-C) — compteurs des badges de preset, GLOBAUX (files de travail), cloisonnement
    # respecté (get_list). by_status via GROUP BY ; 3 files enrichies via la logique exacte.
    counts_by_status = {getattr(row, "status", None): getattr(row, "cnt", 0) for row in frappe.get_list(
        "Admission Applicant", filters={"anonymized": ("!=", 1)},
        fields=["status", "count(name) as cnt"], group_by="status")}
    counts_by_status.pop(None, None)
    # Chaque compteur de file reflète EXACTEMENT le preset front correspondant (statut compris) —
    # sinon le badge mentirait (notes = ETU only ; bourse = ETU/ATT ; sop/notesv = tous statuts).
    prepa_names = list(prepa.keys())
    _notes_rows = frappe.get_list(
        "Admission Applicant", filters={"anonymized": ("!=", 1), "session": ["in", prepa_names or [""]]},
        fields=["status", "notes_concours", "notes_validated"], limit_page_length=0) if prepa_names else []
    _bourse_rows = frappe.get_list(
        "Admission Applicant", filters={"anonymized": ("!=", 1), "status": ["in", ["ETU", "ATT"]]},
        fields=["requested_scholarships", "proposed_scholarships", "validated_scholarships"], limit_page_length=0)
    _pay_count = len(frappe.get_list(
        "Admission Applicant", filters={"anonymized": ("!=", 1), "name": ["in", list(offline) or [""]]},
        pluck="name", limit_page_length=0)) if offline else 0
    counts = {
        "by_status": counts_by_status,
        "queues": {
            "paiement_a_confirmer": _pay_count,                                          # admin sop (tous statuts)
            "notes_absentes": sum(1 for r in _notes_rows if r.status == "ETU" and _notes_state(r) == "absentes"),  # admin notes (ETU)
            "notes_saisies": sum(1 for r in _notes_rows if _notes_state(r) == "saisies"),  # resp notesv (tous statuts prepa)
            "bourse_demandee": sum(1 for r in _bourse_rows if _bourse_state(r) == "demandee"),  # resp bourse (ETU/ATT)
        },
    }

    return _ok({"dossiers": dossiers, "total": total, "limit": limit, "offset": offset,
                "facets": facets, "counts": counts})


def _staff_convocation_available(applicant, session_doc):
    """Prédicat serveur unique du bouton et du téléchargement de convocation staff."""
    if not session_doc or not getattr(session_doc, "exam_date", None):
        return False
    from admission.api.sessions import _state
    if _state(session_doc) != "Open":
        return False
    from admission.api.convocation import _frais1_confirmed_payment
    return bool(_frais1_confirmed_payment(applicant))


# NT-UX (DEC-C) — pour les états où l'avancement ne dépend PAS d'un geste staff (donc pas d'action
# grisée), on nomme la condition manquante et l'acteur attendu. Les états SOU/ACC/ACO sont déjà
# couverts par `blocked_actions` (start_review / enroll / verify_bac_diploma).
_AWAITING_BY_STATE = {
    "SOP": {"reason": "Paiement des frais de candidature à confirmer avant la mise à l'étude",
            "actor": "Administratif"},
    "INC": {"reason": "Complément demandé — en attente du candidat", "actor": "Candidat"},
}


def _awaiting_hint(applicant):
    """{reason, actor} de ce que le dossier attend à son état courant, ou None. Fallback du message
    générique quand ni action disponible ni action grisée ne fait avancer le dossier côté staff."""
    return _AWAITING_BY_STATE.get(applicant.status)


def _default_bourses_keys(details):
    """NT-UX (DEC-D) — sélection par défaut NON conflictuelle : au plus une bourse par groupe
    d'exclusivité (la mieux dotée), via `_apply_exclusivity_local` (source unique, même algo qu'UF).
    Calcul SERVEUR (le front ne déduit pas la règle) et LECTURE SEULE (aucun endpoint mutant)."""
    from admission.api.public import _apply_exclusivity_local
    rows = [{"mirror_key": d["mirror_key"], "rate": d.get("taux") or 0,
             "exclusivity_group": d.get("exclusivity_group") or ""} for d in (details or [])]
    return [r["mirror_key"] for r in _apply_exclusivity_local(rows)]


def _bourses_payload(mirror_details, applicant):
    """Payload bourses de get_dossier + NT-UX `default_validees` (DEC-D) : la modale coche cette
    sélection non conflictuelle (source = proposées sinon demandées) au lieu de tout cocher."""
    demandees = mirror_details(applicant.requested_scholarships)
    proposees = mirror_details(applicant.proposed_scholarships)
    return {"demandees": demandees, "proposees": proposees,
            "validees": mirror_details(applicant.validated_scholarships),
            "default_validees": _default_bourses_keys(proposees or demandees)}


@frappe.whitelist(methods=["GET"])
def get_dossier(dossier_id=None):
    """C4-FRONT — détail shaped d'un dossier pour la page /dossier du front staff.

    (public.get_dossier est candidat/token — celui-ci est staff/session.) check_permission
    explicite → compatible cloisonnement DEC-262. Montants AFFICHÉS tels quels (back fait foi).
    """
    frappe.only_for(STAFF_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    applicant.check_permission("read")
    _viewer_roles = frappe.get_roles(frappe.session.user)   # FIX-PROGRESSION : disponibilité UX

    session_doc = frappe.get_doc("Admission Session", applicant.session) if applicant.session else None
    person_id = applicant.person_id.strip() if isinstance(applicant.person_id, str) else ""
    related_rows = []
    if person_id:
        # DEC-S — rapprochement strict person_id, hors dossier courant et permission-aware.
        related_rows = frappe.get_list(
            "Admission Applicant",
            filters={
                "anonymized": ("!=", 1),
                "person_id": person_id,
                "name": ["!=", applicant.name],
            },
            fields=["name", "programme_code", "programme_label", "session", "status", "creation"],
            order_by="creation desc",
            limit_page_length=5000,
        )
    related_session_ids = sorted({row.session for row in related_rows if row.session})
    related_session_labels = {}
    if related_session_ids:
        related_session_labels = {
            row.name: row.label for row in frappe.get_list(
                "Admission Session",
                filters={"name": ["in", related_session_ids]},
                fields=["name", "label"],
                limit_page_length=len(related_session_ids),
            )
        }
    related_dossiers = [{
        "dossier_id": row.name,
        "programme": {"code": row.programme_code, "label": row.programme_label},
        "session": {"id": row.session, "label": related_session_labels.get(row.session)},
        "statut": row.status,
        "soumis_le": str(row.creation),
        "etat": "clos" if row.status in PAYMENT_FORBIDDEN_STATES else "actif",
    } for row in related_rows]
    fees = frappe.get_all("Applicant Fee", filters={"applicant": dossier_id},
                          fields=["name", "fee_type", "amount_xof", "status"])
    payments = frappe.get_all("Applicant Fee Payment", filters={"applicant": dossier_id},
                              fields=["name", "applicant_fee", "payment_mode", "amount_xof",
                                      "payment_status", "paid_at", "provider_reference",
                                      "receipt_number", "justificatif"],
                              order_by="creation desc")
    transitions = frappe.get_all("Admission Applicant Transition Log",
                                 filters={"applicant": dossier_id},
                                 fields=["from_status", "to_status", "action", "transition_at",
                                         "actor", "source"],
                                 order_by="transition_at desc", limit_page_length=50)
    transfer_payload = _transfer_payload(applicant, session_doc)
    action_ctx = action_context(applicant)
    action_ctx.update(_transfer_action_context(applicant, session_doc))
    # NT-UX — précondition dépendante de la SESSION (miroir de la garde COEF_REQUIRED de saisir_note) :
    # les coefficients d'épreuve de la session sont-ils tous posés ? Fusionné ici (session_doc dispo).
    action_ctx["coef_complete"] = exam_grading.coefficients_complete(
        exam_grading.coefficients_of(session_doc)) if session_doc else True

    def _mirror_details(keys_json):
        keys = json.loads(keys_json or "[]")
        if not keys:
            return []
        rows = frappe.get_all("Admission Scholarship Mirror",
                              filters={"mirror_key": ["in", keys]},
                              fields=["mirror_key", "scholarship_name", "rate", "exclusivity_group"])
        by_key = {r.mirror_key: r for r in rows}
        return [{"mirror_key": k,
                 "nom": by_key[k].scholarship_name if k in by_key else k,
                 "taux": float(by_key[k].rate) if k in by_key else None,
                 "exclusivity_group": (by_key[k].exclusivity_group or "") if k in by_key else ""}
                for k in keys]

    return _ok({
        "dossier_id": applicant.name,
        "statut": applicant.status,
        "conditionnel": bool(applicant.conditionnel),
        "bac_verified": bool(applicant.bac_verified),
        "is_prepa": bool(session_doc.is_prepa_session) if session_doc else False,
        "identite": {"prenom": applicant.first_name, "nom": applicant.last_name,
                     "email": applicant.email, "tel": applicant.phone,
                     "date_naissance": str(getattr(applicant, "date_of_birth", None))
                     if getattr(applicant, "date_of_birth", None) else None,
                     "nom_complet": applicant.applicant_name},
        "programme": {"code": applicant.programme_code, "label": applicant.programme_label,
                      "level_code": applicant.level_code},
        "session": {"id": applicant.session,
                    "label": session_doc.label if session_doc else None,
                    "academic_year": session_doc.academic_year if session_doc else None},
        "person_id": applicant.person_id,
        "related_dossiers": related_dossiers,
        "bac_profile": applicant.bac_profile,
        "motif_incompletude": applicant.motif_incompletude,
        "motif_refus": applicant.motif_refus,
        "motif_desistement": applicant.motif_desistement,
        "rang_liste_attente": applicant.rang_liste_attente,
        "pieces": [{"code": p.piece_code, "label": p.label, "statut": p.status,
                    "requise": requise_effective(p), "staff_requirement": p.staff_requirement,
                    "reject_reason": p.reject_reason, "reject_comment": p.reject_comment,
                    "has_file": bool(p.file)} for p in (applicant.pieces or [])],
        "frais": fees,
        "paiements": payments,
        "notes": _notes_payload(applicant, session_doc),
        "bourses": _bourses_payload(_mirror_details, applicant),
        "promo": {"code": applicant.promo_code, "rate": float(applicant.promo_rate or 0),
                  "captured_date": str(applicant.promo_captured_date or ""),
                  # DEC-345 : droit promo LOCAL fige (snapshot autoporteur, hors miroir UF).
                  "locale": {
                      "entered_code": getattr(applicant, "entered_promo_code", None) or None,
                      "final_annual_xof": float(applicant.final_annual_xof or 0) or None,
                      "snapshot": json.loads(applicant.local_promo_snapshot)
                      if getattr(applicant, "local_promo_snapshot", None) else None,
                  }},
        "acompte_xof": float(applicant.acompte_xof or 0),
        "transitions": transitions,
        "transfer": transfer_payload,
        "soumis_le": str(applicant.creation),
        # FIX-PROGRESSION — disponibilité (UX) dérivée des gardes (source unique _actions).
        # Le front devient pur renderer : il rend ce que le back autorise, il ne devine plus.
        # ctx = préconditions MÉTIER (pièces vérifiées, frais 2 payé…) → aucun bouton montré
        # n'est rejeté sur motif métier (GP6).
        "available_actions": available_actions(
            applicant, _viewer_roles,
            is_prepa=bool(session_doc.is_prepa_session) if session_doc else False,
            ctx=action_ctx),
        # NT-UX (DEC-A/B) — actions pertinentes à l'état mais bloquées par une condition
        # franchissable, à rendre grisées + raison + acteur attendu (EXPOSE la garde, ne l'affaiblit pas).
        "blocked_actions": blocked_actions(
            applicant, _viewer_roles,
            is_prepa=bool(session_doc.is_prepa_session) if session_doc else False,
            ctx=action_ctx),
        # NT-UX (DEC-C) — quand aucun geste staff ne fait avancer le dossier, nommer la condition
        # manquante et l'acteur attendu (calcul serveur, le front ne déduit rien).
        "awaiting": _awaiting_hint(applicant),
        "can_control_pieces": can_control_pieces(applicant, _viewer_roles),
        "can_manage_payments": can_manage_payments(applicant, _viewer_roles),
        # CONVOCATION-PREPA : le serveur pilote le bouton. Règle exacte : session Open,
        # date d'épreuve présente et frais de candidature confirmé.
        "convocation": {
            "available": _staff_convocation_available(applicant, session_doc),
            "numero": getattr(applicant, "convocation_number", None) or None,
        },
    })


@frappe.whitelist(methods=["GET"])
def download_receipt(payment_id=None):
    """C4-FRONT (ARGENT) — reçu PDF téléchargeable par l'agent.

    Réutilise le MÊME gabarit que le reçu mailé au candidat (receipt.render_receipt_html) —
    une seule source de vérité visuelle/financière. Paiement Confirmed uniquement.
    check_permission sur le dossier → compatible DEC-262.
    """
    frappe.only_for(STAFF_ROLES)
    if not payment_id or not frappe.db.exists("Applicant Fee Payment", payment_id):
        return _error("INVALID_PAYMENT", "Paiement inconnu.", 404)
    payment = frappe.get_doc("Applicant Fee Payment", payment_id)
    if payment.payment_status not in ("Confirmed", "Paid"):
        return _error("NOT_CONFIRMED", "Le reçu n'existe que pour un paiement confirmé.", 409)
    applicant = frappe.get_doc("Admission Applicant", payment.applicant)
    applicant.check_permission("read")
    fee = frappe.get_doc("Applicant Fee", payment.applicant_fee) if payment.applicant_fee else None

    from frappe.utils.pdf import get_pdf
    from admission.api.receipt import _get_legal_text, render_receipt_html
    html = render_receipt_html(payment, applicant, fee, legal_text=_get_legal_text())
    frappe.local.response.filename = f"recu-{payment.name}.pdf"
    frappe.local.response.filecontent = get_pdf(html)
    frappe.local.response.type = "pdf"
    log_event("download_receipt", "success", dossier_id=payment.applicant, ref=payment.name)


@frappe.whitelist(methods=["GET"])
def download_convocation(dossier_id=None):
    """CONVOCATION-PREPA — édition de la convocation par le personnel (indispensable au guichet).
    Rôle staff + check_permission (miroir download_receipt). Même garde que `convocation.available` :
    session Open avec date d'épreuve et frais de candidature confirmé. Même PDF que le candidat."""
    frappe.only_for(STAFF_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    applicant.check_permission("read")
    from admission.api.public import _session_doc
    from admission.api.convocation import build_convocation_pdf
    from admission.api.sessions import _state
    session = _session_doc(applicant.session)
    if not session or not getattr(session, "exam_date", None):
        return _error("NO_CONVOCATION", "Cette session ne porte pas de date d'épreuve.", 404)
    if _state(session) != "Open":
        return _error("SESSION_CLOSED", "La convocation n'est pas disponible pour une session fermée.", 409)
    if not _staff_convocation_available(applicant, session):
        return _error("NOT_CONFIRMED", "La convocation n'existe qu'après confirmation du paiement de candidature.", 409)
    pdf, numero = build_convocation_pdf(applicant, session)
    frappe.local.response.filename = f"convocation-{numero}.pdf"
    frappe.local.response.filecontent = pdf
    frappe.local.response.type = "pdf"
    log_event("download_convocation", "success", dossier_id=dossier_id, ref=numero)


def _exam_session_or_error(session):
    if not session or not frappe.db.exists("Admission Session", session):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    if not frappe.db.get_value("Admission Session", session, "exam_date"):
        return _error("NO_EXAM", "Cette session ne porte pas de date d'épreuve.", 409)
    return None


@frappe.whitelist(methods=["GET"])
def print_emargement(session=None):
    """DOCUMENTS-JOUR-EPREUVE — liste d'émargement (PDF paysage) depuis la SESSION. ADMIN_UP.
    À LA DEMANDE, SANS garde de session (jour de l'épreuve = session fermée → GJ6)."""
    frappe.only_for(ADMIN_UP)
    err = _exam_session_or_error(session)
    if err:
        return err
    from admission.api.exam_documents import build_emargement_pdf
    pdf, _sess = build_emargement_pdf(session)
    frappe.local.response.filename = f"emargement-{session}.pdf"
    frappe.local.response.filecontent = pdf
    frappe.local.response.type = "pdf"
    log_event("print_emargement", "success", ref=session)


@frappe.whitelist(methods=["GET"])
def print_etat_concours(session=None):
    """DOCUMENTS-JOUR-EPREUVE — état du concours (PDF paysage) depuis la SESSION. ADMIN_UP."""
    frappe.only_for(ADMIN_UP)
    err = _exam_session_or_error(session)
    if err:
        return err
    from admission.api.exam_documents import build_etat_pdf
    pdf, _sess = build_etat_pdf(session)
    frappe.local.response.filename = f"etat-concours-{session}.pdf"
    frappe.local.response.filecontent = pdf
    frappe.local.response.type = "pdf"
    log_event("print_etat_concours", "success", ref=session)


@frappe.whitelist(methods=["GET"])
def stats_direction():
    """C4-FRONT — agrégats lecture seule du tableau Direction (A03 : montants ENCAISSÉS
    agrégés, jamais d'écriture comptable ni RIB). Direction-only.

    NB : agrégats globaux anonymes (pas de liste nominative) — assumés hors du
    cloisonnement par dossier DEC-262, qui s'applique aux listes.
    """
    frappe.only_for(DIR_UP)
    by_status = dict(frappe.db.sql(
        "SELECT status, COUNT(*) FROM `tabAdmission Applicant` WHERE anonymized != 1 GROUP BY status"))
    by_programme = dict(frappe.db.sql(
        "SELECT programme_code, COUNT(*) FROM `tabAdmission Applicant` WHERE anonymized != 1 GROUP BY programme_code"))
    encaisse = {row[0] or "?": float(row[1] or 0) for row in frappe.db.sql(
        """SELECT f.fee_type, COALESCE(SUM(p.amount_xof), 0)
             FROM `tabApplicant Fee Payment` p
             LEFT JOIN `tabApplicant Fee` f ON p.applicant_fee = f.name
            WHERE p.payment_status IN ('Confirmed', 'Paid')
            GROUP BY f.fee_type""")}
    sessions = frappe.get_all("Admission Session",
                              fields=["name", "label", "academic_year", "programme_code",
                                      "is_open", "opens_on", "closes_on"])
    ins_by_session = dict(frappe.db.sql(
        "SELECT session, COUNT(*) FROM `tabAdmission Applicant` WHERE status='INS' GROUP BY session"))
    for s in sessions:
        s["inscrits"] = int(ins_by_session.get(s.name, 0))
    return _ok({
        "par_statut": {k: int(v) for k, v in by_status.items()},
        "par_programme": {k: int(v) for k, v in by_programme.items()},
        "encaisse_xof": encaisse,
        "sessions": sessions,
    })


# ── C3-ENROLL : inscription réelle (ACC→INS) ──────────────────────────────────


@frappe.whitelist()
def enroll(dossier_id=None):
    """C3-ENROLL (T8) — inscription réelle (ACC→INS). Role-gardé Direction.

    Pré-vérifie les gates (frais 2 payé + consentement DATA_TRANSFER) pour un retour API
    propre, puis passe par save() (le contrôleur) : les gates sont re-vérifiées dans validate
    (defense in depth) et on_update déclenche le pont campus + double-check UF (un essai en
    file, puis la reprise horaire : L3-a, D-ADM-ENQUEUE-RETRY-01). IRRÉVERSIBLE en aval
    (création Student/User/Fee côté campus) — l'idempotence est portée par le dossier au
    campus (`custom_admission_dossier`, L3-a), puis job_id+IntegrationLog cascade, C5
    Student, IntegrationLog fee sync, StudentFee UF + C5.

    Le courriel de félicitations : réglage `identity_emitter_enabled` éteint (défaut), il part
    ici, sans numéro ; allumé au moment de l'INS, le dossier est marqué `ins_deferred_to_ack`
    et le courriel part à l'accusé du pont — il confirme sans porter le matricule (X-Q5 ;
    L3-a : `bridge._accuser`) — même plus tard si le campus était coupé, même si le réglage a
    changé entre-temps.
    """
    frappe.only_for(DIR_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "INS" and applicant.status != "ACC":
        return _error("INVALID_STATE", "Inscription possible seulement depuis Accepté (ACC).", 409)
    if applicant.status == "INS":
        return _ok({"dossier_id": applicant.name, "status": "INS", "idempotent": True})
    from admission.api.legal import _require_consent_record
    from admission.api.public import _check_enrollment_fee_paid
    try:
        _check_enrollment_fee_paid(applicant.name)
        _require_consent_record(applicant.name, "DATA_TRANSFER")
    except Exception as exc:
        return _error("GATE_FAILED", str(exc), 409)
    applicant.status = "INS"
    applicant.save(ignore_permissions=True)  # gates re-vérifiées + on_update → pont/double-check
    # LOT M (M4) : mail « inscription confirmée » (jalon final du parcours candidat).
    # Éteint : student_id inconnu ici (créé en asynchrone côté campus). Allumé (L3-a) : le
    # contrôleur a marqué l'INS différée (`ins_deferred_to_ack`) ; le pont l'enverra à l'accusé —
    # le courriel confirme sans porter le matricule (X-Q5) — même si le réglage a changé
    # entre-temps (revue de code, A3).
    if getattr(applicant, "ins_deferred_to_ack", 0) != 1:
        send_enrolled(applicant)
    log_event("enroll", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "INS"})


# ── C2-BOURSES : proposition (Responsable) / validation (Direction, à l'ACC) ──


def _parse_scholarship_keys(bourses):
    """Parse une sélection de bourses (liste ou JSON string) → (list[str] dédupliquée, None)
    ou (None, message d'erreur). Garde de format, pas de JSON libre arbitraire."""
    if isinstance(bourses, str):
        try:
            bourses = json.loads(bourses)
        except (ValueError, TypeError):
            return None, "Format de bourses invalide (liste JSON de mirror_keys attendue)."
    if not isinstance(bourses, list):
        return None, "Les bourses doivent être une liste de mirror_keys."
    keys = []
    for k in bourses:
        if not isinstance(k, str) or not k.strip():
            return None, "Mirror_key de bourse invalide."
        if k.strip() not in keys:
            keys.append(k.strip())
    return keys, None


def _check_scholarship_selection(applicant, keys, *, enforce_exclusivity):
    """Gardes ARGENT d'une sélection de bourses (C2-BOURSES) : ⊆ requested_scholarships
    (D11 §6.3 — le staff instruit la demande du candidat, il n'en crée pas), existence au
    miroir UF, et cohérence d'exclusivité (ruling R3, à la VALIDATION seulement — réutilise
    _apply_exclusivity_local, même algorithme qu'UF). Admission ne calcule AUCUN montant ici
    (DEC-206) : les taux ne servent qu'à départager l'exclusivité. Retourne un _error ou None."""
    requested = json.loads(applicant.requested_scholarships or "[]")
    not_requested = [k for k in keys if k not in requested]
    if not_requested:
        return _error(
            "SCHOLARSHIP_NOT_REQUESTED",
            f"Bourses non demandées par le candidat : {', '.join(not_requested)}.", 409,
        )
    if not keys:
        return None
    rows = frappe.get_all(
        "Admission Scholarship Mirror",
        filters={"mirror_key": ["in", keys]},
        fields=["mirror_key", "rate", "exclusivity_group"],
    )
    found = {r.mirror_key for r in rows}
    unknown = [k for k in keys if k not in found]
    if unknown:
        return _error(
            "SCHOLARSHIP_UNKNOWN",
            f"Bourses inconnues au catalogue UF : {', '.join(unknown)}.", 404,
        )
    if enforce_exclusivity:
        kept = _apply_exclusivity_local([
            {"mirror_key": r.mirror_key, "rate": float(r.rate or 0),
             "exclusivity_group": r.exclusivity_group or ""}
            for r in rows
        ])
        if len(kept) < len(rows):
            return _error(
                "EXCLUSIVITY_CONFLICT",
                "Sélection incohérente : plusieurs bourses du même groupe d'exclusivité.", 409,
            )
    return None


def _validated_scholarship_details(applicant):
    """Détails [{scholarship_name, rate}] des bourses VALIDÉES du dossier, lus au miroir UF —
    pour la notification (ruling R4 : taux indicatifs, jamais de montants, admission ne calcule pas)."""
    keys = json.loads(applicant.validated_scholarships or "[]")
    if not keys:
        return []
    rows = frappe.get_all(
        "Admission Scholarship Mirror",
        filters={"mirror_key": ["in", keys]},
        fields=["mirror_key", "scholarship_name", "rate"],
    )
    by_key = {r.mirror_key: r for r in rows}
    return [
        {"scholarship_name": by_key[k].scholarship_name, "rate": float(by_key[k].rate or 0)}
        for k in keys if k in by_key
    ]


@frappe.whitelist()
def propose_scholarships(dossier_id=None, bourses=None):
    """C2-BOURSES — proposition de bourses par le Responsable (D11 §6.3, étape 2).

    Responsable, dossier en instruction (ETU ou ATT). `bourses` = liste de mirror_keys
    ⊆ requested_scholarships + existence au miroir UF (l'exclusivité n'est tranchée qu'à la
    validation Direction — ruling R3). Stamp scholarships_proposed_by/date (read-only, trace
    non falsifiable). AUCUN effet financier : la proposition guide la validation à l'ACC.
    Re-proposition possible tant que le dossier est en ETU/ATT (la dernière fait foi).
    """
    frappe.only_for(RESP_EXACT)   # maker EXACT (proposition de bourses = décision Responsable)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status not in ("ETU", "ATT"):
        return _error("INVALID_STATE", "Proposition de bourses possible seulement en étude (ETU) ou liste d'attente (ATT).", 409)
    keys, parse_err = _parse_scholarship_keys(bourses)
    if parse_err:
        return _error("BOURSES_FORMAT_INVALID", parse_err, 400)
    guard = _check_scholarship_selection(applicant, keys, enforce_exclusivity=False)
    if guard:
        return guard
    applicant.proposed_scholarships = json.dumps(keys)
    applicant.scholarships_proposed_by = frappe.session.user
    applicant.scholarships_proposed_date = now_datetime()
    applicant.save(ignore_permissions=True)
    log_event("propose_scholarships", "success", dossier_id=applicant.name, bourses=",".join(keys))
    return _ok({"dossier_id": applicant.name, "proposed_scholarships": keys})


def _apply_validated_scholarships(applicant, bourses_validees):
    """C2-BOURSES (ruling R2) — pose validated_scholarships + stamps sur le doc EN MÉMOIRE,
    SANS save : l'écriture part dans le MÊME save que la transition ACC (validation atomique
    avec la décision, D11 §6.3). Gardes complètes (⊆ requested, existence, exclusivité R3).
    Retourne un _error ou None."""
    keys, parse_err = _parse_scholarship_keys(bourses_validees)
    if parse_err:
        return _error("BOURSES_FORMAT_INVALID", parse_err, 400)
    guard = _check_scholarship_selection(applicant, keys, enforce_exclusivity=True)
    if guard:
        return guard
    applicant.validated_scholarships = json.dumps(keys)
    applicant.scholarships_validated_by = frappe.session.user
    applicant.scholarships_validated_date = now_datetime()
    return None


# ── C1-ACO : admission conditionnelle — vérification diplôme (DEC-214) ─────────


def _has_uploaded_diploma(applicant):
    """True si la pièce diplome_bac du dossier est fournie (status uploaded)."""
    for row in (applicant.pieces or []):
        if row.piece_code == "diplome_bac" and row.status == "uploaded":
            return True
    return False


@frappe.whitelist()
def verify_bac_diploma(dossier_id=None):
    """C1-ACO — vérification du diplôme bac par l'Administratif (DEC-214, étape i).

    Réservé aux dossiers conditionnels (bac-en-attente) en admission conditionnelle (ACO). Exige la
    pièce diplome_bac déposée (status uploaded → sinon DIPLOMA_MISSING). Pose bac_verified + by/date.
    NE LÈVE PAS la condition : la levée (ACO→ACC) est l'étape Direction (lift_condition). INV-HUMAN :
    la vérification humaine (Adm) et la levée humaine (Dir) sont deux gestes séparés.
    """
    frappe.only_for(ADMIN_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ACO":
        return _error("INVALID_STATE", "Vérification du diplôme possible seulement en admission conditionnelle (ACO).", 409)
    if not applicant.conditionnel:
        return _error("NOT_CONDITIONAL", "Dossier non conditionnel : pas de diplôme bac à vérifier.", 409)
    if not _has_uploaded_diploma(applicant):
        return _error("DIPLOMA_MISSING", "Le diplôme du baccalauréat n'a pas été fourni.", 409)
    applicant.bac_verified = 1
    applicant.bac_verified_by = frappe.session.user
    applicant.bac_verified_date = now_datetime()
    applicant.save(ignore_permissions=True)  # status inchangé : ne transitionne PAS (levée = étape c)
    log_event("verify_bac_diploma", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "bac_verified": 1})


# ── Lot 3c — contrôle documentaire par pièce (verify / reject / require / waive + dossier) ─────

REJECT_REASONS = {"Illisible / floue", "Mauvaise pièce", "Incomplète", "Non conforme", "Expirée", "Autre"}


def _resolve_piece_sou(dossier_id, piece_code):
    """Garde commune des verdicts pièce : rôle Administratif + dossier SOU + pièce existante.
    Renvoie (applicant, row, err) — err = réponse _error ou None. Le rôle lève PermissionError."""
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return None, None, _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)   # FIX-D-CONF-04 : couvre verify/reject/require/waive/reset_piece
    if scope_err:
        return None, None, scope_err
    if applicant.status != "SOU":
        return None, None, _error("INVALID_STATE", "Contrôle documentaire possible seulement en Soumis (SOU).", 409)
    row = next((p for p in (applicant.pieces or []) if p.piece_code == piece_code), None)
    if not row:
        return None, None, _error("PIECE_NOT_FOUND", "Pièce inconnue pour ce dossier.", 404)
    return applicant, row, None


@frappe.whitelist()
def verify_piece(dossier_id=None, piece_code=None):
    """Vérifie une pièce déposée (forme conforme). Pose verified + verdict + historique. Diplôme
    fusionné : pose AUSSI bac_verified=1 (dérivé) → lift_condition inchangé."""
    applicant, row, err = _resolve_piece_sou(dossier_id, piece_code)
    if err:
        return err
    if row.status == "missing":
        return _error("PIECE_NOT_UPLOADED", "Aucune pièce déposée à examiner.", 409)
    row.status = "verified"
    row.reject_reason = None
    row.reject_comment = None
    row.verdict_at = now_datetime()
    row.verdict_by = frappe.session.user
    if row.piece_code == "diplome_bac":
        applicant.bac_verified = 1
    applicant.resoumis = 0  # 3c-3a : un re-contrôle staff éteint le marqueur « re-soumis » candidat
    applicant.save(ignore_permissions=True)
    _record_piece_verdict(applicant.name, piece_code, "verify")
    frappe.db.commit()
    return _ok({"dossier_id": applicant.name, "piece_code": piece_code, "status": "verified"})


@frappe.whitelist()
def reject_piece(dossier_id=None, piece_code=None, reason=None, comment=None):
    """Rejette une pièce déposée (motif liste + commentaire). « Autre » force le commentaire. Diplôme
    fusionné : remet bac_verified=0 (cohérence si re-rejet d'un diplôme précédemment vérifié)."""
    applicant, row, err = _resolve_piece_sou(dossier_id, piece_code)
    if err:
        return err
    if row.status == "missing":
        return _error("PIECE_NOT_UPLOADED", "Aucune pièce déposée à examiner.", 409)
    reason = (reason or "").strip()
    if reason not in REJECT_REASONS:
        return _error("REASON_INVALID", "Motif de rejet invalide.", 400)
    comment = (comment or "").strip()
    if reason == "Autre" and not comment:
        return _error("COMMENT_REQUIRED", "Un commentaire est obligatoire pour le motif « Autre ».", 400)
    row.status = "rejected"
    row.reject_reason = reason
    row.reject_comment = comment
    row.verdict_at = now_datetime()
    row.verdict_by = frappe.session.user
    if row.piece_code == "diplome_bac":
        applicant.bac_verified = 0
    applicant.resoumis = 0  # 3c-3a : un re-contrôle staff éteint le marqueur « re-soumis » candidat
    applicant.save(ignore_permissions=True)
    _record_piece_verdict(applicant.name, piece_code, "reject", reason=reason, comment=comment)
    frappe.db.commit()
    return _ok({"dossier_id": applicant.name, "piece_code": piece_code, "status": "rejected"})


def _requirement_locked_error(action):
    """PIECES-REQ (DEC-O) — l'exigence se décide AVANT le dépôt. Dès qu'une pièce est déposée
    (`status != missing`), Exiger/Dispenser/Réinitialiser n'ont plus d'objet : le serveur refuse
    (miroir INVERSE de la garde de verdict `PIECE_NOT_UPLOADED`). Le message de `waive` nomme le
    bon geste : refuser avec motif (traçable), là où une dispense après dépôt effacerait la trace."""
    if action == "waive":
        msg = "Une pièce déposée ne se dispense pas : refusez-la avec un motif (traçable)."
    else:
        msg = "L'exigence se décide avant le dépôt ; cette pièce est déjà déposée."
    return _error("REQUIREMENT_LOCKED", msg, 409)


@frappe.whitelist()
def require_piece(dossier_id=None, piece_code=None):
    """Exige une pièce (surcharge staff) pour CE dossier — sans toucher la liste structurelle.
    DEC-O : possible SEULEMENT tant que la pièce est absente (`status == missing`)."""
    applicant, row, err = _resolve_piece_sou(dossier_id, piece_code)
    if err:
        return err
    if row.status != "missing":
        return _requirement_locked_error("require")
    row.staff_requirement = "required"
    applicant.save(ignore_permissions=True)
    _record_piece_verdict(applicant.name, piece_code, "require")
    frappe.db.commit()
    return _ok({"dossier_id": applicant.name, "piece_code": piece_code, "staff_requirement": "required"})


@frappe.whitelist()
def waive_piece(dossier_id=None, piece_code=None):
    """Dispense une pièce (surcharge staff) — ne bloque plus les gardes (notif, SOU→ETU).
    DEC-O : possible SEULEMENT tant que la pièce est absente ; une pièce déposée se REFUSE (motif)."""
    applicant, row, err = _resolve_piece_sou(dossier_id, piece_code)
    if err:
        return err
    if row.status != "missing":
        return _requirement_locked_error("waive")
    row.staff_requirement = "waived"
    applicant.save(ignore_permissions=True)
    _record_piece_verdict(applicant.name, piece_code, "waive")
    frappe.db.commit()
    return _ok({"dossier_id": applicant.name, "piece_code": piece_code, "staff_requirement": "waived"})


@frappe.whitelist()
def reset_piece_requirement(dossier_id=None, piece_code=None):
    """Réinitialise l'exigence à 'default' (la pièce re-suit la règle structurelle du profil via
    requise_effective). Miroir de require/waive — révisable tant que la pièce est ABSENTE (DEC-O)."""
    applicant, row, err = _resolve_piece_sou(dossier_id, piece_code)
    if err:
        return err
    if row.status != "missing":
        return _requirement_locked_error("reset")
    row.staff_requirement = "default"
    applicant.save(ignore_permissions=True)
    _record_piece_verdict(applicant.name, piece_code, "reset")
    frappe.db.commit()
    return _ok({"dossier_id": applicant.name, "piece_code": piece_code, "staff_requirement": "default"})


@frappe.whitelist()
def reject_dossier(dossier_id=None, motif=None):
    """Rejet documentaire du dossier (SOU→REJ, sortie de boucle de re-soumission). Réversible (reopen).
    Role Administratif, motif obligatoire, notif candidat, PAS de remboursement (CGV)."""
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "SOU":
        return _error("INVALID_STATE", "Rejet documentaire possible seulement depuis Soumis (SOU).", 409)
    if not motif or not str(motif).strip():
        return _error("MOTIF_REQUIRED", "Le motif de rejet est obligatoire.", 400)
    applicant.motif_rejet = str(motif).strip()
    _stamp_decision(applicant)
    applicant.status = "REJ"
    applicant.save(ignore_permissions=True)
    send_decision_notification(applicant, "refusé", motif=applicant.motif_rejet)
    log_event("reject_dossier", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "REJ"})


@frappe.whitelist()
def reopen_dossier(dossier_id=None):
    """Réouverture d'un dossier rejeté (REJ→SOU) — réversibilité du rejet documentaire. Role Administratif."""
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "REJ":
        return _error("INVALID_STATE", "Réouverture possible seulement depuis Rejeté (REJ).", 409)
    applicant.motif_rejet = None
    applicant.status = "SOU"
    applicant.save(ignore_permissions=True)
    log_event("reopen_dossier", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "SOU"})


@frappe.whitelist()
def notify_pieces_recap(dossier_id=None):
    """Geste SÉPARÉ : 1 mail récap (rejetées + à fournir). Bloqué tant qu'une requise_effective n'a
    pas de statut terminal (uploaded non traité / missing requise non qualifié)."""
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "SOU":
        return _error("INVALID_STATE", "Notification possible seulement en Soumis (SOU).", 409)
    if notify_pieces_blocked(applicant):
        return _error("PIECES_NON_TRAITEES",
                      "Toutes les pièces requises doivent être traitées (vérifiées/rejetées) ou qualifiées avant de notifier.", 409)
    recap = pieces_recap(applicant)
    # 3c-3a : CTA tokenisé → /reprise actionnable (pas /suivi passif). Rotation du token (pattern
    # recovery : le clair n'est jamais persisté) ; l'OTP reste re-exigé à l'arrivée (double barrière).
    tok = _generate_token()
    applicant.dossier_token_hash = _hash(tok)
    applicant.token_expires_at = add_days(now_datetime(), TOKEN_TTL_DAYS)
    applicant.otp_verified = 0
    # RAPPELS-J4J6 : ancre STABLE des rappels (chaque récap = nouveau cycle) + reset des flags. Les
    # fenêtres J4/J6 se calculent sur cette date (pas sur token_expires_at qui glisse à l'accès candidat).
    applicant.pieces_recap_sent_at = now_datetime()
    applicant.rappel_j4_sent = 0
    applicant.rappel_j6_sent = 0
    applicant.save(ignore_permissions=True)
    send_pieces_recap_notification(applicant, recap["rejetees"], recap["a_fournir"], token=tok)
    log_event("notify_pieces_recap", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name,
                "rejetees": len(recap["rejetees"]), "a_fournir": len(recap["a_fournir"])})


@frappe.whitelist()
def download_piece_file(dossier_id=None, piece_code=None):
    """Visualisation staff d'une pièce (File privé). Role staff + check_permission (miroir download_receipt)."""
    frappe.only_for(STAFF_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    applicant.check_permission("read")
    row = next((p for p in (applicant.pieces or []) if p.piece_code == piece_code), None)
    if not row or not row.file:
        return _error("PIECE_FILE_NOT_FOUND", "Aucun fichier pour cette pièce.", 404)
    file_doc = frappe.get_doc("File", row.file)
    frappe.local.response.filename = file_doc.file_name
    frappe.local.response.filecontent = file_doc.get_content()
    # D-DOWNLOAD-TYPE-20 : sans response.type, Frappe sérialise filename/filecontent en JSON
    # (le front voit application/json → "Pièce indisponible."). Miroir download_receipt
    # (qui pose response.type), mais "download" (→ as_raw) car les pièces sont pdf/jpg/png :
    # as_raw dérive le Content-Type du nom de fichier (mimetypes.guess_type) → type RÉEL du
    # fichier, donc le blob front rend inline. "pdf" forcerait application/pdf (faux pour jpg/png).
    frappe.local.response.type = "download"


@frappe.whitelist()
def conditional_admission(dossier_id=None):
    """C1-ACO — admission conditionnelle (ETU→ACO). Responsable.

    Réservée aux dossiers conditionnels (bac-en-attente) : admis sous réserve de présentation du
    diplôme. Garde notes Prépa (cohérence C1-CONCOURS : un Prépa entre en ACO avec notes validées).
    stamp decided_by/date + notif (« admission conditionnelle » — Prépa avec notes / Licence générique).
    """
    frappe.only_for(RESP_EXACT)   # maker EXACT (décision d'admission conditionnelle)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ETU":
        return _error("INVALID_STATE", "Admission conditionnelle possible seulement depuis En étude (ETU).", 409)
    if not applicant.conditionnel:
        return _error("NOT_CONDITIONAL", "Admission conditionnelle réservée aux dossiers bac-en-attente.", 409)
    notes_gate = _require_validated_notes_if_prepa(applicant)
    if notes_gate:
        return notes_gate
    _stamp_decision(applicant)
    applicant.status = "ACO"
    # Décision PORTEUSE D'ACTION (déposer le diplôme) → lien tokenisé, même patron qu'accept_admission.
    tok = _generate_token()
    applicant.dossier_token_hash = _hash(tok)
    applicant.token_expires_at = add_days(now_datetime(), TOKEN_TTL_DAYS)
    applicant.otp_verified = 0
    applicant.save(ignore_permissions=True)
    if _is_prepa(applicant):
        send_prepa_decision_notification(applicant, "admission conditionnelle", token=tok)
    else:
        send_decision_notification(applicant, "admission conditionnelle", token=tok)
    log_event("conditional_admission", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ACO"})


@frappe.whitelist()
def lift_condition(dossier_id=None, bourses_validees=None):
    """C1-ACO — levée de la condition (ACO→ACC). Direction (calé sur le Workflow Lift Condition).

    INV-HUMAN : exige bac_verified=1 (vérification humaine préalable de l'Administratif) — AUCUNE
    levée sans vérification, AUCUNE auto-levée. Passe par save() (le contrôleur) → _on_accepted →
    création du frais 2 d'inscription. NE PAS court-circuiter (db.set_value sauterait le frais 2).
    Notifie « admission acceptée » (notes déjà communiquées à l'admission conditionnelle).

    C2-BOURSES (ruling R2) : `bourses_validees` OPTIONNEL — même geste atomique de validation
    Direction que accept_admission (la branche conditionnelle atteint ACC ici, pas par ADM→ACC).
    """
    frappe.only_for(DIR_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ACO":
        return _error("INVALID_STATE", "Levée de condition possible seulement depuis admission conditionnelle (ACO).", 409)
    if not applicant.bac_verified:
        return _error("BAC_NOT_VERIFIED", "Levée impossible : le diplôme bac n'a pas été vérifié.", 409)
    if bourses_validees is not None:
        bourses_err = _apply_validated_scholarships(applicant, bourses_validees)
        if bourses_err:
            return bourses_err  # gardes AVANT toute transition
    applicant.status = "ACC"
    # Même chemin que accept_admission : ACC = frais 2 à régler → le mail doit porter un lien tokenisé.
    tok = _generate_token()
    applicant.dossier_token_hash = _hash(tok)
    applicant.token_expires_at = add_days(now_datetime(), TOKEN_TTL_DAYS)
    applicant.otp_verified = 0
    applicant.save(ignore_permissions=True)  # → _on_accepted (frais 2) ; ne pas court-circuiter
    send_decision_notification(applicant, "admission acceptée",
                               bourses=_validated_scholarship_details(applicant),
                               token=tok)
    log_event("lift_condition", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "ACC",
                "validated_scholarships": json.loads(applicant.validated_scholarships or "[]")})


@frappe.whitelist()
def refuse_condition(dossier_id=None, motif=None):
    """C1-ACO — refus de la condition (ACO→REF). Direction. Motif OBLIGATOIRE (échec bac).

    SPEC §5 : ACO→REF si bac non obtenu (frais 1 non remboursable, PO-3). stamp + notif « refusé »+motif.
    """
    frappe.only_for(DIR_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ACO":
        return _error("INVALID_STATE", "Refus de condition possible seulement depuis admission conditionnelle (ACO).", 409)
    if not motif or not str(motif).strip():
        return _error("MOTIF_REQUIRED", "Le motif de refus est obligatoire.", 400)
    applicant.motif_refus = str(motif).strip()
    _stamp_decision(applicant)
    applicant.status = "REF"
    applicant.save(ignore_permissions=True)
    send_decision_notification(applicant, "refusé", motif=applicant.motif_refus)
    log_event("refuse_condition", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "REF"})


# ── C1-CONCOURS : branche Prépa (DEC-197) ─────────────────────────────────────


def _is_prepa(applicant):
    """True si le dossier relève d'une session Prépa (concours), via Admission Session.is_prepa_session."""
    return bool(frappe.db.get_value("Admission Session", applicant.session, "is_prepa_session"))


def _require_validated_notes_if_prepa(applicant):
    """Garde décision Prépa : un dossier Prépa exige des notes de concours VALIDÉES avant toute
    décision. Un dossier Licence (pas de notes) n'est JAMAIS bloqué. Retourne un _error ou None."""
    if _is_prepa(applicant) and not applicant.notes_validated:
        return _error("NOTES_NOT_VALIDATED", "Décision impossible : les notes de concours ne sont pas validées.", 409)
    return None


def coefficients_locked(session_name):
    """Vrai dès qu'au moins un candidat de la session porte une note (ABS incluse : l'épreuve a eu
    lieu). Primitive « une note existe » — NE décide PAS seule du verrou (cf. coefficients_frozen)."""
    rows = frappe.get_all("Admission Applicant", filters={"session": session_name},
                          fields=["notes_concours"], limit_page_length=0)
    return any((r.notes_concours or "").strip() not in ("", "{}") for r in rows)


def _session_coefficients(session_name):
    """Coefficients d'épreuve effectifs d'une session (via exam_grading). {} si absents."""
    return exam_grading.coefficients_of(frappe.get_doc("Admission Session", session_name))


def coefficients_frozen(session_name):
    """A08/A09 — coefficients FIGÉS = une pondération EXISTE (à protéger) ET au moins une note existe.
    Tant qu'aucune pondération n'est posée, il n'y a RIEN à figer : la 1ʳᵉ pose reste permise même si
    une note traîne (le verrou protège une pondération existante, pas la simple présence d'une note).
    Une fois posée, une note la verrouille définitivement (une modification recalculerait toutes les
    moyennes rétroactivement — acte interdit)."""
    if not exam_grading.coefficients_complete(_session_coefficients(session_name)):
        return False
    return coefficients_locked(session_name)


@frappe.whitelist()
def set_exam_coefficients(session_id=None, coefficients=None):
    """NOTES-CONCOURS (GN2) — pose/modifie les coefficients d'épreuve d'une session.

    Responsable et au-dessus (RESP_UP ; l'Administratif ne définit pas la politique de notation —
    arbitrage 3). Les 3 épreuves, strictement positives. VERROUILLÉ dès la 1ʳᵉ note saisie.
    """
    frappe.only_for(RESP_UP)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    session = frappe.get_doc("Admission Session", session_id)
    if not bool(getattr(session, "is_prepa_session", 0)):
        return _error("NOT_PREPA", "Les coefficients sont réservés aux sessions Prépa.", 409)
    parsed, err = exam_grading.validate_coefficients(coefficients)
    if err:
        return _error("COEF_INVALID", err, 400)
    # A08/A09 : on refuse la MODIFICATION d'une pondération existante dès qu'une note existe. La
    # 1ʳᵉ pose (aucune pondération encore) reste toujours permise — rien à figer.
    if coefficients_frozen(session_id):
        return _error("COEF_LOCKED", "Coefficients verrouillés : une note a déjà été saisie dans "
                      "cette session. La pondération ne se change plus.", 409)
    session.exam_coefficients = json.dumps(parsed, ensure_ascii=False)
    session.save(ignore_permissions=True)
    log_event("set_exam_coefficients", "success", dossier_id=session_id)
    return _ok({"session_id": session_id, "coefficients": parsed})


@frappe.whitelist()
def saisir_note_concours(dossier_id=None, notes=None):
    """C1-CONCOURS / NOTES-CONCOURS — saisie des notes de concours Prépa, NON validées.

    Administratif et au-dessus, dossiers **Prépa** (is_prepa_session), en étude (ETU). `notes` = les
    3 épreuves canoniques dans [0,20] (GN1/GN3) OU l'absence {"__absent__": true} (GN8). Les
    coefficients de la session sont requis au préalable (arbitrage 1). Re-saisie → réinitialise la
    validation (intégrité). Plage bloquante y compris par appel direct (2ᵉ couche = validate() dossier).
    """
    frappe.only_for(ADMIN_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "Saisie de notes réservée aux dossiers Prépa (concours).", 409)
    if applicant.status != "ETU":
        return _error("INVALID_STATE", "Saisie de notes possible seulement en étude (ETU).", 409)
    if not exam_grading.coefficients_complete(_session_coefficients(applicant.session)):
        return _error("COEF_REQUIRED", "Posez d'abord les coefficients des épreuves de la session "
                      "avant de saisir les notes.", 409)
    parsed, err = exam_grading.validate_entry(notes)
    if err:
        return _error("NOTES_INVALID", err, 400)
    # NOTES-FIX-2 (DEC-J) : point de passage UNIQUE (verrou post-validation + journal + écriture)
    lock = _apply_notes(applicant, parsed, "unitaire")
    if lock:
        return _error("NOTES_LOCKED", lock, 409)
    log_event("saisir_note_concours", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "notes": parsed, "absent": exam_grading.is_absent(parsed)})


# ── NOTES-CONCOURS : saisie EN MASSE (liste écran + export/import) ─────────────

_CSV_HEADER = ["dossier_id", "numero_convocation", "nom"] + exam_grading.SUBJECT_KEYS + ["absent"]


def _norm_num(num):
    """NOTES-FIX-0 (DEC-K, tolérance) : Excel coerce les numéros en nombre et STRIPPE les zéros
    de tête (« 08260005 » → « 8260005 ») — on normalise DES DEUX CÔTÉS (index et recherche)."""
    return str(num or "").strip().lstrip("0")


def _notes_roster_index(session_id):
    """Convoqués d'une session (MÊME source et MÊME ordre alpha que la feuille d'émargement),
    indexés par identifiant STABLE. Retourne (liste_ordonnée, by_id, by_num) — by_num indexé
    en forme NORMALISÉE (zéros de tête ignorés, DEC-K)."""
    from admission.api.exam_documents import _convoques_of_session
    _, convoques = _convoques_of_session(session_id)
    by_id, by_num = {}, {}
    for c in convoques:
        by_id[c["dossier_id"]] = c
        num = str(c.get("numero") or "").strip()
        if num and num != "—":
            by_num[_norm_num(num)] = c
    return convoques, by_id, by_num


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "vrai", "oui", "x", "abs", "absent") if v is not None else False


def _row_to_entry(row):
    """Saisie d'une ligne (écran ou import). ABS → absence ; sinon les 3 notes. Retourne
    (None, None) = ligne VIDE (ignorée) · (None, msg) = problème · (dict, None) = valide. La
    validation plage/complétude délègue à exam_grading (SOURCE UNIQUE)."""
    if _truthy(row.get("absent") or row.get("abs")):
        return exam_grading.make_absent(), None
    entry = {}
    for k in exam_grading.SUBJECT_KEYS:
        v = row.get(k)
        if v is not None and str(v).strip() != "":
            entry[k] = v
    if not entry:
        return None, None   # aucune note ni ABS → non renseignée, ignorée (pas un problème)
    return exam_grading.validate_entry(entry)


def _match_row(row, by_id, by_num):
    """Rapproche une ligne par IDENTIFIANT STABLE (dossier_id puis n° convocation), JAMAIS par nom —
    un homonyme recevrait la note d'un autre (mandat §4/§6). (convoque, None) | (None, raison)."""
    did = str(row.get("dossier_id") or "").strip()
    if did:
        return (by_id[did], None) if did in by_id else (None, f"Dossier « {did} » hors des convoqués de la session.")
    num = str(row.get("numero_convocation") or row.get("numero") or "").strip()
    if num:
        key = _norm_num(num)   # DEC-K : tolère les zéros de tête strippés par Excel
        return (by_num[key], None) if key in by_num else (None, f"N° de convocation « {num} » introuvable.")
    return None, "Ligne sans identifiant (dossier_id ou n° de convocation)."


def _row_ref(row):
    return (str(row.get("dossier_id") or "").strip()
            or str(row.get("numero_convocation") or row.get("numero") or "").strip() or "?")


# NOTES-FIX-2 (DEC-J) : message UNIQUE du verrou — servi par les 3 chemins (unitaire/masse/import).
_NOTES_LOCKED_MSG = ("Notes validées : la modification est verrouillée. « Invalider les notes » "
                     "(Responsable) rouvre la saisie — l'acte est journalisé.")


def _log_note_changes(applicant, old_raw, new_parsed, action_type, origin):
    """NOTES-FIX-2 (DEC-J) — journal APPEND-ONLY, écrit dans la MÊME transaction que la note
    (aucun commit ici : le save de la note et ses lignes de journal réussissent ou échouent
    ensemble). Une ligne par CHAMP réellement changé (épreuves + absent)."""
    old = exam_grading._load(old_raw) or {}
    new = new_parsed or {}
    old_abs, new_abs = exam_grading.is_absent(old), exam_grading.is_absent(new)
    rows = []
    if old_abs != new_abs:
        rows.append(("absent", "oui" if old_abs else "non", "oui" if new_abs else "non"))
    for k in exam_grading.SUBJECT_KEYS:
        ov = None if old_abs else old.get(k)
        nv = None if new_abs else new.get(k)
        if (ov is None) != (nv is None) or (ov is not None and float(ov) != float(nv)):
            rows.append((k, "" if ov is None else str(ov), "" if nv is None else str(nv)))
    for champ, ov, nv in rows:
        frappe.get_doc({
            "doctype": "Admission Note Change Log", "applicant": applicant.name,
            "applicant_name": applicant.applicant_name or applicant.name,
            "session": applicant.session, "champ": champ, "old_value": ov, "new_value": nv,
            "action_type": action_type, "origin": origin,
            "author": frappe.session.user, "at": now_datetime(),
        }).insert(ignore_permissions=True)


def _apply_notes(applicant, parsed, origin):
    """NOTES-FIX-2 — POINT DE PASSAGE UNIQUE de l'écriture d'une note (amont commun des 3
    chemins, DEC-J) : verrou post-validation + journal + écriture. Retourne None | message."""
    if applicant.notes_validated:
        return _NOTES_LOCKED_MSG
    _log_note_changes(applicant, applicant.notes_concours, parsed, "saisie", origin)
    applicant.notes_concours = json.dumps(parsed, ensure_ascii=False)
    applicant.notes_validated = 0
    applicant.notes_validated_by = None
    applicant.notes_validated_date = None
    applicant.save(ignore_permissions=True)
    return None


def _invalidate_notes(applicant, origin="invalidation"):
    """DEC-J — point commun d'invalidation explicite, journal puis déverrouillage."""
    if not applicant.notes_validated:
        return False
    frappe.get_doc({
        "doctype": "Admission Note Change Log", "applicant": applicant.name,
        "applicant_name": applicant.applicant_name or applicant.name,
        "session": applicant.session, "champ": "validation",
        "old_value": "validées", "new_value": "en attente",
        "action_type": "invalidation", "origin": origin,
        "author": frappe.session.user, "at": now_datetime(),
    }).insert(ignore_permissions=True)
    applicant.notes_validated = 0
    applicant.notes_validated_by = None
    applicant.notes_validated_date = None
    applicant.save(ignore_permissions=True)
    return True


def _clear_absence_note_for_transfer(applicant):
    """TRANSFERT-SESSION — invalide puis retire la sentinelle ABS via le patron DEC-J.

    Deux lignes sont produites si la note était validée : `validation` puis `absent`. Les deux
    écritures et le déplacement restent dans la même transaction de requête.
    """
    _invalidate_notes(applicant, origin="transfert_absence")
    if not exam_grading.is_absent(applicant.notes_concours):
        return False
    _log_note_changes(
        applicant, applicant.notes_concours, None,
        action_type="invalidation", origin="transfert_absence",
    )
    applicant.notes_concours = None
    applicant.notes_validated = 0
    applicant.notes_validated_by = None
    applicant.notes_validated_date = None
    applicant.save(ignore_permissions=True)
    return True


def _write_one_note(dossier_id, parsed, origin="masse"):
    """Écrit les notes d'UN candidat (atomique : les 3 ou aucune). Mêmes gardes que la saisie unitaire
    (Prépa, ETU, périmètre). `parsed` déjà validé. Retourne True | message d'erreur."""
    if not frappe.db.exists("Admission Applicant", dossier_id):
        return "Dossier inconnu."
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    if _guard_write_scope(applicant):
        return "Hors de votre périmètre de consultation."
    if not _is_prepa(applicant):
        return "Dossier non Prépa."
    if applicant.status != "ETU":
        return f"Dossier non en étude (statut {applicant.status})."
    try:
        err = _apply_notes(applicant, parsed, origin)
        if err:
            return err
    except Exception:
        return "Échec d'enregistrement (dossier rejeté par le contrôle)."
    return True


def _process_notes_rows(session_id, rows, write, origin="masse"):
    """Cœur commun APERÇU / ÉCRITURE. Rapproche + valide chaque ligne → 2 paniers. Écrit (PAR
    candidat, atomique) si write=True. Un candidat non rapproché, incomplet, hors plage ou en double
    → PROBLÈME, jamais deviné, jamais écrit. Le compte À ÉCRIRE est renvoyé d'abord (vigilance 2)."""
    _, by_id, by_num = _notes_roster_index(session_id)
    a_ecrire, problemes, seen = [], [], set()
    for i, row in enumerate(rows or []):
        row = row or {}
        conv, m_err = _match_row(row, by_id, by_num)
        if m_err:
            problemes.append({"ligne": i + 1, "reference": _row_ref(row), "probleme": m_err})
            continue
        entry, e_err = _row_to_entry(row)
        if e_err:
            problemes.append({"ligne": i + 1, "dossier_id": conv["dossier_id"], "nom": conv["nom"], "probleme": e_err})
            continue
        if entry is None:
            continue  # ligne non renseignée : ignorée
        if conv["dossier_id"] in seen:
            problemes.append({"ligne": i + 1, "dossier_id": conv["dossier_id"], "nom": conv["nom"],
                              "probleme": "Candidat présent en double dans le fichier."})
            continue
        seen.add(conv["dossier_id"])
        a_ecrire.append({"dossier_id": conv["dossier_id"], "nom": conv["nom"], "entry": entry,
                         "absent": exam_grading.is_absent(entry)})
    ecrits = 0
    if write:
        for item in a_ecrire:
            r = _write_one_note(item["dossier_id"], item["entry"], origin)
            if r is True:
                ecrits += 1
            else:
                problemes.append({"dossier_id": item["dossier_id"], "nom": item["nom"], "probleme": r})
    apercu = [{"dossier_id": x["dossier_id"], "nom": x["nom"], "absent": x["absent"],
               "notes": (None if x["absent"] else x["entry"])} for x in a_ecrire]
    return {"compte_a_ecrire": len(a_ecrire), "a_ecrire": apercu, "ecrits": ecrits, "problemes": problemes}


# NOTES-FIX-0 (DEC-I) — signatures de MOJIBAKE : séquences produites quand un fichier UTF-8 est
# relu dans un mauvais encodage par un tableur puis RÉ-ENREGISTRÉ (données altérées de façon
# irréversible → on REJETTE, on ne répare jamais en silence). Chaque marqueur avec son origine :
_MOJIBAKE_MARKERS = (
    "√",    # UTF-8 é/è/à… relu MacRoman (Excel Mac) : é→√©, è→√®, à→√†
    "‚Ä",   # UTF-8 ponctuation (—, «, ') relue MacRoman : —→‚Äî, '→‚Äô
    "Ã©",   # UTF-8 é relu Latin-1/CP1252 (Excel Windows mal réglé) : é→Ã©
    "Ã¨",   # idem è→Ã¨
    "Ã ",   # idem à→Ã  (avec espace insécable)
)

_MOJIBAKE_MESSAGE = ("Fichier ré-encodé par le tableur (accents altérés — ex. « é » devenu "
                     "« √© »). Ces données sont corrompues de façon irréversible : réexportez le "
                     "gabarit, ressaisissez, et enregistrez en « CSV UTF-8 » — ne réutilisez pas "
                     "ce fichier.")


def _csv_sanity(csv_text):
    """DEC-I : import STRICT sur les données — un contenu mojibaké est rejeté GLOBALEMENT avec un
    message actionnable (jamais réparé en silence : une « réparation » pourrait altérer un nom).
    La mécanique (BOM, séparateur, zéros), elle, est TOLÉRÉE (_parse_csv). None = sain."""
    for marker in _MOJIBAKE_MARKERS:
        if marker in (csv_text or ""):
            return _MOJIBAKE_MESSAGE
    return None


# NOTES-FIX-0 (DEC-K) — déballage de la protection Excel `="…"` : le SEUL patron qui empêche
# réellement Excel de coercer un identifiant en nombre (les guillemets CSV ne protègent rien).
# NE PAS « simplifier » : sans lui, 08260005 devient 8260005 au premier aller-retour tableur.
# Appliqué à TOUTES les valeurs au parse (exigence : toute colonne identifiante, présente ou future).
_EXCEL_GUARD = re.compile(r'^="?(.*?)"?$')


def _unwrap(value):
    if isinstance(value, str) and value.startswith("="):
        m = _EXCEL_GUARD.match(value.strip())
        if m:
            return m.group(1)
    return value


def _sniff_delimiter(csv_text):
    """Séparateur depuis la ligne d'en-tête : Excel en locale FR enregistre en « ; » — le refuser
    rejetait des fichiers mécaniquement sains (NT-03, cause dominante prouvée à l'audit)."""
    head = (csv_text or "").split("\n", 1)[0]
    return ";" if head.count(";") > head.count(",") else ","


def _parse_csv(csv_text):
    """CSV texte → lignes-dict. Tolère en-têtes techniques (maths…) OU libellés (Mathématiques…),
    le BOM (Excel UTF-8), le séparateur « ; » (locale FR) et la protection `="…"` (NOTES-FIX-0 —
    tolérant sur la MÉCANIQUE ; strict sur les DONNÉES : cf. _csv_sanity)."""
    text = (csv_text or "").lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text), delimiter=_sniff_delimiter(text))
    label_to_key = {v.lower(): k for k, v in exam_grading.SUBJECT_LABELS.items()}
    rows = []
    for raw in reader:
        row = {}
        for header, value in raw.items():
            if header is None:
                continue
            h = header.strip()
            row[h if h in _CSV_HEADER else label_to_key.get(h.lower(), h)] = _unwrap(value)
        rows.append(row)
    return rows


def _coerce_rows(rows, csv_text):
    """Normalise l'entrée : `rows` (liste de dicts, ou JSON string) OU `csv_text`."""
    if rows:
        if isinstance(rows, str):
            try:
                rows = json.loads(rows)
            except (ValueError, TypeError):
                return []
        return rows if isinstance(rows, list) else []
    return _parse_csv(csv_text) if csv_text else []


@frappe.whitelist(methods=["GET"])
def list_notes_roster(session_id=None):
    """NOTES-CONCOURS (GN5) — convoqués d'une session pour la saisie à l'écran, MÊME ordre alpha que
    la feuille d'émargement, avec l'état de notes de chacun + coefficients + définition des épreuves.
    Lecture (ADMIN_UP)."""
    frappe.only_for(ADMIN_UP)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    coefs = exam_grading.coefficients_of(frappe.get_doc("Admission Session", session_id))
    convoques, _, _ = _notes_roster_index(session_id)
    candidats = []
    for c in convoques:
        row = frappe.db.get_value("Admission Applicant", c["dossier_id"],
                                  ["notes_concours", "notes_validated"], as_dict=True) or {}
        candidats.append({"dossier_id": c["dossier_id"], "numero_convocation": c["numero"],
                          "nom": c["nom"], "validees": bool(row.get("notes_validated")),
                          **exam_grading.summary(row.get("notes_concours"), coefs)})
    return _ok({"session_id": session_id, "subjects": exam_grading.subjects_payload(),
                "coefficients": coefs,
                "coefficients_set": exam_grading.coefficients_complete(coefs),
                "coefficients_frozen": coefficients_frozen(session_id),
                "candidats": candidats})


@frappe.whitelist(methods=["GET"])
def export_notes_template(session_id=None):
    """NOTES-CONCOURS (GN7) — CSV des inscrits prêt à remplir, MÊME ordre que la feuille d'émargement,
    colonnes de notes vides. Lecture (ADMIN_UP)."""
    frappe.only_for(ADMIN_UP)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    convoques, _, _ = _notes_roster_index(session_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(_CSV_HEADER)
    for c in convoques:
        # NOTES-FIX-0 (C6) : n'exporter QUE ce qu'on sait réimporter — jamais le placeholder
        # d'affichage « — » (vide à la place) ; numéro protégé `="…"` contre la coercition Excel
        # (zéros de tête, DEC-K — déballé symétriquement par _unwrap à l'import).
        num = str(c.get("numero") or "").strip()
        num_cell = "" if (not num or num == "—") else f'="{num}"'
        w.writerow([c["dossier_id"], num_cell, c["nom"]] + ["" for _ in exam_grading.SUBJECT_KEYS] + [""])
    # BOM UTF-8 : le standard de fait pour qu'Excel (Mac surtout) lise l'UTF-8 au lieu de MacRoman
    # (NT-02 — sans lui, les accents s'affichent mojibakés et reviennent double-encodés).
    return _ok({"session_id": session_id, "filename": f"notes_{session_id}.csv", "csv": "﻿" + buf.getvalue()})


@frappe.whitelist()
def import_notes_preview(session_id=None, csv_text=None, rows=None):
    """NOTES-CONCOURS (GN6) — APERÇU d'un import : ce qui SERA écrit (compte d'abord — vigilance 2)
    et ce qui pose problème (non rapproché / incomplet / hors plage). N'ÉCRIT RIEN. ADMIN_UP."""
    frappe.only_for(ADMIN_UP)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    if not exam_grading.coefficients_complete(_session_coefficients(session_id)):
        return _error("COEF_REQUIRED", "Posez d'abord les coefficients des épreuves de la session.", 409)
    if csv_text:
        moji = _csv_sanity(csv_text)   # DEC-I : strict sur les DONNÉES, tolérant sur la mécanique
        if moji:
            return _error("CSV_MOJIBAKE", moji, 400)
    return _ok(_process_notes_rows(session_id, _coerce_rows(rows, csv_text), write=False))


@frappe.whitelist()
def saisir_notes_masse(session_id=None, rows=None, csv_text=None):
    """NOTES-CONCOURS (GN5/GN6) — écriture EN MASSE (liste écran OU import confirmé). Écriture
    PARTIELLE, ATOMIQUE PAR CANDIDAT : les valides passent, les problèmes sont rapportés et NON
    écrits (arbitrage 2). ADMIN_UP. Coefficients requis (arbitrage 1)."""
    frappe.only_for(ADMIN_UP)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    if not exam_grading.coefficients_complete(_session_coefficients(session_id)):
        return _error("COEF_REQUIRED", "Posez d'abord les coefficients des épreuves de la session.", 409)
    if csv_text:
        moji = _csv_sanity(csv_text)   # DEC-I : même garde que l'aperçu (aucun contournement)
        if moji:
            return _error("CSV_MOJIBAKE", moji, 400)
    # DEC-J : l'origine tracée au journal distingue la liste écran (rows) de l'import fichier
    res = _process_notes_rows(session_id, _coerce_rows(rows, csv_text),
                              write=True, origin=("import" if csv_text else "masse"))
    log_event("saisir_notes_masse", "success", dossier_id=session_id)
    return _ok(res)


@frappe.whitelist(methods=["GET"])
def list_prepa_sessions():
    """NOTES-CONCOURS — sessions Prépa (à concours) pour le sélecteur de saisie des notes. ADMIN_UP."""
    frappe.only_for(ADMIN_UP)
    out = []
    for s in frappe.get_all("Admission Session", filters={"is_prepa_session": 1},
                            fields=["name", "label", "programme_label", "exam_date"],
                            order_by="exam_date desc"):
        coefs = exam_grading.coefficients_of(frappe.get_doc("Admission Session", s.name))
        out.append({"session_id": s.name, "label": s.label, "programme_label": s.programme_label,
                    "exam_date": str(s.exam_date or ""),
                    "coefficients_set": exam_grading.coefficients_complete(coefs),
                    "coefficients_frozen": coefficients_frozen(s.name)})
    return _ok({"sessions": out})


@frappe.whitelist()
def valider_notes_concours(dossier_id=None):
    """C1-CONCOURS — validation des notes de concours Prépa (séparation : saisie Adm ≠ validation Resp).

    Responsable, Prépa-only, notes saisies présentes. Idempotent (déjà validées → no-op). Pose
    notes_validated=1 + notes_validated_by (validateur réel) + notes_validated_date.
    """
    frappe.only_for(RESP_EXACT)   # maker EXACT (validation des notes = décision Responsable)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "Validation de notes réservée aux dossiers Prépa.", 409)
    if applicant.status != "ETU":  # W6 : validation bornée à l'étude (comme la saisie)
        return _error("INVALID_STATE", "Validation des notes possible seulement en étude (ETU).", 409)
    if not applicant.notes_concours:
        return _error("NOTES_MISSING", "Aucune note saisie à valider.", 409)
    if applicant.notes_validated:
        return _ok({"dossier_id": applicant.name, "idempotent": True, "notes_validated": 1})
    applicant.notes_validated = 1
    applicant.notes_validated_by = frappe.session.user
    applicant.notes_validated_date = now_datetime()
    applicant.save(ignore_permissions=True)
    log_event("valider_notes_concours", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "notes_validated": 1})


@frappe.whitelist()
def invalider_notes_concours(dossier_id=None):
    """NOTES-FIX-2 (DEC-J) — INVALIDE des notes validées : rouvre la saisie. Acte EXPLICITE du
    Responsable EXACT (symétrie avec la validation), JOURNALISÉ.

    DEC-M : refusé si une décision est émise. Couplage réel : toute décision (ADM/REF/ATT) sort
    le dossier de ETU, et TOUT le circuit notes (saisie, validation, invalidation) est borné à
    ETU (W6) — la garde de statut EST la garde de décision ; DEC-M la nomme.
    """
    frappe.only_for(RESP_EXACT)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if not _is_prepa(applicant):
        return _error("NOT_PREPA", "Réservé aux dossiers Prépa.", 409)
    if applicant.status != "ETU":
        return _error("DECISION_EMISE", "Décision déjà émise sur ce dossier — l'invalidation des "
                      "notes n'est plus possible (DEC-M).", 409)
    if not applicant.notes_validated:
        return _ok({"dossier_id": applicant.name, "idempotent": True, "notes_validated": 0})
    _invalidate_notes(applicant, origin="invalidation")
    log_event("invalider_notes_concours", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "notes_validated": 0})


def _pending_notes_of_session(session_name):
    """Dossiers d'une session dont les notes sont SAISIES mais NON VALIDÉES (candidats à la validation
    par lot). Requirement 3 : jamais un dossier sans notes, jamais déjà validé. Prépa, en étude (ETU).
    Tri alphabétique (cohérence feuille d'émargement / tableau de revue)."""
    rows = frappe.get_all("Admission Applicant",
                          filters={"session": session_name, "status": "ETU", "notes_validated": 0},
                          fields=["name", "applicant_name", "notes_concours"], limit_page_length=0)
    pending = [a for a in rows if (a.notes_concours or "").strip() not in ("", "{}")]
    pending.sort(key=lambda a: (a.applicant_name or a.name).lower())
    return pending


@frappe.whitelist(methods=["GET"])
def valider_notes_masse_preview(session_id=None):
    """NOTES-CONCOURS — APERÇU de la validation par lot : combien de dossiers seront validés, et
    combien portent un signal éliminatoire (requirement 2 : le geste est explicite, le Responsable
    SAIT ce qu'il approuve AVANT de confirmer). Responsable EXACT — Direction exclue (requirement 1).
    N'ÉCRIT RIEN."""
    frappe.only_for(RESP_EXACT)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    coefs = _session_coefficients(session_id)
    dossiers, avec_signal = [], 0
    for a in _pending_notes_of_session(session_id):
        s = exam_grading.summary(a.notes_concours, coefs)
        if s["eliminatoire"]:
            avec_signal += 1
        dossiers.append({"dossier_id": a.name, "nom": a.applicant_name or a.name,
                         "moyenne": s["moyenne"], "absent": s["absent"], "eliminatoire": s["eliminatoire"]})
    return _ok({"session_id": session_id, "a_valider": len(dossiers), "avec_signal": avec_signal,
                "dossiers": dossiers})


@frappe.whitelist()
def valider_notes_masse(session_id=None):
    """NOTES-CONCOURS — validation EN LOT des notes d'une session, après revue d'ensemble du tableau
    par le Responsable. MÊME acte que la validation unitaire, exercé en lot.

    Requirement 1 : Responsable EXACT (Direction exclue) — pas de porte dérobée pour un autre rôle.
    Requirement 3 : ne valide QUE les dossiers SAISIS-NON-VALIDÉS (jamais sans notes, jamais déjà
    validé). Un dossier à signal ÉLIMINATOIRE est COMPTÉ, ANNONCÉ et VALIDÉ comme les autres — jamais
    écarté ni traité différemment : valider des notes CONFIRME les notes, ce n'est PAS décider
    l'admission (la décision reste un acte séparé, avec ses propres gardes)."""
    frappe.only_for(RESP_EXACT)
    if not session_id or not frappe.db.exists("Admission Session", session_id):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    coefs = _session_coefficients(session_id)
    valides, avec_signal, user, now = 0, 0, frappe.session.user, now_datetime()
    for a in _pending_notes_of_session(session_id):
        doc = frappe.get_doc("Admission Applicant", a.name)
        # re-garde (course) — requirement 3 : jamais sans notes, jamais déjà validé, ETU seulement
        if doc.status != "ETU" or doc.notes_validated or (doc.notes_concours or "").strip() in ("", "{}"):
            continue
        if exam_grading.summary(doc.notes_concours, coefs)["eliminatoire"]:
            avec_signal += 1
        doc.notes_validated = 1
        doc.notes_validated_by = user
        doc.notes_validated_date = now
        doc.save(ignore_permissions=True)
        valides += 1
    log_event("valider_notes_masse", "success", dossier_id=session_id)
    return _ok({"session_id": session_id, "valides": valides, "avec_signal": avec_signal})


@frappe.whitelist()
def initiate_online_payment(dossier_id=None, idempotency_key=None, fee_type="application", acompte_xof=0):
    """Scénario 3 : l'agent (Administratif) initie un paiement online sur le dossier (frais 1 OU frais 2).

    Réutilise le cœur candidat lié au BON dossier + bon fee_type par provider_reference (session staff +
    dossier_id, SANS token candidat). Le webhook promeut ensuite le Pending (phase d). Dispositif
    simulation en dev (DEC-216/217) ; branchement KkiaPay réel = bascule recette/prod.
    """
    frappe.only_for(CONFIRM_ROLES)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    # W3/B0.5 (AUDIT-MANAGEMENT-BACK #4, ASVS 11.1.5) : garde d'état — miroir des règles
    # candidat. Avant : initiation possible sur dossier REF/DES, et création du frais 2
    # AVANT toute acceptation (incohérence argent/états).
    is_enrollment = str(fee_type).strip().lower() == "enrollment"
    guarded_fee_type = "enrollment" if is_enrollment else "application"
    allowed = payment_allowed_states(guarded_fee_type)
    if not payment_state_allowed(applicant.status, guarded_fee_type):
        return _error(
            "INVALID_STATE",
            f"Initiation {'frais 2' if is_enrollment else 'frais 1'} possible seulement depuis {', '.join(allowed)}.",
            409,
        )
    if is_enrollment:
        fee = _ensure_enrollment_fee(applicant)
        if not fee:
            return _error("FEE_NOT_AVAILABLE", "Frais d'inscription indisponible au catalogue.", 500)
        # FIX-FEE2-VERROU : le canal staff-initie passe aussi par le point de passage unique
        # (refuse si Confirmed — GF1 y compris par appel direct ; supplante l'intention antérieure).
        err, _reuse = _prepare_fee_channel(fee, "Online")
        if err:
            return err
        descriptor = prepare_enrollment_online_payment(applicant, fee, acompte_xof=acompte_xof, idempotency_key=idempotency_key)
    else:
        fee = _ensure_fee(applicant)
        err, _reuse = _prepare_fee_channel(fee, "Online")
        if err:
            return err
        descriptor = prepare_online_payment(applicant, fee, idempotency_key=idempotency_key)
    log_event("payment_online", "initiated_by_agent", dossier_id=dossier_id, fee_type=fee_type)
    return _ok(descriptor)


# ── LOT W : cycle de vie complet (AUDIT-MANAGEMENT-BACK #2/#3/#5/#7, arbitrages B0.x) ──

# États sortants vers DES — calés sur le Workflow (Withdraw, rôle Administratif).
WITHDRAW_STATES = ("BRO", "SOP", "SOU", "ETU", "ATT", "ADM", "ACO", "ACC")

# W4 (B0.3) : mapping de clôture — instruits non conclus → REF (motif générique notifié) ;
# jamais aboutis / place non confirmée → DES. INS/REF/DES intacts. La rétention existante
# (REF/DES) prend ensuite le relais : la clôture est LE déclencheur unique de conservation.
SESSION_CLOSE_MAP = {
    "BRO": "DES", "SOP": "DES", "INC": "DES", "ACC": "DES",
    "SOU": "REF", "ETU": "REF", "ATT": "REF", "ADM": "REF", "ACO": "REF",
}


def _reject_pending_payments(dossier_id):
    """AUDIT-RECETTE (F3) + D-CONF-01 (verrou 2) — passe en Rejected TOUS les Pending d'un dossier
    qui se clôt (DES/REF par withdraw ou close_session) : Cash/Bank ET **Online**. Verrou 1
    (_promote_payment) reste le GARANT (la réconciliation « Promoted late » re-promouvrait sinon un
    Rejected) ; ce rejet est l'hygiène qui ne laisse aucun Pending encaissable qui traîne.
    update_modified=False (fenêtres de rétention)."""
    for name in frappe.get_all(
        "Applicant Fee Payment",
        filters={"applicant": dossier_id, "payment_status": "Pending",
                 "payment_mode": ["in", ["Cash", "Bank", "Online"]]},
        pluck="name",
    ):
        frappe.db.set_value("Applicant Fee Payment", name, "payment_status", "Rejected",
                            update_modified=False)
        log_event("payment_offline", "rejected_on_closure", dossier_id=dossier_id, ref=name)


@frappe.whitelist()
def withdraw(dossier_id=None, motif=None):
    """W1 (B0.1) — désistement (→DES). Administratif (calé Workflow Withdraw), motif
    OBLIGATOIRE, candidat NOTIFIÉ (ton neutre — pas un refus). decided_by/date posés
    (acte sensible tracé). Transition par save() : rôle gardé → validate_workflow OK."""
    frappe.only_for(ADMIN_UP)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status not in WITHDRAW_STATES:
        return _error("INVALID_STATE",
                      f"Désistement possible depuis {', '.join(WITHDRAW_STATES)}.", 409)
    if not motif or not str(motif).strip():
        return _error("MOTIF_REQUIRED", "Le motif de désistement est obligatoire.", 400)
    applicant.motif_desistement = str(motif).strip()
    _stamp_decision(applicant)
    applicant.status = "DES"
    applicant.save(ignore_permissions=True)
    _reject_pending_payments(applicant.name)  # F3 : pas de Pending orphelin encaissable
    send_withdrawal_notification(applicant, applicant.motif_desistement)  # non-bloquant
    log_event("withdraw", "success", dossier_id=applicant.name)
    return _ok({"dossier_id": applicant.name, "status": "DES"})


@frappe.whitelist()
def set_waitlist_rank(dossier_id=None, rang=None):
    """W5 — édite le rang de liste d'attente (Responsable, dossier ATT). rang vide → effacé.
    Le rang devient OPPOSABLE : exposé (get_dossier/list_dossiers) et trié au cockpit."""
    frappe.only_for(RESP_EXACT)   # maker EXACT (rang opposable = décision Responsable)
    if not dossier_id or not frappe.db.exists("Admission Applicant", dossier_id):
        return _error("INVALID_DOSSIER", "Dossier inconnu.", 404)
    applicant = frappe.get_doc("Admission Applicant", dossier_id)
    scope_err = _guard_write_scope(applicant)
    if scope_err:
        return scope_err
    if applicant.status != "ATT":
        return _error("INVALID_STATE", "Rang éditable seulement en liste d'attente (ATT).", 409)
    if rang in (None, ""):
        applicant.rang_liste_attente = None
    else:
        try:
            value = int(rang)
            if value < 1:
                raise ValueError
            applicant.rang_liste_attente = value
        except (ValueError, TypeError):
            return _error("RANG_INVALID", "Rang de liste d'attente invalide (entier ≥ 1).", 400)
    applicant.save(ignore_permissions=True)
    log_event("set_waitlist_rank", "success", dossier_id=applicant.name, rang=str(rang))
    return _ok({"dossier_id": applicant.name, "rang": applicant.rang_liste_attente})


@frappe.whitelist()
def close_session(session=None, motif=None, dry_run=1):
    """W4 (B0.3/B0.4) — clôture de session par la DIRECTION.

    dry_run=1 (DÉFAUT) → PRÉVISUALISATION : comptes par bascule, AUCUNE écriture.
    Exécution réelle : ferme la session (is_open=0) puis bascule EN MASSE les dossiers
    non aboutis selon SESSION_CLOSE_MAP, avec notification candidat (REF → mail décision
    motivée ; DES → mail clôture neutre). Motif générique par défaut, surchargé possible.

    Transitions par doc.save(ignore_permissions=True) : le contrôleur revalide les invariants et
    journalise chaque transition. Le bypass du Workflow est privé à cet endpoint de masse ; il ne
    bypass jamais le contrôleur. L'opération est atomique : aucun commit partiel.
    """
    from frappe.utils import cint
    frappe.only_for(DIR_UP)
    if not session or not frappe.db.exists("Admission Session", session):
        return _error("INVALID_SESSION", "Session inconnue.", 404)
    # FIX-D-CONF-04 (granularité session) : une Direction scopée ne clôture pas une session hors périmètre.
    from admission.api import permissions as _perm
    if not _perm.value_in_scope(session, axis_required="session"):
        return _error("FORBIDDEN_SCOPE", "Session hors de votre périmètre (cloisonnement activé).", 403)
    sess = frappe.get_doc("Admission Session", session)
    rows = frappe.get_all(
        "Admission Applicant",
        filters={"session": session, "anonymized": ("!=", 1),
                 "status": ["in", list(SESSION_CLOSE_MAP)]},
        fields=["name", "status", "notes_validated"],
    )
    preview = {}
    for r in rows:
        target = SESSION_CLOSE_MAP[r.status]
        preview.setdefault(f"{r.status}→{target}", 0)
        preview[f"{r.status}→{target}"] += 1
    blocking = sorted(
        r.name for r in rows
        if bool(getattr(sess, "is_prepa_session", 0))
        and SESSION_CLOSE_MAP[r.status] == "REF"
        and not bool(getattr(r, "notes_validated", 0))
    )
    blocking_message = (
        f"{len(blocking)} dossier{'s' if len(blocking) > 1 else ''} Prépa sans notes validées : "
        + ", ".join(blocking)
        if blocking else None
    )
    if cint(dry_run):
        return _ok({"session": session, "is_open": bool(sess.is_open), "dry_run": True,
                    "bascules": preview, "total": len(rows),
                    "can_execute": not blocking,
                    "blocking_dossiers": blocking,
                    "blocking_message": blocking_message})
    if blocking:
        return _error("PREPA_NOTES_NOT_VALIDATED", blocking_message, 409)

    motif = (str(motif).strip() if motif and str(motif).strip()
             else f"Clôture de la session {sess.label or session} — candidature non aboutie.")
    done, changed = {"REF": 0, "DES": 0}, []
    try:
        # Le Workflow natif ne porte pas toutes les sorties de clôture. Ce flag serveur privé
        # désactive sa topologie uniquement ; validate() et les invariants NT-S restent exécutés.
        frappe.flags.nt_s_session_close = True
        if sess.is_open:
            from admission.api.sessions import set_lifecycle
            set_lifecycle(session, "Closed")
        for r in rows:
            target = SESSION_CLOSE_MAP[r.status]
            applicant = frappe.get_doc("Admission Applicant", r.name)
            values = {"status": target, "decided_by": frappe.session.user,
                      "decision_date": now_datetime()}
            values["motif_refus" if target == "REF" else "motif_desistement"] = motif
            applicant.update(values)
            applicant.flags.transition_action = "Session Close"
            applicant.save(ignore_permissions=True)
            _reject_pending_payments(r.name)  # F3 : clôture = plus rien d'encaissable
            changed.append((applicant, target))
            done[target] += 1
    except Exception:
        frappe.db.rollback()
        log_event("close_session", "rolled_back", ref=session, level="error")
        return _error(
            "SESSION_CLOSE_FAILED",
            "Clôture annulée : aucune session ni aucun dossier n'a été modifié.",
            500,
        )
    finally:
        frappe.flags.nt_s_session_close = False

    for applicant, target in changed:
        if target == "REF":
            send_decision_notification(applicant, "refusé", motif=motif)
        else:
            send_withdrawal_notification(applicant, motif)
    log_event("close_session", "success", session=session,
              refused=done["REF"], withdrawn=done["DES"], failed=0)
    return _ok({"session": session, "is_open": False, "dry_run": False,
                "refuses": done["REF"], "desistes": done["DES"], "echecs": 0,
                "bascules": preview, "total": len(rows)})
