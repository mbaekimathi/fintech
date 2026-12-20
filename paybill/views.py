import logging
from datetime import datetime, time as dt_time, timedelta
from decimal import Decimal

from django.contrib import messages
from django.db.models import Q, Sum
from django.utils import timezone
from django.http import JsonResponse
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.generic import ListView, UpdateView

from accounts.mixins import RoleRequiredMixin
from accounts.models import User
from accounts.utils import write_audit
from core.notifications import (
    mark_money_request_notifications_read,
    notify_money_request_result,
    notify_money_request_submitted,
    reprompt_money_request,
)
from integrations.callbacks import expire_stale_queues
from integrations.daraja_client import DarajaError
from integrations.models import DarajaConfig, DarajaOperation
from integrations.c2b import (
    c2b_callback_urls,
    c2b_public_ready,
    c2b_shortcodes_to_register,
    register_c2b_urls,
    simulate_c2b_payment,
)
from paybill.automation import (
    collection_integration_copy,
    collection_stk_api_url,
    ensure_paybill_account,
    hub_company_snapshot,
    monitor_ledger_queryset,
    monitor_ledger_totals,
    request_monitor_balance,
    serialize_collection_monitor,
    serialize_collection_monitor_summary,
)
from paybill.c2b_forms import C2bSimulateForm
from paybill.forms import (
    CollectionMonitorForm,
    CollectionMonitorManualTransferForm,
    CollectionMonitorPayoutForm,
    SupplierForm,
    SupplierPaymentForm,
)
from paybill.manual_transfer import execute_manual_monitor_transfer
from paybill.collection_stk import initiate_monitor_stk_collection
from paybill.models import (
    CollectionMonitor,
    CollectionMonitorCredential,
    LedgerEntry,
    MoneyRequest,
    PaybillAccount,
    Supplier,
)
from paybill.services import (
    approve_and_transfer,
    flash_money_request_transfer_result,
    money_request_by_ledger_reference,
    redirect_after_transfer,
    reject_money_request,
)

logger = logging.getLogger(__name__)

PENDING_REVIEW_ROLES = (
    User.Role.ADMIN,
    User.Role.MANAGER,
    User.Role.ACCOUNTS,
    User.Role.IT_SUPPORT,
)


