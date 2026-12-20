from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from accounts.role_switch import SESSION_KEY
from accounts.role_urls import reset_current_role_slug, set_current_role_slug

UserModel = get_user_model()


class RoleSwitchTests(TestCase):
    def setUp(self):
        self.it = UserModel.objects.create_user(
            staff_code="100001",
            password="test-pass-123",
            email="it.support@example.com",
            first_name="Kimathi",
            last_name="Mbae",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="100002",
            password="test-pass-123",
            email="employee@example.com",
            first_name="Staff",
            last_name="User",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )

    def _url(self, name, role_slug, *args):
        token = set_current_role_slug(role_slug)
        try:
            return reverse(name, args=args)
        finally:
            reset_current_role_slug(token)

    def test_it_support_can_switch_and_access_role_pages(self):
        self.client.force_login(self.it)
        it_people = self._url("accounts:suppliers", "it-support")
        admin_people = self._url("accounts:suppliers", "admin")
        self.assertEqual(self.client.get(it_people).status_code, 200)

        # Visiting another role's URL switches the session and opens that role's pages.
        response = self.client.get(admin_people)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get(SESSION_KEY), User.Role.ADMIN)

        response = self.client.post(reverse("accounts:switch_role"), {"role": User.Role.EMPLOYEE})
        self.assertRedirects(
            response, "/as/employee/", fetch_redirect_response=False
        )
        # IT Support keeps hub Suppliers access from stored permissions while previewing employee.
        self.assertEqual(self.client.get(self._url("accounts:suppliers", "employee")).status_code, 200)
        dash = self.client.get(self._url("core:dashboard", "employee"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Employee")
        self.assertContains(dash, "Switch role")
        self.assertContains(dash, 'href="/as/manager/"')

    def test_it_support_keeps_automations_while_previewing_employee(self):
        from accounts.permissions import sync_permissions_from_role

        sync_permissions_from_role(self.it, reset=True)
        self.client.force_login(self.it)
        self.client.post(reverse("accounts:switch_role"), {"role": User.Role.EMPLOYEE})
        url = self._url("paybill:automations", "employee")
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_menu_links_switch_away_from_employee(self):
        self.client.force_login(self.it)
        self.client.post(reverse("accounts:switch_role"), {"role": User.Role.EMPLOYEE})
        response = self.client.get("/as/manager/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get(SESSION_KEY), User.Role.MANAGER)
        self.assertContains(response, "Manager")
        self.assertContains(response, "viewing")

    def test_role_prefix_appears_in_session_pages(self):
        self.client.force_login(self.it)
        response = self.client.get("/")
        self.assertRedirects(
            response, "/as/it-support/", fetch_redirect_response=False
        )
        self.client.post(reverse("accounts:switch_role"), {"role": User.Role.MANAGER})
        response = self.client.get("/")
        self.assertRedirects(response, "/as/manager/", fetch_redirect_response=False)
        response = self.client.get("/as/manager/hr/")
        self.assertEqual(response.status_code, 200)

    def test_non_it_cannot_switch(self):
        self.client.force_login(self.employee)
        response = self.client.post(reverse("accounts:switch_role"), {"role": User.Role.ADMIN})
        self.assertRedirects(
            response, self._url("core:dashboard", "employee"), fetch_redirect_response=False
        )
        self.assertIsNone(self.client.session.get(SESSION_KEY))
        self.assertEqual(self.client.get(self._url("accounts:suppliers", "employee")).status_code, 403)

    def test_logout_clears_switch(self):
        self.client.force_login(self.it)
        self.client.post(reverse("accounts:switch_role"), {"role": User.Role.ACCOUNTS})
        self.assertEqual(self.client.session.get(SESSION_KEY), User.Role.ACCOUNTS)
        self.client.post(reverse("accounts:logout"))
        self.client.force_login(self.it)
        self.assertIsNone(self.client.session.get(SESSION_KEY))


class KenyaSalaryRegisterTests(TestCase):
    def setUp(self):
        self.hr = UserModel.objects.create_user(
            staff_code="200001",
            password="test-pass-123",
            email="hr.manager@example.com",
            first_name="Ada",
            last_name="Okello",
            role=User.Role.MANAGER,
            is_approved=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="200002",
            password="test-pass-123",
            email="paid.staff@example.com",
            first_name="Paid",
            last_name="Staff",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )

    def _url(self, name, *args):
        token = set_current_role_slug("manager")
        try:
            return reverse(name, args=args)
        finally:
            reset_current_role_slug(token)

    def test_register_page_shows_kenya_fields(self):
        self.client.force_login(self.hr)
        response = self.client.get(self._url("accounts:hr-salary-register", self.employee.pk))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Basic salary")
        self.assertContains(response, "KRA PIN")
        self.assertContains(response, "NSSF number")
        self.assertContains(response, "SHIF / SHA number")
        self.assertContains(response, "Payment method")
        self.assertContains(response, "M-Pesa")

    def test_register_persists_kenya_package(self):
        from decimal import Decimal

        from accounts.models import EmployeeSalary

        self.client.force_login(self.hr)
        response = self.client.post(
            self._url("accounts:hr-salary-register", self.employee.pk),
            {
                "basic_salary": "80000",
                "currency": "KES",
                "national_id": "32109876",
                "kra_pin": "a123456789z",
                "nssf_number": "987654321",
                "shif_number": "7654321",
                "payment_method": "BANK",
                "bank_name": "Equity Bank",
                "bank_branch": "Kisumu",
                "bank_account_number": "012345678901",
                "mpesa_number": "",
                "notes": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        salary = EmployeeSalary.objects.get(employee=self.employee)
        self.assertEqual(salary.basic_salary, Decimal("80000.00"))
        self.assertEqual(salary.amount, Decimal("80000.00"))
        self.assertEqual(salary.kra_pin, "A123456789Z")
        self.assertEqual(salary.nssf_number, "987654321")
        self.assertEqual(salary.shif_number, "7654321")
        self.assertEqual(salary.payment_method, EmployeeSalary.PaymentMethod.BANK)

    def test_register_mpesa_payout(self):
        from accounts.models import EmployeeSalary

        self.client.force_login(self.hr)
        response = self.client.post(
            self._url("accounts:hr-salary-register", self.employee.pk),
            {
                "basic_salary": "50000",
                "currency": "KES",
                "national_id": "32109876",
                "kra_pin": "A123456789Z",
                "nssf_number": "987654321",
                "shif_number": "7654321",
                "payment_method": "MPESA",
                "bank_name": "Equity Bank",
                "bank_branch": "Kisumu",
                "bank_account_number": "012345678901",
                "mpesa_number": "0712345678",
                "notes": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        salary = EmployeeSalary.objects.get(employee=self.employee)
        self.assertEqual(salary.payment_method, EmployeeSalary.PaymentMethod.MPESA)
        self.assertEqual(salary.mpesa_number, "254712345678")
        self.assertEqual(salary.bank_name, "")
        self.assertEqual(salary.bank_account_number, "")


class PayslipTests(TestCase):
    def setUp(self):
        from decimal import Decimal

        from accounts.models import EmployeeSalary

        self.admin = UserModel.objects.create_user(
            staff_code="300001",
            password="test-pass-123",
            email="admin@example.com",
            first_name="Root",
            last_name="Admin",
            role=User.Role.ADMIN,
            is_approved=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300002",
            password="test-pass-123",
            email="payslip.staff@example.com",
            first_name="Payslip",
            last_name="Staff",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.unpaid = UserModel.objects.create_user(
            staff_code="300003",
            password="test-pass-123",
            email="unpaid.staff@example.com",
            first_name="Unpaid",
            last_name="Staff",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        EmployeeSalary.objects.create(
            employee=self.employee,
            basic_salary=Decimal("80000.00"),
            amount=Decimal("80000.00"),
            currency="KES",
            kra_pin="A123456789Z",
            nssf_number="987654321",
            shif_number="7654321",
            payment_method=EmployeeSalary.PaymentMethod.BANK,
            bank_name="Equity Bank",
        )

    def _url(self, name, role_slug, *args):
        token = set_current_role_slug(role_slug)
        try:
            return reverse(name, args=args)
        finally:
            reset_current_role_slug(token)

    def test_admin_dashboard_sidebar_has_payslip_link(self):
        self.client.force_login(self.admin)
        response = self.client.get("/as/admin/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/as/admin/payslip/"')
        self.assertContains(response, ">Payslip<")

    def test_employee_sees_own_payslip(self):
        self.client.force_login(self.employee)
        response = self.client.get(self._url("accounts:payslip", "employee"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Basic salary")
        self.assertContains(response, "KES 80000.00")
        self.assertContains(response, "Gross pay")
        self.assertContains(response, "A123456789Z")
        self.assertContains(response, "Equity Bank")

    def test_employee_without_salary_gets_empty_state(self):
        self.client.force_login(self.unpaid)
        response = self.client.get(self._url("accounts:payslip", "employee"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No salary registered")

    def test_hr_sees_employee_list_and_staff_detail(self):
        self.client.force_login(self.admin)
        response = self.client.get(self._url("accounts:payslip", "admin"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Employee payslips")
        self.assertContains(response, "300001")
        self.assertContains(response, "300002")
        self.assertContains(response, "300003")
        self.assertContains(response, 'href="/as/admin/hr/payslips/')
        # Profile dialog opens/closes by click (Alpine toggle + backdrop close).
        self.assertContains(response, "openPk")
        self.assertContains(response, '>Profile</button>')
        self.assertContains(response, "A123456789Z")
        detail = self.client.get(
            self._url("accounts:hr-payslip", "admin", self.employee.pk)
        )
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Payslip Staff")
        self.assertNotContains(detail, "300002 ·")
        self.assertContains(detail, "KES 80000.00")
        self.assertContains(detail, ">Pay</button>")
        self.assertContains(detail, "payOpen")

    def test_employee_cannot_open_staff_payslip(self):
        self.client.force_login(self.unpaid)
        response = self.client.get(
            self._url("accounts:hr-payslip", "employee", self.employee.pk)
        )
        self.assertEqual(response.status_code, 403)

    def test_pay_records_full_payment(self):
        from accounts.models import SalaryPayment

        self.client.force_login(self.admin)
        response = self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "80000", "reference": "TLK9X2B7MN", "note": "December salary"},
        )
        self.assertEqual(response.status_code, 302)
        payment = SalaryPayment.objects.get(employee=self.employee)
        self.assertEqual(payment.amount, Decimal("80000.00"))
        self.assertEqual(payment.payment_label, "FULL PAYMENT")
        self.assertEqual(payment.reference, "TLK9X2B7MN")
        self.assertEqual(payment.note, "December salary")
        page = self.client.get(self._url("accounts:hr-payslip", "admin", self.employee.pk))
        self.assertContains(page, "FULL PAYMENT")
        self.assertContains(page, "TLK9X2B7MN")
        self.assertContains(page, "December salary")

    def test_pay_records_partial_payment(self):
        from accounts.models import SalaryPayment

        self.client.force_login(self.admin)
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "30000"},
        )
        payment = SalaryPayment.objects.get(employee=self.employee)
        self.assertEqual(payment.payment_label, "PARTIAL PAYMENT")

    def test_pay_rejects_invalid_amount(self):
        from accounts.models import SalaryPayment

        self.client.force_login(self.admin)
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "-5"},
        )
        self.assertFalse(SalaryPayment.objects.filter(employee=self.employee).exists())

    def test_payment_slip_page_and_pdf(self):
        from accounts.models import SalaryPayment

        payment = SalaryPayment.objects.create(
            employee=self.employee,
            amount=Decimal("80000.00"),
            currency="KES",
            reference_gross=Decimal("80000.00"),
            paid_by=self.admin,
        )
        self.client.force_login(self.admin)
        slip = self.client.get(
            self._url("accounts:hr-payment-slip", "admin", self.employee.pk, payment.pk)
        )
        self.assertEqual(slip.status_code, 200)
        self.assertContains(slip, "Payslip Staff")
        self.assertContains(slip, "FULL PAYMENT")
        pdf = self.client.get(
            self._url(
                "accounts:hr-payment-slip-pdf", "admin", self.employee.pk, payment.pk
            )
        )
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_employee_cannot_pay(self):
        from accounts.models import SalaryPayment

        self.client.force_login(self.unpaid)
        response = self.client.post(
            self._url("accounts:hr-payslip-pay", "employee", self.employee.pk),
            {"amount": "80000"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(SalaryPayment.objects.exists())

    def _register_advance(self, amount="30000", monthly="10000"):
        self.client.force_login(self.admin)
        return self.client.post(
            self._url("accounts:hr-salary-advance", "admin", self.employee.pk),
            {"advance_amount": amount, "monthly_deduction": monthly},
        )

    def test_register_advance(self):
        from accounts.models import SalaryAdvance

        response = self._register_advance()
        self.assertEqual(response.status_code, 302)
        advance = SalaryAdvance.objects.get(employee=self.employee)
        self.assertEqual(advance.amount, Decimal("30000.00"))
        self.assertEqual(advance.monthly_deduction, Decimal("10000.00"))
        self.assertEqual(advance.remaining_balance, Decimal("30000.00"))
        self.assertTrue(advance.is_active)

    def test_pay_auto_deducts_advance(self):
        from accounts.models import SalaryAdvance, SalaryPayment

        self._register_advance()
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "70000", "deduct_advance": "1"},
        )
        payment = SalaryPayment.objects.get(employee=self.employee)
        self.assertEqual(payment.advance_deduction, Decimal("10000.00"))
        advance = SalaryAdvance.objects.get(employee=self.employee)
        self.assertEqual(advance.remaining_balance, Decimal("20000.00"))
        page = self.client.get(
            self._url("accounts:hr-payslip", "admin", self.employee.pk)
        )
        self.assertContains(page, "advance")
        self.assertContains(page, "deduct_advance")

    def test_pay_without_deduction_keeps_balance(self):
        from accounts.models import SalaryAdvance, SalaryPayment

        self._register_advance()
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "80000"},
        )
        payment = SalaryPayment.objects.get(employee=self.employee)
        self.assertEqual(payment.advance_deduction, Decimal("0.00"))
        self.assertIsNone(payment.advance)
        advance = SalaryAdvance.objects.get(employee=self.employee)
        self.assertEqual(advance.remaining_balance, Decimal("30000.00"))
        self.assertTrue(advance.is_active)

    def test_advance_ledger_section(self):
        self._register_advance()
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "70000", "deduct_advance": "1", "reference": "QZ123"},
        )
        page = self.client.get(
            self._url("accounts:hr-payslip", "admin", self.employee.pk)
        )
        self.assertContains(page, "Advance transactions")
        self.assertContains(page, ">ADVANCE<")
        self.assertContains(page, ">DEDUCTION<")
        self.assertContains(page, "10,000.00 deducted monthly")
        self.assertContains(page, "ref QZ123")
        self.assertContains(page, "KES 20000.00")
        self.assertContains(page, "Outstanding")

    def test_advance_settles_and_blocks_second(self):
        from accounts.models import SalaryAdvance

        self._register_advance(amount="10000", monthly="10000")
        response = self._register_advance()
        self.assertEqual(SalaryAdvance.objects.filter(employee=self.employee).count(), 1)
        self.client.post(
            self._url("accounts:hr-payslip-pay", "admin", self.employee.pk),
            {"amount": "70000", "deduct_advance": "1"},
        )
        advance = SalaryAdvance.objects.get(employee=self.employee)
        self.assertEqual(advance.remaining_balance, Decimal("0.00"))
        self.assertFalse(advance.is_active)


class ProfileApprovalPasswordTests(TestCase):
    def setUp(self):
        self.reviewer = UserModel.objects.create_user(
            staff_code="600001",
            password="112233",
            email="reviewer@example.com",
            first_name="Review",
            last_name="User",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="600002",
            password="445566",
            email="employee@example.com",
            first_name="Emp",
            last_name="User",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )

    def _url(self, name):
        token = set_current_role_slug("it-support")
        try:
            return reverse(name)
        finally:
            reset_current_role_slug(token)

    def test_reviewer_sees_approval_password_section(self):
        self.client.force_login(self.reviewer)
        response = self.client.get(self._url("accounts:profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Approval password")
        self.assertContains(response, "Not set")
        self.assertContains(response, ">Edit</button>", count=3)
        self.assertContains(response, "••••••")

    def test_employee_without_review_permission_does_not_see_section(self):
        token = set_current_role_slug("employee")
        try:
            profile_url = reverse("accounts:profile")
        finally:
            reset_current_role_slug(token)
        self.client.force_login(self.employee)
        response = self.client.get(profile_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Approval password")

    def test_set_approval_password_must_differ_from_login_password(self):
        self.client.force_login(self.reviewer)
        response = self.client.post(
            self._url("accounts:profile"),
            {
                "action": "approval_password",
                "new_approval_password1": "112233",
                "new_approval_password2": "112233",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "must be different from your login password")
        self.reviewer.refresh_from_db()
        self.assertFalse(self.reviewer.has_approval_password)

    def test_set_and_change_approval_password(self):
        self.client.force_login(self.reviewer)
        created = self.client.post(
            self._url("accounts:profile"),
            {
                "action": "approval_password",
                "new_approval_password1": "778899",
                "new_approval_password2": "778899",
            },
        )
        self.assertRedirects(created, self._url("accounts:profile"))
        self.reviewer.refresh_from_db()
        self.assertTrue(self.reviewer.check_approval_password("778899"))
        self.assertFalse(self.reviewer.check_password("778899"))

        missing_old = self.client.post(
            self._url("accounts:profile"),
            {
                "action": "approval_password",
                "new_approval_password1": "990011",
                "new_approval_password2": "990011",
            },
        )
        self.assertEqual(missing_old.status_code, 200)
        self.assertContains(missing_old, "Enter your old approval password")

        changed = self.client.post(
            self._url("accounts:profile"),
            {
                "action": "approval_password",
                "old_approval_password": "778899",
                "new_approval_password1": "990011",
                "new_approval_password2": "990011",
            },
        )
        self.assertRedirects(changed, self._url("accounts:profile"))
        self.reviewer.refresh_from_db()
        self.assertTrue(self.reviewer.check_approval_password("990011"))

    def test_change_approval_password_shows_old_password_field_before_submit(self):
        self.reviewer.set_approval_password("778899")
        self.reviewer.save(update_fields=["approval_password"])
        self.client.force_login(self.reviewer)
        response = self.client.get(self._url("accounts:profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="old_approval_password"')
        self.assertContains(response, "Old approval password")

    def test_reveal_login_password_after_verification(self):
        self.client.force_login(self.reviewer)
        bad = self.client.post(
            self._url("accounts:profile"),
            {"action": "reveal_login_password", "password": "000000"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(bad.json()["ok"])

        good = self.client.post(
            self._url("accounts:profile"),
            {"action": "reveal_login_password", "password": "112233"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.json(), {"ok": True, "password": "112233"})

    def test_reveal_approval_password_after_set(self):
        self.reviewer.set_approval_password("778899")
        self.reviewer.save(update_fields=["approval_password"])
        self.client.force_login(self.reviewer)
        good = self.client.post(
            self._url("accounts:profile"),
            {"action": "reveal_approval_password", "password": "778899"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.json(), {"ok": True, "password": "778899"})
