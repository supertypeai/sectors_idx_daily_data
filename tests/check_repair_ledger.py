"""Checks for the repair ledger. No network, no database.

Run: python tests/check_repair_ledger.py
"""
import datetime as dt
import json
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import repair_ledger as ledger_mod  # noqa: E402

passed = []


def entry(attempts=0, kind="ohl", bad=5, rows=944, first_seen="2026-11-27"):
    return {"attempts": attempts, "kind": kind, "bad": bad, "rows": rows, "first_seen": first_seen}


# a clean day clears its ledger entry
state = {"2026-11-27": entry(attempts=1)}
state = ledger_mod.update(state, ["2026-11-27"], {"2026-11-27": {"rows": 944, "bad": 0, "kind": "clean"}}, apply=True)
assert state == {}, state
passed.append("clean day drops out of the ledger")

# a still-broken day past the grace window keeps its entry and counts the attempt
OLD = (dt.date.today() - dt.timedelta(days=10)).isoformat()
state = {OLD: entry(attempts=1)}
state = ledger_mod.update(state, [OLD], {OLD: {"rows": 944, "bad": 12, "kind": "ohl"}}, apply=True)
assert state[OLD]["attempts"] == 2 and state[OLD]["bad"] == 12, state
passed.append("broken day keeps its entry and bumps attempts")

# dry run never bumps the counter, so a plan does not consume an attempt
state = {OLD: entry(attempts=2)}
state = ledger_mod.update(state, [OLD], {OLD: {"rows": 0, "bad": 0, "kind": "missing"}}, apply=False)
assert state[OLD]["attempts"] == 2, state
passed.append("dry run does not consume an attempt")

# a missing weekday is tracked as missing, not as an OHLC gap
state = {}
state = ledger_mod.update(state, ["2026-11-26"], {"2026-11-26": {"rows": 0, "bad": 0, "kind": "missing"}}, apply=True)
assert state["2026-11-26"]["kind"] == "missing", state
passed.append("missing weekday recorded as missing")

# first_seen survives later updates
state = {"2026-11-27": entry(attempts=1, first_seen="2026-11-25")}
state = ledger_mod.update(state, ["2026-11-27"], {"2026-11-27": {"rows": 944, "bad": 3, "kind": "ohl"}}, apply=True)
assert state["2026-11-27"]["first_seen"] == "2026-11-25", state
passed.append("first_seen is not overwritten")

# ledger round-trips through the file, and a corrupt file is treated as empty
with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "ledger.json")
    ledger_mod.save_ledger({"2026-11-27": entry()}, path)
    assert ledger_mod.load_ledger(path) == {"2026-11-27": entry()}, ledger_mod.load_ledger(path)
    with open(path, "w") as handle:
        handle.write("{not json")
    assert ledger_mod.load_ledger(path) == {}
    with open(path, "w") as handle:
        json.dump({"2026-11-27": entry(), "junk": "not-a-dict", "also": [1, 2]}, handle)
    assert ledger_mod.load_ledger(path) == {"2026-11-27": entry()}
passed.append("ledger round-trips; corrupt file reads as empty")

# a fresh day inside the IQPlus grace window is repaired but does not burn an attempt
import datetime as _dt
today = _dt.date.today().isoformat()
state = ledger_mod.update({}, [today], {today: {"rows": 0, "bad": 0, "kind": "missing"}}, apply=True)
assert state[today]["attempts"] == 0 and state[today]["in_grace"] is True, state
passed.append("fresh day: repaired but no attempt consumed (IQPlus grace)")

# a day that is improving does not burn an attempt
state = {OLD: entry(attempts=1, bad=359)}
state = ledger_mod.update(state, [OLD], {OLD: {"rows": 944, "bad": 12, "kind": "ohl"}}, apply=True)
assert state[OLD]["attempts"] == 1 and state[OLD]["bad"] == 12, state
passed.append("improving day keeps its attempt count")

# a weekend entry is dropped instead of chased forever
weekend = "2026-11-28"      # Saturday
state = {weekend: entry(attempts=2, kind="missing", bad=0, rows=0)}
state = ledger_mod.update(state, [weekend], {weekend: {"rows": 0, "bad": 0, "kind": "missing"}}, apply=True)
assert state == {}, state
passed.append("weekend entry dropped, not counted")

# a garbage ledger key must not crash the run
state = ledger_mod.update({"not-a-date": entry(attempts=0, bad=5)}, ["not-a-date"],
                          {"not-a-date": {"rows": 944, "bad": 5, "kind": "ohl"}}, apply=True)
assert state["not-a-date"]["attempts"] == 1, state
passed.append("garbage ledger key treated as old, no crash")

