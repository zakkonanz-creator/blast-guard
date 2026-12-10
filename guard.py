#!/usr/bin/env python3
"""Blast guard: catch a mass email or SMS from a HighLevel sub-account before it goes out by mistake.

Read-only. It never changes anything in HighLevel and never messages a contact. Rules only, no AI model.

Every run reads every workflow in one sub-account through the HighLevel Workflows API v3 (Private
Integration Token) and decides two things:

1. Should this workflow still be live? A published workflow with email/SMS steps is STALE when
   - it is named "To Archive", "test" or "copy", or
   - every fixed date in it (Wait-until-date steps, literal event start dates) is in the past, or
   - its name carries a date that has passed (e.g. "Oct 23", "11/26", "2024") and nothing in it is in the future, or
   - it adds contacts to a stale workflow that sends (a live checkout feeding last year's reminders).
   A draft is a problem when contacts sit in it with a send ahead (publishing it again sends to them).

2. Should these contacts still be in it? For contacts waiting with an email/SMS ahead:
   - in a stale published workflow: none should be (critical)
   - the tag that enrolled them has since been removed (they no longer qualify)
   And for new enrollments since the last run: a sudden spike into a sending workflow is the shape of a
   bulk action gone wrong (critical, with the numbers and who added them, so it can be paused in time).

Usage:
    python3 guard.py                  # normal run (fast pass every time, full scan when due)
    python3 guard.py --dry-run        # print the report, send no Slack alert, don't save state
    python3 guard.py --full           # force the full scan
    python3 guard.py --fast           # force a fast pass (spikes + enrollment top-up only)
    python3 guard.py --full --backfill 3000   # allow more log pages when loading history (first run)
    python3 guard.py ok <workflowId> --until 2026-12-31 --note "planned holiday sale"
    python3 guard.py --config path/to/config.json ...

Exit codes: 0 = nothing critical, 1 = critical issues found, 2 = could not read HighLevel or bad config.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    sys.exit("blast guard needs Python 3.9 or newer")

HERE = Path(__file__).resolve().parent
API = "https://services.leadconnectorhq.com"
USER_AGENT = "blast-guard/1.0"

DEFAULTS = {
    "ghl_token": "",
    "location_id": "",
    "timezone": "America/New_York",
    "app_url": "https://app.gohighlevel.com",
    "data_dir": "data",
    "report_path": "data/report.md",
    "slack_webhook_url": "",
    "digest_hour": 8,
    "thresholds": {
        "spike_min": 50,
        "spike_always": 300,
        "spike_factor": 5,
        "big_queue": 1000,
        "contact_checks": 150,
        "realert_hours": 2,
        "full_scan_minutes": 55,
        "log_gap_seconds": 0.9,
        "topup_pages": 400,
        "backfill_pages": 300,
        "name_date_grace_days": 3,
    },
}

SEND = {"email", "sms", "whatsapp_v2"}
NAME_STALE = re.compile(r"to archive|\btest\b|\bcopy\b|\(copy\)", re.I)
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
NAME_DATE = re.compile(r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
                       r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?![a-z])\.?\s*(\d{1,2})(?!\d)(?:st|nd|rd|th)?"
                       r"(?:\s*[-–]\s*(\d{1,2})(?!\d))?(?:,?\s+(20\d\d))?|\b(\d{1,2})/(\d{1,2})(?:/(20\d\d|\d\d))?\b|\b(20[12]\d)\b",
                       re.I)
# log events that mean the enrollment is over
END_TYPES = {"remove_from_workflow", "contact_merged", "contact_deleted", "workflow_finished"}
END_STATUSES = {"finished", "removed", "completed"}


# ------------------------------------------------------------------ settings
class Settings:
    """Everything configurable. Module code reads `S`; configure() replaces it."""

    def __init__(self, cfg: dict, now: Optional[datetime] = None):
        th = dict(DEFAULTS["thresholds"], **(cfg.get("thresholds") or {}))
        self.token = cfg.get("ghl_token") or ""
        self.location = cfg.get("location_id") or ""
        self.tz = ZoneInfo(cfg.get("timezone") or DEFAULTS["timezone"])
        self.app_url = (cfg.get("app_url") or DEFAULTS["app_url"]).rstrip("/")
        base = Path(cfg.get("_base") or HERE)
        self.data = base / (cfg.get("data_dir") or DEFAULTS["data_dir"])
        self.report = base / (cfg.get("report_path") or DEFAULTS["report_path"])
        self.webhook = cfg.get("slack_webhook_url") or ""
        self.digest_hour = int(cfg.get("digest_hour", DEFAULTS["digest_hour"]))
        self.spike_min = int(th["spike_min"])
        self.spike_always = int(th["spike_always"])
        self.spike_factor = float(th["spike_factor"])
        self.big_queue = int(th["big_queue"])
        self.contact_checks = int(th["contact_checks"])
        self.realert = timedelta(hours=float(th["realert_hours"]))
        self.full_every = timedelta(minutes=float(th["full_scan_minutes"]))
        self.log_gap = float(th["log_gap_seconds"])
        self.topup_pages = int(th["topup_pages"])
        self.backfill_pages = int(th["backfill_pages"])
        self.name_grace = timedelta(days=int(th["name_date_grace_days"]))
        self.now = now or datetime.now(timezone.utc)
        self.today = self.now.astimezone(self.tz).date()

    def link(self, wid: str) -> str:
        return f"{self.app_url}/v2/location/{self.location}/automation/workflow/{wid}"


S = Settings({})


def configure(cfg: dict, now: Optional[datetime] = None) -> Settings:
    global S
    S = Settings(cfg, now)
    return S


def load_config(path: Optional[str]) -> dict:
    """config.json (or --config / BLAST_GUARD_CONFIG), then env vars on top."""
    p = Path(path or os.environ.get("BLAST_GUARD_CONFIG") or HERE / "config.json")
    cfg: dict = {}
    if p.exists():
        cfg = json.loads(p.read_text())
        cfg["_base"] = str(p.resolve().parent)
    env = {"GHL_TOKEN": "ghl_token", "GHL_LOCATION_ID": "location_id", "SLACK_WEBHOOK_URL": "slack_webhook_url",
           "BLAST_GUARD_TIMEZONE": "timezone"}
    for k, field in env.items():
        if os.environ.get(k):
            cfg[field] = os.environ[k]
    return cfg


def when(d: datetime, fmt: str) -> str:
    """strftime without the platform-specific %-d / %-I."""
    d = d.astimezone(S.tz)
    return (d.strftime(fmt).replace("{d}", str(d.day)).replace("{I}", str(int(d.strftime("%I")))))


# ------------------------------------------------------------------ reading HighLevel (Workflows API v3)
class FetchError(Exception):
    pass


def http(url: str, headers: dict, data: Optional[dict] = None) -> dict:
    last = ""
    for attempt in range(5):
        time.sleep(0.12)  # HighLevel allows ~100 requests per 10 s per sub-account, shared with your other tools
        req = urllib.request.Request(url, headers={**headers, "User-Agent": USER_AGENT, "Accept": "application/json",
                                                   "Content-Type": "application/json"},
                                     data=json.dumps(data).encode() if data is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode(errors="replace")
            last = f"{e.code} {body}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            raise FetchError(f"{url.split('?')[0]}: {last}")
        except Exception as e:  # network trouble: retry, then give up loudly
            last = str(e)
            time.sleep(2 ** attempt)
    raise FetchError(f"{url.split('?')[0]}: {last}")


class Reader:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_log = 0.0
        self.calls = Counter()

    def headers(self, version: str) -> dict:
        return {"Authorization": f"Bearer {S.token}", "Version": version}

    def v3(self, path: str, data: Optional[dict] = None, logs: bool = False) -> dict:
        if logs:
            with self.lock:  # one /logs call at a time, spaced: that endpoint rate-limits quickly
                wait = self.last_log + S.log_gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last_log = time.time()
        sep = "&" if "?" in path else "?"
        self.calls["logs" if logs else "definition" if "/definition" in path else "other"] += 1
        return http(f"{API}{path}{sep}locationId={S.location}", self.headers("v3"), data)

    def workflows(self) -> List[dict]:
        out, off = [], 0
        while True:
            r = self.v3("/workflows/search", {"limit": 100, "offset": off})
            out += r.get("workflows") or []
            off += 100
            if off >= (r.get("total") or 0) or not r.get("workflows"):
                return out

    def definition(self, w: dict) -> dict:
        """v3 definition (actions, edges, triggers), cached per updatedAt so a run only re-reads what changed."""
        cache = S.data / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        f = cache / f"{re.sub(r'[^A-Za-z0-9_-]', '_', w['id'])}.json"
        if f.exists():
            c = json.loads(f.read_text())
            if c.get("key") == w.get("updatedAt"):
                return c
        try:
            d = self.v3(f"/workflows/{w['id']}/definition").get("definition") or {}
        except FetchError as e:
            if " 404 " not in f" {e} ":  # search can list an id whose definition 404s; treat it as empty
                raise
            d = {"missing": True}
        c = {"key": w.get("updatedAt"), "version": d.get("version"), "def": d}
        f.write_text(json.dumps(c))
        return c

    def logs_page(self, wid: str, cursor: Optional[dict]) -> Tuple[list, Optional[dict]]:
        q = f"/workflows/{wid}/logs?limit=100"
        if cursor:
            q += "&action=next&" + urllib.parse.urlencode(cursor)
        r = self.v3(q, logs=True)
        return r.get("logs") or [], r.get("nextCursor")

    def contact(self, cid: str) -> dict:
        self.calls["contacts"] += 1
        return http(f"{API}/contacts/{cid}", self.headers("2021-07-28")).get("contact") or {}


def parse(s) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


# ------------------------------------------------------------------ enrollments ledger (from the logs)
def ended(e: dict) -> bool:
    return (e.get("type") in END_TYPES or e.get("status") in END_STATUSES
            or bool((e.get("meta") or {}).get("removedFrom")))


def apply(L: dict, e: dict, floor: Optional[str]) -> None:
    """Keep each enrollment's latest event. Order-independent: newest createdAt wins, an end wins a tie.
    Once a workflow's history is fully loaded, events older than the previous watermark were already counted."""
    ws, c = e.get("workflowStatusId"), e.get("createdAt") or ""
    if not ws or (floor and c < floor):
        return
    end = ended(e)
    cur = L["ws"].get(ws)
    if cur is None or c > cur[4] or (c == cur[4] and end and not cur[5]):
        L["ws"][ws] = [e.get("contactId"), e.get("stepId"), e.get("type"), e.get("status"), c, end]