def _safe_next(request, fallback: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


def _hub_paybill_account():
    config = DarajaConfig.load()
    if config.paybill_account_id:
        return config.paybill_account
    return PaybillAccount.objects.filter(is_active=True).order_by("id").first()


def _annotate_ledger_entry(entry: LedgerEntry, lookup: dict[str, MoneyRequest]) -> LedgerEntry:
    """Attach initiator / category / reason for template display."""
    money_request = entry.money_request
    if money_request is None:
        money_request = lookup.get(entry.reference) or lookup.get(entry.mpesa_reference or "")
        if money_request is None and entry.reference.startswith("MR-"):
            money_request = lookup.get(entry.reference.rsplit("-OP-", 1)[0])
    meta = (entry.raw_payload or {}).get("_money_request") or {}
    if money_request is not None:
        requester = money_request.requester
        entry.initiator_name = requester.get_full_name() or requester.staff_code
        entry.initiator_code = requester.staff_code
        entry.expense_category = money_request.get_category_display()
        entry.expense_reason = money_request.reason
        entry.destination_label = money_request.get_destination_type_display()
        entry.destination_value = money_request.destination
        entry.destination_account_ref = money_request.account_ref or ""
        entry.source_paybill_number = money_request.source_paybill.paybill_number
    elif entry.expense_category or meta:
        entry.initiator_name = entry.payer_name or meta.get("initiator") or ""
        entry.initiator_code = meta.get("initiator_code") or ""
        entry.expense_category = entry.expense_category or meta.get("category_label") or ""
        entry.expense_reason = entry.expense_reason or meta.get("reason") or ""
        entry.destination_label = ""
        entry.destination_value = entry.payer_phone or meta.get("destination") or ""
        entry.destination_account_ref = entry.account_ref or meta.get("account_ref") or ""
        entry.source_paybill_number = entry.paybill_account.paybill_number
    else:
        entry.initiator_name = entry.payer_name or ""
        entry.initiator_code = ""
        entry.expense_category = ""
        entry.expense_reason = ""
        entry.destination_label = ""
        entry.destination_value = entry.payer_phone or ""
        entry.destination_account_ref = entry.account_ref or ""
        entry.source_paybill_number = entry.paybill_account.paybill_number
    entry.failure_reason = _payout_failure_reason(entry, money_request)
    return entry


def _payout_failure_reason(entry: LedgerEntry, money_request) -> str:
    """Safaricom's result description for a failed payout, for the detail dialog."""
    if entry.status != LedgerEntry.Status.FAILED:
        return ""
    operation = getattr(money_request, "daraja_operation", None) if money_request else None
    if operation is not None:
        detail = (operation.result_desc or operation.summary or "").strip()
        if detail:
            return detail
    meta = (entry.raw_payload or {}).get("_payout_error") or ""
    return str(meta).strip()


def _serialize_ledger_entry_api(entry: LedgerEntry) -> dict:
    if entry.direction == LedgerEntry.Direction.IN:
        party = entry.payer_phone or entry.payer_name or "—"
    elif getattr(entry, "initiator_name", ""):
        party = entry.initiator_name
    else:
        party = getattr(entry, "destination_value", "") or "—"
    amount_fmt = f"{entry.amount:.2f}"
    if entry.direction == LedgerEntry.Direction.IN:
        amount_html = f'+ {entry.currency} {amount_fmt}'
        amount_class = "automation-ledger-in"
    else:
        amount_html = f'− {entry.currency} {amount_fmt}'
        amount_class = "automation-ledger-out"
    mpesa_ref = entry.mpesa_reference or ""
    ref_fallback = entry.reference[:18] + ("…" if len(entry.reference) > 18 else "")
    narrative = entry.narrative or getattr(entry, "expense_reason", "") or "—"
    return {
        "when": timezone.localtime(entry.posted_at).strftime("%d %b %Y %H:%M"),
        "direction": entry.direction,
        "direction_label": "In" if entry.direction == LedgerEntry.Direction.IN else "Out",
        "mpesa_reference": mpesa_ref,
        "reference": entry.reference,
        "party": party,
        "account_ref": entry.account_ref or "—",
        "amount": amount_fmt,
        "currency": entry.currency,
        "amount_class": amount_class,
        "status": entry.status,
        "status_label": entry.get_status_display(),
        "narrative": narrative,
        "failure_reason": getattr(entry, "failure_reason", ""),
    }


def _serialize_daraja_operation_poll(op: DarajaOperation) -> dict:
    complete = op.status != DarajaOperation.Status.QUEUED
    return {
        "id": op.pk,
        "kind": op.kind,
        "kind_label": op.get_kind_display(),
        "destination": op.destination or "",
        "amount": str(op.amount) if op.amount is not None else "",
        "status": op.status,
        "status_label": op.get_status_display(),
        "summary": op.summary or op.result_desc or "Waiting for Safaricom…",
        "result_desc": op.result_desc or "",
        "mpesa_reference": op.mpesa_reference or "",
        "complete": complete,
        "success": op.status == DarajaOperation.Status.SUCCESS,
    }


def transactions_ledger_queryset(user):
    qs = LedgerEntry.objects.select_related(
        "paybill_account",
        "connected_system",
        "money_request",
        "money_request__requester",
        "money_request__source_paybill",
        "money_request__daraja_operation",
    )
    if user.effective_role == User.Role.CLIENT:
        qs = qs.filter(account_ref=user.staff_code)
    return qs


def transactions_context(request, entries) -> dict:
    """Shared context for the pending-requests + ledger-entries panels."""
    totals = transactions_ledger_queryset(request.user).filter(
        status=LedgerEntry.Status.COMPLETED
    ).aggregate(volume=Sum("amount"))
    lookup = money_request_by_ledger_reference(entries)
    for entry in entries:
        _annotate_ledger_entry(entry, lookup)
    user = request.user
    can_review = user.can_review_requests()
    context = {
        "volume": totals["volume"] or 0,
        "can_review_requests": can_review,
        "can_reprompt_pending": not can_review and user.can_submit_requests(),
    }
    if can_review:
        context["pending_requests"] = (
            MoneyRequest.objects.filter(status=MoneyRequest.Status.PENDING)
            .select_related("requester", "source_paybill")
        )
        context["show_pending_requests"] = True
    elif user.effective_role == User.Role.EMPLOYEE:
        context["pending_requests"] = (
            MoneyRequest.objects.filter(
                status=MoneyRequest.Status.PENDING,
                requester=user,
            ).select_related("requester", "source_paybill")
        )
        context["show_pending_requests"] = True
    else:
        context["pending_requests"] = MoneyRequest.objects.none()
        context["show_pending_requests"] = False
    return context


def transactions_live_on_dashboard(user) -> bool:
    """Transactions panels are merged into the dashboard for these users.

    Role-preview (switched) sessions keep the standalone page so the preview
    shows the target role's workspace without leaking the review queue.
    """
    if getattr(user, "is_role_switched", False):
        return False
    return user.can_view_hub_balance() or not user.can_submit_requests()


def transactions_landing_url(request) -> str:
    if transactions_live_on_dashboard(request.user):
        return reverse("core:dashboard")
    return reverse("paybill:transactions")


class TransactionListView(RoleRequiredMixin, ListView):
    template_name = "paybill/transactions.html"
    context_object_name = "entries"
    paginate_by = 30
    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.EMPLOYEE,
        User.Role.CLIENT,
        User.Role.IT_SUPPORT,
    )

    def get(self, request, *args, **kwargs):
        if transactions_live_on_dashboard(request.user):
            return redirect("core:dashboard")
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        return transactions_ledger_queryset(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(transactions_context(self.request, context["entries"]))
        return context


class MoneyRequestReviewView(RoleRequiredMixin, View):
    required_activity = "review_requests"

    def post(self, request, pk, *args, **kwargs):
        money_request = get_object_or_404(MoneyRequest, pk=pk)
        intent = (request.POST.get("intent") or "").strip().lower()
        next_url = _safe_next(request, transactions_landing_url(request))

        if money_request.status != MoneyRequest.Status.PENDING:
            messages.error(request, "That request is no longer pending.")
            return redirect_after_transfer(request, next_url)

        if intent == "reject":
            reject_money_request(request, money_request)
            mark_money_request_notifications_read(money_request)
            notify_money_request_result(money_request, actor=request.user)
            messages.success(request, "Money request rejected.")
            return redirect_after_transfer(request, next_url)

        if intent != "approve":
            messages.error(request, "Choose approve or reject.")
            return redirect_after_transfer(request, next_url)

        from core.approval import approval_ok

        if not approval_ok(request, money_request=money_request, next_url=next_url):
            return redirect_after_transfer(request, next_url)

        try:
            money_request, operation = approve_and_transfer(request, money_request)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect_after_transfer(request, next_url)
        except DarajaError as exc:
            messages.error(request, str(exc))
            return redirect_after_transfer(request, next_url)

        mark_money_request_notifications_read(money_request)
        if money_request.status in {
            MoneyRequest.Status.PAID,
            MoneyRequest.Status.APPROVED,
            MoneyRequest.Status.FAILED,
        }:
            notify_money_request_result(money_request, actor=request.user)

        flash_money_request_transfer_result(request, money_request, operation)
        return redirect_after_transfer(request, next_url)


class MoneyRequestRepromptView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.EMPLOYEE,)

    def post(self, request, pk, *args, **kwargs):
        if not request.user.can_submit_requests():
            messages.error(request, "You are not allowed to reprompt money requests.")
            return redirect("paybill:transactions")

        money_request = get_object_or_404(
            MoneyRequest,
            pk=pk,
            requester=request.user,
        )
        if money_request.status != MoneyRequest.Status.PENDING:
            messages.error(request, "That request is no longer pending.")
            return redirect("paybill:transactions")

        count = reprompt_money_request(money_request)
        write_audit(
            request,
            "money_request.reprompt",
            object_type="money_request",
            object_id=money_request.pk,
            detail={
                "amount": str(money_request.amount),
                "destination": money_request.destination,
                "reviewers_notified": count,
            },
        )
        if count:
            messages.success(
                request,
                f"Approvers notified again for KES {money_request.amount:,.2f}.",
            )
        else:
            messages.warning(request, "No approvers were available to notify.")
        return redirect("paybill:transactions")