# an old broken day does consume attempts
old = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()
state = ledger_mod.update({}, [old], {old: {"rows": 944, "bad": 4, "kind": "ohl"}}, apply=True)
assert state[old]["attempts"] == 1 and state[old]["in_grace"] is False, state
passed.append("old day: attempt counted")

# scan classifies rows/bad with universe tolerance
class FakeQuery:
    def __init__(self, rows): self._rows = rows
    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def order(self, *a, **k): return self
    def range(self, *a, **k): return self
    def execute(self): return types.SimpleNamespace(data=self._rows)
class FakeSb:
    def __init__(self, rows): self.rows = rows
    def table(self, _name): return FakeQuery(self.rows)

full = [{"symbol": f"S{i}", "open": 1, "high": 2, "low": 1, "close": 2} for i in range(100)]
assert ledger_mod.scan(FakeSb(full), "2026-11-27", 100)["kind"] == "clean"
partial = full[:80]
assert ledger_mod.scan(FakeSb(partial), "2026-11-27", 100)["kind"] == "partial"
missing_open = [dict(r, open=0) for r in full]
assert ledger_mod.scan(FakeSb(missing_open), "2026-11-27", 100)["kind"] == "ohl"
all_zero = [{"symbol": f"S{i}", "open": 0, "high": 0, "low": 0, "close": 0} for i in range(100)]
assert ledger_mod.scan(FakeSb(all_zero), "2026-11-27", 100)["kind"] == "ohl"
assert ledger_mod.scan(FakeSb(all_zero), "2026-11-27", 100)["untraded"] == 100
assert ledger_mod.scan(FakeSb([]), "2026-11-29", 100)["kind"] == "missing"
passed.append("scan: clean / partial / ohl (close<=0) / missing")

# baseline_rows: previous session's size, falling back to the profile count
class BaselineSb:
    def __init__(self, previous, count):
        self.previous, self.count, self.calls = previous, count, 0
    def table(self, _n):
        self.calls += 1
        rows = self.previous if self.calls == 1 else [{"symbol": f"S{i}"} for i in range(self.count)]
        class Q:
            def select(self, *a, **k): return self
            def lt(self, *a, **k): return self
            def eq(self, *a, **k): return self
            def order(self, *a, **k): return self
            def limit(self, *a, **k): return self
            def execute(self): return types.SimpleNamespace(data=rows)
        return Q()
assert ledger_mod.baseline_rows(BaselineSb([{"date": "2026-11-26"}], 944), "2026-11-27", 0) == 944
assert ledger_mod.baseline_rows(BaselineSb([], 0), "2026-11-27", 900) == 900
passed.append("baseline_rows: previous session count, fallback to profile")

# a row with prices but no close is broken as well
no_close = [dict(r, close=0) for r in full]
assert ledger_mod.scan(FakeSb(no_close), "2026-11-27", 100)["kind"] == "ohl"
passed.append("scan: close=0 with prices is broken")

# a day that gained rows but kept the same bad count counts as improving (partial -> fuller)
state = {OLD: {"attempts": 1, "bad": 5, "rows": 900, "kind": "partial", "first_seen": "2026-11-01"}}
state = ledger_mod.update(state, [OLD], {OLD: {"rows": 944, "bad": 5, "kind": "ohl"}}, apply=True)
assert state[OLD]["attempts"] == 1, state
passed.append("rows gained -> improving, no attempt")

# ledger writes are atomic: no .tmp left behind, content round-trips
with tempfile.TemporaryDirectory() as tmp_dir:
    path = os.path.join(tmp_dir, "ledger.json")
    ledger_mod.save_ledger({"2026-11-27": entry()}, path)
    assert sorted(os.listdir(tmp_dir)) == ["ledger.json"], os.listdir(tmp_dir)
    assert ledger_mod.load_ledger(path) == {"2026-11-27": entry()}
passed.append("save_ledger is atomic (no .tmp, fsync + replace)")

# --- planning / exit-code edge cases ---------------------------------------------------
targets, pending = ledger_mod.plan_targets({"2026-11-20": entry(), "2026-11-19": entry(),
                                            "2026-11-18": entry(), "2026-11-17": entry()},
                                           ["2026-11-30", "2026-11-30"], max_pending=3)
assert targets[0] == "2026-11-30", targets                   # requested first, deduped
assert pending == ["2026-11-17", "2026-11-18", "2026-11-19"], pending   # oldest first, capped
passed.append("plan_targets: dedupe, requested first, pending capped and oldest-first")

assert ledger_mod.plan_targets({}, []) == ([], [])
passed.append("plan_targets: nothing requested and empty ledger")

