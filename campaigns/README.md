# Adding campaigns

Create one YAML file per campaign: `campaigns/<campaign-id>.yaml`.

1. Read the current written campaign brief. Confirm India eligibility, permitted destinations, content source and reuse rights, audience/engagement thresholds, visible likes, demographics, tags, CTA, disclosure, post lifetime, prohibited actions, submission and payouts.
2. Copy `first-press.yaml`, assign a unique lowercase kebab-case ID, and replace every campaign-specific value. Do not reuse First Press URLs, terms, handles or thresholds.
3. Create `campaigns/<id>-eligibility.json` with `verified:false`, and `approvals/<id>.json` with an empty decisions map.
4. Add an Actions secret containing the campaign's authorized Dropbox shared-folder URL. Set `source.secret_name` to the exact secret name.
5. Run validation, inventory, processing and review. The current downloader assumes root-level video files in the shared folder; nested-folder sources need a tested downloader change.
6. Record human approvals only after watching every rendered clip.
7. Do not enable live publishing until that campaign's own written terms and destination permissions allow it.
