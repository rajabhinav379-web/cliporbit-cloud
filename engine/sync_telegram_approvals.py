#!/usr/bin/env python3
"""Sync owner approval/rejection clicks or commands from Telegram into approvals/<campaign>.json.

Skips cleanly if TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID are unset.
Never approves unknown candidate IDs, mismatched run IDs, or unauthorized chat IDs.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.campaign_isolation import validate_source_and_campaign  # noqa: E402
from engine.send_telegram_review import redact_secrets, telegram_request  # noqa: E402

TEXT_CMD_RE = re.compile(
    r"^\s*/?(approve|reject)\s+([A-Z0-9][A-Z0-9_-]{2,40})\b(?:\s+(.*))?$",
    re.IGNORECASE,
)


class GitHubAPIError(RuntimeError):
    """GitHub API error preserving HTTP status code for conflict retries."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically via temp file in the destination directory and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_approval_entry(approvals: dict[str, Any], candidate_id: str, run_id: str) -> dict[str, Any]:
    """Resolve an approval entry for candidate_id scoped to run_id, with legacy fallback."""
    run_key = str(run_id or "").strip()
    by_run = (approvals.get("decisions_by_run") or {}).get(run_key) or {}
    if isinstance(by_run.get(candidate_id), dict) and by_run[candidate_id]:
        return by_run[candidate_id]
    decisions = approvals.get("decisions") or {}
    scoped = decisions.get(f"{run_key}:{candidate_id}") if run_key else None
    if isinstance(scoped, dict) and scoped:
        return scoped
    legacy = decisions.get(candidate_id)
    return legacy if isinstance(legacy, dict) else {}


def _entry_sort_key(entry: dict[str, Any]) -> tuple[str, int]:
    ts = str(entry.get("timestamp") or entry.get("reviewed_at") or "")
    rid = str(entry.get("run_id") or entry.get("source_run_id") or "")
    return ts, int(rid) if rid.isdigit() else 0


def _merge_approval_entries(
    ledger: dict[str, Any],
    campaign_id: str,
    run_id: str,
    entries: list[dict[str, Any]],
    now: str,
    *,
    processed_callbacks: dict[str, dict[str, Any]] | None = None,
    last_update_id: int = 0,
    max_processed_callbacks: int = 500,
) -> dict[str, Any]:
    """Merge run-scoped approval entries and callback idempotency markers into a ledger."""
    existing_campaign = ledger.get("campaign_id")
    if existing_campaign and existing_campaign != campaign_id:
        raise ValueError(f"Approvals ledger campaign mismatch: {existing_campaign} != {campaign_id}")
    ledger.setdefault("schema_version", 1)
    ledger["campaign_id"] = campaign_id
    decisions_map = ledger.setdefault("decisions", {})
    by_run_all = ledger.setdefault("decisions_by_run", {})
    for entry in entries:
        cid = entry["candidate_id"]
        target_run_id = str(entry.get("run_id") or entry.get("source_run_id") or run_id).strip()
        run_bucket = by_run_all.setdefault(target_run_id, {})
        run_bucket[cid] = entry
        prev = decisions_map.get(cid)
        if not isinstance(prev, dict) or _entry_sort_key(prev) <= _entry_sort_key(entry):
            decisions_map[cid] = entry

    existing_cb = ledger.get("processed_callbacks")
    cb_map: dict[str, dict[str, Any]] = dict(existing_cb) if isinstance(existing_cb, dict) else {}
    if processed_callbacks:
        cb_map.update(processed_callbacks)
    if len(cb_map) > max_processed_callbacks:
        sorted_items = sorted(
            cb_map.items(),
            key=lambda kv: (
                str((kv[1] or {}).get("recorded_at", "")),
                int((kv[1] or {}).get("update_id") or 0),
            ),
        )
        cb_map = dict(sorted_items[-max_processed_callbacks:])
    if cb_map:
        ledger["processed_callbacks"] = cb_map

    prev_uid = int(ledger.get("telegram_last_update_id") or 0)
    if max(prev_uid, last_update_id) > 0:
        ledger["telegram_last_update_id"] = max(prev_uid, last_update_id)

    ledger["updated_at"] = now
    return ledger