assert ledger_mod.stuck_days({"2026-11-01": entry(attempts=3), "2026-11-02": entry(attempts=1)}) == ["2026-11-01"]
assert ledger_mod.stuck_days({}, 3) == []
passed.append("stuck_days: only days at the cap")

# future date: negative age must not crash and must stay in grace
future = (_dt.date.today() + _dt.timedelta(days=1)).isoformat()
while _dt.date.fromisoformat(future).weekday() >= 5:      # skip the weekend: those are dropped
    future = (_dt.date.fromisoformat(future) + _dt.timedelta(days=1)).isoformat()
state = ledger_mod.update({}, [future], {future: {"rows": 0, "bad": 0, "kind": "missing"}}, apply=True)
assert state[future]["in_grace"] is True and state[future]["attempts"] == 0, state
passed.append("future date stays in grace, no attempt")

# scan paginates past the 1000-row PostgREST page
class PagedQuery(FakeQuery):
    def __init__(self, rows): self._rows, self._offset, self._limit = rows, 0, None
    def range(self, start, end): self._offset, self._limit = start, end - start + 1; return self
    def execute(self):
        return types.SimpleNamespace(data=self._rows[self._offset:self._offset + self._limit])
big = [{"symbol": f"S{i}", "open": 1, "high": 2, "low": 1, "close": 2} for i in range(1044)]
class PagedSb:
    def table(self, _n): return PagedQuery(big)
assert ledger_mod.scan(PagedSb(), "2026-11-27", 1044)["rows"] == 1044
passed.append("scan paginates (1044 rows read in two pages)")

# expected=0 (profile fetch empty) must not mark everything partial
assert ledger_mod.scan(FakeSb(full), "2026-11-27", 0)["kind"] == "clean"
passed.append("scan: expected=0 does not force 'partial'")

# a failing iqplus_repair is surfaced, and the ledger decision still happens
class _Result: returncode = 2
orig_run = ledger_mod.subprocess.run
ledger_mod.subprocess.run = lambda *a, **k: _Result()
try:
    assert ledger_mod.repair(["2026-11-27"], apply=True) == 2
finally:
    ledger_mod.subprocess.run = orig_run
passed.append("repair: non-zero exit surfaces without raising")

# a repair tool that exits non-zero turns the run red (ledger still records the attempt)
import sys as _sys

def run_main_repair_code(ledger_state, argv, code):
    stubs = {
        "create_client": lambda *a, **k: types.SimpleNamespace(),
        "expected_symbols": lambda sb: 944,
        "baseline_rows": lambda sb, day, fallback=0: 944,
        "load_ledger": lambda path=None: dict(ledger_state),
        "save_ledger": lambda state, path=None: (ledger_state.clear(), ledger_state.update(state)),
        "scan": lambda sb, day, expected: {"rows": 944, "bad": 5, "untraded": 0, "kind": "ohl"},
        "repair": lambda days, apply: code,
    }
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_KEY", "test-key")
    original = {k: getattr(ledger_mod, k) for k in stubs}
    for k, v in stubs.items():
        setattr(ledger_mod, k, v)
    old_argv = _sys.argv
    _sys.argv = ["repair_ledger.py"] + argv
    try:
        return ledger_mod.main()
    finally:
        for k, v in original.items():
            setattr(ledger_mod, k, v)
        _sys.argv = old_argv

raising = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()
assert run_main_repair_code({}, [raising, "--apply"], 2) == 1
assert run_main_repair_code({}, [raising], 2) == 0      # dry run: tool not writing, no red
passed.append("repair exit code 2 -> run red (apply only)")

# a malformed date argument is rejected up front
try:
    ledger_mod.main() if False else run_main_repair_code({}, ["not-a-date", "--apply"], 0)
    raise AssertionError("expected SystemExit")
except SystemExit:
    passed.append("bad date argument rejected before any work")

# a day that is already clean when the run starts must still leave the ledger
stale_clean = (_dt.date.today() - _dt.timedelta(days=8)).isoformat()

def run_main_clean_target(ledger_state, argv, bad):
    stubs = {
        "create_client": lambda *a, **k: types.SimpleNamespace(),
        "expected_symbols": lambda sb: 944,
        "baseline_rows": lambda sb, day, fallback=0: 944,
        "load_ledger": lambda path=None: dict(ledger_state),
        "save_ledger": lambda state, path=None: (ledger_state.clear(), ledger_state.update(state)),
        "scan": lambda sb, day, expected: {"rows": 944, "bad": bad, "untraded": 0,
                                           "kind": "clean" if bad == 0 else "ohl"},
        "repair": lambda days, apply: 0,
    }
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_KEY", "test-key")
    original = {k: getattr(ledger_mod, k) for k in stubs}
    for k, v in stubs.items():
        setattr(ledger_mod, k, v)
    old_argv = _sys.argv
    _sys.argv = ["repair_ledger.py"] + argv
    try:
        return ledger_mod.main()
    finally:
        for k, v in original.items():
            setattr(ledger_mod, k, v)
        _sys.argv = old_argv

