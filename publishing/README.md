# Publishing ledger

The live publisher creates `publishing/<campaign-id>.json`. Each candidate/platform pair has one of these states:

- `upload_started`: written before calling the platform API.
- `published`: API returned success and the result was committed.
- `unknown_manual_review`: the outcome is uncertain; the platform may already have received the video.

All three states block automatic retry. Inspect the YouTube channel or Facebook Page manually before resolving an entry. Never delete an uncertain state just to retry. The ledger contains no access tokens.
