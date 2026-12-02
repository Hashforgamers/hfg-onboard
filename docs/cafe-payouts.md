# EOD cafe payouts

Super admin > Payouts shows, for one IST day, what Hash owes each cafe and lets you
record the bank transfer (UTR) or pay through RazorpayX.

## Numbers
Same rules as the cafe dashboard settlement report (`services/settlement_math.py`):
- Hash-collected rows (gateway, Hash wallet, Hash pass): Hash owes `amount - app_fee`.
- Cafe-collected rows (cash, UPI or card at desk, pay at cafe, ...): Hash owes `-app_fee`
  (the app fee is recovered from the payout).
- **Due now** = every unpaid row up to the chosen day, so missed days carry forward.
- Payouts are written to `payout_transactions` (status `SUCCESS`), which the cafe dashboard
  reads, and `cafe_payout_items` records which transactions each payout covered.

## Server setup (hfg-onboard)
- `PAYOUT_SECRETS_KEY`: 32+ random characters. Encrypts the RazorpayX key secret and
  webhook secret in the database. Needed before saving keys. Changing it means saving the keys again.
- `CRON_JOB_API_KEY`: required for the payout cron (the cron refuses to run without it).
- Tables are created on first use; the SQL is in `sql/20261201_cafe_payouts.sql`.

## Auto payout
1. In Payouts > Settings, add the RazorpayX key ID, key secret and RazorpayX account number,
   press Test, then turn on auto payout and pick the EOD time (IST).
2. Schedule `POST /api/cron/payouts/eod` every 10 to 15 minutes with header `X-Cron-Key`.
   It runs once per IST day after the EOD time, pays every cafe with verified bank details and
   money due above the minimum, and updates the status of payouts already in flight.
3. Optional: add a RazorpayX webhook to `POST /api/webhooks/razorpayx` for `payout.*` events
   with the same secret you saved as webhook secret, so statuses update instantly.

Only cafes whose bank details are marked verified are paid automatically. Failed or reversed
payouts release their bookings back to "due".
