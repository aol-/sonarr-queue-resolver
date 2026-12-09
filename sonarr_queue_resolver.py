#!/usr/bin/env python3
"""Safely resolves Sonarr queue items blocked by ID-only matching or orphaned packs.

When Sonarr grabs a release by TVDB/IMDb ID whose folder/file name fails title+year
matching at import time (for example, when an uploader tags a season pack with the
season's air year instead of the series premiere year, such as
`Show.Name.2023.S02` for `Show Name` (2022)), Sonarr blocks automatic import with:
  "Found matching series via grab history, but release was matched to series by ID."

This script evaluates blocked queue items grouped by `downloadId`:
  - AUTO_IMPORT: Only when normalized title/alias matches, release year is valid
    for the series/matched episodes with no cross-series collision, any filename
    episode title matches Sonarr's episode title, manualimport reports zero
    rejections, and ffprobe confirms valid video streams and plausible runtime.
  - WRONG_SHOW: When there is a clear show contradiction (explicit episode-title
    mismatch, region suffix mismatch like US vs UK, year matching a colliding
    series, or a single-file recap movie matched to a full season). Removes from
    client, blocklists the release, and triggers re-search.
  - ORPHANED_PACK: When a download stays stuck in `importPending` with
    "No files found are eligible for import in" after partial episodes already
    imported and only non-video/sample junk or an empty folder remains. Cleans the
    queue/client entry (`blocklist=false` if all queued episodes now have files,
    `blocklist=true` + re-search if episodes are still missing).
  - AMBIGUOUS: Left untouched in queue and logged once per state to avoid noise.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Sequence

DEFAULT_SONARR_URL = "http://127.0.0.1:8989/api/v3"
DEFAULT_STATE_PATH = Path(
    os.environ.get(
        "SONARR_RESOLVER_STATE",
        str(Path.home() / ".local/state/sonarr-queue-resolver/state.json"),
    )
)
DEFAULT_LOCK_PATH = Path(
    os.environ.get(
        "SONARR_RESOLVER_LOCK",
        str(Path(tempfile.gettempdir()) / "sonarr_queue_resolver.lock"),
    )
)
DEFAULT_ORPHAN_MIN_AGE = int(os.environ.get("SONARR_ORPHAN_MIN_AGE", "180"))
DEFAULT_DEAD_GRAB_MIN_AGE = int(os.environ.get("SONARR_DEAD_GRAB_MIN_AGE", "3600"))

ID_MATCH_MSG = "release was matched to series by ID"
NOT_UPGRADE_MSG = "Not an upgrade for existing episode file"
NOT_REVISION_UPGRADE_MSG = "Not a quality revision upgrade for existing episode file"
SINGLE_FILE_SEASON_MSG = "Single episode file contains all episodes in seasons"
NO_FILES_ELIGIBLE_MSG = "No files found are eligible for import in"
SERIES_MISMATCH_MSG = "Series title mismatch"

RECAP_MOVIE_RE = re.compile(
    r"\b(?:gekijouban|theatrical|recap|compilation|movie|extras?|bonus|featurette|"
    r"premiere[ ._-]party|behind[ ._-]the[ ._-]scenes)\b",
    re.I,
)
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".mov", ".wmv"}
ARCHIVE_EXTS = {".rar", ".zip", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"}
RAR_PART_RE = re.compile(r"\.(?:r\d{2,3}|part\d+\.rar)$", re.I)
MIN_NON_SAMPLE_BYTES = 10 * 1024 * 1024
MIN_DEAD_VIDEO_BYTES = 1 * 1024 * 1024
SAMPLE_NAME_RE = re.compile(r"(?:^|[.\-_ \[])sample(?:[.\-_ \]]|$)", re.I)
EPISODE_CODE_RE = re.compile(r"\bs\d{1,3}e\d{1,3}\b|\b\d{1,2}x\d{2,3}\b", re.I)

# Tokens that mark the start of technical/release metadata after SxxExx.
TECH_TOKENS = {
    "2160p", "1080p", "720p", "576p", "480p", "4k", "uhd", "sd",
    "web", "webdl", "web-dl", "webrip", "hdrip", "bdrip", "brrip", "bluray",
    "blu-ray", "dvd", "dvdrip", "hdtv", "pdtv", "remux", "complete",
    "h264", "h.264", "x264", "h265", "h.265", "x265", "hevc", "av1", "xvid",
    "10bit", "8bit", "hdr", "hdr10", "hdr10plus", "dv", "dovi", "sdr", "hybrid",
    "ddp5", "ddp5.1", "ddp2", "ddp2.0", "dd5", "dd5.1", "dd2", "aac", "aac2",
    "ac3", "eac3", "flac", "opus", "dts", "dtshd", "truehd", "atmos", "qaac",
    "repack", "proper", "real", "internal", "remastered", "extended", "uncut",
    "multi", "dual", "dubbed", "subbed", "msubs", "eng", "english", "german",
    "french", "spanish", "japanese", "jpn", "amzn", "hmax", "max", "dsnp",
    "atvp", "nf", "hulu", "pmtp", "pcok", "all4", "bili", "cr", "itunes",
}

REGION_TOKENS = {"us", "uk", "au", "ca", "nz", "de", "fr", "jp"}
ARTICLES = {"the", "a", "an"}


def log(msg: str) -> None:
    """Print a timestamped log line."""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def get_api_key(config_path: Path) -> str:
    """Read Sonarr API key from a Sonarr config.xml file."""
    tree = ET.parse(config_path)
    key = tree.findtext("ApiKey")
    if not key:
        raise RuntimeError(f"ApiKey not found in {config_path}")
    return key.strip()


def resolve_api_key(
    api_key: str | None = None,
    config_xml: str | Path | None = None,
) -> str:
    """Resolve Sonarr API key from explicit value, env var, or config.xml."""
    if api_key and api_key.strip():
        return api_key.strip()
    env_key = os.environ.get("SONARR_API_KEY", "").strip()
    if env_key:
        return env_key
    cfg = config_xml or os.environ.get("SONARR_CONFIG_XML", "").strip()
    if cfg:
        return get_api_key(Path(cfg))
    default_cfg = Path("/config/config.xml")
    if default_cfg.is_file():
        return get_api_key(default_cfg)
    raise RuntimeError(
        "No Sonarr API key configured. Pass --api-key / SONARR_API_KEY or "
        "--config-xml / SONARR_CONFIG_XML."
    )


def add_sonarr_connection_args(parser: argparse.ArgumentParser) -> None:
    """Register common Sonarr API connection flags on an ArgumentParser."""
    parser.add_argument(
        "--url",
        default=os.environ.get("SONARR_URL", DEFAULT_SONARR_URL),
        help="Sonarr v3 API base URL (env: SONARR_URL, default: %(default)s)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Sonarr API key (env: SONARR_API_KEY)",
    )
    parser.add_argument(
        "--config-xml",
        default=None,
        help="Path to Sonarr config.xml containing <ApiKey> (env: SONARR_CONFIG_XML)",
    )


def resolve_connection(args: argparse.Namespace) -> tuple[str, str]:
    """Return (base_url, api_key) from parsed CLI arguments and environment."""
    return args.url.rstrip("/"), resolve_api_key(args.api_key, args.config_xml)


def parse_path_maps(specs: Sequence[str] | None = None) -> tuple[tuple[str, str], ...]:
    """Parse SRC=DST container-to-host path mapping specifications."""
    raw_items: list[str] = []
    env_maps = os.environ.get("SONARR_PATH_MAPS", "").strip()
    if env_maps:
        raw_items.extend(part.strip() for part in re.split(r"[;,\n]+", env_maps) if part.strip())
    if specs:
        raw_items.extend(s.strip() for s in specs if s and s.strip())

    parsed: list[tuple[str, str]] = []
    for item in raw_items:
        if "=" not in item:
            raise ValueError(f"Invalid path map '{item}': expected CONTAINER_PREFIX=HOST_PREFIX")
        src, dst = item.split("=", 1)
        if not src or not dst:
            raise ValueError(f"Invalid path map '{item}': empty prefix")
        parsed.append((src, dst))
    return tuple(parsed)


def extract_queue_messages(rec: dict[str, Any]) -> str:
    """Flatten statusMessages and errorMessage from a Sonarr queue record."""
    msgs = " ".join(
        m for sm in (rec.get("statusMessages") or []) for m in (sm.get("messages") or [])
    )
    if rec.get("errorMessage"):
        msgs = f"{msgs} {rec['errorMessage']}".strip()
    return msgs


class SonarrClient:
    """Minimal HTTP JSON client for Sonarr v3 API."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_SONARR_URL) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, payload: Any = None, timeout: int = 20) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"X-Api-Key": self.api_key}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

    def get(self, path: str, timeout: int = 20) -> Any:
        return self.request("GET", path, timeout=timeout)

    def post(self, path: str, payload: Any, timeout: int = 30) -> Any:
        return self.request("POST", path, payload=payload, timeout=timeout)

    def delete(self, path: str, timeout: int = 20) -> Any:
        return self.request("DELETE", path, timeout=timeout)