class CashBookReportView(RoleRequiredMixin, View):
    """Daily paybill cash book — completed postings with running balance."""

    template_name = "paybill/cash_book.html"
    required_activity = "manage_ledger"

    @staticmethod
    def _parse_date(raw: str):
        try:
            return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    @staticmethod
    def _net(qs) -> Decimal:
        totals = qs.aggregate(
            inbound=Sum("amount", filter=Q(direction=LedgerEntry.Direction.IN)),
            outbound=Sum("amount", filter=Q(direction=LedgerEntry.Direction.OUT)),
        )
        return (totals["inbound"] or Decimal("0")) - (totals["outbound"] or Decimal("0"))

    def _day_url(self, day, account) -> str:
        url = f"{reverse('paybill:cash-book')}?date={day.isoformat()}"
        if account is not None:
            url += f"&paybill={account.pk}"
        return url

    def get(self, request, *args, **kwargs):
        today = timezone.localdate()
        report_date = self._parse_date(request.GET.get("date")) or today
        if report_date > today:
            report_date = today

        account = None
        raw_account = (request.GET.get("paybill") or "").strip()
        if raw_account.isdigit():
            account = PaybillAccount.objects.filter(pk=int(raw_account)).first()

        completed = LedgerEntry.objects.filter(status=LedgerEntry.Status.COMPLETED)
        if account is not None:
            completed = completed.filter(paybill_account=account)

        day_start = timezone.make_aware(datetime.combine(report_date, dt_time.min))
        day_end = day_start + timedelta(days=1)

        opening_balance = self._net(completed.filter(posted_at__lt=day_start))
        entries = list(
            completed.filter(posted_at__gte=day_start, posted_at__lt=day_end)
            .select_related(
                "paybill_account",
                "money_request",
                "money_request__requester",
                "money_request__source_paybill",
            )
            .order_by("posted_at", "pk")
        )
        lookup = money_request_by_ledger_reference(entries)
        total_in = Decimal("0")
        total_out = Decimal("0")
        balance = opening_balance
        for entry in entries:
            _annotate_ledger_entry(entry, lookup)
            if entry.direction == LedgerEntry.Direction.IN:
                total_in += entry.amount
                balance += entry.amount
            else:
                total_out += entry.amount
                balance -= entry.amount
            entry.running_balance = balance

        next_date = report_date + timedelta(days=1)
        account_url = reverse("paybill:cash-book")
        if account is not None:
            account_url += f"?paybill={account.pk}"
        context = {
            "report_date": report_date,
            "today": today,
            "is_today": report_date == today,
            "prev_url": self._day_url(report_date - timedelta(days=1), account),
            "next_url": self._day_url(next_date, account) if next_date <= today else "",
            "today_url": account_url,
            "entries": entries,
            "opening_balance": opening_balance,
            "closing_balance": balance,
            "total_in": total_in,
            "total_out": total_out,
            "paybill_accounts": PaybillAccount.objects.all(),
            "selected_paybill": account,
        }
        return render(request, self.template_name, context)


