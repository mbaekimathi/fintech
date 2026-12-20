import re
from decimal import Decimal

from django import forms

from paybill.models import CollectionMonitor, MoneyRequest, Supplier

FIELD = {"class": "field"}
SELECT = {"class": "select"}


class MoneyRequestForm(forms.ModelForm):
    class Meta:
        model = MoneyRequest
        fields = (
            "category",
            "destination_type",
            "destination",
            "account_ref",
            "amount",
            "reason",
        )
        widgets = {
            "category": forms.Select(attrs={**SELECT, "id": "id_money_category"}),
            "destination_type": forms.Select(
                attrs={**SELECT, "id": "id_money_destination_type"}
            ),
            "destination": forms.TextInput(
                attrs={
                    **FIELD,
                    "id": "id_money_destination",
                    "inputmode": "numeric",
                    "autocomplete": "off",
                    "placeholder": "Phone, paybill, or till",
                }
            ),
            "account_ref": forms.TextInput(
                attrs={
                    **FIELD,
                    "id": "id_money_account_ref",
                    "autocomplete": "off",
                    "placeholder": "Account number on that paybill",
                }
            ),
            "amount": forms.NumberInput(
                attrs={**FIELD, "min": "10", "step": "0.01", "id": "id_money_amount"}
            ),
            "reason": forms.TextInput(
                attrs={
                    **FIELD,
                    "id": "id_money_reason",
                    "placeholder": "Why is this transfer needed?",
                    "maxlength": "255",
                }
            ),
        }
        labels = {
            "category": "Expense category",
            "destination_type": "Transfer to",
            "destination": "Destination details",
            "account_ref": "Account number",
            "amount": "Amount (KES)",
            "reason": "Reason for transfer",
        }
        help_texts = {
            "account_ref": "Required when transferring to a paybill.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].required = True

    def clean_amount(self):
        amount = self.cleaned_data.get("amount")
        if amount is not None and amount < Decimal("10"):
            raise forms.ValidationError("M-Pesa payouts start at KES 10.")
        return amount

    def clean_destination(self):
        return re.sub(r"\D", "", self.cleaned_data.get("destination") or "")

    def clean_account_ref(self):
        return (self.cleaned_data.get("account_ref") or "").strip()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if len(reason) < 5:
            raise forms.ValidationError("Give a short reason (at least 5 characters).")
        return reason

    def clean(self):
        cleaned = super().clean()
        dest_type = cleaned.get("destination_type")
        destination = cleaned.get("destination") or ""
        account_ref = cleaned.get("account_ref") or ""
        if not dest_type or not destination:
            return cleaned

        if dest_type == MoneyRequest.DestinationType.PHONE:
            if not (
                (destination.startswith("254") and len(destination) == 12)
                or (destination.startswith("0") and len(destination) == 10)
                or len(destination) == 9
            ):
                self.add_error(
                    "destination",
                    "Enter a Kenyan mobile number such as 07XXXXXXXX or 2547XXXXXXXX.",
                )
            return cleaned

        if destination.startswith("254") or len(destination) >= 10:
            self.add_error(
                "destination",
                "That looks like a phone number. Choose Phone number, or enter a shortcode / till.",
            )
            return cleaned
        if len(destination) < 5 or len(destination) > 8:
            label = "till" if dest_type == MoneyRequest.DestinationType.TILL else "paybill"
            self.add_error("destination", f"Enter a valid {label} number (5–8 digits).")
            return cleaned
        if dest_type == MoneyRequest.DestinationType.PAYBILL and not account_ref:
            self.add_error("account_ref", "Enter the account number for that paybill.")
        return cleaned


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = (
            "name",
            "phone",
            "destination_type",
            "destination",
            "account_ref",
            "notes",
        )
        widgets = {
            "name": forms.TextInput(
                attrs={**FIELD, "placeholder": "e.g. Nakumatt Supplies Ltd"}
            ),
            "phone": forms.TextInput(
                attrs={
                    **FIELD,
                    "inputmode": "tel",
                    "autocomplete": "off",
                    "placeholder": "07XX XXX XXX (optional)",
                }
            ),
            "destination_type": forms.Select(attrs=SELECT),
            "destination": forms.TextInput(
                attrs={
                    **FIELD,
                    "inputmode": "numeric",
                    "autocomplete": "off",
                    "placeholder": "Phone, paybill, or till",
                }
            ),
            "account_ref": forms.TextInput(
                attrs={
                    **FIELD,
                    "autocomplete": "off",
                    "placeholder": "Account number on that paybill",
                }
            ),
            "notes": forms.TextInput(
                attrs={
                    **FIELD,
                    "autocomplete": "off",
                    "placeholder": "Optional — what they supply, terms, etc.",
                    "maxlength": "255",
                }
            ),
        }
        labels = {
            "name": "Supplier name",
            "phone": "Contact phone",
            "destination_type": "Pay via",
            "destination": "Payout number",
            "account_ref": "Paybill account no.",
            "notes": "Notes",
        }
        help_texts = {
            "destination": "Where money is sent when you pay this supplier.",
            "account_ref": "Required when paying a paybill.",
        }

    def clean_destination(self):
        from integrations.daraja_client import kenya_msisdn

        raw = (self.cleaned_data.get("destination") or "").strip()
        dest_type = self.cleaned_data.get("destination_type") or self.data.get(
            "destination_type"
        )
        if dest_type == MoneyRequest.DestinationType.PHONE:
            try:
                return kenya_msisdn(raw)
            except Exception as exc:
                raise forms.ValidationError(str(exc)) from exc
        return re.sub(r"\D", "", raw)

    def clean_account_ref(self):
        return (self.cleaned_data.get("account_ref") or "").strip()

    def clean(self):
        cleaned = super().clean()
        dest_type = cleaned.get("destination_type")
        destination = cleaned.get("destination") or ""
        if not dest_type or not destination:
            return cleaned

        if dest_type == MoneyRequest.DestinationType.PHONE:
            if not cleaned.get("phone"):
                cleaned["phone"] = destination
            cleaned["account_ref"] = ""
            return cleaned

        if destination.startswith("254") or len(destination) >= 10:
            self.add_error(
                "destination",
                "That looks like a phone number. Choose Phone number, or enter a paybill / till.",
            )
            return cleaned
        if len(destination) < 5 or len(destination) > 8:
            label = "till" if dest_type == MoneyRequest.DestinationType.TILL else "paybill"
            self.add_error("destination", f"Enter a valid {label} number (5–8 digits).")
            return cleaned
        if dest_type == MoneyRequest.DestinationType.PAYBILL:
            if not cleaned.get("account_ref"):
                self.add_error("account_ref", "Enter the account number for that paybill.")
        else:
            cleaned["account_ref"] = ""
        return cleaned


class SupplierPaymentForm(forms.Form):
    amount = forms.DecimalField(
        label="Amount (KES)",
        min_value=Decimal("10"),
        decimal_places=2,
        max_digits=12,
        error_messages={"min_value": "M-Pesa payouts start at KES 10."},
        widget=forms.NumberInput(
            attrs={**FIELD, "min": "10", "step": "1", "inputmode": "decimal"}
        ),
    )
    reason = forms.CharField(
        label="Reason",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                **FIELD,
                "autocomplete": "off",
                "placeholder": "What is this payment for?",
                "maxlength": "255",
            }
        ),
    )
    invoice_ref = forms.CharField(
        label="Invoice code",
        max_length=64,
        required=False,
        widget=forms.TextInput(
            attrs={
                **FIELD,
                "autocomplete": "off",
                "placeholder": "e.g. INV-0012 (optional)",
                "maxlength": "64",
            }
        ),
    )

    def clean_reason(self):
        return (self.cleaned_data.get("reason") or "").strip()

    def clean_invoice_ref(self):
        return (self.cleaned_data.get("invoice_ref") or "").strip()


