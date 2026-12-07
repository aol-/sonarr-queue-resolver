# Sonarr Queue Resolver (`v1.0.0`)

Zero-dependency Python 3 CLI and cron/systemd automation suite that safely unblocks Sonarr v3 completed downloads stuck in **Activity → Queue** (`release was matched to series by ID`, theatrical recap movies matched as full seasons, orphaned partial season packs, and non-upgrade leftovers) without sacrificing safety against wrong-show false imports.

## What It Solves

1. **ID-Matched Releases Blocked at Import (`sonarr_queue_resolver.py`)**
   When Sonarr grabs a release by TVDB/IMDb ID whose folder or file naming fails automatic title+year matching (for example, an uploader tagging Season 2 with `2023` instead of the premiere year `2022`), Sonarr stalls the completed download with:
   > *"Found matching series via grab history, but release was matched to series by ID."*

   The resolver inspects each blocked `downloadId` group across four conservative checks and takes one of three actions:
   - **`AUTO_IMPORT`**: Only when normalized title/alias matches, release year matches either the series premiere year or the matched episode air-date years with no cross-series library collision, any filename episode title matches Sonarr's episode title (with `Part N` normalization), `manualimport` reports zero rejections, and `ffprobe` confirms valid video streams and plausible runtime (`0.35×`–`3.0×` expected). Triggers `ManualImport` and cleans empty completed client entries once imported.
   - **`WRONG_SHOW`**: When a clear contradiction exists (explicit episode-title mismatch such as `Pilot` vs `Who Do You Think You Are?`, regional suffix mismatch such as `US` vs `UK`, year matching a colliding series in the library, or a single theatrical recap/compilation movie matched to a multi-episode season pack). Removes the item (`removeFromClient=true&blocklist=true`) and triggers `EpisodeSearch` or `SeasonSearch`.
   - **`AMBIGUOUS`**: Left untouched in the queue and logged once per state change so manual review stays easy without log spam.

2. **Orphaned Partial Season Packs (`sonarr_queue_resolver.py`)**
   When Sonarr partially imports episodes from a multi-episode release (`downloadFolderImported` in history) and later stalls in `importPending` with *"No files found are eligible for import in ..."* because the folder was deleted or only non-video / `Sample` leftovers (`<= 10 MB`) remain past `--orphan-min-age` (default `180s`):
   - If **all** queued episodes already have `hasFile=True`: removes the queue/client entry with `blocklist=false` so valid releases are not needlessly blocklisted.
   - If any queued episodes still lack files (`hasFile=False`): removes with `blocklist=true` and triggers `EpisodeSearch` / `SeasonSearch` for the missing episodes.

3. **Non-Upgrade Queue Cleaner (`sonarr_clean_non_upgrades.py`)**
   Removes orphaned completed downloads grouped by `downloadId` where every remaining record is blocked solely by *"Not an upgrade for existing episode file"* (`removeFromClient=true&blocklist=false`).

## Requirements

- Python 3.10+ (standard library only — zero external `pip` packages)
- Optional: `ffprobe` (from `ffmpeg`) for media stream & duration verification (skipped gracefully if absent in PATH)
- Sonarr v3 API key (`--api-key`, `SONARR_API_KEY`, or `--config-xml` / `SONARR_CONFIG_XML`)

## Usage

```bash
# Dry-run inspection using Sonarr config.xml and Docker-to-host path mappings
./sonarr_queue_resolver.py \
  --url http://127.0.0.1:8989/api/v3 \
  --config-xml /path/to/sonarr/config.xml \
  --path-map /Media/=/srv/media/ \
  --path-map /Downloads/complete/=/srv/downloads/complete/ \
  --dry-run

# Execute live queue resolution (cron-safe with flock locking)
./sonarr_queue_resolver.py \
  --config-xml /path/to/sonarr/config.xml \
  --path-map /Media/=/srv/media/ \
  --path-map /Downloads/complete/=/srv/downloads/complete/

# Clean completed "Not an upgrade" queue leftovers using environment variables
SONARR_URL="http://127.0.0.1:8989/api/v3" \
SONARR_API_KEY="your-api-key" \
  ./sonarr_clean_non_upgrades.py --dry-run
```

## Configuration Reference

| Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--url` | `SONARR_URL` | `http://127.0.0.1:8989/api/v3` | Sonarr v3 API base URL |
| `--api-key` | `SONARR_API_KEY` | — | Sonarr API key |
| `--config-xml` | `SONARR_CONFIG_XML` | `/config/config.xml` (if present) | Path to Sonarr `config.xml` |
| `--path-map SRC=DST` | `SONARR_PATH_MAPS` (`;` delimited) | — | Maps Sonarr container paths to host paths for `ffprobe` and leftover scans |
| `--state-file` | `SONARR_RESOLVER_STATE` | `~/.local/state/sonarr-queue-resolver/state.json` | Persistent state file to avoid duplicate log entries |
| `--lock-file` | `SONARR_RESOLVER_LOCK` | `<tmp>/sonarr_queue_resolver.lock` | `flock` lock file preventing overlapping runs |
| `--orphan-min-age` | `SONARR_ORPHAN_MIN_AGE` | `180` | Seconds after last `downloadFolderImported` before cleaning empty/junk packs |
| `--dry-run` | — | `false` | Inspect and log planned actions without mutating queue or disk |

## Automation Examples

See [`examples/`](./examples/) for sample cron entries and systemd service/timer units.

## Testing

```bash
python3 test_sonarr_queue_resolver.py -v
```

## License

GPL-3.0-or-later (see `LICENSE`).