class CollectionAutomationMixin:
    required_activity = "manage_ledger"

    def _monitors(self):
        return CollectionMonitor.objects.filter(is_active=True).select_related("paybill_account")

    def _wants_json(self, request) -> bool:
        return (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in (request.headers.get("Accept") or "")
        )

    def _pop_api_key_session(self, request):
        new_api_key = request.session.pop("new_collection_api_key", "")
        new_api_monitor_id = request.session.pop("new_collection_api_monitor_id", None)
        new_api_monitor_label = ""
        new_api_integration_copy = ""
        if new_api_key and new_api_monitor_id:
            key_monitor = CollectionMonitor.objects.filter(pk=new_api_monitor_id).first()
            if key_monitor:
                new_api_monitor_label = key_monitor.label
                new_api_integration_copy = collection_integration_copy(
                    key_monitor,
                    stk_url=collection_stk_api_url(request),
                    api_key=new_api_key,
                )
        return {
            "new_collection_api_key": new_api_key,
            "new_collection_api_monitor_id": new_api_monitor_id,
            "new_api_monitor_label": new_api_monitor_label,
            "new_api_integration_copy": new_api_integration_copy,
        }

    def _api_key_display_context(self, request, monitor: CollectionMonitor, raw_key: str) -> dict:
        return {
            "new_collection_api_key": raw_key,
            "new_collection_api_monitor_id": monitor.pk,
            "new_api_monitor_label": monitor.label,
            "new_api_integration_copy": collection_integration_copy(
                monitor,
                stk_url=collection_stk_api_url(request),
                api_key=raw_key,
            ),
        }

    def _stash_api_key_session(self, request, monitor: CollectionMonitor, raw_key: str) -> None:
        request.session["new_collection_api_key"] = raw_key
        request.session["new_collection_api_monitor_id"] = monitor.pk
        request.session.modified = True
        try:
            request.session.save()
        except Exception:
            logger.exception("Could not persist session for new collection API key")

    def _hub_c2b_context(self, request, *, config: DarajaConfig):
        c2b_ready, c2b_detail = c2b_public_ready(request)
        c2b_urls = c2b_callback_urls(request)
        return {
            "c2b_ready": c2b_ready,
            "c2b_detail": c2b_detail,
            "c2b_validation_url": c2b_urls.get("validation_url", ""),
            "c2b_confirmation_url": c2b_urls.get("confirmation_url", ""),
            "c2b_shortcodes": c2b_shortcodes_to_register(),
            "c2b_registration_log": config.c2b_registration_log,
            "c2b_sandbox": str(config.environment) == DarajaConfig.Environment.SANDBOX,
        }

    def _hub_list_context(self, request, *, form=None):
        config = DarajaConfig.load()
        monitors = list(self._monitors())
        accounts = [serialize_collection_monitor_summary(row, config=config) for row in monitors]
        total_collected = sum(Decimal(a["collected_total"]) for a in accounts)
        ctx = {
            "form": form or CollectionMonitorForm(),
            "simulate_form": C2bSimulateForm(),
            "company": hub_company_snapshot(config=config),
            "accounts": accounts,
            "accounts_count": len(accounts),
            "stk_ready_count": sum(1 for a in accounts if a.get("stk_ready")),
            "total_collected": total_collected,
            "balance_ready": config.balance_ready,
            **self._hub_c2b_context(request, config=config),
        }
        return ctx


