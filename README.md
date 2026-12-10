# Blast Guard for HighLevel

A small script that watches one HighLevel sub-account and warns you before a mass email or text goes out by mistake.

It only reads. It never changes anything in HighLevel and never messages a contact. There is no AI in it: every
decision is a plain rule you can read in `guard.py`.

## What it catches

**A bulk-add mistake, while there is still time to stop it.** Say someone on your team filters contacts by
"Tag: spring-promo", but the filter doesn't apply, and they bulk-add all 6,000 contacts to the "Spring Promo"
workflow instead of the 40 they meant. The first email in that workflow waits until 9 am tomorrow. On its next run,
blast guard sees 6,000 new enrollments in a workflow that usually gets 3 per run, and sends you:

> 🚨 Blast guard: possible mass send
> • Spring Promo: 6000 contacts enrolled since 2:15 PM. Added by: bulk_action x6000. Usual: about 3 per run.
> 4 email/SMS steps. If this wasn't a planned send, set the workflow to Draft now.

You set the workflow to Draft, remove the extra contacts, and nobody gets the email.

Everything it checks:

| Check | How urgent |
|---|---|
| Enrollment spike: 50 or more new contacts since the last run, and either 300 or more, or 5 times the usual rate, into a workflow that sends email or SMS. Says who added them (`bulk_action`, `INTEGRATION`, ...). | 🔴 Critical, sent right away |
| Any contact waiting with an email or SMS ahead in a stale workflow that is still published | 🔴 Critical, repeated every 2 hours while it's still true |
| A stale workflow that is still published (see below) | 🟡 Daily digest |
| Contacts sitting in a draft workflow with a send ahead. Publishing the draft again would send to them. | 🟡 Daily digest |
| Contacts waiting for a send who no longer have the tag that enrolled them | 🟡 Daily digest |
| 1,000 or more contacts waiting with a send ahead in one workflow | 🟡 Daily digest |
| The guard can't read HighLevel at all (bad token, API down, API not switched on) | 🔴 Critical. It never goes quiet. |

A published workflow that sends email or SMS counts as **stale** when:

- its name contains "To Archive", "test" or "copy", or
- every fixed date in it (Wait until a specific date, event start dates) has passed, or
- its name has a date that has passed ("Black Friday Nov 28", "11/26", "2024") and nothing in it is in the future, or
- it adds contacts to another stale workflow (for example a live checkout that still feeds last year's reminders).

All the numbers above can be changed in `config.json`.


## Use it with Claude Code

This folder is also a Claude Code plugin. Install it and Claude walks you through setup, runs the
check, explains what it found and how to fix it:

```
/plugin marketplace add zakkonanz-creator/blast-guard
/plugin install blast-guard@blast-guard
```

Then ask Claude something like "check my HighLevel workflows for anything that could blast by mistake".
The rules still decide what's flagged; Claude only sets it up and explains the results.

## What it does not do

- It never changes anything in HighLevel. It can't pause a workflow for you. You do that, using the link in the alert.
- It never messages your contacts.
- It doesn't watch Marketing > Emails campaigns, or bulk actions that send a message directly without a workflow.
  It only watches workflows.
- It can't see when a waiting contact's next message will go out (HighLevel's logs don't say), so it treats every
  waiting contact in a stale workflow as due.
- HighLevel keeps about 30 days of workflow logs. A contact who entered a long wait more than 30 days before your first
  run is invisible to it.
- HighLevel's API doesn't say whether a trigger is switched off, so a switched-off trigger still counts as a trigger.

## What you need

- Python 3.9 or newer. Nothing else to install.
- A HighLevel sub-account with the **Workflows API** switched on. It is in beta and HighLevel turns it on per
  sub-account. If the first run says `403 WORKFLOW_API_NOT_ENABLED_FOR_LOCATION`, ask HighLevel support to enable the
  Workflows API for that sub-account. A new token won't fix that error.
- A Private Integration Token for that sub-account (below).
- Optional: a Slack incoming webhook URL, if you want alerts in Slack.

## Step 1: create the Private Integration Token

1. In HighLevel, open the **sub-account** you want to watch (not the agency view).
2. Go to **Settings > Private Integrations** and click **Create new Integration**.
3. Name it "Blast guard (read only)".
4. Pick only these scopes (the labels in HighLevel can vary a little; match the scope names in brackets):
   - View workflows (`workflows.readonly`): to list workflows and read their steps.
   - Workflow logs (`workflows.logs`): to see who was enrolled and where they are waiting.
   - View contacts (`contacts.readonly`): only for the "trigger tag was removed" check.
     Leave it out and that one check reports the contacts as "no longer have the tag", so if you skip it, set
     `"contact_checks": 0` in the thresholds.
5. Don't give it any write, edit, publish or delete scopes. The guard doesn't need them.
6. Copy the token. Treat it like a password.
7. Copy the sub-account's **Location ID** from **Settings > Business Profile** (or from the address bar:
   `.../v2/location/THIS_PART/...`).

## Step 2: install

```bash
git clone https://github.com/zakkonanz-creator/blast-guard.git blast-guard
cd blast-guard
cp config.example.json config.json
```

Open `config.json` and fill in:

| Setting | What to put |
|---|---|
| `ghl_token` | The Private Integration Token |
| `location_id` | The sub-account's Location ID |
| `timezone` | The sub-account's time zone, like `America/Chicago`. Fixed-date waits are read in this zone. |
| `app_url` | Where you open HighLevel. `https://app.gohighlevel.com`, or your white-label domain, so links in alerts open your account. |
| `slack_webhook_url` | Optional. A Slack incoming webhook. Leave empty for report-file only. |
| `digest_hour` | Hour of the day (in `timezone`) after which the daily digest goes out. |
| `thresholds` | The numbers from the table above. Defaults are what we'd start with. |

`config.json` is git-ignored so your token never ends up in a commit. You can also leave the token out of the file
and set environment variables instead: `GHL_TOKEN`, `GHL_LOCATION_ID`, `SLACK_WEBHOOK_URL`, `BLAST_GUARD_TIMEZONE`.
`BLAST_GUARD_CONFIG` (or `--config FILE`) points at a config file somewhere else; `data/` is then kept next to that file.

## Step 3: first run, in dry-run mode

```bash
python3 guard.py --dry-run --full --backfill 3000
```

`--dry-run` prints the report and writes `data/report.md`, but sends nothing to Slack and doesn't save the "last run"
time (it does keep the workflow history it loaded in `data/`, so the next run is quicker). `--backfill 3000` lets the first run load more of each workflow's history. On a big account the first run can
take a while because HighLevel limits how fast the logs can be read. Until a workflow's history is fully loaded, its
counts say "at least".

Read the report. Expect a list of old workflows on the first run: that list is the point. Archive or draft the ones
that shouldn't be live, or mark them OK.

## Mark a planned blast as OK

Sending a real campaign to everyone on purpose? Tell the guard first, or the spike alert fires (that's by design):

```bash
python3 guard.py ok <workflowId> --until 2026-12-31 --note "holiday sale, planned"
```

The workflow ID is the last part of the workflow's address in HighLevel
(`.../automation/workflow/THIS_PART`). The workflow is silenced for every check until that date, then
watched again. Without `--until` it is silenced for 30 days. The list lives in `data/allowlist.json`.

## Step 4: run it on a schedule

Every 15 minutes is a good pace. Each run does a quick spike check; about once an hour it also does a full scan
(drafts and loading older history).

**Mac or Linux (cron).** Run `crontab -e` and add one line (change the path):

```
*/15 * * * * cd /path/to/blast-guard && mkdir -p data && /usr/bin/env python3 guard.py >> data/guard.log 2>&1
```

If a run is still going when the next one starts (it can happen on the first big backfill), the new one skips itself.

**Windows.** Use Task Scheduler with a trigger that repeats every 15 minutes, running
`python guard.py` in the blast-guard folder.

### HighLevel rate limits

- HighLevel allows about 100 API requests per 10 seconds per sub-account, shared with every other tool using that
  account. The guard spaces its calls.
- The workflow logs endpoint is stricter and starts refusing after about 20 quick calls, so the guard reads logs one
  at a time, about one per second. On an account with hundreds of sending workflows a run can take a few minutes.
  Don't schedule it more often than every 15 minutes.
- Workflow steps are cached in `data/cache/` and only re-read when a workflow changes.
- The guard doesn't use `/logs/aggregate` (it allows about one call per minute).
- Temporary errors (429, 5xx) are retried with a pause. If the workflow list (or every workflow's logs) still can't be
  read, you get a critical "blast guard is blind" alert, at most every 2 hours while it lasts. If only some workflows'
  logs fail (usually 429s when other tools share the account's limit), each one is listed for review as "couldn't
  read the workflow logs" and is tried again next run.

## Where things go

| Output | When |
|---|---|
| Printed to the screen (or your cron log) | Every run |
| `data/report.md` | Every run, overwritten: the full current list |
| Slack, critical | Right away, repeated every 2 hours while still open, forgotten once fixed |
| Slack, daily digest | Once a day after `digest_hour`, if there is anything to review |

Exit codes, for whatever runs it: `0` nothing critical, `1` critical issues found, `2` couldn't read HighLevel, the
settings are missing or wrong, or a command-line option was wrong.

## All options

```
python3 guard.py                 normal run
python3 guard.py --dry-run       print and write the report, send nothing, don't save state
python3 guard.py --full          force the full scan
python3 guard.py --fast          force a quick spike-only pass
python3 guard.py --backfill N    allow N log pages for loading history this run
python3 guard.py --config FILE   use another config file
python3 guard.py ok <workflowId> [--until YYYY-MM-DD] [--note "why"]   (--config FILE can go before or after)
```

## Tests

```bash
python3 tests/test_guard.py        # or: python3 -m pytest -q tests
```

The tests use made-up workflows and never call HighLevel.

## Files it keeps

All in `data/` (git-ignored): `state.json` (last run, usual rates, what was alerted), `ledger.json` (who is in which
workflow, built from the logs), `cache/` (workflow steps), `allowlist.json` (workflows marked OK), `report.md`.
Deleting `data/` is safe: the next run starts fresh and reloads history.

## License

MIT. See `LICENSE`.