def read_logs(rd, wid: str, L: Optional[dict], since: datetime, budget: int) -> Tuple[dict, list, bool, int]:
    """Top up one workflow's ledger from the newest logs (down to its watermark) and collect the
    added_to_workflow events newer than `since`. Returns (ledger, added events, reached `since`?, pages used)."""
    since_iso = since.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    L = L or {"wm": None, "bf": None, "complete": False, "ws": {}}
    had_wm = L["wm"]
    floor = had_wm if L["complete"] else None  # only skip old events once the history is whole
    stop = min(since_iso, had_wm) if had_wm else since_iso
    added, seen, cursor, pages, nxt, reached, end = [], [], None, 0, None, False, False
    while pages < budget:
        rows, nxt = rd.logs_page(wid, cursor)
        pages += 1
        seen += rows
        for e in rows:
            if (e.get("createdAt") or "") > since_iso and e.get("type") == "added_to_workflow":
                added.append(e)
            apply(L, e, floor)
        if not rows or not nxt:
            reached = end = True
            break
        if (rows[-1].get("createdAt") or "") < stop:
            reached = True
            break
        cursor = nxt
    if had_wm and not reached:
        # couldn't get back to the watermark (a gap): start this workflow's history again from what was just read
        L = {"wm": None, "bf": None, "complete": False, "ws": {}}
        for e in seen:
            apply(L, e, None)
    if not L["wm"]:  # first read (or a reload): everything older than this is backfill
        L["complete"], L["bf"] = end, (None if end else nxt)
    newest = seen[0].get("createdAt") if seen else None
    if newest and (not L["wm"] or newest > L["wm"]):
        L["wm"] = newest
    return L, added, reached or end, pages