class AutomationsView(CollectionAutomationMixin, RoleRequiredMixin, View):
    """Hub: company Daraja snapshot and list of collection accounts."""

    template_name = "paybill/automations.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, self._hub_list_context(request))

    def post(self, request, *args, **kwargs):
        intent = (request.POST.get("intent") or "").strip().lower()
        wants_json = self._wants_json(request)

        if intent == "create":
            form = CollectionMonitorForm(request.POST)
            if not form.is_valid():
                if wants_json:
                    return JsonResponse(
                        {"ok": False, "errors": form.errors.get_json_data()},
                        status=400,
                    )
                messages.error(request, "Fix the highlighted fields and try again.")
                ctx = self._hub_list_context(request, form=form)
                ctx["register_open"] = True
                return render(request, self.template_name, ctx)

            monitor = form.save(commit=False)
            monitor.created_by = request.user
            if monitor.account_type in (
                CollectionMonitor.AccountType.PAYBILL,
                CollectionMonitor.AccountType.TILL,
            ):
                monitor.paybill_account = ensure_paybill_account(
                    label=monitor.label,
                    paybill_number=monitor.identifier,
                )
            monitor.save()
            monitor.ensure_ledger_paybill_account()
            _cred, raw_key = CollectionMonitorCredential.issue(monitor)
            self._stash_api_key_session(request, monitor, raw_key)
            write_audit(
                request,
                "automation.monitor.created",
                object_type="collection_monitor",
                object_id=monitor.pk,
                detail={
                    "type": monitor.account_type,
                    "identifier": monitor.identifier,
                    "collection_code": monitor.collection_code,
                },
            )
            if wants_json:
                config = DarajaConfig.load()
                return JsonResponse(
                    {
                        "ok": True,
                        "account": serialize_collection_monitor(monitor, config=config, request=request),
                    }
                )
            messages.success(
                request,
                f"Added {monitor.label}. Copy the new API key on the account page.",
            )
            return redirect("paybill:automation-account", pk=monitor.pk)

        if intent == "register-c2b":
            try:
                lines = register_c2b_urls(request=request)
            except DarajaError as exc:
                if wants_json:
                    return JsonResponse({"ok": False, "detail": str(exc)}, status=400)
                messages.error(request, str(exc))
                return redirect("paybill:automations")
            detail = " ".join(lines)
            if wants_json:
                return JsonResponse({"ok": True, "detail": detail, "lines": lines})
            messages.success(request, f"C2B URLs registered: {detail}")
            return redirect("paybill:automations")

        if intent == "simulate-c2b":
            sim_form = C2bSimulateForm(request.POST)
            if not sim_form.is_valid():
                messages.error(request, "Fix the sandbox simulation fields.")
                return redirect("paybill:automations")
            try:
                body = simulate_c2b_payment(
                    shortcode=sim_form.cleaned_data["shortcode"],
                    amount=sim_form.cleaned_data["amount"],
                    bill_ref=sim_form.cleaned_data.get("bill_ref") or "NEXUS",
                    msisdn=sim_form.cleaned_data["msisdn"],
                    command_id=sim_form.cleaned_data["command_id"],
                )
            except DarajaError as exc:
                messages.error(request, str(exc))
                return redirect("paybill:automations")
            desc = body.get("ResponseDescription") or body.get("CustomerMessage") or "Simulated"
            messages.success(
                request,
                f"Sandbox C2B simulated. {desc} Confirmation should hit your ledger shortly.",
            )
            return redirect("paybill:automations")

        if wants_json:
            return JsonResponse({"ok": False, "detail": "Unknown action."}, status=400)
        messages.error(request, "Unknown action.")
        return redirect("paybill:automations")


