from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from integrations.models import DarajaOperation
from paybill.auto_payout import (
    auto_payout_is_enabled,
    continue_auto_payout_chain,
    continue_money_request_float_retry,
    float_move_for_destination,
    maybe_auto_payout_inbound,
    resolve_monitor_for_inbound,
    schedule_auto_payout_float_retry,
    schedule_auto_payout_inbound,
    schedule_money_request_float_retry,
    should_move_utility_first,
)
from paybill.forms import CollectionMonitorPayoutForm
from paybill.models import CollectionMonitor, LedgerEntry, MoneyRequest, PaybillAccount


class CollectionMonitorPayoutFormTests(TestCase):
    def setUp(self):
        self.monitor = CollectionMonitor.objects.create(
            label="Shop",
            account_type=CollectionMonitor.AccountType.PAYBILL,
            identifier="174379",
            collection_code="COLAUTO12345",
        )

    def test_requires_destination_when_auto_enabled(self):
        form = CollectionMonitorPayoutForm(
            data={
                "auto_payout_enabled": True,
                "auto_payout_utility_first": False,
                "auto_payout_destination_type": MoneyRequest.DestinationType.PHONE,
                "auto_payout_destination": "",
                "auto_payout_account_ref": "",
            },
            instance=self.monitor,
        )
        self.assertFalse(form.is_valid())

    def test_paybill_destination_allowed_without_utility_first(self):
        phone_monitor = CollectionMonitor.objects.create(
            label="Agent phone",
            account_type=CollectionMonitor.AccountType.PHONE,
            identifier="254712345678",
            collection_code="COLPHONE1234",
        )
        form = CollectionMonitorPayoutForm(
            data={
                "auto_payout_enabled": True,
                "auto_payout_utility_first": False,
                "auto_payout_destination_type": MoneyRequest.DestinationType.PAYBILL,
                "auto_payout_destination": "400200",
                "auto_payout_account_ref": "ACC1",
            },
            instance=phone_monitor,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_till_destination_allowed_without_utility_first(self):
        form = CollectionMonitorPayoutForm(
            data={
                "auto_payout_enabled": True,
                "auto_payout_utility_first": False,
                "auto_payout_destination_type": MoneyRequest.DestinationType.TILL,
                "auto_payout_destination": "123456",
                "auto_payout_account_ref": "",
            },
            instance=self.monitor,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_paybill_requires_account_ref(self):
        form = CollectionMonitorPayoutForm(
            data={
                "auto_payout_enabled": True,
                "auto_payout_utility_first": True,
                "auto_payout_destination_type": MoneyRequest.DestinationType.PAYBILL,
                "auto_payout_destination": "400200",
                "auto_payout_account_ref": "",
            },
            instance=self.monitor,
        )
        self.assertFalse(form.is_valid())

    def test_paybill_collection_phone_payout_can_save_without_utility_flag(self):
        form = CollectionMonitorPayoutForm(
            data={
                "auto_payout_enabled": True,
                "auto_payout_destination_type": MoneyRequest.DestinationType.PHONE,
                "auto_payout_destination": "0712345678",
                "auto_payout_account_ref": "",
            },
            instance=self.monitor,
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertFalse(saved.auto_payout_utility_first)


class AutoPayoutTriggerTests(TestCase):
    def setUp(self):
        self.account = PaybillAccount.objects.create(
            paybill_number="174379",
            account_name="Shop",
        )
        self.monitor = CollectionMonitor.objects.create(
            label="Shop",
            account_type=CollectionMonitor.AccountType.PAYBILL,
            identifier="174379",
            paybill_account=self.account,
            collection_code="COLAUTO99999",
            auto_payout_enabled=True,
            auto_payout_utility_first=True,
            auto_payout_destination_type=MoneyRequest.DestinationType.PHONE,
            auto_payout_destination="254712345678",
            auto_payout_phone="254712345678",
        )
        self.entry = LedgerEntry.objects.create(
            reference="IN-TEST-1",
            paybill_account=self.account,
            direction=LedgerEntry.Direction.IN,
            amount=Decimal("100.00"),
            account_ref=self.monitor.collection_code,
            status=LedgerEntry.Status.COMPLETED,
        )

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_paybill_collection_starts_with_float_move_when_flag_on(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        config = mock_load.return_value
        config.b2b_ready = True
        config.b2c_ready = True
        config.result_url = "https://hub.test/daraja/result/"
        client = mock_client_cls.return_value
        client.working_to_utility.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "600996",
        )

        self.assertTrue(should_move_utility_first(self.monitor))
        op = maybe_auto_payout_inbound(self.monitor, self.entry)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2B)
        # Phone payout debits the utility bucket, so the opt-in pre-move funds it from working.
        client.working_to_utility.assert_called_once()
        client.b2c_send.assert_not_called()

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_utility_success_chains_to_b2c(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        config = mock_load.return_value
        config.b2c_ready = True
        client = mock_client_cls.return_value
        client.b2c_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "254712345678",
        )
        utility_op = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.SUCCESS,
            destination="600996",
            amount=Decimal("100.00"),
            account_ref="UTILITY-WORKING",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "utility",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                },
            },
            summary="Utility moved",
        )

        continue_auto_payout_chain(utility_op)
        client.b2c_send.assert_called_once()
        payout = DarajaOperation.objects.filter(
            kind=DarajaOperation.Kind.B2C,
            request_payload__auto_payout_ledger_id=self.entry.pk,
        ).first()
        self.assertIsNotNone(payout)

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_phone_payout_without_utility_flag_sends_b2c_directly(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        self.monitor.auto_payout_utility_first = False
        self.monitor.save(update_fields=["auto_payout_utility_first"])
        config = mock_load.return_value
        config.b2c_ready = True
        config.b2b_ready = False
        client = mock_client_cls.return_value
        client.b2c_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "254712345678",
        )

        op = maybe_auto_payout_inbound(self.monitor, self.entry)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2C)
        client.b2c_send.assert_called_once()
        client.utility_to_working.assert_not_called()

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_after_utility_success_inbound_retry_sends_b2c(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        config = mock_load.return_value
        config.b2c_ready = True
        client = mock_client_cls.return_value
        client.b2c_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "254712345678",
        )
        DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.SUCCESS,
            destination="600996",
            amount=Decimal("100.00"),
            account_ref="UTILITY-WORKING",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "utility",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                },
            },
            summary="Utility moved",
        )

        op = maybe_auto_payout_inbound(self.monitor, self.entry)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2C)
        client.b2c_send.assert_called_once()

    def test_skips_when_disabled(self):
        self.monitor.auto_payout_enabled = False
        self.monitor.save(update_fields=["auto_payout_enabled"])
        self.assertFalse(auto_payout_is_enabled(self.monitor))
        self.assertIsNone(maybe_auto_payout_inbound(self.monitor, self.entry))

    def test_paybill_payout_destination_does_not_require_utility_move(self):
        self.monitor.auto_payout_utility_first = False
        self.monitor.auto_payout_destination_type = MoneyRequest.DestinationType.PAYBILL
        self.monitor.auto_payout_destination = "400200"
        self.monitor.auto_payout_account_ref = "ACC1"
        self.monitor.save()
        self.assertFalse(should_move_utility_first(self.monitor))
        self.assertEqual(
            float_move_for_destination(MoneyRequest.DestinationType.PAYBILL),
            "utility_to_working",
        )
        self.assertEqual(
            float_move_for_destination(MoneyRequest.DestinationType.PHONE),
            "working_to_utility",
        )

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_paybill_payout_sends_b2b_directly_when_flag_off(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        self.monitor.auto_payout_utility_first = False
        self.monitor.auto_payout_destination_type = MoneyRequest.DestinationType.PAYBILL
        self.monitor.auto_payout_destination = "400200"
        self.monitor.auto_payout_account_ref = "ACC1"
        self.monitor.save()
        config = mock_load.return_value
        config.b2b_ready = True
        client = mock_client_cls.return_value
        client.b2b_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "400200",
        )

        op = maybe_auto_payout_inbound(self.monitor, self.entry)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2B)
        client.b2b_send.assert_called_once()
        client.utility_to_working.assert_not_called()

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_paybill_phone_sends_b2c_directly_even_when_b2b_ready(
        self, mock_load, mock_client_cls, mock_urls
    ):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": ""}
        self.monitor.auto_payout_utility_first = False
        self.monitor.save(update_fields=["auto_payout_utility_first"])
        config = mock_load.return_value
        config.b2b_ready = True
        config.b2c_ready = True
        client = mock_client_cls.return_value
        client.b2c_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "254712345678",
        )
        op = maybe_auto_payout_inbound(self.monitor, self.entry)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2C)
        client.b2c_send.assert_called_once()
        client.utility_to_working.assert_not_called()
        client.working_to_utility.assert_not_called()

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_failed_b2b_payout_retries_via_float_move(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        self.monitor.auto_payout_utility_first = False
        self.monitor.auto_payout_destination_type = MoneyRequest.DestinationType.PAYBILL
        self.monitor.auto_payout_destination = "400200"
        self.monitor.auto_payout_account_ref = "ACC1"
        self.monitor.save()
        config = mock_load.return_value
        config.b2b_ready = True
        client = mock_client_cls.return_value
        client.utility_to_working.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "600996",
        )

        failed_payout = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.FAILED,
            destination="400200",
            amount=Decimal("100.00"),
            result_code="1",
            result_desc="The balance is insufficient for the transaction.",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "payout",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                    "destination_type": MoneyRequest.DestinationType.PAYBILL,
                },
            },
        )

        op = schedule_auto_payout_float_retry(failed_payout)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, DarajaOperation.Kind.B2B)
        self.assertEqual(op.account_ref, "UTILITY-WORKING")
        client.utility_to_working.assert_called_once()
        client.working_to_utility.assert_not_called()

        # Second shortfall must not loop.
        failed_again = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.FAILED,
            destination="400200",
            amount=Decimal("100.00"),
            result_code="1",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "payout",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                    "destination_type": MoneyRequest.DestinationType.PAYBILL,
                },
            },
        )
        self.assertIsNone(schedule_auto_payout_float_retry(failed_again))
        client.utility_to_working.assert_called_once()

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_failed_b2c_payout_retries_via_working_to_utility(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        self.monitor.auto_payout_utility_first = False
        self.monitor.save(update_fields=["auto_payout_utility_first"])
        config = mock_load.return_value
        config.b2b_ready = True
        config.b2c_ready = True
        client = mock_client_cls.return_value
        client.working_to_utility.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "600996",
        )

        failed_payout = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.FAILED,
            destination="254712345678",
            amount=Decimal("100.00"),
            result_code="1",
            result_desc="The balance is insufficient for the transaction.",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "payout",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                    "destination_type": MoneyRequest.DestinationType.PHONE,
                },
            },
        )

        op = schedule_auto_payout_float_retry(failed_payout)
        self.assertIsNotNone(op)
        self.assertEqual(op.account_ref, "WORKING-UTILITY")
        client.working_to_utility.assert_called_once()
        client.utility_to_working.assert_not_called()

    def test_non_balance_failure_does_not_retry(self):
        failed_payout = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2C,
            status=DarajaOperation.Status.FAILED,
            destination="254712345678",
            amount=Decimal("100.00"),
            result_code="2040",
            result_desc="Recipient is not a registered M-Pesa customer.",
            collection_monitor=self.monitor,
            request_payload={
                "auto_payout_ledger_id": self.entry.pk,
                "auto_payout_chain": {
                    "phase": "payout",
                    "monitor_id": self.monitor.pk,
                    "ledger_entry_id": self.entry.pk,
                    "destination_type": MoneyRequest.DestinationType.PHONE,
                },
            },
        )
        self.assertIsNone(schedule_auto_payout_float_retry(failed_payout))

    def test_resolve_monitor_from_ledger_collection_code(self):
        self.entry.account_ref = self.monitor.collection_code
        self.entry.save(update_fields=["account_ref"])
        self.assertEqual(resolve_monitor_for_inbound(self.entry), self.monitor)

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    @patch("paybill.auto_payout.maybe_auto_payout_inbound")
    def test_schedule_resolves_monitor_when_c2b_had_no_bill_match(
        self, mock_maybe, mock_load, mock_client_cls, mock_urls
    ):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": ""}
        mock_load.return_value.b2c_ready = True
        self.entry.account_ref = self.monitor.collection_code
        self.entry.save(update_fields=["account_ref"])
        with self.captureOnCommitCallbacks(execute=True):
            schedule_auto_payout_inbound(None, self.entry)
        mock_maybe.assert_called_once()
        called_monitor, called_entry = mock_maybe.call_args[0]
        self.assertEqual(called_monitor.pk, self.monitor.pk)
        self.assertEqual(called_entry.pk, self.entry.pk)


class MoneyRequestFloatRetryTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        self.paybill = PaybillAccount.objects.create(
            paybill_number="174379",
            account_name="Shop",
        )
        self.user = get_user_model().objects.create_user(
            staff_code="990001",
            password="test-pass-123",
        )
        self.money_request = MoneyRequest.objects.create(
            requester=self.user,
            source_paybill=self.paybill,
            category=MoneyRequest.Category.SUPPLIER,
            destination_type=MoneyRequest.DestinationType.PAYBILL,
            destination="400200",
            account_ref="ACC1",
            amount=Decimal("100.00"),
            reason="Supplier invoice",
            status=MoneyRequest.Status.FAILED,
        )
        self.failed_op = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.FAILED,
            destination="400200",
            amount=Decimal("100.00"),
            result_code="1",
            result_desc="The balance is insufficient for the transaction.",
            request_payload={
                "money_request_id": self.money_request.pk,
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
            },
        )
        self.money_request.daraja_operation = self.failed_op
        self.money_request.save(update_fields=["daraja_operation"])

    @patch("paybill.auto_payout.callback_urls")
    @patch("paybill.auto_payout.DarajaClient")
    @patch("paybill.auto_payout.DarajaConfig.load")
    def test_failed_money_request_queues_float_move(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        config = mock_load.return_value
        config.b2b_ready = True
        client = mock_client_cls.return_value
        client.utility_to_working.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "600996",
        )

        op = schedule_money_request_float_retry(self.failed_op)
        self.assertIsNotNone(op)
        self.assertEqual(op.account_ref, "UTILITY-WORKING")
        self.assertEqual(
            op.request_payload["float_for_money_request"], self.money_request.pk
        )
        client.utility_to_working.assert_called_once()
        # Runs at most once per money request.
        self.assertIsNone(schedule_money_request_float_retry(self.failed_op))
        client.utility_to_working.assert_called_once()

    @patch("paybill.services.callback_urls")
    @patch("paybill.services.DarajaClient")
    @patch("paybill.services.DarajaConfig.load")
    def test_float_success_resends_money_request_payout(self, mock_load, mock_client_cls, mock_urls):
        mock_urls.return_value = {"result_url": "https://hub.test/daraja/result/", "timeout_url": "https://hub.test/daraja/timeout/"}
        config = mock_load.return_value
        config.b2b_ready = True
        client = mock_client_cls.return_value
        client.b2b_send.return_value = (
            {"ResponseDescription": "Accepted"},
            {"Amount": "100"},
            "400200",
        )
        float_op = DarajaOperation.objects.create(
            kind=DarajaOperation.Kind.B2B,
            status=DarajaOperation.Status.SUCCESS,
            destination="600996",
            amount=Decimal("100.00"),
            account_ref="UTILITY-WORKING",
            request_payload={
                "float_for_money_request": self.money_request.pk,
                "destination_type": MoneyRequest.DestinationType.PAYBILL,
            },
        )

        continue_money_request_float_retry(float_op)
        client.b2b_send.assert_called_once()
        self.money_request.refresh_from_db()
        self.assertEqual(self.money_request.status, MoneyRequest.Status.APPROVED)
        self.assertNotEqual(self.money_request.daraja_operation_id, self.failed_op.pk)
