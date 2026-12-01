"""Simulate private Gmail alerts from fictional morning briefs."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from .mail_reader import BriefConfigError, timestamp


def preview(report, checkpoint=None, *, enabled=True):
    """Return candidate notifications and an optionally reusable simulation checkpoint."""
    checkpoint = checkpoint or {"through": None, "active": {}}
    result = {"status": "disabled", "new": [], "retired": [], "checkpoint": checkpoint}
    if not enabled:
        return result
    if report["scope"]["adapter"] != "fixture" or report["case"] is not None:
        raise ValueError("Use a fictional morning brief for the notification simulation.")
    cases = report["scope"]["case_ids"]
    if checkpoint.get("cases", cases) != cases:
        raise ValueError("The checkpoint belongs to a different case scope.")
    result["status"] = "held"
    if report["coverage"] != "complete" or report["review"] or not report["verified_through"]:
        return result
    through = timestamp(report["verified_through"])
    if through != timestamp(report["requested_as_of"]):
        return result
    if checkpoint["through"] and through <= timestamp(checkpoint["through"]):
        result["status"] = "already_checked"
        return result

    active, notices = {}, []
    for action in report["ours"]:
        if action["state"] != "our_reply" or action["case"] not in cases:
            raise ValueError("The brief contains an invalid notification candidate.")
        source = max(action["sources"], key=lambda item: (timestamp(item["date"]), item["id"]))
        if timestamp(source["date"]) > through or action["id"] in active:
            raise ValueError("The notification candidate has invalid evidence.")
        fingerprint = sha256(json.dumps([action["id"], source["id"]]).encode()).hexdigest()
        active[action["id"]] = fingerprint
        if checkpoint["active"].get(action["id"]) != fingerprint:
            notices.append({"id": fingerprint, "case": action["case"],
                            "source_url": source["url"], "due_at": action["due_at"]})
    retired = sorted(set(checkpoint["active"].values()) - set(active.values()))
    return {"status": "preview", "new": notices, "retired": retired,
            "checkpoint": {"through": through.isoformat(), "cases": cases, "active": active}}


def simulate_delivery(result, config, previous=None):
    """Exercise a fictional private destination and return a separate receipt journal."""
    destination = config["destination"]
    operator = config["operator"]
    if (not operator or not destination["id"] or destination["private"] is not True
            or destination["members"] != [operator]):
        raise ValueError("The mock destination must be private and contain only the operator.")
    target = [destination["id"], operator]
    if previous and previous["target"] != target:
        raise ValueError("The receipt journal belongs to a different destination.")
    receipts = dict(previous["receipts"]) if previous else {}
    attempts = []
    if result["status"] != "disabled":
        for ref in config.get("observed_deliveries", []):
            if receipts.get(ref) == "unknown":
                receipts[ref] = "accepted"
        if result["status"] == "preview":
            outcome = config.get("next_outcome", "accepted")
            if outcome not in {"accepted", "unknown"}:
                raise ValueError("The simulated outcome must be accepted or unknown.")
            for candidate in result["new"]:
                ref = candidate["id"]
                if ref not in receipts:
                    receipts[ref] = outcome
                    attempts.append({"id": ref, "outcome": outcome})
    return {"target": target, "attempts": attempts, "receipts": receipts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brief", type=Path, required=True)
    parser.add_argument("--previous", type=Path, help="Output from the previous successful preview")
    parser.add_argument("--disabled", action="store_true", help="Hold notifications and the checkpoint")
    parser.add_argument("--mock-delivery", type=Path, help="Fictional destination and simulated receipt outcomes")
    args = parser.parse_args()
    try:
        report = json.loads(args.brief.read_text(encoding="utf-8"))
        previous = json.loads(args.previous.read_text(encoding="utf-8")) if args.previous else {}
        result = preview(report, previous.get("checkpoint"), enabled=not args.disabled)
        if args.mock_delivery:
            config = json.loads(args.mock_delivery.read_text(encoding="utf-8"))
            result["mock_delivery"] = simulate_delivery(result, config, previous.get("mock_delivery"))
        elif "mock_delivery" in previous:
            result["mock_delivery"] = previous["mock_delivery"]
        print(json.dumps(result, indent=2))
    except (OSError, KeyError, TypeError, ValueError, BriefConfigError) as error:
        print(f"Notification preview: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