class AutomationAccountView(CollectionAutomationMixin, RoleRequiredMixin, View):
    """Single collection account: STK, API keys, balance, integration."""

    template_name = "paybill/automation_account.html"

    @staticmethod
    def _local_phone_display(raw: str) -> str:
        phone = (raw or "").strip()
        if phone.startswith("254") and len(phone) == 12:
            return "0" + phone[3:]
        return phone

    def _payout_form(self, monitor: CollectionMonitor) -> CollectionMonitorPayoutForm:
        from paybill.auto_payout import monitor_payout_destination

        dest = monitor_payout_destination(monitor)
        if (
            monitor.auto_payout_destination_type == MoneyRequest.DestinationType.PHONE
            and dest.startswith("254")
            and len(dest) == 12
        ):
            dest = self._local_phone_display(dest)
        return CollectionMonitorPayoutForm(
            instance=monitor,
            initial={"auto_payout_destination": dest},
        )

    def _monitor(self, pk: int):
        return get_object_or_404(
            CollectionMonitor.objects.select_related("paybill_account"),
            pk=pk,
            is_active=True,
        )

    def _manual_transfer_form(self, monitor: CollectionMonitor, data=None):
        if data is not None:
            return CollectionMonitorManualTransferForm(data, monitor=monitor)
        return CollectionMonitorManualTransferForm(monitor=monitor)

    def _ledger_poll_payload(self, request, monitor: CollectionMonitor) -> dict:
        q = (request.GET.get("q") or "").strip()
        qs = monitor_ledger_queryset(monitor)
        if q:
            qs = qs.filter(
                Q(reference__icontains=q)
                | Q(mpesa_reference__icontains=q)
                | Q(account_ref__icontains=q)
                | Q(payer_phone__icontains=q)
                | Q(payer_name__icontains=q)
                | Q(narrative__icontains=q)
                | Q(expense_reason__icontains=q)
            )
        paginator = Paginator(qs, 30)
        ledger_page = paginator.get_page(request.GET.get("page"))
        lookup = money_request_by_ledger_reference(ledger_page.object_list)
        entries = [
            _serialize_ledger_entry_api(_annotate_ledger_entry(entry, lookup))
            for entry in ledger_page.object_list
        ]
        totals = monitor_ledger_totals(monitor)
        return {
            "ok": True,
            "entries": entries,
            "totals": {
                "inbound": str(totals["inbound"]),
                "outbound": str(totals["outbound"]),
                "net": str(totals["net"]),
            },
            "page": ledger_page.number,
            "num_pages": paginator.num_pages,
            "has_previous": ledger_page.has_previous(),
            "has_next": ledger_page.has_next(),
            "previous_page": ledger_page.previous_page_number() if ledger_page.has_previous() else None,
            "next_page": ledger_page.next_page_number() if ledger_page.has_next() else None,
            "query": q,
            "count": paginator.count,
        }

    def _render_automation_account(
        self,
        request,
        monitor: CollectionMonitor,
        *,
        api_key_context: dict | None = None,
        manual_transfer_form: CollectionMonitorManualTransferForm | None = None,
    ):
        config = DarajaConfig.load()
        pk = monitor.pk
        row = serialize_collection_monitor(monitor, config=config, request=request)
        api_ctx = api_key_context or self._pop_api_key_session(request)
        ledger_qs = monitor_ledger_queryset(monitor)
        paginator = Paginator(ledger_qs, 30)
        ledger_page = paginator.get_page(request.GET.get("page"))
        lookup = money_request_by_ledger_reference(ledger_page.object_list)
        ledger_entries = [_annotate_ledger_entry(entry, lookup) for entry in ledger_page.object_list]
        ledger_totals = monitor_ledger_totals(monitor)
        return render(
            request,
            self.template_name,
            {
                "monitor": monitor,
                "row": row,
                "balance_ready": config.balance_ready,
                "poll_url": reverse("paybill:automation-account", kwargs={"pk": pk}) + "?poll=balances",
                "post_url": reverse("paybill:automation-account", kwargs={"pk": pk}),
                "account_api_url": reverse("paybill:automation-account", kwargs={"pk": pk}),
                "hub_url": reverse("paybill:automations"),
                "ledger_entries": ledger_entries,
                "ledger_page": ledger_page,
                "ledger_totals": ledger_totals,
                "payout_form": self._payout_form(monitor),
                "manual_transfer_form": manual_transfer_form or self._manual_transfer_form(monitor),
                "b2c_ready": config.b2c_ready,
                "b2b_ready": config.b2b_ready,
                **api_ctx,
            },
        )

    def get(self, request, pk, *args, **kwargs):
        monitor = self._monitor(pk)
        config = DarajaConfig.load()
        poll = (request.GET.get("poll") or "").strip().lower()
        if poll == "balances":
            payload = {
                "ok": True,
                "balance_ready": bool(config.balance_ready),
                "accounts": [
                    serialize_collection_monitor(monitor, config=config, request=request),
                ],
            }
            return JsonResponse(payload)

        if poll == "ledger":
            return JsonResponse(self._ledger_poll_payload(request, monitor))

        if poll == "operation":
            expire_stale_queues()
            op_id = request.GET.get("operation_id")
            if not op_id:
                return JsonResponse({"ok": False, "detail": "Missing operation_id."}, status=400)
            op = DarajaOperation.objects.filter(pk=op_id, collection_monitor=monitor).first()
            if op is None:
                return JsonResponse({"ok": False, "detail": "Operation not found."}, status=404)
            return JsonResponse({"ok": True, "operation": _serialize_daraja_operation_poll(op)})

        return self._render_automation_account(request, monitor)

    def post(self, request, pk, *args, **kwargs):
        monitor = self._monitor(pk)
        intent = (request.POST.get("intent") or "").strip().lower()
        wants_json = self._wants_json(request)
        account_url = reverse("paybill:automation-account", kwargs={"pk": pk})
        config = DarajaConfig.load()

        if intent == "save-payout":
            form = CollectionMonitorPayoutForm(request.POST, instance=monitor)
            if not form.is_valid():
                messages.error(request, "Fix the client payout fields.")
                return redirect(f"{account_url}#client-payout")
            form.save()
            write_audit(
                request,
                "collection_monitor.payout_config",
                object_type="collection_monitor",
                object_id=monitor.pk,
                detail={"auto_payout_enabled": monitor.auto_payout_enabled},
            )
            if monitor.auto_payout_enabled:
                messages.success(
                    request,
                    "Client auto-send is on — inbound collections will B2C to the configured phone.",
                )
            else:
                messages.success(request, "Client auto-send is off for this account.")
            return redirect(f"{account_url}#client-payout")

        if intent == "manual-transfer":
            form = self._manual_transfer_form(monitor, data=request.POST)
            if not form.is_valid():
                if wants_json:
                    return JsonResponse(
                        {"ok": False, "errors": form.errors.get_json_data()},
                        status=400,
                    )
                messages.error(request, "Fix the manual transfer fields.")
                return self._render_automation_account(
                    request,
                    monitor,
                    manual_transfer_form=form,
                )
            try:
                operation = execute_manual_monitor_transfer(
                    monitor,
                    amount=form.cleaned_data["amount"],
                    destination=form.cleaned_data["destination"],
                    request=request,
                    created_by=request.user,
                )
            except DarajaError as exc:
                if wants_json:
                    return JsonResponse({"ok": False, "detail": str(exc)}, status=400)
                messages.error(request, str(exc))
                return self._render_automation_account(
                    request,
                    monitor,
                    manual_transfer_form=form,
                )
            write_audit(
                request,
                "collection_monitor.manual_transfer",
                object_type="daraja_operation",
                object_id=operation.pk,
                detail={
                    "monitor": monitor.collection_code,
                    "amount": str(form.cleaned_data["amount"]),
                    "destination": form.cleaned_data["destination"],
                },
            )
            if wants_json:
                return JsonResponse(
                    {
                        "ok": True,
                        "operation": _serialize_daraja_operation_poll(operation),
                    }
                )
            messages.success(
                request,
                f"B2C payout queued — KES {form.cleaned_data['amount']:,.2f}. "
                "Status updates when Safaricom responds.",
            )
            return redirect(f"{account_url}#manual-transfer")

        if intent == "issue-credential":
            _cred, raw_key = CollectionMonitorCredential.issue(monitor)
            messages.success(
                request,
                f"New API key for {monitor.collection_code}. Copy it below — shown once.",
            )
            return self._render_automation_account(
                request,
                monitor,
                api_key_context=self._api_key_display_context(request, monitor, raw_key),
            )

        if intent == "stk-collect":
            from integrations.daraja_client import kenya_msisdn

            phone_raw = (request.POST.get("phone") or "").strip()
            amount_raw = (request.POST.get("amount") or "").strip()
            if not phone_raw:
                messages.error(request, "Enter the payer's M-Pesa phone number.")
                return redirect(account_url)
            try:
                phone = kenya_msisdn(phone_raw)
            except DarajaError as exc:
                messages.error(request, str(exc))
                return redirect(account_url)
            try:
                amount = Decimal(amount_raw)
            except Exception:
                messages.error(request, "Enter a valid amount.")
                return redirect(account_url)
            if amount < 1:
                messages.error(request, "Amount must be at least KES 1.")
                return redirect(account_url)
            try:
                operation = initiate_monitor_stk_collection(
                    monitor=monitor,
                    phone=phone,
                    amount=amount,
                    request=request,
                    created_by=request.user,
                )
            except DarajaError as exc:
                messages.error(request, str(exc))
                return redirect(account_url)
            write_audit(
                request,
                "automation.stk.collect",
                object_type="daraja_operation",
                object_id=operation.pk,
                detail={
                    "monitor": monitor.collection_code,
                    "amount": str(amount),
                    "checkout": operation.checkout_request_id,
                },
            )
            messages.success(
                request,
                (
                    f"STK push sent for KES {amount:,.2f} — customer must enter M-Pesa PIN. "
                    f"After payment, collected total updates for collection ID {monitor.collection_code}."
                ),
            )
            return redirect(account_url)

        if intent == "remove":
            monitor.is_active = False
            monitor.save(update_fields=["is_active", "updated_at"])
            write_audit(
                request,
                "automation.monitor.removed",
                object_type="collection_monitor",
                object_id=monitor.pk,
            )
            if wants_json:
                return JsonResponse({"ok": True})
            messages.success(request, "Account removed from automations.")
            return redirect("paybill:automations")

        if intent == "refresh":
            config = DarajaConfig.load()
            if not config.balance_ready:
                detail = "Configure Daraja live balance (initiator + result URLs) first."
                if wants_json:
                    return JsonResponse({"ok": False, "detail": detail}, status=400)
                messages.error(request, detail)
                return redirect(account_url)
            try:
                request_monitor_balance(monitor=monitor, request=request, created_by=request.user)
            except DarajaError as exc:
                if wants_json:
                    return JsonResponse({"ok": False, "detail": str(exc)}, status=400)
                messages.error(request, str(exc))
                return redirect(account_url)
            config = DarajaConfig.load()
            payload = {
                "ok": True,
                "refreshed": 1,
                "accounts": [
                    serialize_collection_monitor(monitor, config=config, request=request),
                ],
            }
            if wants_json:
                return JsonResponse(payload)
            messages.success(request, "Live balance requested. Value updates when Safaricom responds.")
            return redirect(account_url)

        if wants_json:
            return JsonResponse({"ok": False, "detail": "Unknown action."}, status=400)
        messages.error(request, "Unknown action.")
        return redirect(account_url)