def _merge_ledgers(
    local_ledger: dict[str, Any],
    remote_ledger: dict[str, Any],
    campaign_id: str,
) -> dict[str, Any]:
    """Merge remote approvals into a local ledger cleanly without losing entries."""
    merged = json.loads(json.dumps(remote_ledger)) if isinstance(remote_ledger, dict) else {}
    entries_to_merge: list[dict[str, Any]] = []
    for run_key, bucket in (local_ledger.get("decisions_by_run") or {}).items():
        if isinstance(bucket, dict):
            for entry in bucket.values():
                if isinstance(entry, dict) and entry.get("candidate_id"):
                    entries_to_merge.append(entry)
    for entry in (local_ledger.get("decisions") or {}).values():
        if isinstance(entry, dict) and entry.get("candidate_id"):
            entries_to_merge.append(entry)
    now = str(merged.get("updated_at") or local_ledger.get("updated_at") or datetime.now(timezone.utc).isoformat())
    return _merge_approval_entries(
        merged,
        campaign_id,
        "",
        entries_to_merge,
        now,
        processed_callbacks=local_ledger.get("processed_callbacks") or {},
        last_update_id=int(local_ledger.get("telegram_last_update_id") or 0),
    )


def _callback_identity(update: dict[str, Any], allowed_chat_id: str) -> dict[str, str]:
    """Extract normalized (chat_id, message_id, callback_query_id, update_id, key) for a callback update."""
    cb = update.get("callback_query") or {}
    msg = cb.get("message") or {}
    msg_chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
    from_chat_id = str((cb.get("from") or {}).get("id", "")).strip()
    cb_chat_id = msg_chat_id or from_chat_id
    cb_msg_id = str(msg.get("message_id") or "").strip()
    cb_id = str(cb.get("id") or "").strip()
    uid = str(update.get("update_id") or "").strip()
    key = f"{cb_chat_id or allowed_chat_id}:{cb_msg_id or '0'}:{cb_id or uid}"
    return {
        "chat_id": cb_chat_id,
        "message_id": cb_msg_id,
        "callback_query_id": cb_id,
        "update_id": uid,
        "key": key,
    }


def _gh_api(url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ClipOrbit-Studio",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise GitHubAPIError(
            exc.code,
            f"GitHub API HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:300]}",
        ) from None


def parse_telegram_update(
    update: dict[str, Any],
    allowed_chat_id: str,
    expected_run_id: str,
    valid_cids: set[str],
) -> tuple[str, str, str, str | None] | None:
    """Parse one Telegram update into (candidate_id, decision, notes, callback_query_id) or None."""
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        msg = cb.get("message") or {}
        msg_chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        from_chat_id = str((cb.get("from") or {}).get("id", "")).strip()
        chat_id = msg_chat_id or from_chat_id
        if chat_id != allowed_chat_id:
            return None
        raw_data = str(cb.get("data", "")).strip()
        parts = raw_data.split("|", 2)
        if len(parts) != 3:
            return None
        action, run_id, cid = parts
        if run_id and expected_run_id and run_id != expected_run_id:
            return None
        if cid not in valid_cids:
            return None
        if action == "ap":
            return cid, "approved", "Approved via Telegram button", str(cb.get("id", ""))
        if action == "rj":
            return cid, "rejected", "Rejected via Telegram button", str(cb.get("id", ""))
        return None

    msg = update.get("message")
    if isinstance(msg, dict):
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        if chat_id != allowed_chat_id:
            return None
        text = str(msg.get("text", "")).strip()
        match = TEXT_CMD_RE.match(text)
        if not match:
            return None
        verb, raw_cid, extra_notes = match.groups()
        cid = raw_cid.upper()
        if cid not in valid_cids:
            return None
        decision = "approved" if verb.lower() == "approve" else "rejected"
        notes = (extra_notes or "").strip()[:2000] or f"{decision.title()} via Telegram message"
        return cid, decision, notes, None

    return None


_ARTIFACT_PREFIX = "cliporbit-review-package-"
_SCOPED_ARTIFACT_RE = re.compile(r"^cliporbit-review-package-([a-z0-9]+(?:-[a-z0-9]+)*)-([0-9]+)$")


def _parse_review_artifact_name(name: str) -> tuple[str, str] | None:
    """Parse `(campaign_id, run_id)` from scoped or legacy review-package artifact names."""
    raw = str(name or "").strip()
    m = _SCOPED_ARTIFACT_RE.fullmatch(raw)
    if m:
        return m.group(1), m.group(2)
    if raw.startswith(_ARTIFACT_PREFIX):
        rid = raw[len(_ARTIFACT_PREFIX):]
        if rid.isdigit():
            return "", rid
    return None


