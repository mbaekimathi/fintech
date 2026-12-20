from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, FormView, ListView, TemplateView, UpdateView

from accounts.forms import (
    EmployeeEditForm,
    EmployeeRegisterForm,
    EmployeeSalaryForm,
    LoginForm,
    ProfileApprovalPasswordForm,
    ProfileForm,
    ProfilePasswordForm,
    ProfileRevealApprovalPasswordForm,
    ProfileRevealPasswordForm,
)
from accounts.mixins import ApprovedRequiredMixin, RoleRequiredMixin
from accounts.models import EmployeeSalary, SalaryAdvance, SalaryPayment, User
from accounts.role_switch import clear_view_as_role, set_view_as_role
from accounts.role_urls import role_to_slug, set_current_role_slug, workspace_url
from accounts.utils import client_ip, write_audit

HR_ROLES = (User.Role.ADMIN, User.Role.MANAGER, User.Role.IT_SUPPORT)
ASSIGNABLE_ROLES = tuple(
    choice for choice in User.Role.choices if choice[0] != User.Role.PENDING_APPROVAL
)


def _safe_next(request, fallback: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


class LoginView(FormView):
    template_name = "accounts/login.html"
    form_class = LoginForm

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            set_current_role_slug(role_to_slug(request.user.effective_role))
            return redirect("core:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def form_valid(self, form):
        user = form.get_user()
        login(self.request, user)
        user.last_login_ip = client_ip(self.request)
        user.save(update_fields=["last_login_ip"])
        write_audit(self.request, "login.success", object_type="user", object_id=user.pk)
        set_current_role_slug(role_to_slug(user.role))
        return redirect("core:dashboard")

    def form_invalid(self, form):
        write_audit(self.request, "login.failed", detail={"errors": list(form.non_field_errors())})
        return super().form_invalid(form)


class RegisterView(FormView):
    template_name = "accounts/register.html"
    form_class = EmployeeRegisterForm

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            set_current_role_slug(role_to_slug(request.user.effective_role))
            return redirect("core:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        user = form.save()
        write_audit(
            self.request,
            "register.employee",
            object_type="user",
            object_id=user.pk,
            detail={"staff_code": user.staff_code},
        )
        self.request.session["pending_staff_code"] = user.staff_code
        return redirect("accounts:register_done")


def register_done(request):
    staff_code = request.session.pop("pending_staff_code", None)
    if not staff_code:
        return redirect("accounts:register")
    return render(request, "accounts/register_done.html", {"staff_code": staff_code})


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        write_audit(request, "logout", object_type="user", object_id=request.user.pk)
        # Drop this user's browser push bindings so the next session user on a
        # shared device does not receive the previous employee's tray alerts.
        from core.models import PushSubscription

        PushSubscription.objects.filter(user=request.user).delete()
    clear_view_as_role(request)
    logout(request)
    return redirect("accounts:login")


@login_required
@require_POST
def switch_role(request):
    if not request.user.can_switch_roles():
        messages.error(request, "Only IT Support can switch roles.")
        return HttpResponseRedirect(workspace_url("/", request.user.effective_role))

    role = (request.POST.get("role") or "").strip()
    try:
        set_view_as_role(request, role)
    except ValueError:
        messages.error(request, "Unknown role.")
        return HttpResponseRedirect(workspace_url("/", request.user.effective_role))

    write_audit(
        request,
        "session.role_switch",
        object_type="user",
        object_id=request.user.pk,
        detail={"view_as_role": role, "stored_role": request.user.role},
    )
    messages.success(request, f"Viewing as {request.user.role_label}.")
    # Build the URL from the chosen role so reverse ContextVar state cannot
    # keep the browser on the previous /as/<role>/ workspace.
    return HttpResponseRedirect(workspace_url("/", role))


@login_required
def pending_view(request):
    if not request.user.is_pending:
        set_current_role_slug(role_to_slug(request.user.effective_role))
        return redirect("core:dashboard")
    return render(request, "accounts/pending.html")


class ProfileView(ApprovedRequiredMixin, TemplateView):
    template_name = "accounts/profile.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = User.objects.get(pk=self.request.user.pk)
        profile_form = kwargs.get("profile_form") or ProfileForm(instance=user)
        password_form = kwargs.get("password_form") or ProfilePasswordForm(user=user)
        context["profile_user"] = user
        context["profile_form"] = profile_form
        context["password_form"] = password_form
        context["can_review_requests"] = user.can_review_requests()
        context["has_approval_password"] = user.has_approval_password
        context["edit_profile"] = bool(profile_form.errors)
        context["edit_password"] = bool(password_form.errors)
        context["edit_approval_password"] = False
        if user.can_review_requests():
            approval_password_form = (
                kwargs.get("approval_password_form") or ProfileApprovalPasswordForm(user=user)
            )
            context["approval_password_form"] = approval_password_form
            context["edit_approval_password"] = bool(approval_password_form.errors)
        return context

    def post(self, request, *args, **kwargs):
        user = request.user
        action = request.POST.get("action")

        if action == "profile":
            form = ProfileForm(request.POST, instance=user)
            if form.is_valid():
                form.save()
                write_audit(
                    request,
                    "profile.update",
                    object_type="user",
                    object_id=user.pk,
                )
                messages.success(request, "Profile updated.")
                return redirect("accounts:profile")
            return self.render_to_response(self.get_context_data(profile_form=form))

        if action in {"reveal_login_password", "reveal_approval_password"}:
            if action == "reveal_login_password":
                form = ProfileRevealPasswordForm(user=user, data=request.POST)
            else:
                if not user.can_review_requests():
                    return JsonResponse(
                        {"ok": False, "detail": "You do not have permission to view an approval password."},
                        status=403,
                    )
                form = ProfileRevealApprovalPasswordForm(user=user, data=request.POST)
            if request.headers.get("X-Requested-With") != "XMLHttpRequest":
                return redirect("accounts:profile")
            if form.is_valid():
                return JsonResponse({"ok": True, "password": form.cleaned_data["password"]})
            detail = " ".join(
                error for errors in form.errors.values() for error in errors
            ) or "Could not verify password."
            return JsonResponse({"ok": False, "detail": detail}, status=400)

        if action == "password":
            form = ProfilePasswordForm(user=user, data=request.POST)
            if form.is_valid():
                user.set_password(form.cleaned_data["new_password1"])
                user.save(update_fields=["password"])
                update_session_auth_hash(request, user)
                write_audit(
                    request,
                    "profile.password_change",
                    object_type="user",
                    object_id=user.pk,
                )
                messages.success(request, "Password updated.")
                return redirect("accounts:profile")
            return self.render_to_response(self.get_context_data(password_form=form))

        if action == "approval_password":
            user = User.objects.get(pk=user.pk)
            if not user.can_review_requests():
                messages.error(request, "You do not have permission to set an approval password.")
                return redirect("accounts:profile")
            form = ProfileApprovalPasswordForm(user=user, data=request.POST)
            if form.is_valid():
                user.set_approval_password(form.cleaned_data["new_approval_password1"])
                user.save(update_fields=["approval_password"])
                write_audit(
                    request,
                    "profile.approval_password_change",
                    object_type="user",
                    object_id=user.pk,
                )
                messages.success(request, "Approval password updated.")
                return redirect("accounts:profile")
            return self.render_to_response(self.get_context_data(approval_password_form=form))

        return redirect("accounts:profile")


class HRView(RoleRequiredMixin, ListView):
    template_name = "accounts/hr.html"
    context_object_name = "employees"
    required_activity = "manage_hr"
    paginate_by = 25

    def get_queryset(self):
        return User.objects.exclude(role=User.Role.CLIENT).order_by("staff_code")


class HRPendingApprovalsView(RoleRequiredMixin, ListView):
    template_name = "accounts/hr_pending.html"
    context_object_name = "people"
    required_activity = "manage_hr"
    paginate_by = 25

    def get_queryset(self):
        return (
            User.objects.filter(is_active=True)
            .filter(Q(is_approved=False) | Q(role=User.Role.PENDING_APPROVAL))
            .select_related("approved_by")
            .order_by("staff_code")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["assignable_roles"] = ASSIGNABLE_ROLES
        return context


class HREmployeeEditView(RoleRequiredMixin, UpdateView):
    template_name = "accounts/hr_employee_edit.html"
    form_class = EmployeeEditForm
    context_object_name = "employee"
    required_activity = "manage_hr"
    success_url = reverse_lazy("accounts:hr")

    def get_queryset(self):
        return User.objects.exclude(role=User.Role.CLIENT)

    def form_valid(self, form):
        response = super().form_valid(form)
        write_audit(
            self.request,
            "hr.employee.update",
            object_type="user",
            object_id=self.object.pk,
            detail={
                "staff_code": self.object.staff_code,
                "password_reset": bool(form.cleaned_data.get("new_password1")),
                "approval_password_reset": bool(form.cleaned_data.get("new_approval_password1")),
            },
        )
        messages.success(self.request, f"Updated {self.object.staff_code}.")
        return response


class HREmployeePermissionsView(RoleRequiredMixin, TemplateView):
    template_name = "accounts/hr_permissions.html"
    required_activity = "manage_hr"

    def get_queryset(self):
        return (
            User.objects.exclude(role=User.Role.CLIENT)
            .exclude(role=User.Role.PENDING_APPROVAL)
            .select_related("permissions")
            .order_by("staff_code")
        )

    def get_context_data(self, **kwargs):
        from collections import defaultdict

        from accounts.permissions import (
            ACTIVITIES,
            PERMISSION_GROUPS,
            PERMISSION_ROLE_ORDER,
            activities_by_group,
            permission_map_for_users,
        )

        context = super().get_context_data(**kwargs)
        employees = list(self.get_queryset())
        flags_by_user = permission_map_for_users(employees)
        grouped: dict[str, list] = defaultdict(list)
        for person in employees:
            flags = flags_by_user.get(person.pk, {})
            person.permission_rows = [
                {
                    "code": activity["code"],
                    "label": activity["label"],
                    "short_label": activity.get("short_label") or activity["label"],
                    "group": activity.get("group", ""),
                    "enabled": flags.get(activity["code"], False),
                    "hint": activity["hint"],
                }
                for activity in ACTIVITIES
            ]
            grouped[person.role].append(person)
        context["role_groups"] = [
            {
                "role": role,
                "label": User.Role(role).label,
                "employees": grouped[role],
            }
            for role in PERMISSION_ROLE_ORDER
            if grouped.get(role)
        ]
        context["activities"] = ACTIVITIES
        context["permission_groups"] = PERMISSION_GROUPS
        context["activities_by_group"] = activities_by_group()
        viewer = self.request.user
        context["self_permission_rows"] = [
            {
                "code": activity["code"],
                "label": activity["label"],
                "enabled": viewer.has_activity(activity["code"]),
                "hint": activity["hint"],
            }
            for activity in ACTIVITIES
        ]
        context["role_switch_active"] = viewer.is_role_switched
        context["role_switch_label"] = viewer.role_label if viewer.is_role_switched else ""
        context["self_toggle_url"] = reverse("accounts:hr-permission-toggle", args=[viewer.pk])
        from core.models import AppSettings

        app_settings = AppSettings.load()
        context["app_approval_required"] = app_settings.app_approval_required
        context["stk_pin_approval_required"] = app_settings.stk_pin_approval_required
        context["can_manage_app_settings"] = self.request.user.can_manage_app_settings()
        return context


def _active_staff_qs():
    return (
        User.objects.filter(is_active=True)
        .exclude(role__in=[User.Role.CLIENT, User.Role.PENDING_APPROVAL])
        .order_by("staff_code")
    )


class HRSalariesView(RoleRequiredMixin, ListView):
    template_name = "accounts/hr_salaries.html"
    context_object_name = "employees"
    required_activity = "manage_hr"
    paginate_by = 25

    def get_queryset(self):
        return _active_staff_qs().select_related("salary")


class HRSalaryRegisterView(RoleRequiredMixin, CreateView):
    template_name = "accounts/hr_salary_form.html"
    form_class = EmployeeSalaryForm
    required_activity = "manage_hr"
    success_url = reverse_lazy("accounts:hr-salaries")

    def dispatch(self, request, *args, **kwargs):
        self.employee = get_object_or_404(_active_staff_qs(), pk=kwargs["pk"])
        if EmployeeSalary.objects.filter(employee=self.employee).exists():
            messages.info(request, f"{self.employee.staff_code} already has a salary. Update it instead.")
            return redirect("accounts:hr-salary-update", pk=self.employee.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["employee"] = self.employee
        context["mode"] = "register"
        return context

    def form_valid(self, form):
        form.instance.employee = self.employee
        form.instance.updated_by = self.request.user
        response = super().form_valid(form)
        write_audit(
            self.request,
            "hr.salary.register",
            object_type="employee_salary",
            object_id=self.object.pk,
            detail={
                "staff_code": self.employee.staff_code,
                "basic_salary": str(self.object.basic_salary),
                "amount": str(self.object.amount),
                "kra_pin": self.object.kra_pin,
            },
        )
        messages.success(self.request, f"Registered salary for {self.employee.staff_code}.")
        return response


class HRSalaryUpdateView(RoleRequiredMixin, UpdateView):
    template_name = "accounts/hr_salary_form.html"
    form_class = EmployeeSalaryForm
    context_object_name = "salary"
    required_activity = "manage_hr"
    success_url = reverse_lazy("accounts:hr-salaries")

    def dispatch(self, request, *args, **kwargs):
        self.employee = get_object_or_404(_active_staff_qs(), pk=kwargs["pk"])
        if not EmployeeSalary.objects.filter(employee=self.employee).exists():
            messages.info(request, f"{self.employee.staff_code} has no salary yet. Register it first.")
            return redirect("accounts:hr-salary-register", pk=self.employee.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        return get_object_or_404(EmployeeSalary, employee=self.employee)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["employee"] = self.employee
        context["mode"] = "update"
        return context

    def form_valid(self, form):
        form.instance.updated_by = self.request.user
        response = super().form_valid(form)
        write_audit(
            self.request,
            "hr.salary.update",
            object_type="employee_salary",
            object_id=self.object.pk,
            detail={
                "staff_code": self.employee.staff_code,
                "basic_salary": str(self.object.basic_salary),
                "amount": str(self.object.amount),
                "kra_pin": self.object.kra_pin,
            },
        )
        messages.success(self.request, f"Updated salary for {self.employee.staff_code}.")
        return response


def _payslip_context(employee):
    return {
        "payslip_employee": employee,
        "salary": getattr(employee, "salary", None),
    }


def _advance_context(employee):
    """Ledger of advance registrations and monthly deductions for an employee."""
    advances = list(
        employee.salary_advances.prefetch_related("payments__paid_by")
    )
    ledger = []
    for adv in advances:
        detail = f"{adv.currency} {adv.monthly_deduction:,.2f} deducted monthly"
        if adv.note:
            detail += f" · {adv.note}"
        ledger.append(
            {
                "date": adv.created_at,
                "kind": "ADVANCE",
                "detail": detail,
                "currency": adv.currency,
                "amount": adv.amount,
                "credit": True,
                "balance": adv.amount,
                "by": adv.registered_by,
            }
        )
        running = adv.amount
        for payment in sorted(adv.payments.all(), key=lambda p: p.created_at):
            running -= payment.advance_deduction
            detail = "Salary payment"
            if payment.note:
                detail += f" · {payment.note}"
            if payment.reference:
                detail += f" · ref {payment.reference}"
            ledger.append(
                {
                    "date": payment.created_at,
                    "kind": "DEDUCTION",
                    "detail": detail,
                    "currency": adv.currency,
                    "amount": payment.advance_deduction,
                    "credit": False,
                    "balance": running,
                    "by": payment.paid_by,
                }
            )
    ledger.sort(key=lambda entry: entry["date"], reverse=True)

    totals = None
    if advances:
        advanced = sum(a.amount for a in advances)
        repaid = sum(a.amount - a.remaining_balance for a in advances)
        totals = {
            "currency": advances[0].currency,
            "advanced": advanced,
            "repaid": repaid,
            "outstanding": sum(
                a.remaining_balance for a in advances if a.is_active
            ),
            "repaid_pct": int((repaid / advanced) * 100) if advanced else 0,
        }
    return {
        "advance": next((a for a in advances if a.is_active), None),
        "advance_ledger": ledger,
        "advance_totals": totals,
    }


class PayslipView(ApprovedRequiredMixin, TemplateView):
    """HR roles see the employee list; everyone else sees their own payslip."""

    def get_template_names(self):
        if self.request.user.can_manage_hr():
            return ["accounts/payslip_list.html"]
        return ["accounts/payslip.html"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        if user.can_manage_hr():
            context["staff_rows"] = [
                _payslip_context(person)
                for person in _active_staff_qs().select_related("salary")
            ]
            context["my_payslip_url"] = reverse(
                "accounts:hr-payslip", args=[user.pk]
            )
        else:
            context.update(_payslip_context(user))
            context["own_payslip"] = True
            context.update(_advance_context(user))
        return context


class HRStaffPayslipView(RoleRequiredMixin, TemplateView):
    template_name = "accounts/payslip.html"
    required_activity = "manage_hr"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        employee = get_object_or_404(
            _active_staff_qs().select_related("salary"), pk=self.kwargs["pk"]
        )
        context.update(_payslip_context(employee))
        context["own_payslip"] = employee == self.request.user
        context["back_to_list"] = True
        context["payments"] = employee.salary_payments.select_related("paid_by")
        context.update(_advance_context(employee))
        advance = context["advance"]
        if advance and context["salary"]:
            context["suggested_net"] = context["salary"].amount - advance.next_deduction
        return context


class SalaryPayView(RoleRequiredMixin, View):
    required_activity = "manage_hr"

    def post(self, request, pk):
        employee = get_object_or_404(_active_staff_qs().select_related("salary"), pk=pk)
        salary = getattr(employee, "salary", None)
        if not salary:
            messages.error(request, "Register a salary package before paying.")
            return redirect("accounts:hr-payslip", pk=pk)
        try:
            amount = Decimal(request.POST.get("amount", "")).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            amount = None
        if amount is None or amount <= 0:
            messages.error(request, "Enter a valid payment amount.")
            return redirect("accounts:hr-payslip", pk=pk)
        payment = SalaryPayment(
            employee=employee,
            amount=amount,
            currency=salary.currency,
            reference_gross=salary.amount,
            reference=(request.POST.get("reference") or "").strip()[:64],
            note=(request.POST.get("note") or "").strip()[:255],
            paid_by=request.user,
        )
        if request.POST.get("deduct_advance"):
            advance = (
                employee.salary_advances.filter(is_active=True)
                .order_by("created_at")
                .first()
            )
            if advance:
                deduction = advance.next_deduction
                payment.advance = advance
                payment.advance_deduction = deduction
                advance.remaining_balance -= deduction
                if advance.remaining_balance <= 0:
                    advance.remaining_balance = Decimal("0.00")
                    advance.is_active = False
                advance.save()
        payment.save()
        write_audit(
            request,
            "hr.salary.pay",
            object_type="salary_payment",
            object_id=payment.pk,
            detail={
                "staff_code": employee.staff_code,
                "amount": str(amount),
                "advance_deduction": str(payment.advance_deduction),
                "label": payment.payment_label,
            },
        )
        messages.success(
            request,
            f"Recorded {payment.payment_label.lower()} of {payment.currency} {amount}.",
        )
        return redirect("accounts:hr-payslip", pk=pk)


class SalaryAdvanceView(RoleRequiredMixin, View):
    required_activity = "manage_hr"

    def post(self, request, pk):
        employee = get_object_or_404(_active_staff_qs().select_related("salary"), pk=pk)
        salary = getattr(employee, "salary", None)
        if not salary:
            messages.error(request, "Register a salary package before an advance.")
            return redirect("accounts:hr-payslip", pk=pk)
        if employee.salary_advances.filter(is_active=True).exists():
            messages.error(request, "An advance is already active for this employee.")
            return redirect("accounts:hr-payslip", pk=pk)

        def _decimal(key):
            try:
                return Decimal(request.POST.get(key, "")).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                return None

        amount = _decimal("advance_amount")
        monthly = _decimal("monthly_deduction")
        if not amount or amount <= 0 or not monthly or monthly <= 0:
            messages.error(request, "Enter a valid advance amount and monthly deduction.")
            return redirect("accounts:hr-payslip", pk=pk)
        advance = SalaryAdvance.objects.create(
            employee=employee,
            amount=amount,
            monthly_deduction=monthly,
            remaining_balance=amount,
            currency=salary.currency,
            note=(request.POST.get("note") or "").strip()[:255],
            registered_by=request.user,
        )
        write_audit(
            request,
            "hr.salary.advance",
            object_type="salary_advance",
            object_id=advance.pk,
            detail={
                "staff_code": employee.staff_code,
                "amount": str(amount),
                "monthly_deduction": str(monthly),
            },
        )
        messages.success(
            request,
            f"Advance of {advance.currency} {amount} registered — {advance.currency} {monthly} deducted monthly.",
        )
        return redirect("accounts:hr-payslip", pk=pk)


def _get_salary_payment(pk: int, payment_id: int):
    employee = get_object_or_404(
        _active_staff_qs().select_related("salary"), pk=pk
    )
    payment = get_object_or_404(
        employee.salary_payments.select_related("paid_by"), pk=payment_id
    )
    return employee, payment


class SalaryPaymentSlipView(RoleRequiredMixin, TemplateView):
    template_name = "accounts/salary_payment_slip.html"
    required_activity = "manage_hr"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        employee, payment = _get_salary_payment(
            self.kwargs["pk"], self.kwargs["payment_id"]
        )
        context["payslip_employee"] = employee
        context["salary"] = getattr(employee, "salary", None)
        context["payment"] = payment
        return context


class SalaryPaymentPdfView(RoleRequiredMixin, View):
    required_activity = "manage_hr"

    def get(self, request, pk, payment_id):
        employee, payment = _get_salary_payment(pk, payment_id)
        pdf = _payment_pdf_bytes(employee, getattr(employee, "salary", None), payment)
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="payslip-{employee.staff_code}-{payment.pk}.pdf"'
        )
        return response


def _payment_pdf_bytes(employee, salary, payment) -> bytes:
    from io import BytesIO

    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    teal = HexColor("#0d7377")
    teal_deep = HexColor("#0a5c5f")
    violet = HexColor("#6366f1")
    ink = HexColor("#0c1624")
    muted = HexColor("#64748b")
    line = HexColor("#dfe6ef")
    tint = HexColor("#f0f7f6")

    name = employee.get_full_name() or employee.email
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4

    band_h = 30 * mm
    c.setFillColor(teal)
    c.rect(0, height - band_h, width, band_h, fill=1, stroke=0)
    c.setFillColor(violet)
    c.rect(0, height - band_h - 1.6 * mm, width, 1.6 * mm, fill=1, stroke=0)

    c.setFillColor(HexColor("#ffffff"))
    c.setFont("Helvetica-Bold", 20)
    c.drawString(20 * mm, height - 16 * mm, "PAYSLIP")
    c.setFont("Helvetica", 10)
    c.drawRightString(width - 20 * mm, height - 16 * mm, "NEXUS Ledger")
    c.setFont("Helvetica", 9)
    c.setFillColor(HexColor("#cdeceb"))
    c.drawRightString(
        width - 20 * mm,
        height - 22 * mm,
        payment.created_at.strftime("%d %b %Y %H:%M"),
    )
    c.drawString(
        20 * mm, height - 22 * mm, payment.created_at.strftime("Period · %B %Y")
    )

    y = height - band_h - 12 * mm
    c.setFillColor(ink)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(20 * mm, y, name)
    y -= 5 * mm
    c.setFont("Helvetica", 9)
    c.setFillColor(muted)
    subtitle = employee.get_role_display()
    if employee.department:
        subtitle += f" · {employee.department}"
    c.drawString(20 * mm, y, subtitle)

    y -= 8 * mm
    c.setFillColor(tint)
    c.roundRect(20 * mm, y - 3 * mm, width - 40 * mm, 11 * mm, 2 * mm, fill=1, stroke=0)
    c.setFillColor(teal_deep)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(24 * mm, y, "AMOUNT PAID")
    c.setFont("Helvetica-Bold", 12)
    c.drawRightString(
        width - 24 * mm, y, f"{payment.currency} {payment.amount:,.2f}"
    )
    y -= 3 * mm

    def rule():
        nonlocal y
        y -= 4 * mm
        c.setStrokeColor(line)
        c.setLineWidth(0.6)
        c.line(20 * mm, y, width - 20 * mm, y)
        y -= 1 * mm

    def row(label, value, *, bold=False, accent=False, y_gap=7):
        nonlocal y
        y -= y_gap * mm
        c.setFillColor(muted)
        c.setFont("Helvetica", 9)
        c.drawString(22 * mm, y, label)
        c.setFillColor(teal_deep if accent else ink)
        c.setFont("Helvetica-Bold" if bold or accent else "Helvetica", 10)
        c.drawRightString(width - 22 * mm, y, value)

    rule()
    row("Basic salary", f"{salary.currency} {salary.basic_salary:,.2f}")
    row("Gross pay", f"{salary.currency} {salary.amount:,.2f}", bold=True)
    if payment.advance_deduction:
        row(
            "Advance deduction",
            f"-{payment.currency} {payment.advance_deduction:,.2f}",
        )
    row("Payment type", payment.payment_label)
    row("Reference", payment.reference or "—")
    if payment.note:
        row("Note", payment.note)
    row("Paid on", payment.created_at.strftime("%d %b %Y %H:%M"))
    if payment.paid_by:
        row(
            "Recorded by",
            payment.paid_by.get_full_name() or payment.paid_by.email,
        )

    rule()
    row("National ID / passport", salary.national_id or "—")
    row("KRA PIN", salary.kra_pin or "—")
    row("NSSF number", salary.nssf_number or "—")
    row("SHIF / SHA number", salary.shif_number or "—")
    payout = salary.get_payment_method_display()
    if salary.payment_method == salary.PaymentMethod.BANK and salary.bank_name:
        payout += f" · {salary.bank_name}"
        if salary.bank_branch:
            payout += f", {salary.bank_branch}"
    elif salary.payment_method == salary.PaymentMethod.MPESA and salary.mpesa_number:
        payout += f" · {salary.mpesa_number}"
    row("Payout method", payout)

    c.setFont("Helvetica", 8)
    c.setFillColor(muted)
    c.drawCentredString(
        width / 2, 15 * mm, "Generated by NEXUS Ledger · registered salary package"
    )
    c.showPage()
    c.save()
    return buf.getvalue()


@login_required
@require_POST
def approve_user(request, pk):
    return _set_user_approval(request, pk, approved=True)


@login_required
@require_POST
def set_approval(request, pk):
    raw = str(request.POST.get("is_approved", "")).strip().lower()
    if raw not in {"1", "0", "true", "false"}:
        messages.error(request, "Unknown approval status.")
        return redirect(_safe_next(request, reverse("accounts:hr-pending")))
    return _set_user_approval(request, pk, approved=raw in {"1", "true"})


def _set_user_approval(request, pk, *, approved: bool):
    fallback = reverse("accounts:hr-pending")
    next_url = _safe_next(request, fallback)
    if not (request.user.can_manage_users() or request.user.can_manage_hr()):
        messages.error(request, "You do not have permission to change approval.")
        return redirect("core:dashboard")
    person = get_object_or_404(User, pk=pk)
    if person == request.user and not approved:
        messages.error(request, "You cannot revoke approval on your own account.")
        return redirect(next_url)
    update_fields = person.apply_approval(approved, actor=request.user)
    role = request.POST.get("role")
    if approved and role and role in User.Role.values and role != User.Role.PENDING_APPROVAL:
        person.role = role
        if role == User.Role.ADMIN:
            person.is_staff = True
            update_fields = list({*update_fields, "role", "is_staff"})
        else:
            update_fields = list({*update_fields, "role"})
    person.save(update_fields=update_fields)
    if approved:
        from accounts.permissions import sync_permissions_from_role

        sync_permissions_from_role(person, reset=True)
    write_audit(
        request,
        "user.approve" if approved else "user.unapprove",
        object_type="user",
        object_id=person.pk,
        detail={"is_approved": approved, "role": person.role},
    )
    status = "approved" if approved else "pending approval"
    messages.success(request, f"{person.staff_code} is now {status}.")
    return redirect(next_url)


@login_required
@require_POST
def set_role(request, pk):
    fallback = reverse("accounts:hr-pending")
    next_url = _safe_next(request, fallback)
    if not (request.user.can_manage_users() or request.user.can_manage_hr()):
        messages.error(request, "You do not have permission to change roles.")
        return redirect("core:dashboard")
    person = get_object_or_404(User, pk=pk)
    role = request.POST.get("role")
    if role not in User.Role.values:
        messages.error(request, "Unknown role.")
        return redirect(next_url)
    if person == request.user and role != User.Role.ADMIN and request.user.role == User.Role.ADMIN:
        messages.error(request, "You cannot demote your own admin account.")
        return redirect(next_url)
    person.role = role
    update_fields = ["role"]
    if role == User.Role.ADMIN:
        person.is_staff = True
        update_fields.append("is_staff")
    person.save(update_fields=update_fields)
    from accounts.permissions import sync_permissions_from_role

    sync_permissions_from_role(person, reset=True)
    write_audit(request, "user.role_change", object_type="user", object_id=person.pk, detail={"role": role})
    messages.success(request, f"{person.staff_code} is now {person.get_role_display()}.")
    return redirect(next_url)


@login_required
@require_POST
def toggle_permission(request, pk):
    from accounts.permissions import ACTIVITY_CODES, sync_permissions_from_role

    if not request.user.can_manage_hr():
        messages.error(request, "You do not have permission to change employee access.")
        return redirect("core:dashboard")
    person = get_object_or_404(
        User.objects.exclude(role__in=[User.Role.CLIENT, User.Role.PENDING_APPROVAL]),
        pk=pk,
    )
    activity = (request.POST.get("activity") or "").strip()
    if activity not in ACTIVITY_CODES:
        messages.error(request, "Unknown activity.")
        return redirect("accounts:hr-permissions")
    enabled = str(request.POST.get("enabled", "")).strip().lower() in {"1", "true", "on", "yes"}
    sync_permissions_from_role(person)
    perms = person.permissions
    setattr(perms, activity, enabled)
    perms.save(update_fields=[activity, "updated_at"])
    write_audit(
        request,
        "hr.permission.toggle",
        object_type="user",
        object_id=person.pk,
        detail={"activity": activity, "enabled": enabled},
    )
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from django.http import JsonResponse

        return JsonResponse({"ok": True, "enabled": enabled})
    messages.success(
        request,
        f"{person.staff_code}: {activity.replace('_', ' ')} {'enabled' if enabled else 'disabled'}.",
    )
    return redirect("accounts:hr-permissions")