class AccountConfigurationView(CollectionAutomationMixin, RoleRequiredMixin, View):
    """Legacy URL — client payout is configured on each collection account page."""

    def get(self, request, *args, **kwargs):
        messages.info(
            request,
            "Open a collection account and use Client payout automation on that account’s page.",
        )
        return redirect("paybill:automations")

    def post(self, request, *args, **kwargs):
        return redirect("paybill:automations")


class SuppliersView(RoleRequiredMixin, View):
    """Supplier directory: register payees and raise payments against them."""

    template_name = "paybill/suppliers.html"
    required_activity = "manage_suppliers"

    def _suppliers(self):
        return Supplier.objects.filter(is_active=True).order_by("name")

    def _render(self, request, *, form=None):
        return render(
            request,
            self.template_name,
            {
                "form": form or SupplierForm(),
                "suppliers": self._suppliers(),
            },
        )

    def get(self, request, *args, **kwargs):
        return self._render(request)

    def post(self, request, *args, **kwargs):
        intent = (request.POST.get("intent") or "").strip().lower()
        suppliers_url = reverse("accounts:suppliers")

        if intent == "create":
            form = SupplierForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Fix the highlighted supplier fields and try again.")
                return self._render(request, form=form)
            supplier = form.save(commit=False)
            supplier.created_by = request.user
            supplier.save()
            write_audit(
                request,
                "supplier.create",
                object_type="supplier",
                object_id=supplier.pk,
                detail={
                    "name": supplier.name,
                    "destination_type": supplier.destination_type,
                    "destination": supplier.destination,
                },
            )
            messages.success(request, f"Registered {supplier.name}.")
            return redirect(suppliers_url)

        if intent == "pay":
            supplier = get_object_or_404(
                Supplier, pk=request.POST.get("supplier_id"), is_active=True
            )
            pay_form = SupplierPaymentForm(request.POST)
            if not pay_form.is_valid():
                messages.error(request, "Enter a valid amount for that supplier payment.")
                return redirect_after_transfer(request, suppliers_url)
            source = _hub_paybill_account()
            if not source:
                messages.error(
                    request,
                    "No paybill account is set up yet. Finish Daraja setup first.",
                )
                return redirect_after_transfer(request, suppliers_url)
            amount = pay_form.cleaned_data["amount"]
            reason = pay_form.cleaned_data["reason"] or f"Supplier payment — {supplier.name}"
            invoice_ref = pay_form.cleaned_data["invoice_ref"]
            next_url = _safe_next(request, suppliers_url)
            money_request = MoneyRequest.objects.create(
                requester=request.user,
                source_paybill=source,
                supplier=supplier,
                category=MoneyRequest.Category.SUPPLIER,
                destination_type=supplier.destination_type,
                destination=supplier.destination,
                account_ref=supplier.account_ref,
                invoice_ref=invoice_ref[:64],
                recipient_name=supplier.name,
                amount=amount,
                reason=reason[:255],
            )
            write_audit(
                request,
                "supplier.pay",
                object_type="money_request",
                object_id=money_request.pk,
                detail={
                    "supplier": supplier.name,
                    "amount": str(amount),
                    "destination_type": supplier.destination_type,
                    "destination": supplier.destination,
                    "invoice_ref": invoice_ref,
                },
            )
            from core.approval import approval_ok

            if request.user.can_review_requests() and approval_ok(
                request, money_request=money_request, next_url=next_url
            ):
                try:
                    money_request, operation = approve_and_transfer(request, money_request)
                except (ValueError, DarajaError) as exc:
                    messages.error(request, str(exc))
                    notify_money_request_submitted(money_request)
                    return redirect_after_transfer(request, next_url)
                notify_money_request_result(money_request, actor=request.user)
                flash_money_request_transfer_result(request, money_request, operation)
                return redirect_after_transfer(request, next_url)

            notify_money_request_submitted(money_request)
            if request.user.can_review_requests():
                messages.success(
                    request,
                    f"Payment of KES {amount:,.2f} to {supplier.name} is queued — approve it to send.",
                )
            else:
                messages.success(
                    request,
                    f"Payment of KES {amount:,.2f} to {supplier.name} submitted — awaiting approval.",
                )
            return redirect_after_transfer(request, next_url)

        if intent == "remove":
            supplier = get_object_or_404(
                Supplier, pk=request.POST.get("supplier_id"), is_active=True
            )
            supplier.is_active = False
            supplier.save(update_fields=["is_active", "updated_at"])
            write_audit(
                request,
                "supplier.remove",
                object_type="supplier",
                object_id=supplier.pk,
                detail={"name": supplier.name},
            )
            messages.success(request, f"Removed {supplier.name} from suppliers.")
            return redirect(suppliers_url)

        messages.error(request, "Unknown action.")
        return redirect(suppliers_url)