def strip_trailing_year(title: str) -> tuple[str, int]:
    """Strip an explicit trailing `(YYYY)` or `[YYYY]` from a series title."""
    m = re.match(r"^(.*?)\s*[\(\[](\d{4})[\)\]]\s*$", title.strip())
    if m:
        return m.group(1).strip(), int(m.group(2))
    return title.strip(), 0


def norm_title(s: str) -> str:
    """Normalize a series or episode title for comparison."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = s.replace("&", " and ")
    s = re.sub(r"['’]", "", s)
    tokens = re.findall(r"[a-z0-9]+", s.lower())
    return " ".join(tokens)


def map_container_path(
    container_path: str,
    path_maps: Sequence[tuple[str, str]] = (),
) -> str:
    """Map a Sonarr container path to the corresponding host path."""
    for prefix, host_prefix in path_maps:
        if container_path.startswith(prefix):
            return host_prefix + container_path[len(prefix):]
    return container_path


def _is_sample_video(path: Path, root: Path) -> bool:
    """Return True if path appears to be a sample video rather than an episode."""
    try:
        rel_parts = path.relative_to(root).parts[:-1]
    except ValueError:
        rel_parts = ()
    if any(part.lower() in {"sample", "samples"} for part in rel_parts):
        return True
    return bool(SAMPLE_NAME_RE.search(path.stem)) and not bool(EPISODE_CODE_RE.search(path.stem))


def find_non_sample_videos(
    root: Path,
    min_bytes: int = MIN_NON_SAMPLE_BYTES,
) -> list[Path]:
    """Return non-sample video files larger than min_bytes under root."""
    try:
        if not root.exists():
            return []
        candidates = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    except OSError:
        return []

    found: list[Path] = []
    for p in candidates:
        if p.suffix.lower() not in VIDEO_EXTS:
            continue
        if _is_sample_video(p, root):
            continue
        try:
            if p.stat().st_size > min_bytes:
                found.append(p)
        except OSError:
            continue
    return found


def has_pending_archives(root: Path) -> bool:
    """Return True if root still contains unextracted archive files."""
    try:
        if not root.is_dir():
            return False
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            low = p.name.lower()
            if p.suffix.lower() in ARCHIVE_EXTS or RAR_PART_RE.search(low):
                return True
    except OSError:
        return True
    return False


def detect_single_file_season_mismatch(
    series: dict[str, Any],
    episodes: list[dict[str, Any]],
    release_title: str,
    mi_items: list[dict[str, Any]],
    skip_probe: bool = False,
    path_maps: Sequence[tuple[str, str]] = (),
) -> tuple[bool, str]:
    """Return True if manualimport is a single recap/extra file mapped to a full season."""
    if len(mi_items) != 1:
        return False, ""
    only_item = mi_items[0]
    rej_text = " ".join(r.get("reason", "") for r in (only_item.get("rejections") or []))
    if SINGLE_FILE_SEASON_MSG not in rej_text:
        return False, ""

    season_num = only_item.get("seasonNumber")
    if season_num is None and only_item.get("episodes"):
        season_num = only_item["episodes"][0].get("seasonNumber")
    season_eps = [
        ep for ep in episodes
        if season_num is not None and ep.get("seasonNumber") == season_num
    ]
    fname = only_item.get("name") or only_item.get("relativePath") or ""
    is_non_ep_named = bool(RECAP_MOVIE_RE.search(release_title) or RECAP_MOVIE_RE.search(fname))
    short_runtime = False
    if not skip_probe:
        ok, dur_sec, _ = probe_video(map_container_path(only_item["path"], path_maps))
        series_runtime = int(series.get("runtime") or 0)
        if ok and dur_sec > 0 and series_runtime > 0 and len(season_eps) >= 4:
            expected_season_sec = len(season_eps) * series_runtime * 60
            if dur_sec < 0.60 * expected_season_sec:
                short_runtime = True
    if (is_non_ep_named and len(season_eps) >= 3) or short_runtime:
        return True, (
            f"single file '{fname}' is a recap/compilation/extra rather than full season episodes"
        )
    return False, ""


def extract_episode_title_from_tokens(release_tokens: str, release_group: str = "") -> str:
    """Extract candidate episode title from Sonarr's parsedEpisodeInfo.releaseTokens."""
    if not release_tokens:
        return ""
    text = release_tokens.strip()
    if release_group:
        suffix = f"-{release_group}"
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    text = re.sub(r"\[[^\]]*\]", " ", text)
    raw_parts = [p for p in re.split(r"[\s._]+", text.strip(" ._-")) if p]

    # Skip leading date tokens (e.g. 2026.07.22) or leftover multi-ep markers (e.g. E02)
    idx = 0
    while idx < len(raw_parts) and (
        re.match(r"^\d{2,4}$", raw_parts[idx])
        or re.match(r"^e\d{1,3}$", raw_parts[idx], re.I)
    ):
        idx += 1
    raw_parts = raw_parts[idx:]

    ep_words: list[str] = []
    for tok in raw_parts:
        low_clean = re.sub(r"[^a-z0-9-]", "", tok.lower())
        if not low_clean:
            continue
        if (
            low_clean in TECH_TOKENS
            or low_clean.replace("-", "") in TECH_TOKENS
            or re.match(r"^(2160|1080|720|576|480)[pi]$", low_clean)
            or re.match(r"^(h|x)26[45]$", low_clean)
            or re.match(r"^(ddp?|eac3|ac3|aac)\d", low_clean)
        ):
            break
        ep_words.append(tok)
    return " ".join(ep_words).strip(" -")


