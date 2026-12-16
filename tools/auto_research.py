#!/usr/bin/env python3
"""Persistent, bounded, scheduled Wikimedia research. Never auto-approves artwork."""
import argparse
import csv
import json
import os
import pathlib
import signal
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from commons_tifo import search
from triage_candidates import assess

ROOT = pathlib.Path("Data/research_batches")
ROOT.mkdir(parents=True, exist_ok=True)
STATE = ROOT / "world_progress.json"
RESULTS = ROOT / "world_candidates.jsonl"
ERRORS = ROOT / "world_errors.jsonl"
RESOLVED = ROOT / "world_resolved_errors.jsonl"
CATALOG = ROOT / "seed_40.json"

# Keep enough of the 60-minute GitHub job for committing and pushing.
# A slow Commons search must never consume the whole job.
RUN_BUDGET_SECONDS = 35 * 60
CLUB_BUDGET_SECONDS = 8 * 60

def bounded_search(club_name):
    """Finish a complete club search or raise so it remains eligible for retry."""
    def expired(signum, frame):
        raise TimeoutError("Commons club search exceeded its time budget")
    previous_handler = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, CLUB_BUDGET_SECONDS)
    try:
        return list(search(club_name, limit=3))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)

def append_jsonl(path, data):
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")

def main():
    deadline = time.monotonic() + RUN_BUDGET_SECONDS
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--catalog", default=str(CATALOG))
    args = parser.parse_args()
    if not 1 <= args.count <= 150:
        parser.error("count must be 1..150")
    catalog_path = pathlib.Path(args.catalog)
    if catalog_path.is_dir():
        parts = sorted(catalog_path.glob("part_*.json"))
        if len(parts) != 43:
            raise RuntimeError(f"Expected 43 catalog parts; found {len(parts)}. Refusing incomplete scan.")
        clubs = []
        for part in parts:
            clubs.extend(json.loads(part.read_text(encoding="utf-8")))
        if len(clubs) != 42757:
            raise RuntimeError(f"Expected 42757 clubs; got {len(clubs)}")
        global STATE, RESULTS, ERRORS, RESOLVED
        STATE = ROOT / "world_progress.json"
        RESULTS = ROOT / "world_candidates.jsonl"
        ERRORS = ROOT / "world_errors.jsonl"
        RESOLVED = ROOT / "world_resolved_errors.jsonl"
    else:
        clubs = json.loads(catalog_path.read_text(encoding="utf-8"))
    if isinstance(clubs, dict):
        clubs = clubs["clubs"]
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"next_index": 0, "processed": 0, "errors": 0, "candidates": 0}
    catalog_id = "world-42757-v1" if catalog_path.is_dir() else "seed-40-v1"
    if state.get("catalog_id") != catalog_id:
        state = {"next_index": 0, "processed": 0, "errors": 0, "candidates": 0, "catalog_id": catalog_id}
    start = state["next_index"]
    now = datetime.now(timezone.utc).isoformat()
    # Preserve the append-only error log; track successful retries separately.
    failed = {}
    if ERRORS.exists():
        for line in ERRORS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                if entry.get("retry_needed"):
                    failed[entry["index"]] = entry
    if RESOLVED.exists():
        for line in RESOLVED.read_text(encoding="utf-8").splitlines():
            if line.strip():
                failed.pop(json.loads(line)["index"], None)
    # Rotate retries so one persistently failing club cannot starve all others.
    # Store the cursor with progress; do not rewrite historical error records.
    if failed:
        pending = sorted(failed)
        cursor = int(state.get("retry_cursor", 0))
        index = pending[cursor % len(pending)]
        state["retry_cursor"] = cursor + 1
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        club = clubs[index]
        now_retry = datetime.now(timezone.utc).isoformat()
        try:
            found = 0
            for item in bounded_search(club["name"]):
                item["club_id"] = club["uid"]
                item["women"] = club.get("women", False)
                decision = assess(item)
                append_jsonl(RESULTS, {**item, "triage_status": decision["status"],
                    "triage_reason": decision["reason"], "auto_approved": False,
                    "searched_at": now_retry})
                found += 1
            append_jsonl(RESOLVED, {"index": index, "uid": club["uid"],
                "resolved_at": now_retry, "candidates": found})
            failed.pop(index, None)
            state["errors"] = max(0, state["errors"] - 1)
            state["candidates"] += found
            state["updated_at"] = now_retry
            STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print("RETRY OK", index, club["name"], found, flush=True)
        except Exception as exc:
            print("RETRY PENDING", index, club["name"], str(exc), flush=True)
    if start >= len(clubs):
        if state.get("errors", 0) == 0 and not failed:
            print("COMPLETE: all", len(clubs), "clubs processed; no open errors")
        else:
            print("PENDING: all catalog entries scanned, but retries remain")
        return
    consecutive_failures = 0
    for index in range(start, min(start + args.count, len(clubs))):
        if time.monotonic() >= deadline:
            print("TIME BUDGET: saving completed work before job timeout", flush=True)
            break
        if consecutive_failures >= 2:
            print("BACKOFF: saving progress and deferring further searches", flush=True)
            break
        club = clubs[index]
        found = 0
        try:
            # Search output is only a candidate. Same names can denote men's/women's clubs.
            for item in bounded_search(club["name"]):
                item["club_id"] = club["uid"]
                item["women"] = club.get("women", False)
                decision = assess(item)
                append_jsonl(RESULTS, {**item, "triage_status": decision["status"], "triage_reason": decision["reason"],
                                       "auto_approved": False, "searched_at": now})
                found += 1
            consecutive_failures = 0
            print("OK", index, club["name"], found, flush=True)
        except Exception as exc:
            append_jsonl(ERRORS, {"index": index, "uid": club["uid"], "name": club["name"],
                                  "error": str(exc), "searched_at": now, "retry_needed": True})
            state["errors"] += 1
            consecutive_failures += 1
            print("FAILED", index, club["name"], str(exc), flush=True)
        state["next_index"] = index + 1
        state["processed"] += 1
        state["candidates"] += found
        state["total_clubs"] = len(clubs)
        state["updated_at"] = now
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        time.sleep(3)
    print("PROGRESS", state["next_index"], "/", len(clubs), "candidates", state["candidates"], "errors", state["errors"], flush=True)

if __name__ == "__main__":
    main()
