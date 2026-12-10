---
name: blast-guard
description: Check a HighLevel sub-account for mass email or SMS mistakes before they go out, and set up a watcher that keeps checking. Finds enrollment spikes into sending workflows (a wrong bulk add), old or finished workflows that are still published with people waiting for an email or text, drafts with people paused who would get sends if it is republished, and contacts whose trigger tag was removed. Use when someone asks to audit their HighLevel workflows, check for stale or old workflows, stop an accidental blast, find who is still queued in a workflow, or monitor bulk actions.
---

# Blast guard

The script decides what gets flagged, using plain rules. Your job is to set it up, run it, explain
what it found in plain words, and help the user fix it in HighLevel. The script is read-only: it never
changes anything in HighLevel, and neither should you unless the user asks for a specific change.

The script is `guard.py` in the root of this plugin (two folders up from this SKILL.md). Keep the
user's settings and data outside the plugin folder, so an update never wipes them:

```bash
BG="<plugin root>/guard.py"
WORK="$HOME/blast-guard"           # config.json, data/ and report.md live here
python3 "$BG" --config "$WORK/config.json" <flags>
```

Needs Python 3.9 or newer. No packages to install.

## First-time setup

1. Ask the user for the settings below. The token is a password: don't ask them to paste it into the
   chat. Have them paste it into `$WORK/config.json` themselves (step 2), or export `GHL_TOKEN` in the
   shell that runs the script.
   - A **Private Integration token** for the sub-account (Settings > Private Integrations > create one).
     Scopes: `workflows.readonly`, `workflows.logs`, and `contacts.readonly`. Read-only scopes only.
     Without `contacts.readonly`, set `"contact_checks": 0` in the thresholds.
   - The **location ID** (in the sub-account URL after `/location/`).
   - Their **timezone** (like `America/New_York`).
   - Optional: a **Slack incoming webhook URL** for alerts.
   - Optional: their white-label app domain, for the links in the report (`app_url`).
2. `mkdir -p "$WORK"`, copy `config.example.json` from the plugin root to `$WORK/config.json`, fill in
   everything except the token, and `chmod 600` it. Then ask the user to open the file and paste the
   token into `ghl_token`. Never print the token back, and never put it in a repo or a chat message.
3. First run, always a dry run: `python3 "$BG" --config "$WORK/config.json" --dry-run --full --backfill 300`.
   The first run reads a month of workflow history, so on a big account it can take a while (HighLevel
   allows about one log call per second: `--backfill 3000` can mean close to an hour, and even a fast
   pass on a few hundred sending workflows takes several minutes). Tell the user that before you start,
   and run it in the background rather than with a short command timeout, or the run is cut off. For a
   first look `--backfill 300` (about 15-20 minutes on a few hundred sending workflows) is enough; counts
   then say "at least" until later runs load the rest. Use `--backfill 3000` only if the user is happy to
   wait for the whole month of history.
   Only one run at a time works (a second one skips itself while the first holds `data/.lock`).
4. If it exits with code 2 and says it can't read HighLevel: a 401 means a bad token, a 403 with
   `WORKFLOW_API_NOT_ENABLED_FOR_LOCATION` means the Workflows API isn't switched on for that
   sub-account yet (only HighLevel support can turn it on; a new token won't help), any other 403
   usually means a missing scope. "Missing setting(s)" or "config file not found" means the config
   isn't filled in or the path is wrong. Say which, plainly.

## Explaining the report

Read `$WORK/data/report.md` (or the path in `report_path`). Then tell the user, most urgent first:

- 🔴 **Critical**: a spike (how many were added, by what, into which workflow) or people waiting for a
  send in a workflow that looks finished. Give the workflow name, the count, why the script thinks it
  is finished (archive/test name, all dates passed, feeds a finished workflow), and the link.
- 🟡 **Review**: drafts with people paused, big queues, trigger tags removed.

Don't repeat the whole file. If nothing is critical, say so in one line.

## Helping fix it

Suggest the fix, but the user makes the change in HighLevel:
- Finished workflow with people queued: set it to Draft, or remove those contacts from the workflow.
- Draft with people paused: remove them before anyone republishes it.
- A spike that was planned: mark it OK so it stops alerting:
  `python3 "$BG" --config "$WORK/config.json" ok <workflowId> --until YYYY-MM-DD --note "why"`.
- A spike that was a mistake: stop the workflow (Draft) right away, then remove the wrongly added
  contacts.
- A workflow flagged as finished that isn't: tell the user why it was flagged (usually a date in the
  name or a passed fixed date) so they can rename it or mark it OK.

## Keeping it running

Only after the dry run looks right, and only if the user wants it, offer to schedule it every 15 minutes.
The plugin folder's path changes when the plugin updates, so copy the script next to the settings first
(`cp "$BG" "$WORK/guard.py"`; copy it again after a plugin update). Show the exact line, with `$HOME`
written out as the real path, and ask before adding it:

```
*/15 * * * * cd "$HOME/blast-guard" && mkdir -p data && /usr/bin/env python3 guard.py --config config.json >> data/guard.log 2>&1
```

On Windows, use Task Scheduler with the same command. Exit codes: 0 nothing critical, 1 critical
found, 2 couldn't read HighLevel or settings missing. If HighLevel can't be read, the script posts a
"blast guard is blind" alert instead of going quiet.