def episode_titles_match(candidate: str, expected_titles: list[str]) -> bool:
    """Return True if a filename's candidate episode title matches any expected title."""
    def tokens_for(text: str) -> list[str]:
        n = norm_title(text)
        return [p for p in n.split() if p not in ARTICLES and p != "part"]

    cand_toks = tokens_for(candidate)
    if not cand_toks:
        return True
    cand_set = set(cand_toks)

    for exp in expected_titles:
        exp_toks = tokens_for(exp)
        if not exp_toks:
            continue
        exp_set = set(exp_toks)
        if cand_toks == exp_toks or cand_set == exp_set:
            return True
        overlap = len(cand_set & exp_set)
        if overlap >= max(1, min(len(cand_set), len(exp_set))) and (
            overlap / max(len(cand_set), len(exp_set)) >= 0.75
        ):
            return True
    return False


def probe_video(host_path: str) -> tuple[bool, float, str]:
    """Verify video readability, stream presence, and duration via ffprobe."""
    if not os.path.isfile(host_path):
        return False, 0.0, f"missing host file: {host_path}"
    size = os.path.getsize(host_path)
    if size < 1_000_000:
        return False, 0.0, f"file too small ({size} bytes)"
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration:stream=codec_type", "-of", "json", host_path,
            ],
            stderr=subprocess.STDOUT,
            timeout=20,
        ).decode("utf-8", errors="replace")
        info = json.loads(out)
        streams = info.get("streams") or []
        if not any(s.get("codec_type") == "video" for s in streams):
            return False, 0.0, "no video stream"
        dur = float((info.get("format") or {}).get("duration") or 0.0)
        if dur < 60.0:
            return False, dur, f"duration too short ({dur:.1f}s)"
        return True, dur, "ok"
    except FileNotFoundError:
        return True, 0.0, "ffprobe unavailable"
    except Exception as exc:
        return False, 0.0, f"ffprobe failed: {exc}"


