"""Queue payouts after collection: send directly, auto-move float only on shortfall.

Payouts go straight to the destination — B2C to a phone, B2B to a paybill or
till — without a mandatory float transfer. Safaricom collections land in the
utility bucket; B2C debits utility directly and B2B debits working (MMF). If a
payout comes back with insufficient balance, the matching internal float move
is queued once and the payout retries automatically when it completes.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from django.db import transaction

from integrations.callbacks import expire_stale_queues
from integrations.daraja import callback_urls
from integrations.daraja_client import DarajaClient, DarajaError, kenya_msisdn
from integrations.models import DarajaConfig, DarajaOperation
from paybill.models import CollectionMonitor, LedgerEntry, MoneyRequest
from paybill.services import _ack_fields, _redact, resend_money_request_payout

logger = logging.getLogger(__name__)

_RETRYABLE_STATUSES = {
    DarajaOperation.Status.FAILED,
    DarajaOperation.Status.TIMEOUT,
}


def normalize_client_phone(raw: str) -> str:
    return kenya_msisdn((raw or "").strip())


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def monitor_payout_destination(monitor: CollectionMonitor) -> str:
    raw = (monitor.auto_payout_destination or monitor.auto_payout_phone or "").strip()
    return raw


_FLOAT_MOVE_REFS = {
    "utility_to_working": "UTILITY-WORKING",
    "working_to_utility": "WORKING-UTILITY",
}


def should_move_utility_first(monitor: CollectionMonitor) -> bool:
    """
    Opt-in float move before the client payout.

    Payouts send directly: B2C to a phone debits the utility bucket (where
    collections land), and B2B to a paybill/till debits working float. When a
    payout comes back insufficient-balance, the right float move is queued and
    the payout retries — so no pre-move is required. Turn the flag on only
    when this shortcode's setup needs the payout bucket funded up front.
    """
    return bool(monitor.auto_payout_utility_first)


def float_move_for_destination(dest_type: str) -> str:
    """DarajaClient method that funds the bucket the payout debits.

    B2B paybill/till payouts draw the working (MMF) account → utility→working.
    B2C phone payouts draw the utility account → working→utility.
    """
    if dest_type == MoneyRequest.DestinationType.PHONE:
        return "working_to_utility"
    return "utility_to_working"


def resolve_monitor_for_inbound(entry: LedgerEntry) -> CollectionMonitor | None:
    """Match collection account from ledger row (C2B bill ref, STK tag, or sole paybill monitor)."""
    ref = (entry.account_ref or "").strip()
    if ref:
        qs = CollectionMonitor.objects.filter(is_active=True).select_related("paybill_account")
        hit = qs.filter(collection_code__iexact=ref).first()
        if hit:
            return hit
        hit = qs.filter(account_ref__iexact=ref).first()
        if hit:
            return hit

    if entry.paybill_account_id:
        scoped = CollectionMonitor.objects.filter(
            is_active=True,
            paybill_account_id=entry.paybill_account_id,
        )
        enabled = scoped.filter(auto_payout_enabled=True)
        if enabled.count() == 1:
            return enabled.first()
        if scoped.count() == 1:
            return scoped.first()
    return None


def auto_payout_is_enabled(monitor: CollectionMonitor) -> bool:
    if not monitor.auto_payout_enabled:
        return False
    dest = monitor_payout_destination(monitor)
    if not dest:
        return False
    dest_type = monitor.auto_payout_destination_type or MoneyRequest.DestinationType.PHONE
    if dest_type == MoneyRequest.DestinationType.PAYBILL and not (
        monitor.auto_payout_account_ref or ""
    ).strip():
        return False
    return True


def _auto_payout_ops_for_ledger(ledger_entry_id: int):
    return DarajaOperation.objects.filter(
        request_payload__auto_payout_ledger_id=ledger_entry_id,
    )


def _chain_phase(operation: DarajaOperation) -> str:
    chain = (operation.request_payload or {}).get("auto_payout_chain") or {}
    return (chain.get("phase") or "payout").strip().lower()


def _payout_already_queued(ledger_entry_id: int) -> bool:
    """True when a final payout op exists and should not be duplicated."""
    for op in _auto_payout_ops_for_ledger(ledger_entry_id):
        if _chain_phase(op) == "utility":
            continue
        if op.status in _RETRYABLE_STATUSES:
            continue
        if op.status == DarajaOperation.Status.QUEUED and not op.is_fresh_queue():
            continue
        return True
    return False


def _utility_step_pending(ledger_entry_id: int) -> bool:
    """True while utility→working is queued and not yet finished."""
    for op in _auto_payout_ops_for_ledger(ledger_entry_id):
        if _chain_phase(op) != "utility":
            continue
        if op.status == DarajaOperation.Status.SUCCESS:
            return False
        if op.status in _RETRYABLE_STATUSES:
            continue
        if op.status == DarajaOperation.Status.QUEUED and not op.is_fresh_queue():
            continue
        return True
    return False


def _utility_step_succeeded(ledger_entry_id: int) -> bool:
    for op in _auto_payout_ops_for_ledger(ledger_entry_id):
        if _chain_phase(op) == "utility" and op.status == DarajaOperation.Status.SUCCESS:
            return True
    return False


def _chain_payload(*, monitor: CollectionMonitor, entry: LedgerEntry, phase: str) -> dict:
    return {
        "phase": phase,
        "monitor_id": monitor.pk,
        "ledger_entry_id": entry.pk,
        "collection_code": monitor.collection_code,
        "destination_type": monitor.auto_payout_destination_type,
    }


def execute_auto_payout_transfer(
    monitor: CollectionMonitor,
    entry: LedgerEntry,
    *,
    skip_utility: bool = False,
) -> DarajaOperation | None:
    """Send payout for one inbound ledger row (B2B/B2C, optional float move first)."""
    if entry.direction != LedgerEntry.Direction.IN or entry.status != LedgerEntry.Status.COMPLETED:
        return None
    if entry.amount is None or entry.amount < Decimal("10"):
        return None
    if not monitor.auto_payout_enabled:
        return None
    if _payout_already_queued(entry.pk):
        return None

    expire_stale_queues()

    config = DarajaConfig.load()
    urls = callback_urls()
    result_url = urls.get("result_url") or (config.result_url or "").strip()
    timeout_url = urls.get("timeout_url") or (config.timeout_url or "").strip()
    if not result_url:
        logger.warning(
            "Auto payout skipped for ledger %s: no public result URL (set DARAJA_PUBLIC_BASE_URL)",
            entry.pk,
        )
        return None

    dest_type = monitor.auto_payout_destination_type or MoneyRequest.DestinationType.PHONE
    wants_utility = should_move_utility_first(monitor) and not skip_utility

    if wants_utility and _utility_step_succeeded(entry.pk):
        wants_utility = False
    elif wants_utility:
        if _utility_step_pending(entry.pk):
            return None
        if not config.b2b_ready:
            logger.warning(
                "Auto payout ledger %s: float move needs B2B on Daraja setup — sending directly.",
                entry.pk,
            )
            wants_utility = False
        else:
            client = DarajaClient(config)
            method = float_move_for_destination(dest_type)
            try:
                body, payload, shortcode = getattr(client, method)(
                    amount=entry.amount,
                    result_url=result_url,
                    timeout_url=timeout_url,
                )
            except DarajaError as exc:
                logger.warning(
                    "Float move failed for ledger %s (%s); sending payout directly.",
                    entry.pk,
                    exc,
                )
                wants_utility = False
            else:
                meta = {
                    "auto_payout_ledger_id": entry.pk,
                    "auto_payout_chain": _chain_payload(monitor=monitor, entry=entry, phase="utility"),
                    "float_move": method,
                }
                with transaction.atomic():
                    return DarajaOperation.objects.create(
                        kind=DarajaOperation.Kind.B2B,
                        destination=shortcode,
                        amount=entry.amount,
                        account_ref=_FLOAT_MOVE_REFS[method],
                        request_payload={**_redact(payload), **meta},
                        summary=body.get("ResponseDescription") or "Float move (auto payout step 1).",
                        collection_monitor=monitor,
                        **_ack_fields(body),
                    )

    if wants_utility:
        return None

    raw_dest = monitor_payout_destination(monitor)
    client = DarajaClient(config)

    try:
        if dest_type == MoneyRequest.DestinationType.PHONE:
            if not config.b2c_ready:
                logger.warning("Auto payout skipped for ledger %s: B2C not ready", entry.pk)
                return None
            phone = normalize_client_phone(raw_dest)
            body, payload, dest = client.b2c_send(
                phone=phone,
                amount=entry.amount,
                result_url=result_url,
                timeout_url=timeout_url,
            )
            kind = DarajaOperation.Kind.B2C
            account_ref = monitor.collection_code
        else:
            if not config.b2b_ready:
                logger.warning("Auto payout skipped for ledger %s: B2B not ready", entry.pk)
                return None
            to_till = dest_type == MoneyRequest.DestinationType.TILL
            body, payload, dest = client.b2b_send(
                destination=_digits(raw_dest),
                amount=entry.amount,
                to_till=to_till,
                account_ref=(monitor.auto_payout_account_ref or "").strip(),
                result_url=result_url,
                timeout_url=timeout_url,
            )
            kind = DarajaOperation.Kind.B2B
            account_ref = (monitor.auto_payout_account_ref or monitor.collection_code or "")[:64]
    except DarajaError as exc:
        logger.warning("Auto payout failed for ledger %s: %s", entry.pk, exc)
        return None

    meta = {
        "auto_payout_ledger_id": entry.pk,
        "auto_payout_chain": _chain_payload(monitor=monitor, entry=entry, phase="payout"),
        "auto_payout_source": "monitor",
    }
    with transaction.atomic():
        return DarajaOperation.objects.create(
            kind=kind,
            destination=dest,
            amount=entry.amount,
            account_ref=account_ref,
            request_payload={**_redact(payload), **meta},
            summary=body.get("ResponseDescription") or "Client auto payout queued.",
            collection_monitor=monitor,
            **_ack_fields(body),
        )


def continue_auto_payout_chain(operation: DarajaOperation) -> None:
    """After a float move succeeds, run the configured paybill/till/phone payout."""
    chain = (operation.request_payload or {}).get("auto_payout_chain") or {}
    if chain.get("phase") != "utility":
        return
    if operation.status != DarajaOperation.Status.SUCCESS:
        return
    monitor_id = chain.get("monitor_id")
    ledger_id = chain.get("ledger_entry_id")
    if not monitor_id or not ledger_id:
        return
    monitor = CollectionMonitor.objects.filter(pk=monitor_id, is_active=True).first()
    entry = LedgerEntry.objects.filter(pk=ledger_id).first()
    if not monitor or not entry:
        return
    execute_auto_payout_transfer(monitor, entry, skip_utility=True)


def _float_move_step_exists(ledger_entry_id: int) -> bool:
    return any(
        _chain_phase(op) == "utility"
        for op in _auto_payout_ops_for_ledger(ledger_entry_id)
    )


def _insufficient_balance(operation: DarajaOperation) -> bool:
    code = str(operation.result_code or "").strip()
    desc = f"{operation.result_desc or ''} {operation.summary or ''}".lower()
    return code in {"1"} or "insufficient" in desc or "not enough" in desc


def schedule_auto_payout_float_retry(operation: DarajaOperation) -> DarajaOperation | None:
    """Auto-move float once when a payout fails on insufficient balance.

    The payout went straight to Safaricom and came back short: B2B draws the
    working bucket, B2C draws utility. Queue the matching internal transfer
    (phase "utility") so continue_auto_payout_chain reruns the payout when it
    lands. Runs at most once per collection — a second shortfall stays failed.
    """
    chain = (operation.request_payload or {}).get("auto_payout_chain") or {}
    if chain.get("phase") != "payout":
        return None
    if operation.status != DarajaOperation.Status.FAILED:
        return None
    if not _insufficient_balance(operation):
        return None
    ledger_id = chain.get("ledger_entry_id")
    monitor_id = chain.get("monitor_id")
    if not ledger_id or not monitor_id or _float_move_step_exists(ledger_id):
        return None

    entry = LedgerEntry.objects.filter(pk=ledger_id).first()
    monitor = CollectionMonitor.objects.filter(pk=monitor_id, is_active=True).first()
    if not monitor or not entry:
        return None

    config = DarajaConfig.load()
    if not config.b2b_ready:
        logger.warning(
            "Auto payout retry for ledger %s: float move needs B2B on Daraja setup.",
            entry.pk,
        )
        return None
    urls = callback_urls()
    result_url = urls.get("result_url") or (config.result_url or "").strip()
    timeout_url = urls.get("timeout_url") or (config.timeout_url or "").strip()
    if not result_url:
        return None

    dest_type = chain.get("destination_type") or MoneyRequest.DestinationType.PHONE
    method = float_move_for_destination(dest_type)
    amount = operation.amount or entry.amount
    client = DarajaClient(config)
    try:
        body, payload, shortcode = getattr(client, method)(
            amount=amount,
            result_url=result_url,
            timeout_url=timeout_url,
        )
    except DarajaError as exc:
        logger.warning("Float retry move failed for ledger %s: %s", entry.pk, exc)
        return None

    meta = {
        "auto_payout_ledger_id": entry.pk,
        "auto_payout_chain": _chain_payload(monitor=monitor, entry=entry, phase="utility"),
        "float_move": method,
        "auto_retry_after": operation.pk,
    }
    with transaction.atomic():
        return DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            destination=shortcode,
            amount=amount,
            account_ref=_FLOAT_MOVE_REFS[method],
            request_payload={**_redact(payload), **meta},
            summary=body.get("ResponseDescription") or "Float move queued to retry payout.",
            collection_monitor=monitor,
            **_ack_fields(body),
        )


def _money_request_float_exists(money_request_id: int) -> bool:
    return DarajaOperation.objects.filter(
        request_payload__float_for_money_request=money_request_id,
    ).exists()


def schedule_money_request_float_retry(operation: DarajaOperation) -> DarajaOperation | None:
    """Insufficient-balance recovery for approved money-request payouts."""
    payload = operation.request_payload or {}
    mr_id = payload.get("money_request_id")
    if not mr_id or payload.get("auto_payout_chain"):
        return None
    if operation.status != DarajaOperation.Status.FAILED:
        return None
    if not _insufficient_balance(operation) or _money_request_float_exists(mr_id):
        return None

    money_request = MoneyRequest.objects.filter(pk=mr_id).first()
    if money_request is None:
        return None
    config = DarajaConfig.load()
    if not config.b2b_ready:
        logger.warning("Money request %s float retry: B2B not ready.", mr_id)
        return None
    urls = callback_urls()
    result_url = urls.get("result_url") or (config.result_url or "").strip()
    timeout_url = urls.get("timeout_url") or (config.timeout_url or "").strip()
    if not result_url:
        return None

    method = float_move_for_destination(money_request.destination_type)
    client = DarajaClient(config)
    try:
        body, move_payload, shortcode = getattr(client, method)(
            amount=money_request.amount,
            result_url=result_url,
            timeout_url=timeout_url,
        )
    except DarajaError as exc:
        logger.warning("Money request %s float move failed: %s", mr_id, exc)
        return None

    meta = {
        "float_for_money_request": money_request.pk,
        "destination_type": money_request.destination_type,
        "auto_retry_after": operation.pk,
    }
    with transaction.atomic():
        return DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            destination=shortcode,
            amount=money_request.amount,
            account_ref=_FLOAT_MOVE_REFS[method],
            request_payload={**_redact(move_payload), **meta},
            summary=body.get("ResponseDescription") or "Float move queued to retry payout.",
            **_ack_fields(body),
        )


def continue_money_request_float_retry(operation: DarajaOperation) -> None:
    """After a money-request float move succeeds, re-send the payout."""
    mr_id = (operation.request_payload or {}).get("float_for_money_request")
    if not mr_id or operation.status != DarajaOperation.Status.SUCCESS:
        return
    money_request = MoneyRequest.objects.filter(pk=mr_id).first()
    if money_request is None or money_request.status != MoneyRequest.Status.FAILED:
        return
    try:
        resend_money_request_payout(money_request)
    except (ValueError, DarajaError) as exc:
        logger.warning("Money request %s resend failed: %s", mr_id, exc)


def maybe_auto_payout_inbound(
    monitor: CollectionMonitor,
    entry: LedgerEntry,
) -> DarajaOperation | None:
    return execute_auto_payout_transfer(monitor, entry)


def schedule_auto_payout_inbound(
    monitor: CollectionMonitor | None,
    entry: LedgerEntry,
) -> None:
    if entry.direction != LedgerEntry.Direction.IN:
        return
    if entry.status != LedgerEntry.Status.COMPLETED:
        return
    monitor_id = monitor.pk if monitor is not None else None
    entry_id = entry.pk

    def _run() -> None:
        fresh_entry = LedgerEntry.objects.filter(pk=entry_id).first()
        if not fresh_entry:
            return
        fresh_monitor = None
        if monitor_id:
            fresh_monitor = CollectionMonitor.objects.filter(pk=monitor_id, is_active=True).first()
        if fresh_monitor is None:
            fresh_monitor = resolve_monitor_for_inbound(fresh_entry)
        if fresh_monitor is None or not auto_payout_is_enabled(fresh_monitor):
            return
        maybe_auto_payout_inbound(fresh_monitor, fresh_entry)

    transaction.on_commit(_run)
