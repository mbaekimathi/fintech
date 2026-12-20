# NEXUS Ledger — project notes

## M-Pesa / Daraja float model (verified)

A paybill org has internal buckets visible via AccountBalance:

- **Utility** — customer C2B/STK collections land here.
- **Working (MMF)** — B2B payouts (`BusinessPayBill`, `BusinessBuyGoods`) debit this.
- **B2C (phone payouts)** debit the **utility** bucket — collections fund B2C directly.
- Float moves use `/mpesa/b2b/v1/paymentrequest` with `PartyA == PartyB == shortcode`:
  - `BusinessTransferFromUtilityToMMF` → utility → working (funds B2B).
  - `BusinessTransferFromMMFToUtility` → working → utility (funds B2C).
- `DarajaClient.float_move` / `utility_to_working` / `working_to_utility` wrap these.

## Payout logic

- `paybill/auto_payout.py` sends payouts **directly** — no mandatory float pre-move.
- If a payout fails with insufficient balance (result code `1`), the matching
  float move is queued once and the payout retries on its success callback
  (`continue_auto_payout_chain` / `continue_money_request_float_retry` in
  `integrations/callbacks.py`).
- `CollectionMonitor.auto_payout_utility_first` is opt-in: pre-funds the bucket
  the destination debits (direction via `float_move_for_destination`).

## Performance notes

- `AppSettings.load()` and `DarajaConfig.load()` are cached per request
  (`core.models.request_scoped_singleton`, reset on `request_started` /
  `request_finished`, invalidated by `save()`). Do NOT mutate them via
  `QuerySet.update()` — that bypasses invalidation.
- `permission_flags_for_user` memoizes `EmployeePermissions` flags on the user
  instance; `User.refresh_from_db()` and `permissions.save()` refresh it.
- `money_request_by_ledger_reference(entries)` only fetches requests referenced
  by the given entries — pass the page's entries, never omit the argument.

## Verify changes

```bash
python manage.py test paybill integrations core
python manage.py makemigrations
```

Known pre-existing failures (fail on HEAD too): `test_admin_dashboard_unchanged`,
`test_app_settings_page_and_sidebar_link`, `test_approve_skips_app_pin_when_person_toggle_off`.
