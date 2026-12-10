"""Run with:  python3 -m pytest -q tests   (or: python3 tests/test_guard.py)

Everything here is synthetic: invented workflow ids, names, tags and contacts. No network calls.
"""
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import guard  # noqa: E402

FIX = json.loads((Path(__file__).parent / "fixtures" / "definitions.json").read_text())
T0 = datetime(2026, 6, 10, 16, 0, tzinfo=timezone.utc)


def setup(tmp=None, now=T0, **extra):
    cfg = {"ghl_token": "test-token", "location_id": "loc-test", "timezone": "America/Chicago",
           "_base": tmp or tempfile.mkdtemp(), **extra}
    return guard.configure(cfg, now)


def wf(name, definition, status="published", wid="w1"):
    return guard.Flow({"id": wid, "name": name, "status": status}, {"def": definition})


# ------------------------------------------------------------------ rules
def test_spike():
    setup()
    assert guard.is_spike(5000, 3)            # bulk add into a quiet workflow
    assert guard.is_spike(300, 250)           # a big number always gets a look
    assert not guard.is_spike(40, 0)          # below the floor
    assert not guard.is_spike(120, 60)        # normal for a busy workflow


def test_spike_thresholds_come_from_config():
    setup(thresholds={"spike_min": 10, "spike_always": 20})
    assert guard.is_spike(20, 100)
    assert not guard.is_spike(9, 0)
    setup()


def test_name_dates():
    setup()
    assert guard.name_dates("Payment reminders 1/2") == []
    assert guard.name_dates("Partner 2 nurture") == []
    assert guard.name_dates("Spring Sale 2026 part 3 Oct 23")[0].month == 10
    assert guard.name_dates("Promo Nov30 B")[0].day == 30
    assert guard.name_dates("Holiday promo 2024") == [guard.date(2024, 12, 31)]


def test_archived_and_expired():
    setup()
    f = wf("(To Archive) old summer promo", FIX["branchy"])
    f.judge(set())
    assert any("named to archive" in r for r in f.stale)
    f = wf("Webinar reminders", FIX["dated"])  # waits until Mar 14 / Mar 15 2024
    f.judge(set())
    assert any("fixed date" in r and "Mar 15 2024" in r for r in f.stale)
    quiet = dict(FIX["dated"], actions=[a for a in FIX["dated"]["actions"] if a["type"] not in guard.SEND])
    assert wf("Webinar reminders", quiet).sends == []  # no messages, never stale


def test_dated_name_passed():
    setup()
    f = wf("Flash sale Mar 3 2025", FIX["branchy"])
    f.judge(set())
    assert any("name is dated Mar 03 2025" in r for r in f.stale)
    f = wf("Flash sale Jun 9", FIX["branchy"])  # inside the grace days
    f.judge(set())
    assert f.stale == []


def test_live_feeds_stale():
    setup()
    f = wf("Checkout", FIX["branchy"])
    f.judge({"wf-feeder-target"})
    assert any("stale workflow" in r for r in f.stale)


def test_stale_propagates_through_judge_all():
    setup()
    old = guard.Flow({"id": "wf-feeder-target", "name": "Reminders 2024", "status": "published"}, {"def": FIX["dated"]})
    live = guard.Flow({"id": "wf-checkout", "name": "Checkout", "status": "published"}, {"def": FIX["branchy"]})
    flows = {"wf-feeder-target": old, "wf-checkout": live}
    guard.judge_all(flows)
    assert old.stale and any("stale workflow" in r for r in live.stale)


def test_triggers():
    setup()
    f = wf("x", FIX["branchy"])
    assert f.tags_trig == {"spring-list"} and f.active_trig
    assert not wf("x", dict(FIX["dated"], triggers=[])).active_trig


def test_sends_ahead_follows_edges_branches_and_gotos():
    setup()
    f = wf("x", FIX["branchy"])

    def ids(step):
        return {s["id"] for s in f.sends_ahead(step)}

    sms = {"sms-1", "sms-2"}
    # if/else at the top: both email branches, then the link-click wait leads on to the SMS path
    assert ids("if-top") == {"email-a", "email-b"} | sms
    # the link-click wait: only the SMS path still sends (the other path ends in hand-offs)
    assert ids("wait-click") == sms
    assert ids("path-click") == sms        # a wait path id (edge branch) as the logged step
    assert ids("path-noclick") == set()
    # the email in branch 1 jumps back (goto) to the wait, so the SMS are still ahead
    assert ids("email-a") == sms
    # the last SMS jumps back to the if/else after the wait, whose paths all end without a send
    assert ids("sms-2") == set()
    assert ids("added_to_workflow") == {"email-a", "email-b"} | sms   # just enrolled: everything
    assert f.unknown_steps == 0
    assert ids("some-internal-node") == {"email-a", "email-b"} | sms  # unknown step: assume all (safe side)
    assert f.unknown_steps == 1