class SupplierDetailView(RoleRequiredMixin, ListView):
    """Supplier account: payout details plus the full payment history."""

    template_name = "paybill/supplier_detail.html"
    context_object_name = "payments"
    required_activity = "manage_suppliers"
    paginate_by = 30

    def dispatch(self, request, *args, **kwargs):
        self.supplier = get_object_or_404(Supplier, pk=kwargs["pk"], is_active=True)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return self.supplier.money_requests.select_related(
            "requester", "source_paybill", "reviewed_by"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = self.get_queryset()
        context["supplier"] = self.supplier
        context["total_paid"] = qs.filter(status=MoneyRequest.Status.PAID).aggregate(
            total=Sum("amount")
        )["total"] or 0
        context["paid_count"] = qs.filter(status=MoneyRequest.Status.PAID).count()
        context["pending_count"] = qs.filter(status=MoneyRequest.Status.PENDING).count()
        context["source_paybill"] = _hub_paybill_account()
        return context


class SupplierUpdateView(RoleRequiredMixin, UpdateView):
    template_name = "paybill/supplier_form.html"
    form_class = SupplierForm
    context_object_name = "supplier"
    required_activity = "manage_suppliers"
    success_url = reverse_lazy("accounts:suppliers")

    def get_queryset(self):
        return Supplier.objects.filter(is_active=True)

    def form_valid(self, form):
        response = super().form_valid(form)
        write_audit(
            self.request,
            "supplier.update",
            object_type="supplier",
            object_id=self.object.pk,
            detail={"name": self.object.name},
        )
        messages.success(self.request, f"Updated {self.object.name}.")
        return response