class CollectionMonitorForm(forms.ModelForm):
    class Meta:
        model = CollectionMonitor
        fields = (
            "label",
            "account_type",
            "identifier",
            "account_ref",
            "auto_refresh",
            "use_hub_daraja",
            "daraja_consumer_key",
            "daraja_consumer_secret",
            "daraja_passkey",
            "daraja_shortcode",
        )
        widgets = {
            "label": forms.TextInput(attrs={**FIELD, "placeholder": "e.g. Main shop paybill"}),
            "account_type": forms.Select(attrs=SELECT),
            "identifier": forms.TextInput(
                attrs={
                    **FIELD,
                    "inputmode": "numeric",
                    "autocomplete": "off",
                    "placeholder": "Paybill, till, or phone",
                }
            ),
            "account_ref": forms.TextInput(
                attrs={
                    **FIELD,
                    "autocomplete": "off",
                    "placeholder": "Optional paybill account number",
                }
            ),
            "auto_refresh": forms.CheckboxInput(attrs={"class": "check"}),
            "use_hub_daraja": forms.CheckboxInput(attrs={"class": "check"}),
            "daraja_consumer_key": forms.TextInput(attrs={**FIELD, "autocomplete": "off"}),
            "daraja_consumer_secret": forms.PasswordInput(
                attrs={**FIELD, "autocomplete": "new-password"},
                render_value=True,
            ),
            "daraja_passkey": forms.PasswordInput(
                attrs={**FIELD, "autocomplete": "new-password"},
                render_value=True,
            ),
            "daraja_shortcode": forms.TextInput(attrs={**FIELD, "inputmode": "numeric"}),
        }
        labels = {
            "label": "Display name",
            "account_type": "Account type",
            "identifier": "Number",
            "account_ref": "Paybill account no.",
            "auto_refresh": "Auto-refresh live balance",
            "use_hub_daraja": "Use hub Daraja STK credentials",
            "daraja_consumer_key": "Consumer key (override)",
            "daraja_consumer_secret": "Consumer secret (override)",
            "daraja_passkey": "Lipa passkey (override)",
            "daraja_shortcode": "Lipa shortcode (override)",
        }
        help_texts = {
            "account_ref": "Optional. Extra paybill account label; collections use the unique collection code.",
            "auto_refresh": "Poll Safaricom when balance API is configured (same initiator as hub).",
            "use_hub_daraja": "When checked, STK uses hub Daraja setup but still tags payments with this account's collection code.",
            "daraja_shortcode": "Required when overriding credentials — the shortcode registered on your Daraja app.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("daraja_consumer_secret", "daraja_passkey"):
            self.fields[name].required = False

    def clean_identifier(self):
        from paybill.automation import normalize_monitor_identifier

        account_type = self.cleaned_data.get("account_type") or self.data.get("account_type")
        raw = self.cleaned_data.get("identifier") or ""
        if not account_type:
            return raw
        try:
            return normalize_monitor_identifier(account_type, raw)
        except Exception as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean_account_ref(self):
        return (self.cleaned_data.get("account_ref") or "").strip()

    def clean(self):
        cleaned = super().clean()
        account_type = cleaned.get("account_type")
        identifier = cleaned.get("identifier") or ""
        if not account_type or not identifier:
            return cleaned
        if account_type in (
            CollectionMonitor.AccountType.PAYBILL,
            CollectionMonitor.AccountType.TILL,
        ):
            if identifier.startswith("254") or len(identifier) >= 10:
                self.add_error(
                    "identifier",
                    "That looks like a phone number. Choose Phone number or enter a paybill/till.",
                )
            elif len(identifier) < 5 or len(identifier) > 8:
                label = "till" if account_type == CollectionMonitor.AccountType.TILL else "paybill"
                self.add_error("identifier", f"Enter a valid {label} number (5–8 digits).")
        elif account_type == CollectionMonitor.AccountType.PHONE:
            cleaned["account_ref"] = ""
        return cleaned


class CollectionMonitorPayoutForm(forms.ModelForm):
    class Meta:
        model = CollectionMonitor
        fields = (
            "auto_payout_enabled",
            "auto_payout_utility_first",
            "auto_payout_destination_type",
            "auto_payout_destination",
            "auto_payout_account_ref",
        )
        widgets = {
            "auto_payout_enabled": forms.CheckboxInput(attrs={"class": "check"}),
            "auto_payout_utility_first": forms.CheckboxInput(attrs={"class": "check"}),
            "auto_payout_destination_type": forms.Select(attrs={**SELECT, "class": "select select-compact"}),
            "auto_payout_destination": forms.TextInput(
                attrs={
                    **FIELD,
                    "autocomplete": "off",
                    "placeholder": "Phone, paybill, or till",
                }
            ),
            "auto_payout_account_ref": forms.TextInput(
                attrs={
                    **FIELD,
                    "autocomplete": "off",
                    "placeholder": "Paybill account no.",
                }
            ),
        }
        labels = {
            "auto_payout_enabled": "Auto-send after collection",
            "auto_payout_utility_first": "Move float first",
            "auto_payout_destination_type": "Send to",
            "auto_payout_destination": "Destination",
            "auto_payout_account_ref": "Paybill account no.",
        }

    def clean(self):
        from paybill.auto_payout import normalize_client_phone
        from paybill.models import MoneyRequest

        cleaned = super().clean()
        if not cleaned.get("auto_payout_enabled"):
            return cleaned

        dest_type = cleaned.get("auto_payout_destination_type") or MoneyRequest.DestinationType.PHONE
        raw = (cleaned.get("auto_payout_destination") or "").strip()
        if not raw:
            self.add_error("auto_payout_destination", "Enter where funds should be sent.")
            return cleaned

        digits = re.sub(r"\D", "", raw)
        if dest_type == MoneyRequest.DestinationType.PHONE:
            try:
                phone = normalize_client_phone(raw)
            except Exception as exc:
                self.add_error("auto_payout_destination", str(exc))
                return cleaned
            cleaned["auto_payout_destination"] = phone
            cleaned["auto_payout_phone"] = phone
            cleaned["auto_payout_account_ref"] = ""
        elif dest_type in (
            MoneyRequest.DestinationType.PAYBILL,
            MoneyRequest.DestinationType.TILL,
        ):
            if raw.startswith("254") or len(digits) >= 10:
                self.add_error(
                    "auto_payout_destination",
                    "Enter a paybill or till number, not a phone.",
                )
            elif len(digits) < 5 or len(digits) > 8:
                self.add_error("auto_payout_destination", "Enter a valid paybill/till (5–8 digits).")
            else:
                cleaned["auto_payout_destination"] = digits
                cleaned["auto_payout_phone"] = ""
            if dest_type == MoneyRequest.DestinationType.PAYBILL:
                ref = (cleaned.get("auto_payout_account_ref") or "").strip()
                if not ref:
                    self.add_error("auto_payout_account_ref", "Required for paybill payouts.")
            else:
                cleaned["auto_payout_account_ref"] = ""
        return cleaned

    def save(self, commit=True):
        from paybill.models import MoneyRequest as MR

        instance = super().save(commit=False)
        if instance.auto_payout_destination_type == MR.DestinationType.PHONE:
            instance.auto_payout_phone = instance.auto_payout_destination
        if commit:
            instance.save()
        return instance


class CollectionMonitorManualTransferForm(forms.Form):
    amount = forms.DecimalField(
        label="Amount (KES)",
        min_value=Decimal("10"),
        decimal_places=2,
        max_digits=12,
        error_messages={"min_value": "M-Pesa payouts start at KES 10."},
        widget=forms.NumberInput(
            attrs={**FIELD, "min": "10", "step": "1", "inputmode": "decimal", "id": "id_manual_transfer_amount"}
        ),
    )
    destination = forms.CharField(
        label="Phone",
        max_length=20,
        required=False,
        widget=forms.TextInput(
            attrs={
                **FIELD,
                "autocomplete": "off",
                "placeholder": "07XX XXX XXX (optional if saved above)",
                "inputmode": "tel",
                "id": "id_manual_transfer_destination",
            }
        ),
    )

    def __init__(self, *args, monitor: CollectionMonitor | None = None, **kwargs):
        self.monitor = monitor
        super().__init__(*args, **kwargs)
        if monitor and not self.data:
            if monitor.auto_payout_destination_type == MoneyRequest.DestinationType.PHONE:
                dest = (monitor.auto_payout_destination or monitor.auto_payout_phone or "").strip()
                if dest.startswith("254") and len(dest) == 12:
                    dest = "0" + dest[3:]
                if dest:
                    self.fields["destination"].initial = dest

    def _default_phone(self) -> str:
        if not self.monitor:
            return ""
        if self.monitor.auto_payout_destination_type != MoneyRequest.DestinationType.PHONE:
            return ""
        return (self.monitor.auto_payout_destination or self.monitor.auto_payout_phone or "").strip()

    def clean(self):
        from paybill.auto_payout import normalize_client_phone

        cleaned = super().clean()
        destination = (cleaned.get("destination") or "").strip() or self._default_phone()
        if not destination:
            self.add_error(
                "destination",
                "Enter a phone number, or save a phone client destination in payout rules above.",
            )
            return cleaned
        try:
            cleaned["destination"] = normalize_client_phone(destination)
        except Exception as exc:
            self.add_error("destination", str(exc))
        return cleaned