def backfill(rd, wid: str, L: dict, budget: int) -> int:
    """Keep loading older history for a workflow whose ledger isn't whole yet. Returns pages used."""
    pages = 0
    while pages < budget and not L["complete"]:
        if not L.get("bf"):
            L["complete"] = True
            break
        rows, nxt = rd.logs_page(wid, L["bf"])
        pages += 1
        for e in rows:
            apply(L, e, None)
        if not rows or not nxt:
            L["complete"], L["bf"] = True, None
        else:
            L["bf"] = nxt
    if L["complete"]:
        L["ws"] = {k: v for k, v in L["ws"].items() if not v[5]}  # drop finished enrollments
    return pages


# ------------------------------------------------------------------ the rules
class Flow:
    """One workflow from its v3 definition: actions + edges {from, to, branch} + triggers."""

    def __init__(self, w: dict, c: dict):
        self.w, self.id, self.name, self.status = w, w["id"], w.get("name") or w["id"], w.get("status")
        d = c["def"] if isinstance(c.get("def"), dict) else {}
        self.T = [a for a in d.get("actions") or [] if isinstance(a, dict) and a.get("id")]
        # v3 has no on/off flag on triggers; a listed trigger counts as active
        self.trig = [t for t in d.get("triggers") or [] if isinstance(t, dict)]
        self.active_trig = [t for t in self.trig if t.get("active", True) and not t.get("deleted")]
        self.by = {t["id"]: t for t in self.T}
        self.sends = [t for t in self.T if t.get("type") in SEND]
        self.succ: Dict[str, set] = defaultdict(set)
        into = set()
        for e in d.get("edges") or []:
            if isinstance(e, dict) and e.get("from") and e.get("to"):
                self.succ[e["from"]].add(e["to"])
                into.add(e["to"])
                if e.get("branch"):  # a branch / wait-path id can be a goto target or a logged step
                    self.succ[e["branch"]].add(e["to"])
        for t in self.T:
            a = t.get("attributes") or {}
            if t.get("type") == "goto" and a.get("targetNodeId"):
                self.succ[t["id"]].add(a["targetNodeId"])
        self.roots = [t["id"] for t in self.T if t["id"] not in into] or [t["id"] for t in self.T[:1]]
        self.adds_to = set()
        for t in self.T:
            if t.get("type") == "add_to_workflow":
                ids = (t.get("attributes") or {}).get("workflow_id")
                self.adds_to |= {i for i in (ids if isinstance(ids, list) else [ids]) if i}
        self.tags_trig = {str(v).lower() for t in self.active_trig if t.get("type") == "contact_tag"
                          for cnd in t.get("conditions") or [] if "remov" not in str(cnd.get("title", "")).lower()
                          for v in (cnd.get("value") if isinstance(cnd.get("value"), list) else [cnd.get("value")]) if v}
        self._ahead: Dict[str, list] = {}
        self.unknown_steps = 0
        self.stale: List[str] = []

    def sends_ahead(self, step_id: str) -> list:
        """Email/SMS steps reachable after `step_id` (a logged stepId)."""
        if step_id not in self._ahead:
            if step_id in self.by or step_id in self.succ:
                start, incl = [step_id], False
            elif step_id in ("added_to_workflow", "contact_merged"):
                start, incl = self.roots, True  # just enrolled: everything from the top is ahead
            else:
                # a step id the definition doesn't show (e.g. an if/else's internal condition node): assume
                # anything can still be sent, the safe side for a blast guard
                self.unknown_steps += 1
                start, incl = self.roots, True
            seen, stack, out = set(), list(start), []
            if incl:
                seen |= set(start)
                out += [self.by[s] for s in start if s in self.by and self.by[s].get("type") in SEND]
            while stack:
                for y in self.succ.get(stack.pop(), ()):
                    if y not in seen:
                        seen.add(y)
                        stack.append(y)
                        if y in self.by and self.by[y].get("type") in SEND:
                            out.append(self.by[y])
            self._ahead[step_id] = out
        return self._ahead[step_id]

    def fixed_dates(self) -> List[datetime]:
        out = []
        for t in self.T:
            a = t.get("attributes") or {}
            if t.get("type") == "wait" and a.get("type") == "specific_date" and a.get("specificDate"):
                try:
                    h = int(a.get("specificTimeHour") or 0) % 12 + (12 if str(a.get("specificTimePeriod")).upper() == "PM" else 0)
                    d = datetime.fromisoformat(a["specificDate"]).replace(hour=h, minute=int(a.get("specificTimeMinute") or 0),
                                                                         tzinfo=S.tz)
                    out.append(d)
                except (ValueError, TypeError):
                    pass
            if t.get("type") == "event_start_date":
                v = str(a.get("value") or "")
                d = parse(v) if "{{" not in v else None
                if d:
                    out.append(d if d.tzinfo else d.replace(tzinfo=S.tz))
        return out

    def judge(self, stale_ids: set) -> None:
        """Fill self.stale with the reasons this workflow should no longer be live."""
        r = []
        if not self.sends:
            self.stale = r
            return
        m = NAME_STALE.search(self.name)
        if m:
            r.append("named " + m.group(0).strip("()").lower())
        fx = self.fixed_dates()
        if fx and max(fx) < S.now - timedelta(days=1):
            r.append(f"every fixed date has passed (last {max(fx).astimezone(S.tz):%b %d %Y})")
        nd = name_dates(self.name)
        if nd and max(nd) < S.today - S.name_grace and not any(d > S.now for d in fx):
            r.append(f"name is dated {max(nd):%b %d %Y}")
        if any(i in stale_ids for i in self.adds_to):
            r.append("adds contacts to stale workflow(s)")
        self.stale = r