def evaluate_release(
    client: Any,
    series: dict[str, Any],
    all_series: list[dict[str, Any]],
    episodes: list[dict[str, Any]],
    release_title: str,
    mi_items: list[dict[str, Any]],
    parse_cache: dict[str, dict[str, Any]],
    skip_probe: bool = False,
    path_maps: Sequence[tuple[str, str]] = (),
) -> tuple[str, str, list[dict[str, Any]]]:
    """Evaluate a blocked ID-matched download.

    Returns (decision, reason, eligible_items) where decision is one of:
      - "AUTO_IMPORT"
      - "WRONG_SHOW"
      - "AMBIGUOUS"
    """
    def parse(title: str) -> dict[str, Any]:
        if title not in parse_cache:
            parse_cache[title] = client.get("/parse?title=" + urllib.parse.quote(title))
        return parse_cache[title]

    eligible = [
        it for it in mi_items
        if not it.get("rejections") and it.get("series") and it.get("episodes")
        and it["series"].get("id") == series["id"]
    ]
    if not eligible:
        reasons = [
            f"{it.get('relativePath')}: {[r.get('reason') for r in (it.get('rejections') or [])]}"
            for it in mi_items
        ]
        is_recap_or_extra, mismatch_reason = detect_single_file_season_mismatch(
            series=series,
            episodes=episodes,
            release_title=release_title,
            mi_items=mi_items,
            skip_probe=skip_probe,
            path_maps=path_maps,
        )
        if is_recap_or_extra:
            return "WRONG_SHOW", mismatch_reason, []
        return "AMBIGUOUS", f"no eligible manualimport items ({'; '.join(reasons[:3])})", []

    ep_by_id = {ep["id"]: ep for ep in episodes}

    series_base_title, series_title_year = strip_trailing_year(series["title"])
    series_has_year_suffix = series_title_year > 0
    valid_title_norms = {norm_title(series_base_title)}
    for alt in series.get("alternateTitles") or []:
        t = (alt.get("title") or "").strip()
        if t:
            valid_title_norms.add(norm_title(strip_trailing_year(t)[0]))

    rel_parse = parse(release_title) if release_title else {}
    rel_pe = rel_parse.get("parsedEpisodeInfo") or {}
    rel_sti = rel_pe.get("seriesTitleInfo") or {}
    rel_title_ny = (rel_sti.get("titleWithoutYear") or "").strip()
    rel_year = int(rel_sti.get("year") or 0)

    file_years: set[int] = set()
    file_titles_ny: set[str] = set()
    explicit_ep_title_checks: list[tuple[str, bool, str]] = []
    matched_ep_air_years: set[int] = set()

    for it in eligible:
        fname = it.get("name") or Path(it["path"]).stem
        fp = parse(fname)
        fpe = fp.get("parsedEpisodeInfo") or {}
        fsti = fpe.get("seriesTitleInfo") or {}
        ftitle_ny = (fsti.get("titleWithoutYear") or "").strip()
        fyear = int(fsti.get("year") or 0)
        if ftitle_ny:
            file_titles_ny.add(norm_title(ftitle_ny))
        if fyear:
            file_years.add(fyear)

        ep_objs = [ep_by_id.get(ep["id"], ep) for ep in (it.get("episodes") or [])]
        for ep in ep_objs:
            ad = ep.get("airDate") or ""
            if len(ad) >= 4 and ad[:4].isdigit():
                matched_ep_air_years.add(int(ad[:4]))

        cand_ep_title = extract_episode_title_from_tokens(
            fpe.get("releaseTokens") or "",
            fpe.get("releaseGroup") or it.get("releaseGroup") or "",
        )
        if cand_ep_title:
            expected_titles = [ep.get("title", "") for ep in ep_objs if ep.get("title")]
            matched = episode_titles_match(cand_ep_title, expected_titles)
            explicit_ep_title_checks.append((cand_ep_title, matched, "; ".join(expected_titles)))

    if not file_titles_ny and not rel_title_ny:
        return "AMBIGUOUS", "could not parse series title from release or files", []

    if file_titles_ny and rel_title_ny and norm_title(rel_title_ny) not in file_titles_ny:
        return "AMBIGUOUS", f"folder/file title mismatch ({rel_title_ny} vs {sorted(file_titles_ny)})", []

    if len(file_titles_ny) > 1:
        return "AMBIGUOUS", f"inconsistent series titles across files: {sorted(file_titles_ny)}", []

    effective_title_norm = next(iter(file_titles_ny)) if file_titles_ny else norm_title(rel_title_ny)
    if len(file_years) > 1:
        return "AMBIGUOUS", f"inconsistent years across files: {sorted(file_years)}", []
    effective_year = next(iter(file_years)) if len(file_years) == 1 else rel_year

    # 1. Episode title contradiction check
    mismatched_ep_titles = [c for c in explicit_ep_title_checks if not c[1]]
    if mismatched_ep_titles:
        sample = mismatched_ep_titles[0]
        if len(mismatched_ep_titles) == len(explicit_ep_title_checks):
            return "WRONG_SHOW", f"episode title mismatch (got '{sample[0]}', expected '{sample[2]}')", []
        return "AMBIGUOUS", f"partial episode title mismatch (got '{sample[0]}', expected '{sample[2]}')", []

    # 2. Normalized title match against target series + aliases
    if effective_title_norm not in valid_title_norms:
        base_norm = norm_title(series_base_title)
        extra_tokens = set(effective_title_norm.split()) - set(base_norm.split())
        if effective_title_norm.startswith(base_norm + " ") and (extra_tokens & REGION_TOKENS):
            return "WRONG_SHOW", f"region mismatch title '{effective_title_norm}' for '{series['title']}'", []
        return "AMBIGUOUS", f"parsed title '{effective_title_norm}' not in series titles/aliases {sorted(valid_title_norms)}", []

    # 3. Collision check against other series in Sonarr
    colliding_series = []
    for other in all_series:
        if other["id"] == series["id"]:
            continue
        o_base, _ = strip_trailing_year(other["title"])
        o_norms = {norm_title(o_base)}
        for alt in other.get("alternateTitles") or []:
            at = (alt.get("title") or "").strip()
            if at:
                o_norms.add(norm_title(strip_trailing_year(at)[0]))
        if effective_title_norm in o_norms:
            colliding_series.append(other)

    if effective_year > 0:
        for other in colliding_series:
            if int(other.get("year") or 0) == effective_year and effective_year not in matched_ep_air_years:
                return "WRONG_SHOW", (
                    f"year {effective_year} matches another series '{other['title']}' "
                    f"and not matched episode air years {sorted(matched_ep_air_years)}"
                ), []

        series_year = int(series.get("year") or 0)
        year_matches_episode_air = (
            effective_year in matched_ep_air_years
            or any(abs(effective_year - y) <= 1 for y in matched_ep_air_years)
        )
        if series_has_year_suffix:
            all_ep_titles_verified = bool(explicit_ep_title_checks) and all(c[1] for c in explicit_ep_title_checks)
            if effective_year != series_year and not (effective_year in matched_ep_air_years and all_ep_titles_verified):
                return ("WRONG_SHOW" if not year_matches_episode_air else "AMBIGUOUS"), (
                    f"year-disambiguated series '{series['title']}' got release year {effective_year} "
                    f"(air years={sorted(matched_ep_air_years)})"
                ), []
        else:
            if effective_year != series_year and not year_matches_episode_air:
                return "AMBIGUOUS", (
                    f"release year {effective_year} does not match series year {series_year} "
                    f"or episode air years {sorted(matched_ep_air_years)}"
                ), []
    else:
        if series_has_year_suffix or colliding_series:
            all_ep_titles_verified = bool(explicit_ep_title_checks) and all(c[1] for c in explicit_ep_title_checks)
            if not all_ep_titles_verified:
                return "AMBIGUOUS", (
                    f"ambiguous/year-disambiguated series '{series['title']}' with no year in release "
                    "and without verified episode titles"
                ), []

    # 4. Media file integrity & runtime check
    if not skip_probe:
        series_runtime = int(series.get("runtime") or 0)
        for it in eligible:
            host_path = map_container_path(it["path"], path_maps)
            ok, dur_sec, probe_msg = probe_video(host_path)
            if not ok:
                return "AMBIGUOUS", f"media check failed on {it.get('relativePath')}: {probe_msg}", []
            if dur_sec > 0 and series_runtime > 0:
                ep_count = max(1, len(it.get("episodes") or []))
                expected_sec = series_runtime * 60 * ep_count
                if dur_sec < 0.35 * expected_sec or dur_sec > 3.0 * expected_sec:
                    return "AMBIGUOUS", (
                        f"duration {dur_sec/60:.1f}m out of range for {it.get('relativePath')} "
                        f"(expected ~{series_runtime * ep_count}m)"
                    ), []

    return "AUTO_IMPORT", (
        f"verified '{series['title']}' (release_year={effective_year}, "
        f"ep_air_years={sorted(matched_ep_air_years)}, files={len(eligible)})"
    ), eligible


