from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from accounts.role_urls import reset_current_role_slug, role_to_slug, set_current_role_slug
from paybill.models import MoneyRequest, PaybillAccount

UserModel = get_user_model()


class MoneyRequestDashboardTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888111",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300001",
            password="test-pass-123",
            email="employee.money@example.com",
            first_name="Emp",
            last_name="Loyee",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.admin = UserModel.objects.create_user(
            staff_code="300002",
            password="test-pass-123",
            email="admin.money@example.com",
            first_name="Ad",
            last_name="Min",
            role=User.Role.ADMIN,
            is_approved=True,
        )

    def _dash(self, role: str) -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse("core:dashboard")
        finally:
            reset_current_role_slug(token)

    def test_employee_sees_request_form(self):
        self.client.force_login(self.employee)
        response = self.client.get(self._dash(User.Role.EMPLOYEE))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Request money")
        self.assertContains(response, "Hub Paybill")
        self.assertContains(response, "Expense category")

    def test_employee_can_submit_phone_request(self):
        self.client.force_login(self.employee)
        response = self.client.post(
            self._dash(User.Role.EMPLOYEE),
            {
                "category": MoneyRequest.Category.TRAVEL,
                "destination_type": MoneyRequest.DestinationType.PHONE,
                "destination": "0712345678",
                "account_ref": "",
                "amount": "750.00",
                "reason": "Field visit fuel",
            },
        )
        self.assertRedirects(
            response, self._dash(User.Role.EMPLOYEE), fetch_redirect_response=False
        )
        req = MoneyRequest.objects.get(requester=self.employee)
        self.assertEqual(req.source_paybill, self.paybill)
        self.assertEqual(req.destination, "0712345678")
        self.assertEqual(req.amount, Decimal("750.00"))
        self.assertEqual(req.status, MoneyRequest.Status.PENDING)

    def test_employee_sees_pending_and_approved_sections(self):
        from integrations.models import DarajaOperation

        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("750.00"),
            reason="Field visit fuel",
            status=MoneyRequest.Status.PENDING,
        )
        operation = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.SUCCESS,
            destination="254712345678",
            amount=Decimal("500.00"),
            summary="Sent KES 500.00 · QWE123XYZ",
            result_payload={
                "Result": {
                    "ResultParameters": {
                        "ResultParameter": [
                            {"Key": "TransactionReceipt", "Value": "QWE123XYZ"},
                        ]
                    }
                }
            },
        )
        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.MEALS,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0711111111",
            amount=Decimal("500.00"),
            reason="Client lunch",
            status=MoneyRequest.Status.PAID,
            daraja_operation=operation,
        )
        self.client.force_login(self.employee)
        response = self.client.get(self._dash(User.Role.EMPLOYEE))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pending requests")
        self.assertContains(response, "Approved requests")
        self.assertContains(response, "0712345678")
        self.assertContains(response, "0711111111")
        self.assertContains(response, "M-Pesa reference")
        self.assertContains(response, "QWE123XYZ")

    def test_paybill_requires_account_ref(self):
        self.client.force_login(self.employee)
        response = self.client.post(
            self._dash(User.Role.EMPLOYEE),
            {
                "category": MoneyRequest.Category.UTILITIES,
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
                "destination": "123456",
                "account_ref": "",
                "amount": "100",
                "reason": "Water bill payment",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the account number for that paybill.")
        self.assertFalse(MoneyRequest.objects.exists())

    def test_amount_below_mpesa_minimum_rejected(self):
        self.client.force_login(self.employee)
        response = self.client.post(
            self._dash(User.Role.EMPLOYEE),
            {
                "category": MoneyRequest.Category.TRAVEL,
                "destination_type": MoneyRequest.DestinationType.PHONE,
                "destination": "0712345678",
                "account_ref": "",
                "amount": "5",
                "reason": "Tiny payout",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "M-Pesa payouts start at KES 10.")
        self.assertFalse(MoneyRequest.objects.exists())

    def test_admin_dashboard_unchanged(self):
        self.client.force_login(self.admin)
        response = self.client.get(self._dash(User.Role.ADMIN))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Request money")
        self.assertContains(response, "Latest")


class PendingTransactionsTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888111",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300011",
            password="test-pass-123",
            email="employee.pending@example.com",
            first_name="Emp",
            last_name="Loyee",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.it_support = UserModel.objects.create_user(
            staff_code="300012",
            password="test-pass-123",
            email="it.pending@example.com",
            first_name="IT",
            last_name="Support",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )

    def _url(self, role: str, name: str = "paybill:transactions") -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse(name)
        finally:
            reset_current_role_slug(token)

    def test_employee_request_appears_in_it_pending_transactions(self):
        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("750.00"),
            reason="Field visit fuel",
            status=MoneyRequest.Status.PENDING,
        )
        self.client.force_login(self.it_support)
        response = self.client.get(self._url(User.Role.IT_SUPPORT, "core:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pending transactions")
        self.assertContains(response, "0712345678")
        self.assertContains(response, "750.00")
        self.assertContains(response, "Emp Loyee")
        self.assertContains(response, "300011")
        self.assertContains(response, "Travel")
        self.assertContains(response, "Field visit fuel")
        self.assertContains(response, "Initiator")
        self.assertContains(response, "Approve &amp; send")
        self.assertContains(response, "Reject")

    def test_employee_sees_reprompt_on_pending_transactions(self):
        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("750.00"),
            reason="Field visit fuel",
            status=MoneyRequest.Status.PENDING,
        )
        self.client.force_login(self.employee)
        response = self.client.get(self._url(User.Role.EMPLOYEE))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pending transactions")
        self.assertContains(response, "Reprompt")
        self.assertNotContains(response, "Approve &amp; send")

    def test_employee_can_reprompt_from_transactions(self):
        from core.models import Notification

        req = MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("750.00"),
            reason="Field visit fuel",
            status=MoneyRequest.Status.PENDING,
        )
        old_note = Notification.objects.create(
            recipient=self.it_support,
            actor=self.employee,
            kind=Notification.Kind.MONEY_REQUEST,
            title="Emp Loyee requested KES 750.00",
            body="Phone number · 0712345678",
            money_request=req,
            is_read=True,
        )
        self.client.force_login(self.employee)
        token = set_current_role_slug(role_to_slug(User.Role.EMPLOYEE))
        try:
            reprompt_url = reverse("paybill:money-request-reprompt", kwargs={"pk": req.pk})
        finally:
            reset_current_role_slug(token)
        response = self.client.post(reprompt_url)
        self.assertRedirects(response, self._url(User.Role.EMPLOYEE), fetch_redirect_response=False)
        self.assertFalse(Notification.objects.filter(pk=old_note.pk).exists())
        new_note = Notification.objects.get(
            recipient=self.it_support,
            money_request=req,
            kind=Notification.Kind.MONEY_REQUEST,
        )
        self.assertFalse(new_note.is_read)

    def test_entries_show_initiator_and_clickable_category(self):
        from paybill.models import LedgerEntry

        LedgerEntry.objects.create(
            reference="NX-INIT-001",
            paybill_account=self.paybill,
            amount=Decimal("750.00"),
            payer_name="Emp Loyee",
            status=LedgerEntry.Status.COMPLETED,
            raw_payload={
                "_money_request": {
                    "id": 1,
                    "category": MoneyRequest.Category.TRAVEL,
                    "category_label": "Travel",
                    "reason": "Field visit fuel",
                    "initiator": "Emp Loyee",
                    "initiator_code": "300011",
                }
            },
        )
        self.client.force_login(self.it_support)
        response = self.client.get(self._url(User.Role.IT_SUPPORT, "core:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "NX-INIT-001")
        self.assertContains(response, "Emp Loyee")
        self.assertContains(response, "300011")
        self.assertContains(response, "Travel")
        self.assertContains(response, "Field visit fuel")
        self.assertContains(response, "View transfer details")
        self.assertContains(response, "Transfer details")
        self.assertContains(response, "Reason")


class MoneyRequestReviewTests(TestCase):
    def setUp(self):
        from integrations.models import DarajaConfig

        self.paybill = PaybillAccount.objects.create(
            paybill_number="888111",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300021",
            password="test-pass-123",
            email="employee.review@example.com",
            first_name="Emp",
            last_name="Loyee",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.it_support = UserModel.objects.create_user(
            staff_code="300022",
            password="test-pass-123",
            email="it.review@example.com",
            first_name="IT",
            last_name="Support",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )
        config = DarajaConfig.load()
        config.environment = DarajaConfig.Environment.SANDBOX
        config.paybill_account = self.paybill
        config.shortcode = "174379"
        config.org_shortcode = "600996"
        config.initiator_name = "testapi"
        config.security_credential = "Safaricom123!!"
        config.consumer_key = "key"
        config.consumer_secret = "secret"
        config.passkey = "pass"
        config.stk_callback_url = "https://example.test/api/v1/daraja/stk/callback/"
        config.result_url = "https://example.test/api/v1/daraja/result/"
        config.timeout_url = "https://example.test/api/v1/daraja/timeout/"
        config.b2c_enabled = True
        config.b2c_command_id = DarajaConfig.B2CCommand.BUSINESS
        config.b2b_enabled = True
        config.save()

    def _url(self, role: str, name: str, **kwargs) -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse(name, kwargs=kwargs or None)
        finally:
            reset_current_role_slug(token)

    def _pending_phone_request(self) -> MoneyRequest:
        return MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("750.00"),
            reason="Field visit fuel",
            status=MoneyRequest.Status.PENDING,
        )

    def test_reject_pending_request(self):
        req = self._pending_phone_request()
        self.client.force_login(self.it_support)
        response = self.client.post(
            self._url(User.Role.IT_SUPPORT, "paybill:money-request-review", pk=req.pk),
            {"intent": "reject"},
        )
        self.assertRedirects(
            response,
            self._url(User.Role.IT_SUPPORT, "core:dashboard"),
            fetch_redirect_response=False,
        )
        req.refresh_from_db()
        self.assertEqual(req.status, MoneyRequest.Status.REJECTED)
        self.assertEqual(req.reviewed_by, self.it_support)

    def test_approve_triggers_daraja_b2c(self):
        from unittest.mock import patch

        from integrations.models import DarajaOperation

        req = self._pending_phone_request()
        ack = {
            "ResponseCode": "0",
            "ResponseDescription": "Accept the service request successfully.",
            "ConversationID": "AG_REVIEW_1",
            "OriginatorConversationID": "ORIG_REVIEW_1",
        }
        self.client.force_login(self.it_support)
        with patch("integrations.daraja_client.DarajaClient.access_token", return_value="token"):
            with patch("integrations.daraja_client._json_request") as mock_req:
                mock_req.return_value = (200, ack)
                response = self.client.post(
                    self._url(
                        User.Role.IT_SUPPORT, "paybill:money-request-review", pk=req.pk
                    ),
                    {"intent": "approve"},
                )
        self.assertRedirects(
            response,
            self._url(User.Role.IT_SUPPORT, "core:dashboard"),
            fetch_redirect_response=False,
        )
        req.refresh_from_db()
        self.assertEqual(req.status, MoneyRequest.Status.APPROVED)
        self.assertIsNotNone(req.daraja_operation_id)
        self.assertEqual(req.daraja_operation.kind, DarajaOperation.Kind.B2C)
        self.assertEqual(req.daraja_operation.status, DarajaOperation.Status.QUEUED)
        self.assertTrue(mock_req.called)


class MpesaReferenceCaptureTests(TestCase):
    def setUp(self):
        from integrations.models import DarajaConfig

        self.paybill = PaybillAccount.objects.create(
            paybill_number="888222",
            account_name="Hub Paybill Capture",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300031",
            password="test-pass-123",
            email="employee.capture@example.com",
            first_name="Cap",
            last_name="Ture",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        config = DarajaConfig.load()
        config.paybill_account = self.paybill
        config.shortcode = "888222"
        config.save(update_fields=["paybill_account", "shortcode", "updated_at"])

    def test_result_callback_persists_mpesa_reference_everywhere(self):
        from integrations.callbacks import apply_result_callback
        from integrations.models import DarajaOperation
        from paybill.models import LedgerEntry

        operation = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.QUEUED,
            destination="254712345678",
            amount=Decimal("250.00"),
            originator_conversation_id="ORIG_CAPTURE_1",
            conversation_id="AG_CAPTURE_1",
        )
        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("250.00"),
            reason="Site visit",
            status=MoneyRequest.Status.APPROVED,
            daraja_operation=operation,
        )
        apply_result_callback(
            {
                "Result": {
                    "ResultType": 0,
                    "ResultCode": 0,
                    "ResultDesc": "The service request is processed successfully.",
                    "OriginatorConversationID": "ORIG_CAPTURE_1",
                    "ConversationID": "AG_CAPTURE_1",
                    "TransactionID": "NLJ7RT61SV",
                    "ResultParameters": {
                        "ResultParameter": [
                            {"Key": "TransactionAmount", "Value": 250},
                            {"Key": "TransactionReceipt", "Value": "NLJ7RT61SV"},
                            {
                                "Key": "ReceiverPartyPublicName",
                                "Value": "254712345678 - Test",
                            },
                        ]
                    },
                }
            }
        )
        operation.refresh_from_db()
        req = MoneyRequest.objects.get(daraja_operation=operation)
        entry = LedgerEntry.objects.get(reference="NLJ7RT61SV")
        self.assertEqual(operation.mpesa_reference, "NLJ7RT61SV")
        self.assertEqual(req.mpesa_reference, "NLJ7RT61SV")
        self.assertEqual(req.status, MoneyRequest.Status.PAID)
        self.assertEqual(entry.mpesa_reference, "NLJ7RT61SV")
        self.assertEqual(entry.expense_category, "Travel")
        self.assertEqual(entry.expense_reason, "Site visit")
        self.assertEqual(entry.payer_name, "Cap Ture")
        self.assertEqual(entry.money_request_id, req.pk)

    def test_failed_result_marks_request_and_ledger_failed(self):
        from integrations.callbacks import apply_result_callback
        from integrations.models import DarajaOperation
        from paybill.models import LedgerEntry
        from paybill.services import ensure_money_request_ledger_entry

        operation = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.QUEUED,
            destination="254712345678",
            amount=Decimal("250.00"),
            originator_conversation_id="ORIG_FAIL_1",
            conversation_id="AG_FAIL_1",
        )
        req = MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("250.00"),
            reason="Site visit",
            status=MoneyRequest.Status.APPROVED,
            daraja_operation=operation,
        )
        ensure_money_request_ledger_entry(req, operation)
        apply_result_callback(
            {
                "Result": {
                    "ResultType": 0,
                    "ResultCode": 1,
                    "ResultDesc": "The balance is insufficient for the transaction.",
                    "OriginatorConversationID": "ORIG_FAIL_1",
                    "ConversationID": "AG_FAIL_1",
                    "TransactionID": "",
                }
            }
        )
        operation.refresh_from_db()
        req.refresh_from_db()
        entry = LedgerEntry.objects.get(money_request=req)
        self.assertEqual(operation.status, DarajaOperation.Status.FAILED)
        self.assertEqual(req.status, MoneyRequest.Status.FAILED)
        self.assertEqual(req.daraja_operation_id, operation.pk)
        self.assertEqual(entry.status, LedgerEntry.Status.FAILED)
        self.assertIn(
            "insufficient",
            entry.raw_payload.get("_payout_error", "").lower(),
        )

    def test_failed_entry_shows_safaricom_reason_on_page(self):
        from integrations.callbacks import apply_result_callback
        from integrations.models import DarajaOperation
        from paybill.models import LedgerEntry
        from paybill.services import ensure_money_request_ledger_entry

        it_support = UserModel.objects.create_user(
            staff_code="300032",
            password="test-pass-123",
            email="it.capture@example.com",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )
        operation = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.QUEUED,
            destination="254712345678",
            amount=Decimal("250.00"),
            originator_conversation_id="ORIG_FAIL_2",
            conversation_id="AG_FAIL_2",
        )
        req = MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("250.00"),
            reason="Site visit",
            status=MoneyRequest.Status.APPROVED,
            daraja_operation=operation,
        )
        ensure_money_request_ledger_entry(req, operation)
        apply_result_callback(
            {
                "Result": {
                    "ResultType": 0,
                    "ResultCode": 2,
                    "ResultDesc": "Declined due to limit rule, amount is below minimum.",
                    "OriginatorConversationID": "ORIG_FAIL_2",
                    "ConversationID": "AG_FAIL_2",
                    "TransactionID": "",
                }
            }
        )
        self.client.force_login(it_support)
        response = self.client.get(self._dash_url(it_support))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "below minimum")

    def _dash_url(self, user):
        token = set_current_role_slug(role_to_slug(user.effective_role))
        try:
            return reverse("core:dashboard")
        finally:
            reset_current_role_slug(token)