def name_dates(name: str) -> List[date]:
    """Dates in a workflow name. A month/day beats a bare year ("Promo 2026 ... Oct 23" is Oct 23)."""
    out, years = [], []
    for m in NAME_DATE.finditer(name):
        try:
            if m.group(1):
                mo, dd = MONTHS[m.group(1)[:3].lower()], int(m.group(3) or m.group(2))
                y = int(m.group(4)) if m.group(4) else None
            elif m.group(5):
                mo, dd = int(m.group(5)), int(m.group(6))
                y = int(m.group(7)) if m.group(7) else None
                y = y + 2000 if y and y < 100 else y
                if mo > 12 or (y is None and mo <= 3 and dd <= 3):  # "1/2", "2/3" are part numbers, not dates
                    continue
            else:
                years.append(date(int(m.group(8)), 12, 31))
                continue
            if y is None:  # "Oct 23" with no year: this year, unless that's far in the future
                y = S.today.year
                if date(y, mo, dd) > S.today + timedelta(days=120):
                    y -= 1
            out.append(date(y, mo, dd))
        except (ValueError, KeyError):
            pass
    return out or years


def is_spike(new: int, usual: float) -> bool:
    """New enrollments since the last run look like a bulk action, not normal traffic."""
    return new >= S.spike_min and (new >= S.spike_always or new >= S.spike_factor * max(usual, 2))