def trigger_manual_import(client: SonarrClient, download_id: str, items: list[dict[str, Any]]) -> tuple[bool, str]:
    """Submit Sonarr ManualImport command and wait for completion."""
    files_payload = []
    for it in items:
        entry: dict[str, Any] = {
            "path": it["path"],
            "folderName": it.get("folderName", ""),
            "seriesId": it["series"]["id"],
            "episodeIds": [ep["id"] for ep in it["episodes"]],
            "releaseGroup": it.get("releaseGroup") or "",
            "quality": it["quality"],
            "languages": it["languages"],
            "indexerFlags": it.get("indexerFlags", 0),
            "releaseType": it.get("releaseType") or "unknown",
            "downloadId": download_id,
        }
        if it.get("episodeFileId"):
            entry["episodeFileId"] = it["episodeFileId"]
        files_payload.append(entry)

    cmd = client.post("/command", {
        "name": "ManualImport",
        "files": files_payload,
        "importMode": "auto",
    })
    cmd_id = cmd.get("id")
    deadline = time.time() + 180
    while time.time() < deadline:
        st = client.get(f"/command/{cmd_id}")
        status = st.get("status")
        if status == "completed":
            return True, f"command #{cmd_id} completed"
        if status in ("failed", "aborted", "cancelled"):
            return False, f"command #{cmd_id} {status}: {st.get('message')}"
        time.sleep(2)
    return False, f"command #{cmd_id} timed out"