def _list_active_review_package_run_ids(
    repo: str,
    github_token: str,
    campaign_id: str = "",
) -> set[str] | None:
    """Return active non-expired review-package run IDs from GitHub Actions artifacts, or None if unavailable."""
    if not github_token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    try:
        resp = _gh_api(
            f"https://api.github.com/repos/{repo}/actions/artifacts?per_page=100",
            github_token,
        )
    except Exception:
        return None
    if not isinstance(resp, dict) or not isinstance(resp.get("artifacts"), list):
        return None
    target_cid = str(campaign_id or "").strip().lower()
    scoped_ids: set[str] = set()
    legacy_ids: set[str] = set()
    for art in resp["artifacts"]:
        if art.get("expired") is True:
            continue
        parsed = _parse_review_artifact_name(str(art.get("name") or ""))
        if not parsed:
            continue
        art_cid, rid = parsed
        if art_cid:
            if not target_cid or art_cid == target_cid:
                scoped_ids.add(rid)
        else:
            legacy_ids.add(rid)
    if target_cid and scoped_ids:
        return scoped_ids
    return scoped_ids | legacy_ids


def parse_telegram_update_for_campaign(
    update: dict[str, Any],
    allowed_chat_id: str,
    campaign_id: str,
    manifest_run_id: str,
    manifest_cids: set[str],
    valid_run_ids: set[str] | None = None,
) -> tuple[str, str, str, str, str | None] | None:
    """Parse one Telegram update into (run_id, candidate_id, decision, notes, callback_query_id) or None.

    Accepts callbacks for any valid review-package run of ``campaign_id`` so clicks from earlier
    review batches are preserved instead of being discarded when a newer run completes.
    """
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        msg = cb.get("message") or {}
        msg_chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        from_chat_id = str((cb.get("from") or {}).get("id", "")).strip()
        chat_id = msg_chat_id or from_chat_id
        if chat_id != allowed_chat_id:
            return None
        raw_data = str(cb.get("data", "")).strip()
        parts = raw_data.split("|", 2)
        if len(parts) != 3:
            return None
        action, cb_run_id, raw_cid = parts
        cb_run_id = cb_run_id.strip()
        cid = raw_cid.strip().upper()
        if action not in {"ap", "rj"} or not cb_run_id.isdigit():
            return None

        if cb_run_id == manifest_run_id:
            if cid not in manifest_cids:
                return None
        else:
            if valid_run_ids is not None and cb_run_id not in valid_run_ids and cb_run_id != manifest_run_id:
                return None
            expected_prefix = f"CO-{campaign_id.upper()}-"
            matches_campaign = cid.startswith(expected_prefix) and len(cid) > len(expected_prefix)
            if cid not in manifest_cids and not (matches_campaign and re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,40}", cid)):
                return None

        cb_id = str(cb.get("id", ""))
        if action == "ap":
            return cb_run_id, cid, "approved", "Approved via Telegram button", cb_id
        return cb_run_id, cid, "rejected", "Rejected via Telegram button", cb_id

    parsed = parse_telegram_update(update, allowed_chat_id, manifest_run_id, manifest_cids)
    if not parsed:
        return None
    cid, decision, notes, cb_id = parsed
    return manifest_run_id, cid, decision, notes, cb_id


def _answer_callback_queries(
    token: str,
    callback_acks: list[tuple[str, str]],
    secrets: list[str],
) -> None:
    """Promptly acknowledge Telegram callback queries, treating expired query errors as non-fatal."""
    for cb_id, ack_text in callback_acks:
        try:
            telegram_request(
                token,
                "answerCallbackQuery",
                {"callback_query_id": cb_id, "text": ack_text[:180]},
                timeout=15,
                secrets=secrets,
            )
        except Exception as exc:
            err_msg = str(redact_secrets(exc, secrets))
            low = err_msg.lower()
            if "query is too old" in low or "query id is invalid" in low:
                print(
                    f"INFO: Telegram callback {cb_id} already expired before ack (decision still processed): {err_msg}"
                )
            else:
                print(f"WARNING: answerCallbackQuery failed: {err_msg}", file=sys.stderr)