def added_by(events: list) -> str:
    """'bulk_action x5000, INTEGRATION x3' from the added_to_workflow events' meta.addedSource."""
    c = Counter(((e.get("meta") or {}).get("addedSource") or {}).get("source") or "unknown" for e in events)
    return ", ".join(f"{k} x{v}" for k, v in c.most_common(3))


def judge_all(flows: Dict[str, Flow]) -> None:
    stale_ids: set = set()
    for _ in range(3):  # propagate "adds to a stale workflow" a few hops
        for f in flows.values():
            f.judge(stale_ids)
        stale_ids = {i for i, f in flows.items() if f.stale and f.status == "published"}


def check_contacts(flows: Dict[str, Flow], ledger: dict, issue, lookup) -> int:
    """Contacts still in a workflow with a send ahead. `lookup(contact_id)` returns the contact (for tags).
    Returns the number of workflows whose history is still loading."""
    checks = 0
    loading = 0
    for wid, L in ledger.items():
        f = flows.get(wid)
        if not f or not f.sends:
            continue
        partial = "" if L["complete"] else "at least "
        loading += not L["complete"]
        live = [{"contactId": v[0], "stepId": v[1], "type": v[2], "status": v[3], "at": v[4]}
                for v in L["ws"].values() if not v[5]]
        waiting = [x for x in live if f.sends_ahead(x["stepId"])]
        if not waiting:
            continue
        if f.status == "draft":
            paused = [x for x in waiting if "paused" in str(x["status"])] or waiting
            issue(f"paused:{f.id}", "warn", f, f"{partial}{len(paused)} contacts paused with a send ahead",
                  "Publishing this draft resumes them, on the timing set when they enrolled. "
                  "Remove them first if that isn't wanted.")
            continue
        if f.status != "published":
            continue
        if f.stale:
            # The public logs carry no next-send time, so every waiting contact counts.
            oldest = parse(min(x["at"] for x in waiting))
            issue(f"stale-queue:{f.id}", "crit", f, f"{partial}{len(waiting)} contacts queued in a stale workflow",
                  f"Waiting with an email/SMS ahead (earliest entered their step {when(oldest, '%b {d}')}). "
                  f"HighLevel's logs don't say when it sends, so treat it as due. Reasons: {'; '.join(f.stale)}.")
        if f.tags_trig and checks < S.contact_checks:
            gone = []
            for x in sorted(waiting, key=lambda x: x["at"])[: S.contact_checks - checks]:
                checks += 1
                try:
                    c = lookup(x["contactId"])
                except FetchError:
                    gone.append(x["contactId"])
                    continue
                if not f.tags_trig & {str(t).lower() for t in c.get("tags", [])}:
                    gone.append(x["contactId"])
            if gone:
                issue(f"unqualified:{f.id}", "warn", f,
                      f"{len(gone)} contacts waiting for a send no longer have the trigger tag",
                      "Tag removed (or contact deleted) after they enrolled; they will still get the message. "
                      f"First contact ids: {', '.join(gone[:5])}")
        if len(waiting) >= S.big_queue:
            issue(f"bigq:{f.id}", "warn", f, f"{partial}{len(waiting)} contacts waiting with a send ahead",
                  "Large queue (the logs don't give send times, so this counts everyone waiting). "
                  "If it's intended, mark it ok so this stops.")
    return loading


# ------------------------------------------------------------------ files
def jload(p: Path, default):
    try:
        return json.loads(p.read_text()) if p.exists() else default
    except ValueError:
        return default


def allowlist() -> dict:
    """Workflows marked ok (a planned blast): silenced until their date."""
    r = jload(S.data / "allowlist.json", {})
    return {k: v for k, v in (r.get("workflows") or {}).items() if v.get("until", "") >= S.today.isoformat()}