class EnsureLedgerShowsInitiatorCategoryTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888333",
            account_name="Hub Paybill Init",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300041",
            password="test-pass-123",
            email="employee.initcat@example.com",
            first_name="Kimathi",
            last_name="Mbae",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.it_support = UserModel.objects.create_user(
            staff_code="300042",
            password="test-pass-123",
            email="it.initcat@example.com",
            first_name="IT",
            last_name="Support",
            role=User.Role.IT_SUPPORT,
            is_approved=True,
        )

    def _url(self, role: str, name: str = "paybill:transactions") -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse(name)
        finally:
            reset_current_role_slug(token)

    def test_approved_request_appears_in_entries_with_initiator_and_category(self):
        from integrations.models import DarajaOperation
        from paybill.services import ensure_money_request_ledger_entry

        operation = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.QUEUED,
            destination="254712345678",
            amount=Decimal("1.00"),
        )
        req = MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.OFFICE,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            amount=Decimal("1.00"),
            reason="testnsubject",
            status=MoneyRequest.Status.APPROVED,
            daraja_operation=operation,
        )
        ensure_money_request_ledger_entry(req, operation)

        self.client.force_login(self.it_support)
        response = self.client.get(self._url(User.Role.IT_SUPPORT, "core:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Kimathi Mbae")
        self.assertContains(response, "Office supplies")
        self.assertContains(response, "testnsubject")


class DestinationLookupTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888111",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.merchant = PaybillAccount.objects.create(
            paybill_number="888222",
            account_name="Acme Supplies Ltd",
            is_active=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300101",
            password="test-pass-123",
            email="employee.lookup@example.com",
            first_name="Look",
            last_name="Up",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )
        self.admin = UserModel.objects.create_user(
            staff_code="300102",
            password="test-pass-123",
            email="admin.lookup@example.com",
            first_name="Ad",
            last_name="Min",
            role=User.Role.ADMIN,
            is_approved=True,
        )

    def _url(self, role: str) -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse("core:destination-lookup")
        finally:
            reset_current_role_slug(token)

    def test_catalog_paybill_lookup(self):
        self.client.force_login(self.employee)
        response = self.client.get(
            self._url(User.Role.EMPLOYEE),
            {
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
                "destination": "888222",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["found"])
        self.assertEqual(payload["name"], "Acme Supplies Ltd")
        self.assertEqual(payload["source"], "catalog")

    def test_incomplete_phone_is_rejected(self):
        self.client.force_login(self.employee)
        response = self.client.get(
            self._url(User.Role.EMPLOYEE),
            {
                "destination_type": MoneyRequest.DestinationType.PHONE,
                "destination": "07123",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["found"])

    def test_history_phone_name(self):
        MoneyRequest.objects.create(
            requester=self.employee,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.TRAVEL,
            destination_type=MoneyRequest.DestinationType.PHONE,
            destination="0712345678",
            recipient_name="Jane Wanjiku",
            amount=Decimal("100.00"),
            reason="Earlier trip",
            status=MoneyRequest.Status.PAID,
        )
        self.client.force_login(self.employee)
        response = self.client.get(
            self._url(User.Role.EMPLOYEE),
            {
                "destination_type": MoneyRequest.DestinationType.PHONE,
                "destination": "254712345678",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["found"])
        self.assertEqual(payload["name"], "Jane Wanjiku")
        self.assertEqual(payload["source"], "history")

    def test_daraja_hakikisha_for_till(self):
        from unittest.mock import patch

        from integrations.models import DarajaConfig

        config = DarajaConfig.load()
        config.consumer_key = "key"
        config.consumer_secret = "secret"
        config.save()

        self.client.force_login(self.employee)
        with patch(
            "paybill.lookup.DarajaClient.hakikisha",
            return_value={
                "ResponseCode": "4000",
                "OrganizationName": "Corner Shop Till",
                "OrganizationShortCode": "654321",
            },
        ):
            response = self.client.get(
                self._url(User.Role.EMPLOYEE),
                {
                    "destination_type": MoneyRequest.DestinationType.TILL,
                    "destination": "654321",
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["found"])
        self.assertEqual(payload["name"], "Corner Shop Till")
        self.assertEqual(payload["source"], "daraja")

    def test_non_employee_forbidden(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            self._url(User.Role.ADMIN),
            {
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
                "destination": "888222",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_submit_stores_catalog_recipient_name(self):
        self.client.force_login(self.employee)
        token = set_current_role_slug(role_to_slug(User.Role.EMPLOYEE))
        try:
            dash = reverse("core:dashboard")
        finally:
            reset_current_role_slug(token)
        response = self.client.post(
            dash,
            {
                "category": MoneyRequest.Category.OFFICE,
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
                "destination": "888222",
                "account_ref": "INV-9",
                "amount": "250.00",
                "reason": "Office stationery order",
            },
        )
        self.assertRedirects(response, dash, fetch_redirect_response=False)
        req = MoneyRequest.objects.get(requester=self.employee)
        self.assertEqual(req.recipient_name, "Acme Supplies Ltd")


class CollectionApiKeyRotateTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888333",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.admin = UserModel.objects.create_user(
            staff_code="300099",
            password="test-pass-123",
            email="admin.apikey@example.com",
            role=User.Role.ADMIN,
            is_approved=True,
        )
        from paybill.models import CollectionMonitor

        self.monitor = CollectionMonitor.objects.create(
            label="Rotate test",
            account_type=CollectionMonitor.AccountType.PAYBILL,
            identifier="123456",
            paybill_account=self.paybill,
        )
        token = set_current_role_slug(role_to_slug(User.Role.ADMIN))
        try:
            self.url = reverse("paybill:automation-account", kwargs={"pk": self.monitor.pk})
        finally:
            reset_current_role_slug(token)

    def test_rotate_key_renders_copy_dialog_on_same_response(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, {"intent": "issue-credential"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "automation-apikey-dialog")
        self.assertContains(response, 'id="rotated-collection-api-key"')
        self.assertContains(response, "cm_")
        self.assertContains(response, self.monitor.collection_code)


class CashBookReportTests(TestCase):
    def setUp(self):
        self.paybill = PaybillAccount.objects.create(
            paybill_number="888444",
            account_name="Hub Paybill",
            is_active=True,
        )
        self.admin = UserModel.objects.create_user(
            staff_code="300111",
            password="test-pass-123",
            email="admin.cashbook@example.com",
            role=User.Role.ADMIN,
            is_approved=True,
        )
        self.employee = UserModel.objects.create_user(
            staff_code="300112",
            password="test-pass-123",
            email="employee.cashbook@example.com",
            role=User.Role.EMPLOYEE,
            is_approved=True,
        )

    def _url(self, role: str, query: str = "") -> str:
        token = set_current_role_slug(role_to_slug(role))
        try:
            return reverse("paybill:cash-book") + query
        finally:
            reset_current_role_slug(token)

    def test_cash_book_shows_opening_and_closing_balances(self):
        from datetime import timedelta

        from django.utils import timezone

        from paybill.models import LedgerEntry

        prior = LedgerEntry.objects.create(
            reference="NX-CB-OPEN",
            paybill_account=self.paybill,
            direction=LedgerEntry.Direction.IN,
            amount=Decimal("1000.00"),
            status=LedgerEntry.Status.COMPLETED,
        )
        LedgerEntry.objects.filter(pk=prior.pk).update(
            posted_at=timezone.now() - timedelta(days=1)
        )
        LedgerEntry.objects.create(
            reference="NX-CB-IN",
            paybill_account=self.paybill,
            direction=LedgerEntry.Direction.IN,
            amount=Decimal("500.00"),
            status=LedgerEntry.Status.COMPLETED,
        )
        LedgerEntry.objects.create(
            reference="NX-CB-OUT",
            paybill_account=self.paybill,
            direction=LedgerEntry.Direction.OUT,
            amount=Decimal("200.00"),
            status=LedgerEntry.Status.COMPLETED,
        )
        LedgerEntry.objects.create(
            reference="NX-CB-PEND",
            paybill_account=self.paybill,
            direction=LedgerEntry.Direction.OUT,
            amount=Decimal("999.00"),
            status=LedgerEntry.Status.PENDING,
        )
        self.client.force_login(self.admin)
        response = self.client.get(self._url(User.Role.ADMIN))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Opening balance")
        self.assertContains(response, "KES 1000.00")
        self.assertContains(response, "KES 500.00")
        self.assertContains(response, "KES 200.00")
        self.assertContains(response, "KES 1300.00")
        self.assertNotContains(response, "NX-CB-PEND")

    def test_employee_cannot_open_cash_book(self):
        self.client.force_login(self.employee)
        response = self.client.get(self._url(User.Role.EMPLOYEE))
        self.assertEqual(response.status_code, 403)
