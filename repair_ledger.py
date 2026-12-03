"""Repair only the trading days that are actually broken.

The daily scrape writes a fresh day, and OHLC gaps are filled from IQPlus later. IQPlus
publishes ~2 trading days behind, so the repair that runs the same night always finds nothing
for the fresh day, and doing a fixed "last N days" sweep every day burns requests for days
that are already clean.

This ledger keeps the list instead:
  * a day is added when its rows are missing or its OHLC is broken,
  * a day is dropped as soon as a repair pass leaves it clean,
  * a day that survives MAX_ATTEMPTS passes fails the run, so a stuck day cannot hide.

Run from the repo root:
  python repair_ledger.py 2026-11-30            # plan only (dry run)
  python repair_ledger.py 2026-11-30 --apply    # repair today + any pending day
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import date
from zoneinfo import ZoneInfo

from supabase import create_client

LEDGER_PATH = os.getenv("REPAIR_LEDGER", "data_incomplete/idx_daily_repair_ledger.json")
MAX_ATTEMPTS = 3
MAX_PENDING = 3          # never chase more than this many old days in one run
# IQPlus publishes ~2 TRADING days behind, and a Friday repair is first retried on Monday, so
# the window is calendar days with weekend headroom: a day is repaired every run but only
# consumes an attempt once it is older than this.
GRACE_DAYS = 4
PARTIAL_RATIO = 0.9      # below this share of the baseline a day counts as partial, not full
MAX_AGE_DAYS = 45        # a day this old can no longer be repaired from IQPlus: stop chasing it
JAKARTA = ZoneInfo("Asia/Jakarta")     # trading days are Jakarta days, not container days


def _age_days(day: str) -> int:
    try:
        return (today_jakarta() - date.fromisoformat(day)).days
    except ValueError:
        return MAX_AGE_DAYS + 1


def today_jakarta() -> date:
    """The trading calendar's "today"; the container runs in UTC and drifts a day at 17:00Z."""
    from datetime import datetime
    return datetime.now(JAKARTA).date()


