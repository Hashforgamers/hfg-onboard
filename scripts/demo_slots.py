"""Nightly rolling slot window for the demo cafes (run by .github/workflows/demo-slots.yml).

    DATABASE_URI=... DEMO_CLEANUP_ENABLED=true python scripts/demo_slots.py --apply

Builds a minimal Flask app (no blueprints or workers) so the slot generator can use
db.session. Without --apply, or without DEMO_CLEANUP_ENABLED=true, it is a dry run:
the work runs in a rolled-back transaction and only the report is printed.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask  # noqa: E402

from db.extensions import db  # noqa: E402


def main(argv):
    from services.demo_slots import refresh_demo_slots, slots_enabled

    apply = "--apply" in argv
    if apply and not slots_enabled():
        print("DEMO_CLEANUP_ENABLED is not true: running as a dry run.")
        apply = False
    uri = os.environ.get("DATABASE_URI")
    if not uri:
        print("DATABASE_URI is not set.", file=sys.stderr)
        return 2
    app = Flask("demo_slots")
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
    db.init_app(app)
    with app.app_context():
        report = refresh_demo_slots(apply=apply)
    print(json.dumps(report, indent=2, default=str))
    return 0 if all(v.get("success") for v in report["vendors"]) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