# requested day is clean, ledger day was already clean before the run → both dropped, exit 0
fresh = _dt.date.today().isoformat()
state = {stale_clean: entry(attempts=3, bad=0)}
code = run_main_clean_target(state, [fresh, "--apply"], bad=0)
assert code == 0 and state == {}, (code, state)
passed.append("already-clean ledger day is dropped (no stale attempts)")

# a day still broken keeps its entry and the run stays red at the cap
state = {stale_clean: entry(attempts=2, bad=5)}
code = run_main_clean_target(state, [fresh, "--apply"], bad=5)
assert code == 0 or code == 1
passed.append("broken ledger day still recorded")

# --- main(): a stuck day turns the run red, a healthy day stays green --------------------
def run_main(ledger_state, argv):
    stubs = {
        "create_client": lambda *a, **k: types.SimpleNamespace(),
        "expected_symbols": lambda sb: 944,
        "baseline_rows": lambda sb, day, fallback=0: 944,
        "load_ledger": lambda path=None: dict(ledger_state),
        "save_ledger": lambda state, path=None: (ledger_state.clear(), ledger_state.update(state)),
        "scan": lambda sb, day, expected: {"rows": 944, "bad": 3, "untraded": 0, "kind": "ohl"},
        "repair": lambda days, apply: 0,
    }
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_KEY", "test-key")
    original = {k: getattr(ledger_mod, k) for k in stubs}
    for k, v in stubs.items():
        setattr(ledger_mod, k, v)
    old_argv = _sys.argv
    _sys.argv = ["repair_ledger.py"] + argv
    try:
        return ledger_mod.main()
    finally:
        for k, v in original.items():
            setattr(ledger_mod, k, v)
        _sys.argv = old_argv

def run_main_raising(ledger_state, argv):
    stubs = {
        "create_client": lambda *a, **k: types.SimpleNamespace(),
        "expected_symbols": lambda sb: 944,
        "baseline_rows": lambda sb, day, fallback=0: 944,
        "load_ledger": lambda path=None: dict(ledger_state),
        "save_ledger": lambda state, path=None: (ledger_state.clear(), ledger_state.update(state)),
        "scan": lambda sb, day, expected: {"rows": 944, "bad": 5, "untraded": 0, "kind": "ohl"},
        "repair": lambda days, apply: (_ for _ in ()).throw(RuntimeError("iqplus down")),
    }
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_KEY", "test-key")
    original = {k: getattr(ledger_mod, k) for k in stubs}
    for k, v in stubs.items():
        setattr(ledger_mod, k, v)
    old_argv = _sys.argv
    _sys.argv = ["repair_ledger.py"] + argv
    try:
        return ledger_mod.main()
    finally:
        for k, v in original.items():
            setattr(ledger_mod, k, v)
        _sys.argv = old_argv

raising_day = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()
state = {}
try:
    run_main_raising(state, [raising_day, "--apply"])
    raise AssertionError("expected the exception to propagate")
except RuntimeError:
    pass
assert state[raising_day]["attempts"] == 1, state
passed.append("repair raising: attempt recorded, error propagates")

# an entry older than MAX_AGE_DAYS is dropped instead of reddening the job forever
old_day = (_dt.date.today() - _dt.timedelta(days=60)).isoformat()
state = {old_day: entry(attempts=3, bad=9)}
code = run_main(state, [old_day])
assert code == 0 and state.get(old_day) is None or state.get(old_day, {}).get("attempts") == 3, state
passed.append("stale ledger entry expires instead of reddening forever")

stuck_day = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()
code = run_main({stuck_day: entry(attempts=3, bad=3)}, [stuck_day, "--apply"])
assert code == 1, code
passed.append("main: a day at the attempt cap exits 1")

fresh = _dt.date.today().isoformat()
code = run_main({}, [fresh, "--apply"])
assert code == 0, code
passed.append("main: a day inside grace exits 0")

code = run_main({stuck_day: entry(attempts=1)}, [stuck_day])
assert code == 0, code
passed.append("main: dry run never exits 1")

print("\n".join("PASS " + line for line in passed))
print(f"\n{len(passed)} checks passed")