def _reconcile_approvals_with_remote(
    approvals_path: Path,
    campaign_id: str,
    github_token: str,
    github_repo: str,
    ref: str,
) -> dict[str, Any]:
    """Refresh local approvals ledger from remote origin/main when GitHub credentials are present."""
    if approvals_path.is_file():
        local_ledger = json.loads(approvals_path.read_text(encoding="utf-8"))
    else:
        local_ledger = {"schema_version": 1, "campaign_id": campaign_id, "decisions": {}, "decisions_by_run": {}}

    if github_token and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github_repo):
        api_url = f"https://api.github.com/repos/{github_repo}/contents/approvals/{campaign_id}.json"
        try:
            remote = _gh_api(f"{api_url}?ref={ref}", github_token)
            if remote and remote.get("content"):
                remote_ledger = json.loads(base64.b64decode(remote["content"]).decode("utf-8"))
                reconciled = _merge_ledgers(local_ledger, remote_ledger, campaign_id)
                _atomic_write_json(approvals_path, reconciled)
                return reconciled
        except Exception:
            pass
    return local_ledger


def sync_approvals(
    *,
    campaign_id: str,
    manifest_path: Path,
    approvals_path: Path,
    reviewer: str = "telegram-owner",
    ref: str = "main",
    github_token: str = "",
    github_repo: str = "",
) -> dict[str, Any]:
    """Poll Telegram updates and record valid owner decisions into approvals/<campaign>.json."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    secrets = [s for s in (token, chat_id, github_token) if s]

    if not token or not chat_id:
        print("Telegram approval sync skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set.")
        return {"status": "skipped", "recorded": []}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if str(manifest.get("campaign_id", "")) != campaign_id:
        raise ValueError("Manifest campaign_id mismatch")
    run_id = str(manifest.get("source_run_id", "")).strip()
    if not run_id:
        raise ValueError("Manifest missing source_run_id")
    valid_cids = {str(c.get("candidate_id", "")) for c in manifest.get("clips") or [] if c.get("candidate_id")}
    if not valid_cids:
        return {"status": "empty_manifest", "recorded": []}

    all_recorded: list[dict[str, Any]] = []
    valid_run_ids: set[str] | None = None
    poll_offset: int | None = None
    max_pages = 10

    for page in range(1, max_pages + 1):
        poll_fields: dict[str, Any] = {
            "timeout": 0,
            "limit": 100,
            "allowed_updates": ["callback_query", "message"],
        }
        if poll_offset is not None:
            poll_fields["offset"] = poll_offset
        updates_resp = telegram_request(
            token,
            "getUpdates",
            poll_fields,
            timeout=30,
            secrets=secrets,
        )
        raw_updates = list(updates_resp.get("result") or [])
        if not raw_updates:
            if page == 1:
                reconciled = _reconcile_approvals_with_remote(
                    approvals_path, campaign_id, github_token, github_repo, ref
                )
                run_approved = sum(
                    1
                    for dec in ((reconciled.get("decisions_by_run") or {}).get(run_id) or {}).values()
                    if isinstance(dec, dict) and dec.get("decision") == "approved"
                )
                print(
                    f"No pending Telegram approval updates. "
                    f"(Reconciled ledger has {run_approved} approved clip(s) for run {run_id}.)"
                )
                return {"status": "no_updates", "recorded": []}
            break

        updates = sorted(
            raw_updates,
            key=lambda u: int(u.get("update_id") or 0) if str(u.get("update_id") or "").lstrip("-").isdigit() else 0,
        )

        if valid_run_ids is None and github_token and github_repo:
            has_other_run_cb = any(
                isinstance(upd.get("callback_query"), dict)
                and (lambda parts: len(parts) == 3 and parts[1].strip().isdigit() and parts[1].strip() != run_id)(
                    str((upd.get("callback_query") or {}).get("data", "")).strip().split("|", 2)
                )
                for upd in updates
            )
            if has_other_run_cb:
                active_ids = _list_active_review_package_run_ids(github_repo, github_token, campaign_id)
                if active_ids is not None:
                    valid_run_ids = active_ids | {run_id}

        if approvals_path.is_file():
            ledger = json.loads(approvals_path.read_text(encoding="utf-8"))
        else:
            ledger = {"schema_version": 1, "campaign_id": campaign_id, "decisions": {}, "decisions_by_run": {}}
        processed_cb_map = ledger.get("processed_callbacks") or {}

        parsed_decisions: dict[tuple[str, str], dict[str, Any]] = {}
        new_cb_markers: dict[str, dict[str, Any]] = {}
        callback_acks: list[tuple[str, str]] = []
        max_update_id = 0
        now = datetime.now(timezone.utc).isoformat()

        for upd in updates:
            uid = 0
            try:
                uid = int(upd.get("update_id", 0))
                if uid > max_update_id:
                    max_update_id = uid
            except (TypeError, ValueError):
                pass
            parsed = parse_telegram_update_for_campaign(
                upd,
                chat_id,
                campaign_id,
                run_id,
                valid_cids,
                valid_run_ids=valid_run_ids,
            )
            if not parsed:
                cb = upd.get("callback_query")
                if isinstance(cb, dict):
                    cb_info = _callback_identity(upd, chat_id)
                    cb_chat_id = cb_info["chat_id"]
                    cb_id = cb_info["callback_query_id"]
                    if cb_chat_id == chat_id and cb_id:
                        parts = str(cb.get("data", "")).strip().split("|", 2)
                        if len(parts) == 3 and valid_run_ids is not None and parts[1].strip() not in valid_run_ids:
                            ack_msg = f"Ignored: review package for run {parts[1].strip()} expired or missing"
                        elif len(parts) == 3:
                            ack_msg = f"Ignored: {parts[2].strip()} is not a valid candidate for {campaign_id}"
                        else:
                            ack_msg = "Ignored: unrecognized or expired approval action"
                        callback_acks.append((cb_id, ack_msg))
                continue

            target_run_id, cid, decision, notes, cb_id = parsed
            cb_info = _callback_identity(upd, chat_id) if isinstance(upd.get("callback_query"), dict) else None
            if cb_info and cb_info["key"] in processed_cb_map:
                if cb_id:
                    callback_acks.append((cb_id, f"Already recorded: {cid} ({decision}, run {target_run_id})"))
                continue

            item: dict[str, Any] = {
                "run_id": target_run_id,
                "candidate_id": cid,
                "decision": decision,
                "notes": notes,
            }
            if uid:
                item["update_id"] = uid
            if cb_info:
                item["chat_id"] = cb_info["chat_id"]
                item["message_id"] = cb_info["message_id"]
                item["callback_query_id"] = cb_info["callback_query_id"]
                new_cb_markers[cb_info["key"]] = {
                    "candidate_id": cid,
                    "run_id": target_run_id,
                    "decision": decision,
                    "chat_id": cb_info["chat_id"],
                    "message_id": cb_info["message_id"],
                    "callback_query_id": cb_info["callback_query_id"],
                    "update_id": uid,
                    "recorded_at": now,
                }
            parsed_decisions[(target_run_id, cid)] = item
            if cb_id:
                callback_acks.append((cb_id, f"{cid}: {decision} (run {target_run_id})"))

        # Acknowledge callback queries immediately before slow disk/GitHub persistence
        # so Telegram buttons stop spinning and live taps don't hit query-too-old.
        if callback_acks:
            _answer_callback_queries(token, callback_acks, secrets)

        if parsed_decisions:
            recorded: list[dict[str, Any]] = []
            for (target_run_id, cid), item in parsed_decisions.items():
                entry: dict[str, Any] = {
                    "candidate_id": cid,
                    "campaign_id": campaign_id,
                    "run_id": target_run_id,
                    "source_run_id": target_run_id,
                    "decision": item["decision"],
                    "notes": item["notes"],
                    "reviewer": reviewer,
                    "timestamp": now,
                    "reviewed_at": now,
                }
                for meta_key in ("chat_id", "message_id", "callback_query_id", "update_id"):
                    if item.get(meta_key):
                        entry[meta_key] = item[meta_key]
                recorded.append(entry)

            _merge_approval_entries(
                ledger,
                campaign_id,
                run_id,
                recorded,
                now,
                processed_callbacks=new_cb_markers,
                last_update_id=max_update_id,
            )
            _atomic_write_json(approvals_path, ledger)

            if github_token and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github_repo):
                rel_path = f"approvals/{campaign_id}.json"
                api_url = f"https://api.github.com/repos/{github_repo}/contents/{rel_path}"
                max_attempts = 5
                run_summary = ", ".join(dict.fromkeys(r["run_id"] for r in recorded))
                for attempt in range(1, max_attempts + 1):
                    remote = _gh_api(f"{api_url}?ref={ref}", github_token)
                    sha = remote.get("sha") if remote else None
                    if remote and remote.get("content"):
                        base_ledger = json.loads(base64.b64decode(remote["content"]).decode("utf-8"))
                    else:
                        base_ledger = {"schema_version": 1, "campaign_id": campaign_id, "decisions": {}, "decisions_by_run": {}}
                    remote_cb = base_ledger.get("processed_callbacks") or {}
                    pending_for_remote = [
                        r for r in recorded
                        if not r.get("callback_query_id")
                        or f"{r.get('chat_id') or chat_id}:{r.get('message_id') or '0'}:{r['callback_query_id']}" not in remote_cb
                    ]
                    if not pending_for_remote and remote and new_cb_markers:
                        _atomic_write_json(approvals_path, base_ledger)
                        break
                    ledger_to_push = _merge_approval_entries(
                        base_ledger,
                        campaign_id,
                        run_id,
                        pending_for_remote or recorded,
                        now,
                        processed_callbacks=new_cb_markers,
                        last_update_id=max_update_id,
                    )
                    body: dict[str, Any] = {
                        "message": f"Record Telegram review approvals for {campaign_id} (runs: {run_summary})",
                        "content": base64.b64encode((json.dumps(ledger_to_push, indent=2) + "\n").encode("utf-8")).decode("ascii"),
                        "branch": ref,
                    }
                    if sha:
                        body["sha"] = sha
                    try:
                        _gh_api(api_url, github_token, method="PUT", payload=body)
                        _atomic_write_json(approvals_path, ledger_to_push)
                        break
                    except GitHubAPIError as exc:
                        if exc.status_code in {409, 422} and attempt < max_attempts:
                            time.sleep(0.25 * attempt)
                            continue
                        raise

            all_recorded.extend(recorded)
        elif page == 1:
            _reconcile_approvals_with_remote(approvals_path, campaign_id, github_token, github_repo, ref)

        if max_update_id:
            try:
                telegram_request(
                    token,
                    "getUpdates",
                    {"offset": max_update_id + 1, "timeout": 0},
                    timeout=15,
                    secrets=secrets,
                )
            except Exception as exc:
                print(f"WARNING: Telegram offset ack failed: {redact_secrets(exc, secrets)}", file=sys.stderr)

        if len(raw_updates) < 100:
            break
        poll_offset = max_update_id + 1

    if not all_recorded:
        print("No matching Telegram approval decisions for this package.")
        return {"status": "no_matching_decisions", "recorded": []}

    run_ids_summary = ", ".join(dict.fromkeys(r["run_id"] for r in all_recorded))
    summary_lines = [
        "ClipOrbit Approval Recorded",
        f"Campaign: {campaign_id}",
        f"Run ID: {run_ids_summary}",
    ]
    for r in all_recorded:
        summary_lines.append(
            f"- {r['candidate_id']} (run {r['run_id']}): {r['decision']} (at {r['timestamp']})"
        )
    try:
        telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": "\n".join(summary_lines)[:3900]},
            timeout=15,
            secrets=secrets,
        )
    except Exception as exc:
        print(f"WARNING: Telegram confirmation message failed: {redact_secrets(exc, secrets)}", file=sys.stderr)

    for r in all_recorded:
        print(f"TELEGRAM APPROVAL RECORDED: {r['candidate_id']} -> {r['decision']} (run {r['run_id']})")
    return {"status": "recorded", "recorded": all_recorded}


def find_latest_review_package_artifact(
    repo: str,
    github_token: str,
    campaign_id: str = "",
) -> dict[str, str] | None:
    """Find the newest completed workflow run ID and artifact name scoped by `campaign_id`."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GITHUB_REPOSITORY")
    if not github_token:
        raise RuntimeError("Missing GITHUB_TOKEN")

    runs_resp = _gh_api(
        f"https://api.github.com/repos/{repo}/actions/runs?status=completed&per_page=50",
        github_token,
    ) or {}
    completed_ids = {
        str(r.get("id"))
        for r in runs_resp.get("workflow_runs") or []
        if r.get("id") is not None
    }

    artifacts_resp = _gh_api(
        f"https://api.github.com/repos/{repo}/actions/artifacts?per_page=100",
        github_token,
    ) or {}
    target_cid = str(campaign_id or "").strip().lower()
    scoped_candidates: list[tuple[str, str, str]] = []
    legacy_candidates: list[tuple[str, str, str]] = []
    for art in artifacts_resp.get("artifacts") or []:
        if art.get("expired") is True:
            continue
        name = str(art.get("name") or "")
        parsed = _parse_review_artifact_name(name)
        if not parsed:
            continue
        art_cid, run_id = parsed
        if completed_ids and run_id not in completed_ids:
            continue
        created_at = str(art.get("created_at") or "")
        if art_cid:
            if not target_cid or art_cid == target_cid:
                scoped_candidates.append((created_at, run_id, name))
        else:
            legacy_candidates.append((created_at, run_id, name))

    pool = scoped_candidates if (target_cid and scoped_candidates) else (scoped_candidates or legacy_candidates)
    if not pool:
        return None
    pool.sort(key=lambda item: (item[0], int(item[1])), reverse=True)
    return {"run_id": pool[0][1], "artifact_name": pool[0][2]}