def load_state(state_path: Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    try:
        if state_path.exists():
            return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"logged": {}}


def save_state(state: dict[str, Any], state_path: Path = DEFAULT_STATE_PATH) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as exc:
        log(f"WARN: failed saving state: {exc}")


def trigger_research(client: SonarrClient, series_id: int, recs: list[dict[str, Any]]) -> None:
    """Trigger EpisodeSearch or SeasonSearch for unimported episodes in recs."""
    ep_ids = sorted({
        r["episodeId"]
        for r in recs
        if r.get("episodeId") and not (r.get("episode") or {}).get("hasFile")
    })
    if not ep_ids:
        return
    if len(ep_ids) <= 5:
        client.post("/command", {"name": "EpisodeSearch", "episodeIds": ep_ids})
    else:
        seasons = sorted({
            (r.get("episode") or {}).get("seasonNumber")
            for r in recs
            if r.get("episodeId")
            and not (r.get("episode") or {}).get("hasFile")
            and (r.get("episode") or {}).get("seasonNumber") is not None
        })
        for sn in seasons:
            client.post("/command", {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": sn})


def should_blocklist_orphan(recs: list[dict[str, Any]]) -> bool:
    """Return True if any queued episode still lacks a file on disk."""
    return any(
        r.get("episodeId") and not (r.get("episode") or {}).get("hasFile")
        for r in recs
    )


def is_orphaned_partial_pack(
    client: Any,
    dl_id: str,
    output_path: str,
    min_age_seconds: int = DEFAULT_ORPHAN_MIN_AGE,
    dead_grab_min_age: int = DEFAULT_DEAD_GRAB_MIN_AGE,
    now_utc: datetime.datetime | None = None,
    path_maps: Sequence[tuple[str, str]] = (),
) -> tuple[bool, str]:
    """Return True if output_path has no eligible videos after partial import or stale dead grab."""
    if not output_path:
        return False, "no outputPath"
    host_path = Path(map_container_path(output_path.rstrip("/"), path_maps))
    try:
        path_exists = host_path.exists()
    except OSError as exc:
        return False, f"host path inaccessible ({exc})"

    hist = client.get(f"/history?downloadId={urllib.parse.quote(dl_id)}")
    records = hist.get("records") or []
    now_dt = now_utc or datetime.datetime.now(datetime.timezone.utc)

    imports = [r for r in records if r.get("eventType") == "downloadFolderImported" and r.get("date")]
    if imports:
        if path_exists:
            remaining_videos = find_non_sample_videos(host_path, min_bytes=MIN_NON_SAMPLE_BYTES)
            if remaining_videos:
                return False, f"output path still contains {len(remaining_videos)} video file(s)"
            folder_state = "leftover path has no non-sample videos >10MB"
        else:
            folder_state = "folder removed"
        latest = max(
            datetime.datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
            for r in imports
        )
        age = (now_dt - latest).total_seconds()
        if age < min_age_seconds:
            return False, f"import too recent ({age:.0f}s)"
        return True, f"{len(imports)} episode(s) already imported {age/60:.0f}m ago; {folder_state}"

    # Dead/par2-only completed download: zero imports, zero videos >1MB or archives, grabbed long ago.
    if path_exists:
        if find_non_sample_videos(host_path, min_bytes=MIN_DEAD_VIDEO_BYTES):
            return False, "output path still contains video files"
        if has_pending_archives(host_path):
            return False, "output path still contains unextracted archives"
        grabs = [r for r in records if r.get("eventType") == "grabbed" and r.get("date")]
        if grabs:
            latest_grab = max(
                datetime.datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
                for r in grabs
            )
            grab_age = (now_dt - latest_grab).total_seconds()
            if grab_age < dead_grab_min_age:
                return False, f"grab too recent with no videos ({grab_age:.0f}s)"
            return True, f"no videos/archives present {grab_age/60:.0f}m after grab; only non-video leftovers remain"

    return False, "no prior downloadFolderImported event"


def run(
    dry_run: bool = False,
    base_url: str = DEFAULT_SONARR_URL,
    api_key: str | None = None,
    config_xml: str | Path | None = None,
    path_maps: Sequence[tuple[str, str]] = (),
    state_path: Path = DEFAULT_STATE_PATH,
    orphan_min_age: int = DEFAULT_ORPHAN_MIN_AGE,
    dead_grab_min_age: int = DEFAULT_DEAD_GRAB_MIN_AGE,
    client: Any | None = None,
    now_utc: datetime.datetime | None = None,
) -> int:
    """Inspect queue and resolve blocked or orphaned downloads."""
    if client is None:
        key = resolve_api_key(api_key=api_key, config_xml=config_xml)
        client = SonarrClient(key, base_url=base_url)

    try:
        queue = client.get("/queue?page=1&pageSize=200&includeUnknownSeriesItems=true&includeSeries=true&includeEpisode=true")
    except urllib.error.URLError as exc:
        if dry_run:
            log(f"ERROR: cannot reach Sonarr API: {exc}")
            return 1
        return 0

    records = queue.get("records") or []
    blocked_groups: dict[str, list[dict[str, Any]]] = {}
    single_file_groups: dict[str, list[dict[str, Any]]] = {}
    orphan_groups: dict[str, list[dict[str, Any]]] = {}
    mismatch_groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec.get("status") != "completed":
            continue
        msgs = extract_queue_messages(rec)
        dl_id = rec.get("downloadId")
        if not dl_id:
            continue
        if ID_MATCH_MSG in msgs:
            blocked_groups.setdefault(dl_id, []).append(rec)
        elif SINGLE_FILE_SEASON_MSG in msgs:
            single_file_groups.setdefault(dl_id, []).append(rec)
        elif rec.get("trackedDownloadState") == "importPending" and NO_FILES_ELIGIBLE_MSG in msgs:
            orphan_groups.setdefault(dl_id, []).append(rec)
        elif SERIES_MISMATCH_MSG in msgs and not rec.get("seriesId"):
            mismatch_groups.setdefault(dl_id, []).append(rec)

    if not blocked_groups and not single_file_groups and not orphan_groups and not mismatch_groups:
        if dry_run:
            log("No blocked or orphaned downloads found in queue.")
        return 0

    all_series = client.get("/series")
    series_by_id = {s["id"]: s for s in all_series}
    parse_cache: dict[str, dict[str, Any]] = {}
    state = load_state(state_path)
    logged_state: dict[str, str] = state.setdefault("logged", {})

    active_ids = (
        set(blocked_groups.keys())
        | set(single_file_groups.keys())
        | set(orphan_groups.keys())
        | set(mismatch_groups.keys())
    )
    for k in list(logged_state.keys()):
        if k not in active_ids:
            del logged_state[k]

    exit_code = 0
    for dl_id, recs in blocked_groups.items():
        first = recs[0]
        series_id = first.get("seriesId") or (first.get("series") or {}).get("id")
        if not series_id or series_id not in series_by_id:
            if dry_run or logged_state.get(dl_id) != "no_series":
                log(f"SKIP [{dl_id}] '{first.get('title')}': no matching seriesId in queue record")
                if not dry_run:
                    logged_state[dl_id] = "no_series"
            continue

        series = series_by_id[series_id]
        episodes = client.get(f"/episode?seriesId={series_id}")
        mi_items = client.get(f"/manualimport?downloadId={urllib.parse.quote(dl_id)}&filterExistingFiles=true")
        decision, reason, eligible = evaluate_release(
            client=client,
            series=series,
            all_series=all_series,
            episodes=episodes,
            release_title=first.get("title") or "",
            mi_items=mi_items,
            parse_cache=parse_cache,
            path_maps=path_maps,
        )

        if decision == "AUTO_IMPORT":
            if dry_run:
                log(f"DRY-RUN AUTO_IMPORT [{dl_id}] '{first.get('title')}': {reason}")
                continue
            ok, msg = trigger_manual_import(client, dl_id, eligible)
            if ok:
                log(f"IMPORTED [{dl_id}] '{first.get('title')}': {reason} ({msg})")
                time.sleep(2)
                q_after = client.get("/queue?page=1&pageSize=200&includeUnknownSeriesItems=true")
                rem = [r for r in (q_after.get("records") or []) if r.get("downloadId") == dl_id]
                if rem:
                    mi_after = client.get(f"/manualimport?downloadId={urllib.parse.quote(dl_id)}&filterExistingFiles=true")
                    if not mi_after:
                        try:
                            client.delete(f"/queue/{rem[0]['id']}?removeFromClient=true&blocklist=false")
                            log(f"CLEANED remaining empty queue item #{rem[0]['id']} for [{dl_id}]")
                        except urllib.error.HTTPError as exc:
                            if exc.code != 404:
                                log(f"WARN: cleanup queue #{rem[0]['id']} failed: {exc}")
                logged_state.pop(dl_id, None)
            else:
                log(f"ERROR importing [{dl_id}] '{first.get('title')}': {msg}")
                exit_code = 1

        elif decision == "WRONG_SHOW":
            if dry_run:
                log(f"DRY-RUN BLOCKLIST_WRONG_SHOW [{dl_id}] '{first.get('title')}': {reason}")
                continue
            try:
                client.delete(f"/queue/{first['id']}?removeFromClient=true&blocklist=true")
                trigger_research(client, series_id, recs)
                log(f"BLOCKLISTED wrong show [{dl_id}] '{first.get('title')}': {reason}; triggered re-search")
                logged_state.pop(dl_id, None)
            except Exception as exc:
                log(f"ERROR blocklisting [{dl_id}] '{first.get('title')}': {exc}")
                exit_code = 1

        else:
            state_sig = f"AMBIGUOUS:{reason}"
            if dry_run or logged_state.get(dl_id) != state_sig:
                prefix = "DRY-RUN " if dry_run else ""
                log(f"{prefix}SKIP [{dl_id}] '{first.get('title')}' for '{series['title']}': {reason}")
                if not dry_run:
                    logged_state[dl_id] = state_sig

    for dl_id, recs in orphan_groups.items():
        first = recs[0]
        series_id = first.get("seriesId") or (first.get("series") or {}).get("id")
        is_orphan, why = is_orphaned_partial_pack(
            client,
            dl_id,
            first.get("outputPath") or "",
            min_age_seconds=orphan_min_age,
            dead_grab_min_age=dead_grab_min_age,
            now_utc=now_utc,
            path_maps=path_maps,
        )
        if not is_orphan:
            if dry_run:
                log(f"DRY-RUN SKIP_ORPHAN [{dl_id}] '{first.get('title')}': {why}")
            continue
        blocklist = should_blocklist_orphan(recs)
        blocklist_str = "true" if blocklist else "false"
        if dry_run:
            log(f"DRY-RUN CLEAN_PARTIAL_PACK [{dl_id}] '{first.get('title')}': {why} (blocklist={blocklist_str})")
            continue
        try:
            client.delete(f"/queue/{first['id']}?removeFromClient=true&blocklist={blocklist_str}")
            out_path = (first.get("outputPath") or "").rstrip("/")
            if out_path:
                host_dir = Path(map_container_path(out_path, path_maps))
                try:
                    if (
                        host_dir.is_dir()
                        and len(host_dir.parts) >= 2
                        and not find_non_sample_videos(host_dir, min_bytes=MIN_DEAD_VIDEO_BYTES)
                    ):
                        shutil.rmtree(host_dir, ignore_errors=True)
                except OSError:
                    pass
            if blocklist and series_id and series_id in series_by_id:
                trigger_research(client, series_id, recs)
            action_note = "triggered re-search" if blocklist else "no missing episodes (blocklist=false)"
            log(f"CLEANED orphaned partial pack [{dl_id}] '{first.get('title')}': {why}; {action_note}")
            logged_state.pop(dl_id, None)
        except Exception as exc:
            log(f"ERROR cleaning partial pack [{dl_id}] '{first.get('title')}': {exc}")
            exit_code = 1

    for dl_id, recs in single_file_groups.items():
        first = recs[0]
        series_id = first.get("seriesId") or (first.get("series") or {}).get("id")
        if not series_id or series_id not in series_by_id:
            continue
        series = series_by_id[series_id]
        episodes = client.get(f"/episode?seriesId={series_id}")
        mi_items = client.get(f"/manualimport?downloadId={urllib.parse.quote(dl_id)}&filterExistingFiles=true")
        is_mismatch, mismatch_why = detect_single_file_season_mismatch(
            series=series,
            episodes=episodes,
            release_title=first.get("title") or "",
            mi_items=mi_items,
            path_maps=path_maps,
        )
        if not is_mismatch:
            continue
        if dry_run:
            log(f"DRY-RUN BLOCKLIST_SINGLE_FILE_MISMATCH [{dl_id}] '{first.get('title')}': {mismatch_why}")
            continue
        try:
            client.delete(f"/queue/{first['id']}?removeFromClient=true&blocklist=true")
            trigger_research(client, series_id, recs)
            log(f"BLOCKLISTED single-file mismatch [{dl_id}] '{first.get('title')}': {mismatch_why}; triggered re-search")
            logged_state.pop(dl_id, None)
        except Exception as exc:
            log(f"ERROR blocklisting single-file mismatch [{dl_id}] '{first.get('title')}': {exc}")
            exit_code = 1

    for dl_id, recs in mismatch_groups.items():
        first = recs[0]
        state_sig = "SERIES_MISMATCH_NO_SERIES"
        if dry_run or logged_state.get(dl_id) != state_sig:
            prefix = "DRY-RUN " if dry_run else ""
            log(f"{prefix}SKIP [{dl_id}] '{first.get('title')}': series not in Sonarr (deleted or unmatched)")
            if not dry_run:
                logged_state[dl_id] = state_sig

    if not dry_run:
        save_state(state, state_path)
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve Sonarr queue items blocked by ID-only matching.")
    add_sonarr_connection_args(parser)
    parser.add_argument(
        "--path-map",
        action="append",
        default=[],
        metavar="SRC=DST",
        help="Container-to-host path prefix mapping (repeatable; env: SONARR_PATH_MAPS)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="Path to state JSON file (env: SONARR_RESOLVER_STATE, default: %(default)s)",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=DEFAULT_LOCK_PATH,
        help="Path to flock file (env: SONARR_RESOLVER_LOCK, default: %(default)s)",
    )
    parser.add_argument(
        "--orphan-min-age",
        type=int,
        default=DEFAULT_ORPHAN_MIN_AGE,
        help="Minimum seconds after last downloadFolderImported before cleaning empty/junk packs (default: %(default)s)",
    )
    parser.add_argument(
        "--dead-grab-min-age",
        type=int,
        default=DEFAULT_DEAD_GRAB_MIN_AGE,
        help="Minimum seconds after grab before cleaning par2/non-video downloads with zero video/archive files (default: %(default)s)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect and log planned actions without mutating.")
    args = parser.parse_args()

    base_url, api_key = resolve_connection(args)
    path_maps = parse_path_maps(args.path_map)

    args.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(args.lock_file, "w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.dry_run:
                log("Another instance is already running.")
            return 0
        return run(
            dry_run=args.dry_run,
            base_url=base_url,
            api_key=api_key,
            path_maps=path_maps,
            state_path=args.state_file,
            orphan_min_age=args.orphan_min_age,
            dead_grab_min_age=args.dead_grab_min_age,
        )


if __name__ == "__main__":
    sys.exit(main())