# ------------------------------------------------------------------ the enrollments ledger
def ev(minutes, ws, typ, status=None, step="s", source=None, contact=None):
    e = {"id": f"{ws}-{typ}-{minutes}", "createdAt": (T0 + timedelta(minutes=minutes)).isoformat(timespec="milliseconds")
         .replace("+00:00", "Z"), "workflowStatusId": ws, "contactId": contact or f"c{ws}", "stepId": step,
         "type": typ, "status": status or typ, "meta": {}}
    if source:
        e["meta"]["addedSource"] = {"source": source}
    return e


class FakeReader:
    """Serves `events` newest-first, 2 per page, with a cursor like /logs."""

    def __init__(self, events):
        self.events = sorted(events, key=lambda e: e["createdAt"], reverse=True)
        self.pages = 0

    def logs_page(self, wid, cursor):
        self.pages += 1
        i = cursor["i"] if cursor else 0
        rows = self.events[i:i + 2]
        return rows, ({"i": i + 2} if i + 2 < len(self.events) else None)


def test_ledger_spike_backfill_and_topup():
    history = [ev(0, "a", "added_to_workflow"), ev(1, "a", "wait_time", "waiting", step="w1"),
               ev(2, "b", "added_to_workflow"), ev(3, "b", "email", "success", step="e1"),
               ev(4, "b", "remove_from_workflow", "finished", step="e1")]
    bulk = [ev(60 + i, f"n{i}", "added_to_workflow", source="bulk_action") for i in range(3)]
    rd = FakeReader(history + bulk)
    L, added, reached, _ = guard.read_logs(rd, "w", None, T0 + timedelta(minutes=30), 100)
    assert len(added) == 3 and reached and guard.added_by(added) == "bulk_action x3"
    assert not L["complete"] and L["bf"]  # older history left for backfill
    guard.backfill(rd, "w", L, 100)
    assert L["complete"]
    live = {k: v for k, v in L["ws"].items() if not v[5]}
    assert set(live) == {"a", "n0", "n1", "n2"} and live["a"][1] == "w1"  # b finished, a waits at w1
    # next run: only the new events are read; an old event re-read doesn't resurrect anything
    rd2 = FakeReader(history + bulk + [ev(90, "a", "wait_finished", step="w1"),
                                       ev(91, "a", "remove_from_workflow", "finished", step="e2")])
    L, added, reached, pages = guard.read_logs(rd2, "w", L, T0 + timedelta(minutes=80), 100)
    assert added == [] and reached and pages <= 3
    guard.backfill(rd2, "w", L, 100)
    assert "a" not in L["ws"] and "b" not in L["ws"]


def test_ledger_gap_reloads():
    old = [ev(i, f"x{i}", "added_to_workflow") for i in range(10)]
    L = {"wm": old[-1]["createdAt"], "bf": None, "complete": True,
         "ws": {"ghost": ["c", "s", "wait_time", "waiting", old[0]["createdAt"], False]}}
    newer = [ev(100 + i, f"y{i}", "added_to_workflow") for i in range(10)]
    L, added, reached, pages = guard.read_logs(FakeReader(old + newer), "w", L, T0 + timedelta(minutes=99), 2)
    assert not reached and pages == 2
    assert not L["complete"] and L["bf"] and "ghost" not in L["ws"]  # couldn't reach the watermark: start over


def test_ended():
    assert guard.ended({"type": "remove_from_workflow", "status": "finished"})
    assert guard.ended({"type": "email", "status": "success", "meta": {"removedFrom": {"type": "goal_action"}}})
    assert not guard.ended({"type": "wait_time", "status": "waiting", "meta": {}})


# ------------------------------------------------------------------ contacts still queued
def ledger_with(entries):
    return {"complete": True, "wm": None, "bf": None,
            "ws": {f"ws{i}": [cid, step, "wait_time", status, "2026-06-01T00:00:00.000Z", False]
                   for i, (cid, step, status) in enumerate(entries)}}