# ------------------------------------------------------------------ one run
def run(dry: bool, force_full: bool, force_fast: bool, backfill_pages: Optional[int]) -> Tuple[dict, dict]:
    S.data.mkdir(parents=True, exist_ok=True)
    state_path, ledger_path = S.data / "state.json", S.data / "ledger.json"
    state = jload(state_path, {})
    ledger = jload(ledger_path, {})
    ok = allowlist()
    rd = Reader()
    last_full = parse(state.get("last_full"))
    full = force_full or (not force_fast and (not last_full or S.now - last_full > S.full_every))
    since = parse(state.get("last_run")) or S.now - timedelta(minutes=15)
    since = max(since, S.now - timedelta(days=2))  # after a long outage, count spikes over the last 2 days only
    bf_budget = backfill_pages if backfill_pages is not None else S.backfill_pages

    wfs = rd.workflows()  # a failure here raises: the caller alerts that the guard is blind
    with ThreadPoolExecutor(3) as ex:
        defs = dict(zip([w["id"] for w in wfs], ex.map(rd.definition, wfs)))
    flows = {w["id"]: Flow(w, defs[w["id"]]) for w in wfs}
    judge_all(flows)

    issues: Dict[str, dict] = {}

    def issue(key, sev, f, title, detail=""):
        if f.id in ok:
            return
        issues[key] = {"sev": sev, "wf": f.id, "name": f.name, "title": title, "detail": detail}

    for wid in [k for k in ledger if k not in flows]:
        ledger.pop(wid)  # deleted workflows

    for f in flows.values():
        if f.status == "published" and f.stale:
            how = "a trigger" if f.active_trig else "manual / bulk add only"
            issue(f"stale:{f.id}", "warn", f, "still published but looks stale",
                  f"{'; '.join(f.stale)}. {len(f.sends)} messages inside. Can enroll via {how}.")

    # enrollments from the logs: spikes + ledger top-up for published senders every run; drafts on full scans
    base = state.setdefault("rate", {})
    targets = [f for f in flows.values() if f.sends and (f.status == "published" or full)]
    failed = 0
    print(f"{len(flows)} workflows read; reading enrollment logs for {len(targets)} that send email/SMS "
          f"(about {len(targets) * S.log_gap / 60:.0f} min or more, HighLevel allows about one log call a second)...",
          file=sys.stderr, flush=True)
    t_logs = time.time()
    for f in targets:
        try:
            L, added, complete, _ = read_logs(rd, f.id, ledger.get(f.id), since, S.topup_pages)
        except FetchError as e:
            failed += 1
            issues[f"read:{f.id}"] = {"sev": "warn", "wf": f.id, "name": f.name,
                                      "title": "couldn't read the workflow logs", "detail": str(e)[:200]}
            continue
        ledger[f.id] = L
        new = len({e.get("contactId") or e.get("workflowStatusId") for e in added})
        avg = base.get(f.id, 0.0)
        if f.status == "published" and is_spike(new, avg):
            issue(f"spike:{f.id}", "crit", f, f"{'at least ' if not complete else ''}{new} contacts enrolled since "
                  f"{when(since, '{I}:%M %p')}",
                  f"Added by: {added_by(added)}. Usual: about {avg:.0f} per run. {len(f.sends)} email/SMS steps. "
                  + ("Workflow looks stale: " + "; ".join(f.stale) + ". " if f.stale else "")
                  + "If this wasn't a planned send, set the workflow to Draft now.")
        base[f.id] = round(avg * 0.9 + new * 0.1, 2)
    t_logs = time.time() - t_logs
    if targets and failed == len(targets):
        issues["api:logs"] = {"sev": "crit", "wf": "", "name": "All workflows",
                              "title": "could not read any workflow logs",
                              "detail": "The guard can't see enrollments this run, so a mass send would go unnoticed. "
                                        "Check the token has the workflow logs scope and the API is reachable."}

    bf_pages = 0
    if full:  # load older history where the ledger isn't whole yet (stale published first, then drafts)
        order = sorted((f for f in targets if f.id in ledger and not ledger[f.id]["complete"]),
                       key=lambda f: (not (f.status == "published" and f.stale), f.status != "draft", f.name))
        for f in order:
            if bf_pages >= bf_budget:
                break
            before = rd.calls["logs"]
            try:
                backfill(rd, f.id, ledger[f.id], bf_budget - bf_pages)
            except FetchError as e:
                issues[f"read:{f.id}"] = {"sev": "warn", "wf": f.id, "name": f.name,
                                          "title": "couldn't read the workflow logs", "detail": str(e)[:200]}
            bf_pages += rd.calls["logs"] - before  # count pages read even when a page failed part-way
        state["last_full"] = S.now.isoformat()
    for L in ledger.values():
        if L["complete"]:
            L["ws"] = {k: v for k, v in L["ws"].items() if not v[5]}
    ledger_path.write_text(json.dumps(ledger))  # a cache of what the logs say, saved even on --dry-run

    loading = check_contacts(flows, ledger, issue, rd.contact)

    state["last_run"] = S.now.isoformat()
    stats = {"workflows": len(flows), "published": sum(1 for f in flows.values() if f.status == "published"),
             "stale_published": sum(1 for f in flows.values() if f.status == "published" and f.stale),
             "full": full, "logs_s": round(t_logs), "calls": dict(rd.calls), "backfill_pages": bf_pages,
             "loading": loading, "ledger": len(ledger),
             "unknown_steps": sum(f.unknown_steps for f in flows.values())}
    write_report(issues, stats, dry)
    if not dry:
        alert(issues, state)
        state_path.write_text(json.dumps(state, indent=1))
    return issues, stats


