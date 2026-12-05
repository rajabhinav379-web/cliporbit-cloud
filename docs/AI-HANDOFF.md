# ClipOrbit Studio — AI Operator Handoff

**Purpose:** This document is the operating manual for a future AI assistant (including Gemini Pro). It should allow another assistant to inspect, test and extend the repository without relying on this conversation.

## 1. Project objective

ClipOrbit Studio is a cloud-first, faceless short-form clipping system. It takes campaign-authorized long-form podcast footage, transcribes it, finds candidate business moments, renders portrait clips with captions, and presents them for human review.

The active first campaign is First Press Podcast. The Mac is not the media-processing machine. GitHub Actions downloads media into temporary runner storage, processes it, uploads time-limited review artifacts, and discards the runner. Do not commit videos, transcripts, OAuth tokens or Dropbox URLs into the Git repository.

The goal is not automatic campaign submission. The system prepares review clips; a human checks them, approves them, publishes them only where campaign terms permit, and manually submits proof through the campaign's actual submission system.

## 2. Non-negotiable operating rules

1. Use only footage from the source folder and licence/reuse rights authorized by that campaign.
2. Never comment on campaign videos. The recorded First Press terms prohibit comments.
3. Never assume a successful GitHub run means creator eligibility, campaign acceptance or payout eligibility.
4. Every clip needs a human watch-through with sound. Check opening and ending, subtitles, names, claims, framing, prohibited content and campaign fit.
5. Processing, approval recording and publishing are separate workflows.
6. Publishing is dry-run by default. A live upload requires the owner to deliberately set `publish_live=true`.
7. A destination must be explicitly enabled in the selected campaign YAML. First Press Facebook is disabled because written Facebook distribution permission is not present in the stored brief.
8. YouTube uploads default to unlisted and must verify that the authenticated OAuth channel matches the configured creator-owned publisher channel ID.
9. Before a live upload, the publisher commits `upload_started` to a persistent ledger. It writes `published` on confirmed success or `unknown_manual_review` after an uncertain result. All these states block retries until a human checks the native platform account. Never clear an uncertain state just to retry.
10. Keep API credentials and private source links in GitHub Actions secrets. Never put them in source code, logs, issue comments, the handoff PDF or messages to an AI.
11. Do not automatically submit campaign entries, comment, boost posts, or change campaign content rules.
12. Add campaigns as separate YAML/eligibility/approval/ledger files. Never copy one campaign's source URL, thresholds, licence or payout assumptions into another.

## 3. End-to-end data flow

1. Owner starts **ClipOrbit Campaign Processing and Review** in GitHub Actions.
2. The workflow checks the actor is the repository owner, validates the selected campaign, verifies that the selected Dropbox secret name matches that campaign's `source.secret_name`, authenticates with Dropbox and downloads the selected root-level video to `/tmp/cliporbit`.
3. FFprobe validates the video/audio streams. FFmpeg extracts mono 16 kHz audio.
4. faster-whisper transcribes speech with word-level timestamps. The model files are cached on the temporary runner.
5. `engine/detect_moments.py` ranks 30–60 second transcript windows using transparent heuristic business-topic signals. Candidate IDs include the campaign slug to avoid collisions.
6. `engine/render_candidates.py` processes all selected candidates. It improves boundaries only when a nearby transcript sentence boundary still fits the allowed duration, creates word-timed subtitles, burns them into 1080×1920 MP4s and emits SRT, WebVTT and proof images. It verifies video dimensions, audio and duration. Render failures are recorded in the manifest rather than silently omitted.
7. `engine/build_review_dashboard.py` creates a portable offline HTML dashboard and records the source workflow run ID in the manifest.
8. GitHub uploads `cliporbit-review-package-<run-id>`. Download it and keep the directory structure intact.
9. The human opens `index.html`, watches every clip, chooses Approve / Reject / Request changes and exports JSON.
10. The owner starts **ClipOrbit Record Approvals**. It downloads the exact artifact from the run ID in the JSON and checks candidate IDs, campaign and run provenance before writing `approvals/<campaign>.json`.
11. The owner starts **ClipOrbit Publish Approved Clips**. It downloads that exact package, loads the approval ledger and current eligibility record, validates metadata and destination authorization, and defaults to preflight-only dry-run.
12. Live publication is attempted only after all gates pass and the owner explicitly sets `publish_live=true`. Each upload is tracked in `publishing/<campaign>.json`.
13. The owner manually checks platform processing and manually follows the campaign's submission steps.

## 4. Repository layout