def test_check_contacts_stale_draft_and_unqualified():
    setup()
    stale = guard.Flow({"id": "wf-old", "name": "Reminders 2024", "status": "published"}, {"def": FIX["dated"]})
    draft = guard.Flow({"id": "wf-draft", "name": "Nurture", "status": "draft"}, {"def": FIX["branchy"]})
    live = guard.Flow({"id": "wf-live", "name": "Nurture live", "status": "published"}, {"def": FIX["branchy"]})
    flows = {f.id: f for f in (stale, draft, live)}
    guard.judge_all(flows)
    ledger = {"wf-old": ledger_with([("c1", "wait-day1", "waiting")]),
              "wf-draft": ledger_with([("c2", "wait-click", "paused"), ("c3", "sms-2", "paused")]),
              "wf-live": ledger_with([("c4", "wait-click", "waiting"), ("c5", "wait-click", "waiting")])}
    issues = {}

    def issue(key, sev, f, title, detail=""):
        issues[key] = {"sev": sev, "wf": f.id, "title": title}

    tags = {"c4": ["spring-list"], "c5": ["other"]}
    guard.check_contacts(flows, ledger, issue, lambda cid: {"tags": tags.get(cid, [])})
    assert issues["stale-queue:wf-old"]["sev"] == "crit"
    assert issues["paused:wf-draft"]["title"].startswith("1 contacts paused")  # c3 has nothing ahead
    assert issues["unqualified:wf-live"]["title"].startswith("1 contacts")      # c5 lost the tag
    assert "bigq:wf-live" not in issues


# ------------------------------------------------------------------ a whole run against a fake HighLevel
def fake_api(workflows, logs, fail=False):
    def http(url, headers, data=None):
        if fail:
            raise guard.FetchError(f"{url.split('?')[0]}: 401 invalid token")
        path = url.split("services.leadconnectorhq.com")[1].split("?")[0]
        if path == "/workflows/search":
            return {"workflows": workflows, "total": len(workflows)}
        if path.endswith("/definition"):
            wid = path.split("/")[2]
            return {"definition": FIX["branchy"] if wid == "wf-promo" else FIX["dated"]}
        if path.endswith("/logs"):
            return {"logs": logs.get(path.split("/")[2], []), "nextCursor": None}
        if path.startswith("/contacts/"):
            return {"contact": {"tags": ["spring-list"]}}
        raise AssertionError(path)
    return http


def bulk_logs(n):
    return [ev(-1 - i / 100, f"ws{i}", "added_to_workflow", source="bulk_action", contact=f"c{i}") for i in range(n)]


def test_run_flags_bulk_add_and_ok_silences_it(monkeypatch=None):
    tmp = tempfile.mkdtemp()
    setup(tmp)
    workflows = [{"id": "wf-promo", "name": "Spring promo", "status": "published", "updatedAt": "1"},
                 {"id": "wf-webinar", "name": "Webinar reminders", "status": "published", "updatedAt": "1"}]
    old_http, old_gap = guard.http, guard.S.log_gap
    guard.http = fake_api(workflows, {"wf-promo": bulk_logs(400)})
    try:
        guard.S.log_gap = 0
        issues, stats = guard.run(dry=True, force_full=True, force_fast=False, backfill_pages=None)
        assert issues["spike:wf-promo"]["sev"] == "crit"
        assert "bulk_action x400" in issues["spike:wf-promo"]["detail"]
        assert issues["stale:wf-webinar"]["sev"] == "warn"
        report = (Path(tmp) / "data" / "report.md").read_text()
        assert "Critical" in report and "Spring promo" in report
        assert not (Path(tmp) / "data" / "state.json").exists()  # dry run keeps no state

        guard.mark_ok(["wf-promo", "--until", "2026-06-30", "--note", "planned"])
        issues, _ = guard.run(dry=True, force_full=True, force_fast=False, backfill_pages=None)
        assert "spike:wf-promo" not in issues
    finally:
        guard.http, guard.S.log_gap = old_http, old_gap


def test_api_failure_is_loud():
    tmp = tempfile.mkdtemp()
    cfg = Path(tmp) / "config.json"
    cfg.write_text(json.dumps({"ghl_token": "bad", "location_id": "loc-test"}))
    old = guard.http
    guard.http = fake_api([], {}, fail=True)
    try:
        code = guard.main(["--config", str(cfg), "--dry-run"])
    finally:
        guard.http = old
    assert code == 2
    report = (Path(tmp) / "data" / "report.md").read_text()
    assert "could not read HighLevel" in report and "401" in report