# ------------------------------------------------------------------ output: report file + stdout + Slack webhook
def write_report(issues: dict, stats: dict, dry: bool) -> str:
    lines = [f"# Blast guard: {when(S.now, '%a %b {d}, {I}:%M %p %Z')}", ""]
    if stats.get("error"):
        lines += ["## 🔴 Critical", "", f"- **The guard could not read HighLevel.** {stats['error']}",
                  "  Nothing was checked this run. Fix the token or connection; until then mass sends go unnoticed.", ""]
    else:
        lines += [f"{stats['workflows']} workflows ({stats['published']} published). "
                  f"{'Full scan.' if stats['full'] else 'Fast pass (spikes only); full scan about hourly.'}",
                  f"Stale but published with email/SMS: **{stats['stale_published']}**. "
                  f"Critical now: **{sum(1 for i in issues.values() if i['sev'] == 'crit')}**.", ""]
        if stats.get("loading"):
            lines += [f"Enrollment history still loading for {stats['loading']} of {stats['ledger']} workflows "
                      "(their counts say \"at least\").", ""]
        for sev, head in (("crit", "## 🔴 Critical"), ("warn", "## 🟡 Review")):
            rows = [i for i in issues.values() if i["sev"] == sev]
            if rows:
                lines += [head, ""]
                for i in sorted(rows, key=lambda i: i["title"]):
                    name = f"[{i['name']}]({S.link(i['wf'])})" if i["wf"] else i["name"]
                    lines.append(f"- **{name}**: {i['title']}. {i['detail']}")
                lines.append("")
        if not issues:
            lines.append("Nothing to flag.")
    text = "\n".join(lines) + "\n"
    S.report.parent.mkdir(parents=True, exist_ok=True)
    S.report.write_text(text)
    print(text)
    if dry:
        print(f"[stats] {json.dumps(stats)}")
    return text


def send_webhook(text: str) -> None:
    """Post to a Slack incoming webhook. Raises FetchError if Slack refuses it."""
    if not S.webhook:
        return
    req = urllib.request.Request(S.webhook, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
    except Exception as e:
        raise FetchError(f"Slack webhook failed: {e}")


def safe_send(text: str) -> bool:
    """Send, or print the failure loudly and return False so the alert is retried next run."""
    try:
        send_webhook(text)
        return True
    except FetchError as e:
        print(f"ERROR: {e}. The alert is in the report file and will be retried next run.", file=sys.stderr)
        return False


def alert(issues: dict, state: dict) -> None:
    """Critical: right away, repeated every `realert_hours` while still open. Review items: one digest a day."""
    sent = state.setdefault("alerted", {})
    for k in [k for k in sent if k not in issues]:
        sent.pop(k)  # resolved: forget, so a recurrence alerts again
    crit = [(k, i) for k, i in issues.items() if i["sev"] == "crit"
            and (k not in sent or S.now - (parse(sent[k]) or S.now) > S.realert)]
    if crit:
        txt = "🚨 *Blast guard*: possible mass send\n" + "\n".join(
            (f"• <{S.link(i['wf'])}|{i['name']}>: " if i["wf"] else f"• {i['name']}: ") + f"{i['title']}. {i['detail']}"
            for _, i in crit)
        if safe_send(txt):
            for k, _ in crit:
                sent[k] = S.now.isoformat()
    local = S.now.astimezone(S.tz)
    if local.hour >= S.digest_hour and state.get("digest_day") != local.date().isoformat():
        warn = sorted((i for i in issues.values() if i["sev"] == "warn"), key=lambda i: i["title"])
        if warn:
            body = "\n".join(f"• <{S.link(i['wf'])}|{i['name']}>: {i['title']}" for i in warn[:15])
            more = f"\n…and {len(warn) - 15} more." if len(warn) > 15 else ""
            if not safe_send(f"🟡 *Blast guard*: {len(warn)} workflows to review (stale but published, paused "
                             f"contacts, queues). Full report: {S.report}\n{body}{more}"):
                return  # Slack refused: try the digest again next run
        state["digest_day"] = local.date().isoformat()


def blind(err: str, dry: bool) -> None:
    """The guard couldn't read HighLevel: say so loudly (report, stdout, Slack), never go quiet."""
    write_report({}, {"error": err}, dry)
    print(f"ERROR: {err}", file=sys.stderr)
    if dry:
        return
    state_path = S.data / "state.json"
    state = jload(state_path, {})
    sent = state.setdefault("alerted", {})
    last = parse(sent.get("api:down"))
    if not last or S.now - last > S.realert:
        if safe_send(f"🚨 *Blast guard is blind*: it could not read HighLevel, so nothing was checked.\n{err}"):
            sent["api:down"] = S.now.isoformat()
    S.data.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=1))