- `.github/workflows/first-press-download.yml`: cloud processing, transcription, candidate ranking, rendering and review-package upload. Workflow inputs include campaign ID, source filename, Dropbox secret name and max candidate count.
- `.github/workflows/cliporbit-approval.yml`: owner-only review-decision recording.
- `.github/workflows/cliporbit-publish.yml`: owner-only preflight or explicitly requested live publishing.
- `.github/workflows/cliporbit-ci.yml`: compile check, unit tests, synthetic FFmpeg media render and campaign validation.
- `.github/workflows/dropbox-inventory.yml`: read-only source-folder inventory; it does not download videos.
- `.github/workflows/dropbox-link-check.yml`: safe Dropbox connection check.
- `.github/workflows/cliporbit-pipeline.yml`: campaign configuration validation.
- `engine/detect_moments.py`: transcript-based candidate ranking.
- `engine/render_candidates.py`: all-candidate vertical rendering and word-timed subtitles.
- `engine/build_review_dashboard.py`: offline review dashboard.
- `engine/record_approvals.py`: validates owner decisions against the exact artifact and saves the approval ledger.
- `engine/publish.py`: campaign eligibility, approvals, artifact and destination preflight, YouTube/Facebook adapters and duplicate-prevention ledger.
- `engine/validate_campaign.py`: validates campaign YAML, output and publishing safeguards.
- `campaigns/<id>.yaml`: source, campaign rules, metadata and allowed posting destinations.
- `campaigns/<id>-eligibility.json`: human-verified eligibility, channel, country, payout, KYC and licence state.
- `approvals/<id>.json`: decisions with reviewer, timestamp and source run.
- `publishing/<id>.json`: live upload states; created when needed.
- `tests/`: unit and synthetic FFmpeg integration tests.
- `docs/CAMPAIGN-ONBOARDING-CHECKLIST.md`: new campaign checklist.

## 5. Required GitHub Actions secrets

### Dropbox
- `DROPBOX_APP_KEY`
- `DROPBOX_APP_SECRET`
- `FIRST_PRESS_DROPBOX_URL`: authorized folder URL. Do not put this URL in campaign YAML.

For every future campaign, create a new secret for its authorized Dropbox folder and set the campaign YAML `source.secret_name` to the exact secret name. The processing workflow accepts that secret name as an input and cross-checks it against YAML.

### YouTube (only if live uploads are intended)
- `YOUTUBE_CLIENT_ID`
- `YOUTUBE_CLIENT_SECRET`
- `YOUTUBE_REFRESH_TOKEN`: OAuth token must include `youtube.upload` and `youtube.readonly` scopes and belong to the intended creator-owned channel.

Also populate `publishing.destinations.youtube.publisher_channel_id` with the ID of the creator-owned publishing channel. It is deliberately blank until the target account is confirmed. The publisher checks `channels.list(mine=true)` before uploading.

### Facebook (only after written campaign permission)
- `FACEBOOK_PAGE_ID`
- `FACEBOOK_PAGE_ACCESS_TOKEN`: Page token with current Meta permissions and Page task access appropriate for video/Reels creation and publishing.

Facebook adapter is present, but the First Press campaign currently has Facebook disabled. Do not enable it unless the current written brief permits it and the Meta Graph API version/permissions are confirmed.

Never paste secret values into a chat or an AI agent.

## 6. First Press recorded requirements and open items

Recorded project brief requirements (re-check the live campaign brief before any use because terms can change):
- minimum Tier-1 audience: 40%;
- minimum engagement: 0.20%;
- visible likes required;
- demographic verification required;
- minimum post lifetime: 30 days;
- paid boosting not allowed;
- comments not allowed;
- official First Press Dropbox footage only.

First Press still has unresolved fields by design:
- creator-owned YouTube publisher channel ID;
- current creator country/India eligibility;
- Tier-1 audience and engagement analytics;
- Indian bank withdrawal/payout route, fees, currency conversion and KYC;
- exact current footage reuse/licence terms;
- required client tags;
- episode CTA text;
- advertising disclosure wording;
- final campaign submission method confirmation.

`campaigns/first-press-eligibility.json` begins with `verified:false` and all extra eligibility booleans false. Keep them false until checked. The publisher requires creator-country eligibility, payout method, KYC and source/reuse terms to be explicitly verified. The YAML leaves CTA, disclosure and tags blank and `submission.method_confirmed:false`; those conditions intentionally block live publication.

First Press Facebook is disabled in `publishing.destinations.facebook`. Do not override it based on an account being available. The campaign must explicitly permit that destination.

## 7. How to operate the workflows

### A. Generate all candidates
GitHub Actions → **ClipOrbit Campaign Processing and Review** → Run workflow:
- `campaign_id`: `first-press`
- `episode_filename`: exact root-level filename in authorized Dropbox, initially `Lauren Episode.mp4`
- `dropbox_secret_name`: `FIRST_PRESS_DROPBOX_URL`
- `max_candidates`: 12