def test_missing_settings_exit_2():
    tmp = tempfile.mkdtemp()
    cfg = Path(tmp) / "config.json"
    cfg.write_text(json.dumps({"ghl_token": ""}))
    import os
    saved = {k: os.environ.pop(k, None) for k in ("GHL_TOKEN", "GHL_LOCATION_ID")}
    try:
        assert guard.main(["--config", str(cfg)]) == 2
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_alert_dedupes_criticals():
    setup()
    sent = []
    old = guard.send_webhook
    guard.send_webhook = sent.append
    try:
        guard.S.webhook = "https://example.invalid/hook"
        state = {}
        issues = {"spike:w": {"sev": "crit", "wf": "w", "name": "Promo", "title": "500 contacts enrolled", "detail": ""}}
        guard.alert(issues, state)
        guard.alert(issues, state)  # same run window: no repeat
        assert sum("possible mass send" in t for t in sent) == 1
        guard.alert({}, state)      # resolved: forgotten, so a recurrence alerts again
        assert "spike:w" not in state["alerted"]
    finally:
        guard.send_webhook = old


def test_ok_works_with_config_before_or_after():
    for order in ("before", "after"):
        tmp = tempfile.mkdtemp()
        cfg = Path(tmp) / "config.json"
        cfg.write_text(json.dumps({"ghl_token": "t", "location_id": "loc-test"}))
        tail = ["ok", "wf-1", "--until", "2999-01-01", "--note", "planned"]
        argv = (["--config", str(cfg)] + tail) if order == "before" else (tail + ["--config", str(cfg)])
        old, guard.http = guard.http, None  # an `ok` must never reach HighLevel
        try:
            assert guard.main(argv) == 0
        finally:
            guard.http = old
        ok = json.loads((Path(tmp) / "data" / "allowlist.json").read_text())["workflows"]
        assert ok["wf-1"]["until"] == "2999-01-01" and ok["wf-1"]["note"] == "planned"
        assert not (Path(tmp) / "data" / "report.md").exists()  # no guard run happened


def test_bad_input_exits_2_without_traceback():
    tmp = tempfile.mkdtemp()
    cfg = Path(tmp) / "config.json"
    cfg.write_text(json.dumps({"ghl_token": "t", "location_id": "loc-test"}))
    for bad in (["ok", "wf-1", "--until", "2026-13-45"], ["ok", "wf-1", "--until"], ["ok", "wf-1", "--until", "2000-01-01"],
                ["ok"], ["--backfill", "lots", "--dry-run"]):
        assert guard.main(bad + ["--config", str(cfg)]) == 2, bad
    assert not (Path(tmp) / "data" / "allowlist.json").exists()
    assert guard.main(["--config", str(Path(tmp) / "nope.json")]) == 2
    assert guard.main(["--dryrun", "--config", str(cfg)]) == 2  # a typo must not start a live run
    assert not (Path(tmp) / "data" / "report.md").exists()
    assert guard.main(["--help"]) == 0
    (Path(tmp) / "broken.json").write_text("{not json")
    assert guard.main(["--config", str(Path(tmp) / "broken.json")]) == 2
    (Path(tmp) / "tz.json").write_text(json.dumps({"timezone": "Mars/Olympus"}))
    assert guard.main(["--config", str(Path(tmp) / "tz.json")]) == 2


def test_digest_retried_when_slack_fails():
    setup(now=datetime(2026, 6, 10, 20, 0, tzinfo=timezone.utc))
    old = guard.send_webhook

    def down(text):
        raise guard.FetchError("Slack webhook failed: refused")
    guard.send_webhook = down
    try:
        guard.S.webhook = "https://example.invalid/hook"
        state = {}
        warn = {"stale:w": {"sev": "warn", "wf": "w", "name": "Old promo", "title": "still published", "detail": ""}}
        guard.alert(warn, state)
        assert "digest_day" not in state  # not marked sent, so next run tries again
        sent = []
        guard.send_webhook = sent.append
        guard.alert(warn, state)
        assert state.get("digest_day") and any("to review" in t for t in sent)
    finally:
        guard.send_webhook = old


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("all passed")