def find_latest_review_package_run_id(repo: str, github_token: str, campaign_id: str = "") -> str | None:
    """Find the newest completed workflow run ID that has an active review-package artifact."""
    found = find_latest_review_package_artifact(repo, github_token, campaign_id=campaign_id)
    return found["run_id"] if found else None


def resolve_upload_entry(
    ledger: dict[str, Any],
    candidate_id: str,
    platform: str,
    run_id: str,
) -> tuple[str, dict[str, Any]]:
    """Resolve upload state scoped by (source_run_id, candidate_id, platform).

    Checks run-scoped keys first (``<run_id>:<candidate_id>:<platform>`` in ``uploads`` and
    ``uploads_by_run[run_id][<candidate_id>:<platform>]``), then falls back to legacy un-scoped
    keys (``<candidate_id>:<platform>``) only when the legacy entry matches ``run_id`` or has no
    recorded ``source_run_id``/``run_id``.
    """
    run_key = str(run_id or "").strip()
    legacy_key = f"{candidate_id}:{platform}"
    scoped_key = f"{run_key}:{candidate_id}:{platform}" if run_key else legacy_key
    uploads = ledger.get("uploads") or {}

    if run_key and isinstance(uploads.get(scoped_key), dict) and uploads[scoped_key]:
        return scoped_key, uploads[scoped_key]

    by_run = ((ledger.get("uploads_by_run") or {}).get(run_key) or {}) if run_key else {}
    if isinstance(by_run.get(legacy_key), dict) and by_run[legacy_key]:
        return scoped_key, by_run[legacy_key]

    legacy_entry = uploads.get(legacy_key)
    if isinstance(legacy_entry, dict) and legacy_entry:
        entry_run = str(legacy_entry.get("source_run_id") or legacy_entry.get("run_id") or "").strip()
        if not entry_run or not run_key or entry_run == run_key:
            return legacy_key, legacy_entry

    return scoped_key, {}


