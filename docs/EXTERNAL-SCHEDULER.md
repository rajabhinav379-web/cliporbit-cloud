# Deterministic External Scheduling Guide (`workflow_dispatch`)

## Why GitHub `on.schedule` Crons Drift

GitHub Actions `on.schedule` triggers run on a shared, best-effort queue. During `13:00–15:00 UTC` (peak afternoon/evening load), hosted `ubuntu-latest` cron jobs routinely queue **4 to 5 hours late**:

| Workflow | Configured Cron | UTC Target | IST Target | Observed Delayed Trigger (Dec 17–18) |
| :--- | :--- | :--- | :--- | :--- |
| [first-press-download.yml](../.github/workflows/first-press-download.yml) | `30 13 * * *` | 13:30 UTC | 07:00 PM IST | ~18:13–18:31 UTC (11:43 PM–12:01 AM IST) |
| [cliporbit-publish.yml](../.github/workflows/cliporbit-publish.yml) | `20 14 * * *` | 14:20 UTC | 07:50 PM IST | ~19:02–19:07 UTC (12:32–12:37 AM IST) |
| [weekly-analytics.yml](../.github/workflows/weekly-analytics.yml) | `30 3 * * 0` | Sun 03:30 UTC | Sun 09:00 AM IST | Weekly summary |
| All other workflows (`cliporbit-pipeline.yml`, `cliporbit-approval.yml`, `cliporbit-ci.yml`, `cloud-check.yml`, `dropbox-inventory.yml`, `dropbox-link-check.yml`) | *None* | — | — | Manual / CI only |

In contrast, `workflow_dispatch` triggers start **within seconds**. Keeping `on.schedule` as an automatic fallback while firing `workflow_dispatch` from an external clock guarantees exact 7:00 PM IST and 7:50 PM IST execution.

---

## Option 1: macOS `launchd` (Recommended Local Clock in IST)

Create a fine-grained GitHub Personal Access Token (`Actions: Read and write` for `rajabhinav379-web/cliporbit-cloud`) and store it in your user shell / Keychain or launchd environment (never commit tokens to the repository).

Test locally first without triggering anything:

```bash
python3 engine/dispatch_workflows.py --workflow download --campaign boxabl-clipping --dry-run
python3 engine/dispatch_workflows.py --workflow publish --campaign boxabl-clipping --publish-live --dry-run
```

### 7:00 PM IST Daily Review Dispatch (`~/Library/LaunchAgents/com.cliporbit.download.plist`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.cliporbit.download</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/Users/abhinavraj/Projects/cliporbit-cloud/engine/dispatch_workflows.py</string>
    <string>--workflow</string><string>download</string>
    <string>--campaign</string><string>boxabl-clipping</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>GITHUB_TOKEN</key><string>REPLACE_WITH_GH_PAT</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>19</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key><string>/tmp/cliporbit-dispatch-download.log</string>
  <key>StandardErrorPath</key><string>/tmp/cliporbit-dispatch-download.err</string>
</dict>
</plist>
```

### 7:50 PM IST Daily Publish Dispatch (`~/Library/LaunchAgents/com.cliporbit.publish.plist`)

Use the same plist layout with `Label` = `com.cliporbit.publish`, `Hour` = `19`, `Minute` = `50`, and arguments:

```text
--workflow publish --campaign boxabl-clipping --platforms youtube,instagram --publish-live
```

Load both schedules:

```bash
launchctl load -w ~/Library/LaunchAgents/com.cliporbit.download.plist
launchctl load -w ~/Library/LaunchAgents/com.cliporbit.publish.plist
```

---

## Option 2: Hosted HTTP Cron (`cron-job.org` or Cloudflare Worker)

If your Mac is asleep at 7:00 PM IST, configure two HTTP `POST` jobs in `Asia/Kolkata` timezone:

- **7:00 PM IST (`0 19 * * *` IST)** — `https://api.github.com/repos/rajabhinav379-web/cliporbit-cloud/actions/workflows/first-press-download.yml/dispatches`
  - Headers: `Authorization: Bearer <GITHUB_PAT>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
  - Body: `{"ref":"main","inputs":{"campaign_id":"boxabl-clipping"}}`
- **7:50 PM IST (`50 19 * * *` IST)** — `https://api.github.com/repos/rajabhinav379-web/cliporbit-cloud/actions/workflows/cliporbit-publish.yml/dispatches`
  - Same headers
  - Body: `{"ref":"main","inputs":{"campaign_id":"boxabl-clipping","platforms":"youtube,instagram","publish_live":"true"}}`

---

## Telegram Approval Troubleshooting Checklist

1. **Single `getUpdates` consumer only**: Only [engine/sync_telegram_approvals.py](../engine/sync_telegram_approvals.py) calls Telegram `getUpdates`. Do not enable a webhook or run another polling bot against the same `TELEGRAM_BOT_TOKEN` (otherwise `getUpdates` drops updates or raises HTTP 409).
2. **Verify no webhook is active** (read-only check):
   `curl -s "https://api.github.com/...` — or Telegram Bot API `getWebhookInfo` (url should be empty `""`).
3. **Why `"No pending Telegram approval updates."` appears**:
   - Either the button click already ran through an earlier `cliporbit-publish.yml` sync (check `approvals/boxabl-clipping.json` -> `decisions_by_run[<run_id>]`), OR the click happened >24 hours ago (Telegram expires unpolled updates after 24h), OR another poller consumed `offset`.
   - `sync_telegram_approvals.py` now reconciles `approvals/boxabl-clipping.json` with `origin/main` even when `getUpdates` is empty, paginates up to 100 updates per page without losing later pages, and deduplicates callbacks idempotently by `(chat_id, message_id, callback_query_id)`.
