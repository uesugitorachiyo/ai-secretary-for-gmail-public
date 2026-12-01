"""Run the documented fictional acceptance scenario with an authenticated local agent."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "fixtures/gmail_brief/demo.json"


def invoke(runner, module, cutoff, *args, exit_code=0):
    command = [sys.executable, "-B", "-m", module, *args,
               "--runner", runner, "--config", str(CONFIG), "--as-of", cutoff]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=210)
    report = json.loads(result.stdout) if result.stdout else {}
    if result.returncode != exit_code:
        issues = report.get("issues") or report.get("issue") or result.stderr.strip()
        raise RuntimeError(f"{runner}: unexpected exit {result.returncode} at {cutoff}: {issues}")
    return report


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(runner):
    for cutoff, group, decisive in (
        ("2026-11-06T16:00:00Z", "ours", {"pine": "Pine1", "maple": "Maple1", "cove": "Cove1"}),
        ("2026-11-07T16:00:00Z", "theirs", {"pine": "Pine2"}),
    ):
        report = invoke(runner, "okf_memory.cli", cutoff, "morning-brief", "--format", "json")
        require(report["coverage"] == "complete" and not report["review"], "Morning coverage is incomplete.")
        tracked = {"pine", "maple", "cove"}
        require({a["case"] for a in report[group] if a["case"] in tracked} == decisive.keys(),
                "The focused morning list has missing or unexpected actions.")
        for case, source_id in decisive.items():
            require(any(a["case"] == case and any(s["id"] == source_id and s["url"].endswith(f"/{source_id}.txt")
                        for s in a["sources"]) for a in report[group]), f"{case} lacks its decisive original.")
        if group == "theirs":
            require([a["case"] for a in report["ours"] if a["case"] in tracked] == ["cove"],
                    "Only Cove should remain on our reply list among the three cases.")
            require(not any(a["case"] == "maple" for a in report["ours"] + report["theirs"]),
                    "Maple should be closed.")
    print(f"{runner}: morning reply ownership and source links verified", flush=True)

    before = "2026-11-04T08:09:00Z"
    correction = "2026-11-04T08:10:00Z"
    args = ("case-status", "--case", "atlas", "--attachment-name", "Q17.pdf", "--reply-preview", "--format", "json")
    atlas = invoke(runner, "okf_memory.cli", correction, *args)
    facts = atlas["attachment_facts"]
    evidence = " ".join(fact["quote"] for fact in facts)
    require(atlas["coverage"] == "complete" and len(atlas["ours"]) == 2,
            "Atlas should still owe both a confirmation and an approval.")
    require({row["due_at"] for row in atlas["ours"]} == {None, "2026-11-09"},
            "Only the approval should carry the corrected November 9 deadline.")
    require("USD 3650" in evidence and "12 business days" in evidence and all(
        f["page"] == 1 and f["source"]["id"] == "M04" and f["source"]["url"].endswith("/M04.txt")
        for f in facts), "Atlas PDF evidence is missing or incorrect.")
    require(atlas["reply_preview"]["status"] == "for_review", "Atlas should have a local reply preview.")
    print(f"{runner}: competing Atlas actions, PDF evidence and reply preview verified", flush=True)

    with tempfile.TemporaryDirectory(prefix="oam-acceptance-") as path:
        arguments = ("--case", "atlas", "--store", path)
        start = invoke(runner, "okf_memory.case_card", before, *arguments)
        update = invoke(runner, "okf_memory.case_card", correction, *arguments)
        quiet = invoke(runner, "okf_memory.case_card", correction, *arguments)
        require((start["new_bodies_read"], update["new_bodies_read"], quiet["new_bodies_read"]) == (2, 1, 0),
                "Atlas card read counts should progress from initial to incremental to quiet.")
        require(start["revision"] < update["revision"] == quiet["revision"] and
                start["revision"] in update["prior_revisions"], "The Atlas revision chain did not persist.")
        full_actions = {(a["id"], a["state"], a["due_at"]) for a in atlas["ours"]}
        card_actions = {(a["id"], a["state"], a["due_at"]) for a in update["actions"] if a["state"] == "our_reply"}
        require(full_actions == card_actions, "The new Atlas card differs from the full read.")
        held = invoke(runner, "okf_memory.case_card", "2026-11-10T00:00:00Z", *arguments, exit_code=3)
        require(held["current_status"] == "unknown" and held["last_verified"]["revision"] == update["revision"],
                "Incomplete coverage must hold the last verified card.")
    print(f"{runner}: full and incremental Atlas agreement, revision history and coverage failure verified",
          flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", choices=("claude", "codex", "antigravity"), required=True)
    run(parser.parse_args().runner)