Download the artifact named `cliporbit-review-package-<run-id>`. Open `index.html` locally; keep videos, subtitles and posters folders beside it.

### B. Review
Watch each candidate with sound. Check full start/end meaning, caption accuracy, names, medical/financial statements, framing, prohibited content and campaign fit. Scores are heuristic rank indicators, not confidence or quality guarantees. The detector cannot see camera framing, expressions or shot changes.

### C. Record decisions
Use the dashboard to export JSON. Run **ClipOrbit Record Approvals** with campaign ID and the full JSON. The workflow downloads the exact source run's package and refuses unknown candidate IDs or mismatched campaign/run IDs.

### D. Run preflight
Run **ClipOrbit Publish Approved Clips** with campaign ID, source processing run ID, only approved candidate IDs and allowed destination list. Keep `publish_live=false`. Inspect `publish-report.json`; live posting should remain blocked until all missing fields are verified.

### E. Live upload
Only after current written terms, account identities, OAuth/Page permissions, eligibility, payout/KYC/licence, CTA/disclosure/tags and submission instructions are confirmed should the owner consider setting `publish_live=true`. YouTube privacy defaults to unlisted. Inspect the native platform account after every upload. Campaign submission is manual and campaign acceptance/payment is not guaranteed.

## 8. Adding another campaign (one or two at a time)

1. Get the current written brief. Verify India eligibility, source ownership/reuse, allowed destinations, thresholds, engagement definition, visible likes, demographics, forbidden actions, tags, CTA, disclosure, post lifetime, KYC, payment and submission rules.
2. Copy `campaigns/first-press.yaml` to `campaigns/<new-id>.yaml`, use a unique lowercase kebab-case ID and replace every campaign-specific field.
3. Create `campaigns/<new-id>-eligibility.json` with `verified:false` and all eligibility booleans false.
4. Create `approvals/<new-id>.json` with an empty decisions object.
5. Add a separate GitHub Actions secret for the campaign's authorized Dropbox folder and set `source.secret_name` to that exact secret name.
6. Run validator, Dropbox inventory, processing and review. Downloader currently assumes a root-level file in the shared folder; do not assume nested folder sources work without tested code changes.
7. Do not copy First Press permissions, thresholds, payout assumptions, content licence or publisher account ID.
8. Enable only destinations permitted in that specific campaign's written terms.

## 9. Testing and acceptance

Run in CI or locally:
```bash
python -m pip install 'PyYAML>=6.0,<7'
python -m py_compile engine/*.py
python -m unittest discover -s tests -v
CAMPAIGN_ID=first-press python engine/validate_campaign.py
```

A complete cloud acceptance run should verify:
- correct campaign and Dropbox secret match;
- source file and video/audio stream checks pass;
- transcript has word-level timestamps;
- candidate count and rendering success/failure counts are visible;
- every successful clip has MP4, SRT, WebVTT and proof image;
- MP4 dimensions are 1080×1920, audio exists and duration is 30–60 seconds;
- captions and every opening/ending are manually watched;
- dashboard export contains the correct campaign and processing run ID;
- approval workflow validates exact artifact provenance;
- publisher blocks unapproved candidates, mismatched runs, missing eligibility, missing CTA/disclosure/tags, disabled destinations, missing publisher channel IDs and missing credentials;
- dry-run makes no upload call;
- live upload ledger is saved before an upload request;
- interrupted or uncertain upload cannot be retried without manual platform reconciliation.

## 10. Known limitations

- Sentence boundaries are inferred from Whisper punctuation. This is not true editorial understanding; listen to every clip.
- Whisper small can mishear names, figures and sensitive claims. Correct captions after listening.
- No diarization, face tracking, automatic shot detection, B-roll selection, music editing or semantic fact checking.
- Instagram and TikTok do not have publishing adapters in this version.
- Facebook adapter is not live-validated; First Press destination is disabled pending written authorization. Recheck Meta's currently supported Graph API version and permission model before enabling.
- YouTube OAuth/channel ID, quota and account verification are external prerequisites.
- GitHub Actions artifacts expire. Review package retention is 14 days; download packages before expiry.
- Publishing does not imply campaign acceptance or payout.

## 11. Instructions for the next AI assistant

First inspect the repository tree, current branch and main branch. Read this handoff, campaign YAML, eligibility, approvals, publishing ledger, workflows and latest GitHub Actions logs. Keep secrets private. Work on a feature branch and open a pull request. Run compile checks, all tests and campaign validation. Do not infer account identity, creator-country eligibility, payout entitlement, content licence or campaign acceptance from successful CI. Explain exactly which human step remains. Never publish, comment, submit or change secrets without a direct owner instruction.
