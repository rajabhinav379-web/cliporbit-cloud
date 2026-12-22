# ClipOrbit Studio

Cloud-first podcast clipping automation with mandatory human review and approval-gated publishing.

Read [docs/AI-HANDOFF.md](docs/AI-HANDOFF.md) before operating or extending this repository. For deterministic 7:00 PM / 7:50 PM IST `workflow_dispatch` scheduling and Telegram approval notes, see [docs/EXTERNAL-SCHEDULER.md](docs/EXTERNAL-SCHEDULER.md).

## Workflow

Authorized Dropbox source → FFprobe/FFmpeg → faster-whisper transcript → business moment detection → all-candidate vertical rendering → offline review dashboard → recorded owner approvals → campaign eligibility and publishing preflight → optional explicit live upload.

## Safety model

- Video processing uses temporary GitHub-hosted runners, not the Mac.
- Campaign settings and authorized source secrets are separate per campaign.
- All detected candidates are rendered when possible; failures are reported visibly.
- A dashboard decision does not publish anything.
- Approval recording and publishing are separate owner-triggered workflows.
- Publishing defaults to dry-run; live upload needs an explicit workflow input and all gates.
- Comments and campaign submissions are never automated.
- Uncertain live uploads are recorded and block automatic retry.

## Local checks

```bash
python -m pip install 'PyYAML>=6.0,<7'
python -m py_compile engine/*.py
python -m unittest discover -s tests -v
CAMPAIGN_ID=boxabl-clipping python engine/validate_campaign.py
```