class UsageError(Exception):
    pass


OK_USAGE = "usage: guard.py ok <workflowId> [--until YYYY-MM-DD] [--note \"why\"]"


def mark_ok(argv: list) -> None:
    if not argv or argv[0].startswith("-"):
        raise UsageError(OK_USAGE)
    wid = argv[0]

    def value(flag):
        i = argv.index(flag) + 1
        if i >= len(argv) or argv[i].startswith("--"):
            raise UsageError(f"{flag} needs a value. {OK_USAGE}")
        return argv[i]

    until = value("--until") if "--until" in argv else (S.today + timedelta(days=30)).isoformat()
    try:
        until_d = date.fromisoformat(until)  # fail on a typo rather than silence forever
    except ValueError:
        raise UsageError(f"--until must be a date like 2026-12-31, got {until!r}. Nothing was changed.")
    if until_d < S.today:
        raise UsageError(f"--until {until} is already in the past, so it would silence nothing. Nothing was changed.")
    note = value("--note") if "--note" in argv else ""
    p = S.data / "allowlist.json"
    r = jload(p, {"workflows": {}})
    r.setdefault("workflows", {})[wid] = {"until": until, "note": note, "added": S.today.isoformat()}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(r, indent=1))
    print(f"ok: {wid} silenced until {until}")


class Lock:
    """Skip this run if the previous one is still going (cron every 15 min, a first backfill can take longer)."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        if self.path.exists():
            try:
                os.kill(int(self.path.read_text().strip()), 0)
                print("previous run still going; skipping")
                sys.exit(0)
            except (ValueError, ProcessLookupError, PermissionError):
                pass
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *a):
        self.path.unlink(missing_ok=True)


def main(argv: List[str]) -> int:
    def opt(name):
        return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None

    def fail(msg: str) -> int:
        print(f"ERROR: {msg}", file=sys.stderr)
        return 2

    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    if not (argv and argv[0] == "ok") and "ok" not in argv:  # the `ok` sub-command checks its own options
        known, takes_value = {"--dry-run", "--full", "--fast", "--config", "--backfill"}, {"--config", "--backfill"}
        i = 0
        while i < len(argv):
            if argv[i] not in known:
                return fail(f"unknown option {argv[i]!r}. Run guard.py --help. Nothing was run.")
            i += 2 if argv[i] in takes_value else 1

    cfg_path = opt("--config") or os.environ.get("BLAST_GUARD_CONFIG")
    if "--config" in argv and not opt("--config"):
        return fail("--config needs a file path.")
    if cfg_path and not Path(cfg_path).exists():
        return fail(f"config file not found: {cfg_path}")
    try:
        configure(load_config(cfg_path))
    except (ValueError, KeyError, OSError) as e:  # bad JSON, unknown timezone, non-number threshold
        return fail(f"bad settings in {cfg_path or 'config.json'}: {type(e).__name__}: {e}")
    rest = list(argv)
    if "--config" in rest:  # `--config FILE` may come before or after the `ok` sub-command
        i = rest.index("--config")
        del rest[i:i + 2]
    if rest and rest[0] == "ok":
        try:
            mark_ok(rest[1:])
        except UsageError as e:
            return fail(str(e))
        return 0
    if "ok" in rest:
        return fail("put `ok <workflowId>` first, e.g. guard.py ok <workflowId> --until 2026-12-31 --config FILE")
    dry = "--dry-run" in argv
    bf = opt("--backfill")
    if "--backfill" in argv and not (bf and bf.isdigit()):
        return fail("--backfill needs a whole number of log pages, e.g. --backfill 300")
    missing = [k for k, v in (("ghl_token", S.token), ("location_id", S.location)) if not v]
    if missing:
        blind(f"Missing setting(s): {', '.join(missing)}. Put them in config.json or set GHL_TOKEN / GHL_LOCATION_ID.",
              dry=True)
        return 2
    t = time.time()
    with Lock(S.data / ".lock"):
        try:
            issues, _ = run(dry, "--full" in argv, "--fast" in argv, int(bf) if bf else None)
        except FetchError as e:
            blind(str(e)[:400], dry)
            return 2
        except Exception as e:  # anything unexpected: still never quiet
            blind(f"{type(e).__name__}: {e}"[:400], dry)
            return 2
    print(f"done in {time.time() - t:.0f}s")
    return 1 if any(i["sev"] == "crit" for i in issues.values()) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
