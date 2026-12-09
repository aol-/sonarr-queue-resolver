#!/usr/bin/env python3
"""Auto-removes orphaned completed Sonarr queue items blocked by Not an upgrade."""

from __future__ import annotations

import argparse
import sys
import urllib.error

from sonarr_queue_resolver import (
    NOT_REVISION_UPGRADE_MSG,
    NOT_UPGRADE_MSG,
    SINGLE_FILE_SEASON_MSG,
    SonarrClient,
    add_sonarr_connection_args,
    extract_queue_messages,
    log,
    resolve_connection,
)


def _is_cleanable_non_upgrade(rec: dict) -> bool:
    """Return True when completed record is blocked only by non-upgrade/non-revision."""
    if rec.get("status") != "completed":
        return False
    msgs = extract_queue_messages(rec)
    if SINGLE_FILE_SEASON_MSG in msgs:
        return False
    return NOT_UPGRADE_MSG in msgs or NOT_REVISION_UPGRADE_MSG in msgs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Remove completed Sonarr queue items blocked by 'Not an upgrade for existing episode file'."
    )
    add_sonarr_connection_args(parser)
    parser.add_argument("--dry-run", action="store_true", help="Log matching downloads without deleting.")
    args = parser.parse_args()

    base_url, api_key = resolve_connection(args)
    client = SonarrClient(api_key=api_key, base_url=base_url)

    try:
        q = client.get("/queue?includeUnknownSeriesItems=true&includeEpisode=true&pageSize=200")
    except urllib.error.URLError:
        return 0

    by_dl: dict[str, list[dict]] = {}
    for rec in q.get("records", []):
        key = str(rec.get("downloadId") or rec.get("id"))
        by_dl.setdefault(key, []).append(rec)

    for dl_key, recs in by_dl.items():
        if not recs:
            continue
        if not all(
            _is_cleanable_non_upgrade(rec) and bool((rec.get("episode") or {}).get("hasFile"))
            for rec in recs
        ):
            continue

        target = recs[0]
        if args.dry_run:
            log(f"DRY-RUN cleanup non-upgrade download [{dl_key}] (#{target['id']}): {target.get('title')}")
            continue
        try:
            client.delete(f"/queue/{target['id']}?removeFromClient=true&blocklist=false")
            log(f"Cleaned non-upgrade download [{dl_key}] (#{target['id']}): {target.get('title')}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                log(f"Failed cleaning #{target['id']}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