def load_ledger(path: str = LEDGER_PATH) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def save_ledger(ledger: dict, path: str = LEDGER_PATH) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as handle:
        json.dump(ledger, handle, indent=1, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def baseline_rows(sb, day: str, fallback: int = 0) -> int:
    """Row count of the previous session with data: the honest size for this day.

    The active-company profile drifts (IPOs, delistings), so comparing a day against it marks
    normal days as partial; the previous session is what the day should look like.
    """
    previous = (sb.table("idx_daily_data").select("date")
                .lt("date", day).order("date", desc=True).limit(5).execute().data)
    counts = []
    for row in previous:
        rows = (sb.table("idx_daily_data").select("symbol").eq("date", row["date"]).execute().data)
        counts.append(len(rows))
    return max(counts) if counts and max(counts) else fallback


def scan(sb, day: str, expected: int) -> dict:
    """What is wrong with one day: rows missing, untraded rows, or OHLC still zero/empty."""
    rows, offset = [], 0
    while True:
        page = (sb.table("idx_daily_data")
                .select("symbol,open,high,low,close")
                .eq("date", day).order("symbol")
                .range(offset, offset + 999).execute().data)
        rows += page
        if len(page) < 1000:
            break
        offset += 1000
    def all_zero(r):
        return not any((r.get(k) or 0) > 0 for k in ("open", "high", "low", "close"))

    untraded = sum(1 for r in rows if all_zero(r))
    bad = sum(1 for r in rows
              if not (r.get("open") or 0) > 0 or not (r.get("high") or 0) > 0
              or not (r.get("low") or 0) > 0 or not (r.get("close") or 0) > 0)
    if not rows:
        kind = "missing"
    elif expected and len(rows) < expected * PARTIAL_RATIO:
        kind = "partial"
    else:
        # All-zero rows count as broken on purpose: a halted *market* writes no rows at all,
        # while all-zero rows mean the scrape wrote prices it does not have.
        kind = "ohl" if bad else "clean"
    return {"rows": len(rows), "bad": bad, "untraded": untraded, "kind": kind}


def expected_symbols(sb) -> int:
    return len(sb.table("idx_active_company_profile").select("symbol").execute().data)


def repair(days: list[str], apply: bool) -> int:
    """One IQPlus pass over `days`; --fill-missing also invents rows for a missing day."""
    command = [sys.executable, "iqplus_repair.py", *days, "--fill-missing"]
    if apply:
        command.append("--apply")
    result = subprocess.run(command, check=False)
    if result.returncode != 0:
        # The repair tool failed loudly; the rescan below decides what to record, but the
        # operator should see why the day did not move.
        print(f"iqplus_repair exited {result.returncode} for {', '.join(days)}", file=sys.stderr)
    return result.returncode


def update(ledger: dict, days: list[str], after: dict, apply: bool) -> dict:
    """Record what is still broken after the pass, and drop what is clean."""
    today = today_jakarta().isoformat()
    for day in days:
        entry = ledger.get(day, {})
        kind = after[day]["kind"]
        if kind == "clean":
            ledger.pop(day, None)
            continue
        # A day inside the IQPlus grace window is still publishing: repair it, but do not
        # count the pass as a failed attempt, or every fresh day would go red on day two.
        try:
            parsed = date.fromisoformat(day)
            age_days = (today_jakarta() - parsed).days
        except ValueError:      # hand-edited/garbage key: treat as old, never crash the run
            parsed, age_days = None, GRACE_DAYS + 1
        if parsed is not None and parsed.weekday() >= 5:
            ledger.pop(day, None)      # weekend: there is no session to repair, so stop chasing
            continue
        in_grace = age_days <= GRACE_DAYS
        # Attempts count *failed* passes only: a day that is improving (fewer broken rows than
        # last time) is still publishing, and failing the run on that would be wrong.
        previous_bad = int(entry.get("bad", 0) or 0)
        previous_rows = int(entry.get("rows", 0) or 0)
        # only a *measured* gain counts: a fresh entry has no previous row count to beat
        improved = after[day]["bad"] < previous_bad or (previous_rows > 0
                                                        and after[day]["rows"] > previous_rows)
        bump = 1 if (apply and not in_grace and not improved) else 0
        ledger[day] = {
            "attempts": int(entry.get("attempts", 0)) + bump,
            "in_grace": in_grace,
            "kind": kind,
            "rows": after[day]["rows"],
            "bad": after[day]["bad"],
            "first_seen": entry.get("first_seen", today),
        }
    return ledger


def plan_targets(ledger: dict, days: list[str], max_pending: int = MAX_PENDING) -> tuple[list[str], list[str]]:
    """(targets, pending): the requested days first (deduped, ordered), then the ledger's."""
    requested = list(dict.fromkeys(d for d in days if d))
    pending = sorted(d for d in ledger if d not in requested)[:max_pending]
    return requested + pending, pending


def stuck_days(ledger: dict, max_attempts: int = MAX_ATTEMPTS) -> list[str]:
    """Days that already used up their attempts; the run goes red while one of these exists."""
    return sorted(d for d, e in ledger.items() if int(e.get("attempts", 0)) >= max_attempts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Repair the trading days that are still broken")
    parser.add_argument("days", nargs="*", help="trading days to consider, YYYY-MM-DD")
    parser.add_argument("--apply", action="store_true", help="write repairs (default: dry run)")
    parser.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS)
    args = parser.parse_args()

    for day in args.days:
        try:
            date.fromisoformat(day)
        except ValueError:
            raise SystemExit(f"bad date {day!r}, expected YYYY-MM-DD")

    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    universe = expected_symbols(sb)
    ledger = load_ledger()
    expired = [d for d in ledger
               if d not in args.days and _age_days(d) > MAX_AGE_DAYS]
    for day in expired:
        print(f"{day}: older than {MAX_AGE_DAYS} days, dropped from the ledger (needs a manual repair)")
        ledger.pop(day, None)
    if expired and args.apply:
        save_ledger(ledger)

    targets, pending = plan_targets(ledger, args.days)
    if not targets:
        print("nothing to repair")
        return 0

    baseline = {d: baseline_rows(sb, d, universe) for d in targets}
    before = {d: scan(sb, d, baseline[d]) for d in targets}
    for day in targets:
        state = before[day]
        source = "ledger" if day in pending else "requested"
        print(f"{day} {source}: rows={state['rows']}/{baseline[day]} bad={state['bad']} "
              f"untraded={state['untraded']} -> {state['kind']}")

    broken = [d for d in targets if before[d]["kind"] != "clean"]
    if not broken:
        ledger = update(ledger, targets, before, args.apply)
        if args.apply:
            save_ledger(ledger)
        print("all target days are clean; nothing to repair")
        return 0

    print(f"repairing {', '.join(broken)} via IQPlus ({'apply' if args.apply else 'dry run'})")
    repair_code = 0
    try:
        repair_code = repair(broken, args.apply)
        after = {d: scan(sb, d, baseline[d]) for d in broken}
    except Exception:
        # The pass itself broke (network, DB, subprocess): record the attempt and re-raise so the
        # job is red *and* the ledger knows, instead of retrying forever without a trace.
        if args.apply:
            for day in broken:
                entry = ledger.setdefault(day, {"attempts": 0,
                                                "first_seen": today_jakarta().isoformat()})
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                entry["last_error"] = "repair pass raised"
            save_ledger(ledger)
        raise
    for day in broken:
        if after[day]["kind"] == "missing":
            # Still nothing after a repair pass: either a market holiday or IQPlus has no bars
            # for that day yet. Chasing it would turn every holiday red, so it leaves the ledger.
            print(f"{day}: still no rows after repair - treated as no-session, dropped from ledger")
            after[day]["kind"] = "clean"
    # Record every target, not only the ones that were broken at scan time: a day that was
    # already clean (repaired earlier, or healed between runs) has to leave the ledger too,
    # otherwise a clean day with old attempts would keep the run red forever.
    final = {d: (after[d] if d in after else before[d]) for d in targets}
    ledger = update(ledger, targets, final, args.apply)
    if args.apply:
        save_ledger(ledger)
    for day in broken:
        state = after[day]
        entry = ledger.get(day, {})
        grace = " (grace, no attempt counted)" if entry.get("in_grace") else ""
        print(f"{day} after: rows={state['rows']}/{baseline[day]} bad={state['bad']} "
              f"-> {state['kind']} (attempts {entry.get('attempts', 0)}){grace}")

    stuck = stuck_days(ledger, args.max_attempts)
    if stuck and args.apply:
        print(f"still broken after {args.max_attempts} attempts: {', '.join(stuck)}", file=sys.stderr)
        return 1
    if repair_code and args.apply:
        print(f"iqplus_repair exited {repair_code}; see its output above", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
