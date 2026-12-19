
## Rolling slot window for the demo cafes

`.github/workflows/demo-slots.yml` runs `scripts/demo_slots.py` every night at
00:05 IST (18:35 UTC). For each demo cafe (`DEMO_VENDOR_IDS`, default 41 and 98) it:

1. deletes `VENDOR_<id>_SLOT` rows dated before today or after today + 2, and past
   `cafe_slot_reservations` rows;
2. clears today .. today + 2 and rebuilds them at full capacity from the cafe's saved
   schedule, with the same generator as the slot cron
   (`VendorService.extend_vendor_slot_window`).

Other cafes and the setup tables (games, slots, schedules) are never touched.

Switch it on (GitHub → hfg-onboard → Settings → Secrets and variables → Actions):

- secret `DEMO_CLEANUP_DATABASE_URI`: the prod database URI (`postgresql+psycopg2://…`);
- variable `DEMO_CLEANUP_ENABLED=true`: without it the job is skipped;
- variable `DEMO_CLEANUP_APPLY=true`: without it the job only reports (dry run, in a
  rolled-back transaction).

Run it by hand from Actions → "Demo cafes rolling slots" → Run workflow (tick
"apply" to write). Locally:
`DATABASE_URI=... DEMO_CLEANUP_ENABLED=true python scripts/demo_slots.py --apply`.