def plan_pending_uploads(
    *,
    campaign_path: Path,
    manifest_path: Path,
    approvals_path: Path,
    publishing_path: Path,
    platforms: list[str] | None = None,
) -> dict[str, list[str]]:
    """Compute approved, not-yet-published candidate IDs per enabled destination."""
    import yaml

    campaign = yaml.safe_load(campaign_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    approvals = (
        json.loads(approvals_path.read_text(encoding="utf-8"))
        if approvals_path.is_file()
        else {"decisions": {}}
    )
    ledger = (
        json.loads(publishing_path.read_text(encoding="utf-8"))
        if publishing_path.is_file()
        else {"uploads": {}}
    )

    campaign_cid = str((campaign.get("campaign") or {}).get("id") or "").strip()
    manifest_cid = str(manifest.get("campaign_id") or "").strip()
    if campaign_cid and manifest_cid and manifest_cid != campaign_cid:
        raise ValueError(f"Manifest campaign mismatch: expected {campaign_cid!r}, got {manifest_cid!r}")

    run_id = str(manifest.get("source_run_id", "")).strip()
    destinations = campaign.get("publishing", {}).get("destinations", {})
    target_platforms = platforms or ["youtube", "instagram"]
    source_policy = campaign.get("source")

    plan: dict[str, list[str]] = {}
    for plat in target_platforms:
        if destinations.get(plat, {}).get("enabled") is not True:
            continue
        pending: list[str] = []
        for clip in manifest.get("clips") or []:
            cid = str(clip.get("candidate_id", "")).strip()
            if not cid:
                continue
            if campaign_cid:
                iso_issues = validate_source_and_campaign(
                    campaign_id=campaign_cid,
                    declared_campaign_id=str(clip.get("campaign_id") or manifest_cid).strip(),
                    source_campaign_id=str(clip.get("source_campaign_id") or manifest.get("source_campaign_id") or "").strip(),
                    candidate_id=cid,
                    source_provider=str(clip.get("source_provider") or manifest.get("source_provider") or "").strip(),
                    source_url=str(clip.get("source_url") or manifest.get("source_url") or "").strip(),
                    source_file=str(clip.get("video_path") or manifest.get("source_file") or "").strip(),
                    text=" ".join(
                        [
                            str(clip.get("title") or ""),
                            str(clip.get("hook_idea") or ""),
                            str(clip.get("transcript_excerpt") or ""),
                        ]
                    ),
                    source_policy=source_policy,
                )
                if iso_issues:
                    print(
                        f"WARNING: Skipping {cid} due to campaign/source isolation check: {'; '.join(iso_issues)}",
                        file=sys.stderr,
                    )
                    continue
            dec = resolve_approval_entry(approvals, cid, run_id)
            dec_run_id = str(dec.get("source_run_id") or dec.get("run_id") or "").strip()
            dec_ts = str(dec.get("reviewed_at") or dec.get("timestamp") or "").strip()
            if dec.get("decision") != "approved" or dec_run_id != run_id:
                continue
            if not dec.get("reviewer") or not dec_ts:
                continue
            upload_key, upload_entry = resolve_upload_entry(ledger, cid, plat, run_id)
            state = str(upload_entry.get("status", "")).strip()
            if state in {"upload_started", "published", "unknown_manual_review"}:
                if state in {"upload_started", "unknown_manual_review"}:
                    print(
                        f"WARNING: Skipping {upload_key} with prior state={state}; manual review needed",
                        file=sys.stderr,
                    )
                continue
            pending.append(cid)
        if pending:
            plan[plat] = pending
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", required=False, default=os.getenv("CAMPAIGN_ID", "boxabl-clipping"))
    parser.add_argument("--manifest", required=False, type=Path)
    parser.add_argument("--approvals", required=False, type=Path)
    parser.add_argument("--campaign-file", required=False, type=Path)
    parser.add_argument("--publishing", required=False, type=Path)
    parser.add_argument("--platforms", default="youtube,instagram")
    parser.add_argument("--reviewer", default=os.getenv("GITHUB_ACTOR", "telegram-owner"))
    parser.add_argument("--ref", default="main")
    parser.add_argument(
        "--resolve-run-id",
        action="store_true",
        help="Print the latest completed review-package run ID and exit.",
    )
    parser.add_argument(
        "--resolve-artifact-json",
        action="store_true",
        help="Print JSON with run_id and artifact_name for the selected campaign and exit.",
    )
    parser.add_argument(
        "--plan-output",
        type=Path,
        default=None,
        help="Optional path to write per-platform pending approved candidate IDs JSON.",
    )
    args = parser.parse_args(argv)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    secrets = [s for s in (token, chat_id, gh_token) if s]

    try:
        if args.resolve_artifact_json:
            found = find_latest_review_package_artifact(gh_repo, gh_token, campaign_id=args.campaign)
            print(json.dumps(found or {}))
            return 0
        if args.resolve_run_id:
            run_id = find_latest_review_package_run_id(gh_repo, gh_token, campaign_id=args.campaign)
            if run_id:
                print(run_id)
            return 0

        if not args.manifest or not args.approvals:
            parser.error("--manifest and --approvals are required unless --resolve-run-id is used")

        sync_approvals(
            campaign_id=args.campaign,
            manifest_path=args.manifest,
            approvals_path=args.approvals,
            reviewer=args.reviewer or "telegram-owner",
            ref=args.ref,
            github_token=gh_token,
            github_repo=gh_repo,
        )

        if args.plan_output is not None:
            campaign_file = args.campaign_file or Path(f"campaigns/{args.campaign}.yaml")
            publishing_file = args.publishing or Path(f"publishing/{args.campaign}.json")
            plat_list = [x.strip().lower() for x in args.platforms.split(",") if x.strip()]
            plan = plan_pending_uploads(
                campaign_path=campaign_file,
                manifest_path=args.manifest,
                approvals_path=args.approvals,
                publishing_path=publishing_file,
                platforms=plat_list,
            )
            args.plan_output.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        return 0
    except Exception as exc:
        print(f"ERROR: {redact_secrets(exc, secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
