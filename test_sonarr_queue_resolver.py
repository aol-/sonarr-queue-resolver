#!/usr/bin/env python3
"""Unit tests for sonarr_queue_resolver.py."""

import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import sonarr_queue_resolver as sqr


class FakeClient:
    def __init__(
        self,
        parse_map: dict[str, dict],
        history_map: dict[str, dict] | None = None,
        queue_records: list[dict] | None = None,
        series_list: list[dict] | None = None,
        episode_map: dict[int, list[dict]] | None = None,
        mi_map: dict[str, list[dict]] | None = None,
    ) -> None:
        self.parse_map = parse_map
        self.history_map = history_map or {}
        self.queue_records = queue_records or []
        self.series_list = series_list or []
        self.episode_map = episode_map or {}
        self.mi_map = mi_map or {}
        self.deleted: list[str] = []
        self.posted: list[tuple[str, dict]] = []

    def get(self, path: str) -> dict | list:
        if path.startswith("/parse?title="):
            title = urllib.parse.unquote(path.split("title=", 1)[1])
            return self.parse_map[title]
        if path.startswith("/history?downloadId="):
            dl_id = urllib.parse.unquote(path.split("downloadId=", 1)[1])
            return self.history_map.get(dl_id, {"records": []})
        if path.startswith("/episode?seriesId="):
            sid = int(path.split("seriesId=", 1)[1])
            return self.episode_map.get(sid, [])
        if path.startswith("/manualimport?downloadId="):
            dl_part = path.split("downloadId=", 1)[1].split("&", 1)[0]
            return self.mi_map.get(urllib.parse.unquote(dl_part), [])
        if path.startswith("/queue"):
            return {"records": self.queue_records}
        if path == "/series":
            return self.series_list
        raise KeyError(path)

    def post(self, path: str, payload: dict) -> dict:
        self.posted.append((path, payload))
        return {"id": 999}

    def delete(self, path: str) -> dict:
        self.deleted.append(path)
        return {}


def mk_parse(title_ny: str, year: int, tokens: str, group: str = "GRP") -> dict:
    return {
        "parsedEpisodeInfo": {
            "seriesTitleInfo": {"titleWithoutYear": title_ny, "year": year},
            "releaseTokens": tokens,
            "releaseGroup": group,
        }
    }


def mk_mi(series: dict, ep: dict, name: str, group: str = "GRP", rejections: list | None = None) -> dict:
    return {
        "path": f"/Media/downloads/complete/pkg/{name}.mkv",
        "relativePath": f"{name}.mkv",
        "folderName": "pkg",
        "name": name,
        "series": series,
        "episodes": [ep],
        "quality": {"quality": {"id": 18, "name": "WEBDL-2160p"}},
        "languages": [{"id": 1, "name": "English"}],
        "releaseGroup": group,
        "rejections": rejections or [],
    }


class ResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gilded = {"id": 85, "title": "The Gilded Age", "year": 2022, "runtime": 55, "alternateTitles": [{"title": "La Edad Dorada"}]}
        self.ghosts_uk = {"id": 442, "title": "Ghosts (2019)", "year": 2019, "runtime": 28, "alternateTitles": [{"title": "Ghosts UK"}]}
        self.saved = {"id": 518, "title": "Saved by the Bell", "year": 1989, "runtime": 23, "alternateTitles": []}
        self.dm_2015 = {"id": 225, "title": "Dark Matter", "year": 2015, "runtime": 45, "alternateTitles": []}
        self.dm_2024 = {"id": 455, "title": "Dark Matter (2024)", "year": 2024, "runtime": 54, "alternateTitles": [{"title": "Dark Matter"}]}
        self.honey = {"id": 600, "title": "Honey and Clover", "year": 2005, "runtime": 24, "alternateTitles": []}
        self.all_series = [self.gilded, self.ghosts_uk, self.saved, self.dm_2015, self.dm_2024, self.honey]

    def test_gilded_age_season_year_2023_auto_imports(self) -> None:
        rel = "The.Gilded.Age.2023.S02.Complete.2160p.HMAX.WEB-DL-UBWEB"
        fname = "The.Gilded.Age.2023.S02E01.2160p.HMAX.WEB-DL-UBWEB"
        ep = {"id": 1, "seasonNumber": 2, "episodeNumber": 1, "title": "You Don't Even Like Opera", "airDate": "2023-10-29"}
        client = FakeClient({
            rel: mk_parse("The Gilded Age", 2023, ".2160p.HMAX.WEB-DL-UBWEB", "UBWEB"),
            fname: mk_parse("The Gilded Age", 2023, ".2160p.HMAX.WEB-DL-UBWEB", "UBWEB"),
        })
        decision, reason, eligible = sqr.evaluate_release(
            client, self.gilded, self.all_series, [ep], rel, [mk_mi(self.gilded, ep, fname, "UBWEB")], {}, skip_probe=True
        )
        self.assertEqual(decision, "AUTO_IMPORT", reason)
        self.assertEqual(len(eligible), 1)

    def test_saved_by_the_bell_1991_part_title_auto_imports(self) -> None:
        rel = "Saved.by.the.Bell.1991.S03E13.Wicked.Stepbrother.Part.1.PROPER.DVD-SPACESAVERS"
        ep = {"id": 2, "seasonNumber": 3, "episodeNumber": 13, "title": "The Wicked Stepbrother (1)", "airDate": "1991-11-02"}
        client = FakeClient({
            rel: mk_parse("Saved by the Bell", 1991, ".Wicked.Stepbrother.Part.1.PROPER.DVD-SPACESAVERS", "SPACESAVERS"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.saved, self.all_series, [ep], rel, [mk_mi(self.saved, ep, rel, "SPACESAVERS")], {}, skip_probe=True
        )
        self.assertEqual(decision, "AUTO_IMPORT", reason)

    def test_ghosts_us_2021_for_ghosts_2019_wrong_show(self) -> None:
        rel = "Ghosts.US.2021.S01E02.Hello.1080p.Blu-ray-YELLO"
        ep = {"id": 3, "seasonNumber": 1, "episodeNumber": 2, "title": "Gorilla War", "airDate": "2019-04-22"}
        client = FakeClient({
            rel: mk_parse("Ghosts US", 2021, ".Hello.1080p.Blu-ray-YELLO", "YELLO"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.ghosts_uk, self.all_series, [ep], rel, [mk_mi(self.ghosts_uk, ep, rel, "YELLO")], {}, skip_probe=True
        )
        self.assertEqual(decision, "WRONG_SHOW", reason)

    def test_ghosts_no_year_pilot_for_ghosts_2019_wrong_show(self) -> None:
        rel = "Ghosts.S01E01.Pilot.1080p.BluRay-iVy"
        ep = {"id": 4, "seasonNumber": 1, "episodeNumber": 1, "title": "Who Do You Think You Are?", "airDate": "2019-04-15"}
        client = FakeClient({
            rel: mk_parse("Ghosts", 0, ".Pilot.1080p.BluRay-iVy", "iVy"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.ghosts_uk, self.all_series, [ep], rel, [mk_mi(self.ghosts_uk, ep, rel, "iVy")], {}, skip_probe=True
        )
        self.assertEqual(decision, "WRONG_SHOW", reason)

    def test_ghosts_no_year_no_ep_title_is_ambiguous(self) -> None:
        rel = "Ghosts.S01E01.1080p.BluRay-iVy"
        ep = {"id": 4, "seasonNumber": 1, "episodeNumber": 1, "title": "Who Do You Think You Are?", "airDate": "2019-04-15"}
        client = FakeClient({
            rel: mk_parse("Ghosts", 0, ".1080p.BluRay-iVy", "iVy"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.ghosts_uk, self.all_series, [ep], rel, [mk_mi(self.ghosts_uk, ep, rel, "iVy")], {}, skip_probe=True
        )
        self.assertEqual(decision, "AMBIGUOUS", reason)

    def test_dark_matter_2024_for_2015_series_wrong_show(self) -> None:
        rel = "Dark.Matter.2024.S01E01.2160p.WEB-DL-NTb"
        ep = {"id": 5, "seasonNumber": 1, "episodeNumber": 1, "title": "Episode One", "airDate": "2015-06-12"}
        client = FakeClient({
            rel: mk_parse("Dark Matter", 2024, ".2160p.WEB-DL-NTb", "NTb"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.dm_2015, self.all_series, [ep], rel, [mk_mi(self.dm_2015, ep, rel, "NTb")], {}, skip_probe=True
        )
        self.assertEqual(decision, "WRONG_SHOW", reason)

    def test_dark_matter_2016_season2_auto_imports(self) -> None:
        rel = "Dark.Matter.2016.S02E01.1080p.WEB-DL-NTb"
        ep = {"id": 6, "seasonNumber": 2, "episodeNumber": 1, "title": "Welcome to Your New Home", "airDate": "2016-07-01"}
        client = FakeClient({
            rel: mk_parse("Dark Matter", 2016, ".1080p.WEB-DL-NTb", "NTb"),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.dm_2015, self.all_series, [ep], rel, [mk_mi(self.dm_2015, ep, rel, "NTb")], {}, skip_probe=True
        )
        self.assertEqual(decision, "AUTO_IMPORT", reason)

    def test_unlisted_foreign_title_stays_ambiguous(self) -> None:
        rel = "[Moozzi2] Hachimitsu to Clover S2-07 [BD 1920x1080 x.264-10Bit Flac]"
        ep = {"id": 7, "seasonNumber": 2, "episodeNumber": 7, "title": "Ep 7", "airDate": "2006-08-11"}
        client = FakeClient({
            rel: mk_parse("Hachimitsu to Clover", 0, " [BD 1920x1080 x.264-10Bit Flac]", ""),
        })
        decision, reason, _ = sqr.evaluate_release(
            client, self.honey, self.all_series, [ep], rel, [mk_mi(self.honey, ep, rel, "")], {}, skip_probe=True
        )
        self.assertEqual(decision, "AMBIGUOUS", reason)

    def test_gekijouban_recap_movie_for_season_pack_is_wrong_show(self) -> None:
        aot = {"id": 527, "title": "Attack on Titan", "year": 2013, "runtime": 24, "alternateTitles": []}
        eps = [{"id": 100 + i, "seasonNumber": 2, "episodeNumber": i, "title": f"Ep {i}"} for i in range(1, 13)]
        rel = "[Moozzi2] Gekijouban Shingeki no Kyojin S2 Kakusei no Houkou [BD 3840x2160 x265-10Bit Flac]"
        mi = [{
            "path": "/Media/downloads/complete/pkg/movie.mkv",
            "relativePath": "movie.mkv",
            "name": "[Moozzi2] Gekijouban Shingeki no Kyojin S2 Kakusei no Houkou (BD 3840x2160 x265-10Bit Flac)",
            "series": aot,
            "seasonNumber": 2,
            "episodes": eps,
            "rejections": [{"reason": "Single episode file contains all episodes in seasons. Review file name or manually import"}],
        }]
        decision, reason, _ = sqr.evaluate_release(
            FakeClient({}), aot, [aot], eps, rel, mi, {}, skip_probe=True
        )
        self.assertEqual(decision, "WRONG_SHOW", reason)

    def test_single_file_without_recap_keywords_stays_ambiguous(self) -> None:
        aot = {"id": 527, "title": "Attack on Titan", "year": 2013, "runtime": 24, "alternateTitles": []}
        eps = [{"id": 100 + i, "seasonNumber": 2, "episodeNumber": i, "title": f"Ep {i}"} for i in range(1, 13)]
        rel = "Attack.on.Titan.S02.Complete.1080p"
        mi = [{
            "path": "/Media/downloads/complete/pkg/s02.mkv",
            "relativePath": "s02.mkv",
            "name": "Attack.on.Titan.S02.Complete.1080p",
            "series": aot,
            "seasonNumber": 2,
            "episodes": eps,
            "rejections": [{"reason": "Single episode file contains all episodes in seasons. Review file name or manually import"}],
        }]
        decision, reason, _ = sqr.evaluate_release(
            FakeClient({}), aot, [aot], eps, rel, mi, {}, skip_probe=True
        )
        self.assertEqual(decision, "AMBIGUOUS", reason)

    def test_is_orphaned_partial_pack_default_180s(self) -> None:
        now = datetime.datetime(2026, 12, 7, 18, 50, 0, tzinfo=datetime.timezone.utc)
        client = FakeClient({}, history_map={
            "dl-old": {"records": [{"eventType": "downloadFolderImported", "date": "2026-12-07T18:46:30Z"}]},
            "dl-fresh": {"records": [{"eventType": "downloadFolderImported", "date": "2026-12-07T18:48:00Z"}]},
            "dl-none": {"records": [{"eventType": "grabbed", "date": "2026-12-07T18:00:00Z"}]},
        })
        self.assertTrue(sqr.is_orphaned_partial_pack(client, "dl-old", "/Media/downloads/complete/nonexistent_dir_xyz", now_utc=now)[0])
        self.assertFalse(sqr.is_orphaned_partial_pack(client, "dl-fresh", "/Media/downloads/complete/nonexistent_dir_xyz", now_utc=now)[0])
        self.assertFalse(sqr.is_orphaned_partial_pack(client, "dl-none", "/Media/downloads/complete/nonexistent_dir_xyz", now_utc=now)[0])

    def test_leftover_dir_sample_and_junk_only_is_orphaned(self) -> None:
        now = datetime.datetime(2026, 12, 7, 18, 50, 0, tzinfo=datetime.timezone.utc)
        client = FakeClient({}, history_map={
            "dl-junk": {"records": [{"eventType": "downloadFolderImported", "date": "2026-12-07T18:45:00Z"}]},
        })
        with tempfile.TemporaryDirectory() as tmpdir:
            host_root = Path(tmpdir) / "downloads"
            pack_dir = host_root / "Show.S01"
            (pack_dir / "Sample").mkdir(parents=True)
            (pack_dir / "release.nfo").write_text("nfo", encoding="utf-8")
            with open(pack_dir / "Sample" / "show.s01-sample.mkv", "wb") as fh:
                fh.truncate(15 * 1024 * 1024)
            with open(pack_dir / "tiny_extra.mkv", "wb") as fh:
                fh.truncate(2 * 1024 * 1024)

            path_maps = (("/Downloads/complete/", f"{host_root}/"),)
            ok, why = sqr.is_orphaned_partial_pack(
                client,
                "dl-junk",
                "/Downloads/complete/Show.S01",
                now_utc=now,
                path_maps=path_maps,
            )
            self.assertTrue(ok, why)

            # Adding a real non-sample episode >10MB must prevent orphan cleanup.
            with open(pack_dir / "Show.S01E05.mkv", "wb") as fh:
                fh.truncate(25 * 1024 * 1024)
            ok2, why2 = sqr.is_orphaned_partial_pack(
                client,
                "dl-junk",
                "/Downloads/complete/Show.S01",
                now_utc=now,
                path_maps=path_maps,
            )
            self.assertFalse(ok2, why2)

    def test_orphan_blocklist_flag_depends_on_has_file(self) -> None:
        now = datetime.datetime(2026, 12, 7, 18, 50, 0, tzinfo=datetime.timezone.utc)
        series = {"id": 527, "title": "Show", "year": 2013, "runtime": 24, "alternateTitles": []}

        with tempfile.TemporaryDirectory() as tmpdir:
            host_root = Path(tmpdir) / "downloads"
            junk_dir = host_root / "Good.Release.S02"
            junk_dir.mkdir(parents=True)
            (junk_dir / "info.nfo").write_text("leftover", encoding="utf-8")
            state_file = Path(tmpdir) / "state.json"

            # Case 1: all episodes already imported -> blocklist=false, no re-search, junk dir deleted.
            recs_all_have = [
                {
                    "id": 10,
                    "downloadId": "dl-complete",
                    "seriesId": 527,
                    "episodeId": 101,
                    "status": "completed",
                    "trackedDownloadState": "importPending",
                    "title": "Good.Release.S02",
                    "outputPath": "/Downloads/complete/Good.Release.S02",
                    "episode": {"id": 101, "seasonNumber": 2, "episodeNumber": 10, "hasFile": True},
                    "statusMessages": [{"messages": [sqr.NO_FILES_ELIGIBLE_MSG]}],
                }
            ]
            client1 = FakeClient(
                {},
                history_map={"dl-complete": {"records": [{"eventType": "downloadFolderImported", "date": "2026-12-07T18:45:00Z"}]}},
                queue_records=recs_all_have,
                series_list=[series],
            )
            rc1 = sqr.run(
                path_maps=(("/Downloads/complete/", f"{host_root}/"),),
                state_path=state_file,
                client=client1,
                now_utc=now,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(client1.deleted, ["/queue/10?removeFromClient=true&blocklist=false"])
            self.assertEqual(client1.posted, [])
            self.assertFalse(junk_dir.exists())

            # Case 2: missing episode remains -> blocklist=true + EpisodeSearch triggered.
            recs_missing = [
                {
                    "id": 11,
                    "downloadId": "dl-incomplete",
                    "seriesId": 527,
                    "episodeId": 102,
                    "status": "completed",
                    "trackedDownloadState": "importPending",
                    "title": "Broken.Pack.S03",
                    "outputPath": "/Downloads/complete/nonexistent_dir",
                    "episode": {"id": 102, "seasonNumber": 3, "episodeNumber": 3, "hasFile": False},
                    "statusMessages": [{"messages": [sqr.NO_FILES_ELIGIBLE_MSG]}],
                }
            ]
            client2 = FakeClient(
                {},
                history_map={"dl-incomplete": {"records": [{"eventType": "downloadFolderImported", "date": "2026-12-07T18:40:00Z"}]}},
                queue_records=recs_missing,
                series_list=[series],
            )
            rc2 = sqr.run(state_path=state_file, client=client2, now_utc=now)
            self.assertEqual(rc2, 0)
            self.assertEqual(client2.deleted, ["/queue/11?removeFromClient=true&blocklist=true"])
            self.assertEqual(client2.posted, [("/command", {"name": "EpisodeSearch", "episodeIds": [102]})])

    def test_config_and_path_map_parsing(self) -> None:
        old_env = dict(os.environ)
        try:
            os.environ["SONARR_PATH_MAPS"] = "/Media/=/srv/media/;/Downloads/=/srv/dl/"
            maps = sqr.parse_path_maps(["/Extra/=/srv/extra/"])
            self.assertEqual(
                maps,
                (
                    ("/Media/", "/srv/media/"),
                    ("/Downloads/", "/srv/dl/"),
                    ("/Extra/", "/srv/extra/"),
                ),
            )
            os.environ["SONARR_API_KEY"] = "env-secret-123"
            self.assertEqual(sqr.resolve_api_key(), "env-secret-123")
            self.assertEqual(sqr.resolve_api_key(api_key="cli-secret"), "cli-secret")

            with tempfile.TemporaryDirectory() as tmpdir:
                cfg = Path(tmpdir) / "config.xml"
                cfg.write_text("<Config><ApiKey>xml-secret-456</ApiKey></Config>", encoding="utf-8")
                del os.environ["SONARR_API_KEY"]
                self.assertEqual(sqr.resolve_api_key(config_xml=cfg), "xml-secret-456")
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_single_file_extras_without_id_match_blocklists_via_run(self) -> None:
        rm = {"id": 44, "title": "Rick and Morty", "year": 2013, "runtime": 22, "alternateTitles": []}
        eps = [{"id": 16540 + i, "seasonNumber": 2, "episodeNumber": i + 1, "title": f"Ep {i+1}", "hasFile": False} for i in range(10)]
        rel = "Rick and Morty S02 Extras Rick and Morty Season 2 Premiere Party 1080p-NTb"
        mi = [{
            "path": "/Media/downloads/complete/rm/extras.mkv",
            "relativePath": "extras.mkv",
            "name": rel,
            "series": rm,
            "seasonNumber": 2,
            "episodes": eps,
            "rejections": [{"reason": sqr.SINGLE_FILE_SEASON_MSG}],
        }]
        recs = [{
            "id": 91 + i,
            "downloadId": "dl-rm-extras",
            "seriesId": 44,
            "episodeId": eps[i]["id"],
            "status": "completed",
            "trackedDownloadState": "importPending",
            "title": rel,
            "episode": eps[i],
            "statusMessages": [{"messages": [sqr.SINGLE_FILE_SEASON_MSG]}],
        } for i in range(10)]
        client = FakeClient({}, queue_records=recs, series_list=[rm], episode_map={44: eps}, mi_map={"dl-rm-extras": mi})
        with tempfile.TemporaryDirectory() as tmpdir:
            rc = sqr.run(state_path=Path(tmpdir) / "state.json", client=client)
        self.assertEqual(rc, 0)
        self.assertEqual(client.deleted, ["/queue/91?removeFromClient=true&blocklist=true"])
        self.assertEqual(client.posted, [("/command", {"name": "SeasonSearch", "seriesId": 44, "seasonNumber": 2})])

    def test_dead_par2_only_download_cleaned_and_archives_preserved(self) -> None:
        now = datetime.datetime(2026, 12, 9, 23, 0, 0, tzinfo=datetime.timezone.utc)
        ng = {"id": 536, "title": "New Girl", "year": 2011, "runtime": 22, "alternateTitles": []}
        with tempfile.TemporaryDirectory() as tmpdir:
            host_root = Path(tmpdir) / "downloads"
            par2_dir = host_root / "Dead.Par2.Show.S04E16"
            par2_dir.mkdir(parents=True)
            (par2_dir / "ep.vol01+02.par2").write_bytes(b"par2data")

            rar_dir = host_root / "Pending.Rar.Show.S04E16"
            rar_dir.mkdir(parents=True)
            (rar_dir / "ep.part01.rar").write_bytes(b"rar")

            path_maps = (("/Downloads/complete/", f"{host_root}/"),)
            recs = [
                {
                    "id": 201,
                    "downloadId": "dl-par2",
                    "seriesId": 536,
                    "episodeId": 70645,
                    "status": "completed",
                    "trackedDownloadState": "importPending",
                    "title": "Dead.Par2.Show.S04E16",
                    "outputPath": "/Downloads/complete/Dead.Par2.Show.S04E16",
                    "episode": {"id": 70645, "seasonNumber": 4, "episodeNumber": 16, "hasFile": False},
                    "statusMessages": [{"messages": [sqr.NO_FILES_ELIGIBLE_MSG]}],
                },
                {
                    "id": 202,
                    "downloadId": "dl-rar",
                    "seriesId": 536,
                    "episodeId": 70646,
                    "status": "completed",
                    "trackedDownloadState": "importPending",
                    "title": "Pending.Rar.Show.S04E16",
                    "outputPath": "/Downloads/complete/Pending.Rar.Show.S04E16",
                    "episode": {"id": 70646, "seasonNumber": 4, "episodeNumber": 17, "hasFile": False},
                    "statusMessages": [{"messages": [sqr.NO_FILES_ELIGIBLE_MSG]}],
                },
            ]
            hist = {
                "dl-par2": {"records": [{"eventType": "grabbed", "date": "2026-12-08T13:57:04Z"}]},
                "dl-rar": {"records": [{"eventType": "grabbed", "date": "2026-12-08T13:57:04Z"}]},
            }
            client = FakeClient({}, history_map=hist, queue_records=recs, series_list=[ng])
            rc = sqr.run(
                path_maps=path_maps,
                state_path=Path(tmpdir) / "state.json",
                client=client,
                now_utc=now,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(client.deleted, ["/queue/201?removeFromClient=true&blocklist=true"])
            self.assertEqual(client.posted, [("/command", {"name": "EpisodeSearch", "episodeIds": [70645]})])
            self.assertFalse(par2_dir.exists())
            self.assertTrue(rar_dir.exists())

    def test_oserror_during_mount_outage_does_not_crash(self) -> None:
        class BrokenPath:
            def __init__(self, *_a, **_kw) -> None:
                pass

            def exists(self) -> bool:
                raise OSError(112, "Host is down")

        orig_path = sqr.Path
        try:
            sqr.Path = BrokenPath  # type: ignore[assignment]
            ok, why = sqr.is_orphaned_partial_pack(FakeClient({}), "dl-any", "/Media/downloads/complete/X")
            self.assertFalse(ok)
            self.assertIn("inaccessible", why)
        finally:
            sqr.Path = orig_path  # type: ignore[assignment]

    def test_reason_classifier_categories(self) -> None:
        self.assertEqual(
            sqr.classify_queue_record(
                {"status": "warning", "errorMessage": "The download is stalled with no connections"}
            )["category"],
            "stalled_no_connections",
        )
        self.assertTrue(
            sqr.classify_queue_record(
                {"status": "warning", "errorMessage": "The download is stalled with no connections"}
            )["transient"]
        )
        self.assertEqual(
            sqr.classify_queue_record(
                {"status": "completed", "trackedDownloadState": "importBlocked", "errorMessage": "Archive is password protected"}
            )["category"],
            "unpack_or_archive_error",
        )
        self.assertEqual(
            sqr.classify_queue_record(
                {"status": "completed", "trackedDownloadState": "importBlocked", "errorMessage": "No space left on device"}
            )["category"],
            "disk_or_permission_error",
        )
        self.assertEqual(
            sqr.classify_queue_record(
                {"status": "completed", "statusMessages": [{"messages": [sqr.NOT_UPGRADE_MSG]}]}
            )["category"],
            "not_upgrade",
        )
        self.assertEqual(
            sqr.classify_queue_record({"status": "downloading", "trackedDownloadStatus": "ok"})["category"],
            "healthy",
        )

    def test_strike_tracking_decay_window_prevents_permanent_blocking(self) -> None:
        strikes: dict[str, dict] = {}
        t0 = 1_700_000_000.0
        # 2 transient blips 5 minutes apart
        s1 = sqr.record_strike(strikes, "dl-blip", "stalled_no_connections", "0 seeds", t0, decay_seconds=1800)
        self.assertEqual(s1["count"], 1)
        s2 = sqr.record_strike(strikes, "dl-blip", "stalled_no_connections", "0 seeds", t0 + 300, decay_seconds=1800)
        self.assertEqual(s2["count"], 2)

        # After 1 full decay window (30 min), strike count decays by 1 (2 -> 1)
        decayed = sqr.decay_strikes(strikes, t0 + 300 + 1800, decay_seconds=1800)
        self.assertEqual(decayed, 1)
        self.assertEqual(strikes["dl-blip"]["count"], 1)

        # After another decay window, strike count reaches 0 and entry is purged cleanly
        decayed2 = sqr.decay_strikes(strikes, t0 + 300 + 3600, decay_seconds=1800)
        self.assertEqual(decayed2, 1)
        self.assertNotIn("dl-blip", strikes)

    def test_dry_run_json_summary_and_stalled_strike_escalation(self) -> None:
        series = {"id": 85, "title": "The Gilded Age", "year": 2022, "runtime": 55, "alternateTitles": []}
        recs = [
            {
                "id": 301,
                "downloadId": "dl-stalled",
                "seriesId": 85,
                "episodeId": 1001,
                "status": "warning",
                "trackedDownloadStatus": "warning",
                "title": "The.Gilded.Age.S02E01.1080p",
                "errorMessage": "The download is stalled with no connections",
                "episode": {"id": 1001, "seasonNumber": 2, "episodeNumber": 1, "hasFile": False},
                "statusMessages": [],
            },
            {
                "id": 302,
                "downloadId": "dl-pw",
                "seriesId": 85,
                "episodeId": 1002,
                "status": "completed",
                "trackedDownloadState": "importBlocked",
                "title": "The.Gilded.Age.S02E02.1080p",
                "errorMessage": "Unpack failed: password protected archive",
                "episode": {"id": 1002, "seasonNumber": 2, "episodeNumber": 2, "hasFile": False},
                "statusMessages": [],
            },
        ]
        client = FakeClient({}, queue_records=recs, series_list=[series])
        t0 = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)

        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.json"
            # Dry-run JSON summary emits pure parseable JSON without mutating queue or state
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = sqr.run(
                    dry_run=True,
                    json_output=True,
                    state_path=state_file,
                    client=client,
                    now_utc=t0,
                    strike_threshold=2,
                    strike_decay_seconds=1800,
                )
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertTrue(rep["dry_run"])
            self.assertEqual(rep["counts_by_category"]["stalled_no_connections"], 1)
            self.assertEqual(rep["counts_by_category"]["unpack_or_archive_error"], 1)
            self.assertEqual(rep["counts_by_action"]["STRIKE_WAIT"], 1)
            self.assertEqual(rep["counts_by_action"]["CLASSIFIED_ONLY"], 1)
            self.assertEqual(client.deleted, [])
            self.assertFalse(state_file.exists())

            # Live run #1: strike 1/2 -> waits without blocklisting
            rc1 = sqr.run(
                dry_run=False,
                state_path=state_file,
                client=client,
                now_utc=t0,
                strike_threshold=2,
                strike_decay_seconds=1800,
                escalate_stalled=True,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(client.deleted, [])

            # Live run #2 within decay window: strike 2/2 -> escalates, blocklists & triggers re-search
            rc2 = sqr.run(
                dry_run=False,
                state_path=state_file,
                client=client,
                now_utc=t0 + datetime.timedelta(minutes=5),
                strike_threshold=2,
                strike_decay_seconds=1800,
                escalate_stalled=True,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(client.deleted, ["/queue/301?removeFromClient=true&blocklist=true"])
            self.assertEqual(client.posted, [("/command", {"name": "EpisodeSearch", "episodeIds": [1001]})])

    def test_mixed_category_download_id_dedup_and_corrupt_strikes_recovery(self) -> None:
        # Corrupt strike records must be pruned cleanly without crashing
        corrupt_strikes: dict[str, dict] = {
            "bad_count": {"count": "bad", "last_seen_ts": 1_700_000_000.0},
            "bad_inf": {"count": 2, "last_seen_ts": float("-inf")},
            "bad_nan": {"count": 2, "last_seen_ts": float("nan")},
            "bad_bool": {"count": True, "last_seen_ts": 1_700_000_000.0},
            "valid": {"count": 2, "last_seen_ts": 1_700_000_000.0, "decayed_total": "corrupt"},
        }
        decayed = sqr.decay_strikes(corrupt_strikes, 1_700_001_900.0, decay_seconds=1800)
        self.assertEqual(decayed, 1)
        self.assertEqual(set(corrupt_strikes.keys()), {"valid"})
        self.assertEqual(corrupt_strikes["valid"]["count"], 1)
        self.assertEqual(corrupt_strikes["valid"]["decayed_total"], 1)

        # Single downloadId with both id_only_match AND stalled_no_connections is counted/handled ONCE
        series = {"id": 85, "title": "The Gilded Age", "year": 2022, "runtime": 55, "alternateTitles": []}
        recs = [
            {
                "id": 401,
                "downloadId": "dl-mixed",
                "seriesId": 85,
                "status": "warning",
                "errorMessage": "The download is stalled with no connections",
                "title": "The.Gilded.Age.2023.S02E01.1080p",
                "statusMessages": [],
            },
            {
                "id": 402,
                "downloadId": "dl-mixed",
                "seriesId": 85,
                "status": "completed",
                "title": "The.Gilded.Age.2023.S02E01.1080p",
                "statusMessages": [{"messages": [sqr.ID_MATCH_MSG]}],
            },
        ]
        client = FakeClient({}, queue_records=recs, series_list=[series], episode_map={85: []}, mi_map={"dl-mixed": []})
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = sqr.run(
                    dry_run=True,
                    json_output=True,
                    state_path=Path(td) / "state.json",
                    client=client,
                )
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertEqual(rep["total_groups"], 1)
            self.assertEqual(len(rep["items"]), 1)
            self.assertEqual(rep["items"][0]["download_id"], "dl-mixed")
            self.assertEqual(rep["items"][0]["category"], "id_only_match")
            self.assertEqual(rep["items"][0]["record_count"], 2)
            self.assertNotIn("stalled_no_connections", rep["counts_by_category"])

    def test_delete_errors_recorded_in_json_and_cli_json_errors(self) -> None:
        class DeleteFailClient(FakeClient):
            def delete(self, path: str) -> dict:
                raise urllib.error.HTTPError(
                    f"http://sonarr/api/v3{path}", 500, "Server Error", {}, io.BytesIO(b"boom")
                )

        series = {"id": 50, "title": "Severance", "year": 2022, "runtime": 50, "alternateTitles": []}
        recs = [
            {
                "id": 501,
                "downloadId": "dl-wrong",
                "seriesId": 50,
                "status": "completed",
                "title": "Wrong.Show.S01E01.1080p",
                "statusMessages": [{"messages": [sqr.ID_MATCH_MSG]}],
            },
            {
                "id": 502,
                "downloadId": "dl-orphan",
                "seriesId": 50,
                "status": "completed",
                "trackedDownloadState": "importPending",
                "title": "Severance.S01.1080p",
                "outputPath": "/Media/downloads/complete/orphan_empty",
                "statusMessages": [{"messages": [sqr.NO_FILES_ELIGIBLE_MSG]}],
                "episode": {"id": 900, "seasonNumber": 1, "episodeNumber": 1, "hasFile": False},
            },
        ]
        now_dt = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            orphan_dir = Path(td) / "downloads" / "complete" / "orphan_empty"
            orphan_dir.mkdir(parents=True)
            client = DeleteFailClient(
                parse_map={},
                history_map={
                    "dl-orphan": {
                        "records": [{"eventType": "downloadFolderImported", "date": "2026-12-10T11:00:00Z"}]
                    }
                },
                queue_records=recs,
                series_list=[series],
                episode_map={50: [{"id": 900, "seasonNumber": 1, "episodeNumber": 1, "title": "Good News"}]},
                mi_map={"dl-wrong": []},
            )
            buf = io.StringIO()
            with (
                mock.patch.object(sqr, "evaluate_release", return_value=("WRONG_SHOW", "mismatched show", [])),
                redirect_stdout(buf),
            ):
                rc = sqr.run(
                    dry_run=False,
                    json_output=True,
                    state_path=Path(td) / "state.json",
                    path_maps=(("/Media", td),),
                    client=client,
                    now_utc=now_dt,
                )
            self.assertEqual(rc, 1)
            rep = json.loads(buf.getvalue())
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["counts_by_action"].get("ERROR"), 2)
            self.assertEqual({it["download_id"] for it in rep["items"]}, {"dl-wrong", "dl-orphan"})
            self.assertTrue(all(it["action"] == "ERROR" for it in rep["items"]))

            # CLI missing API key / bad --path-map / non-positive flags under --json emit clean JSON & exit 2
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("SONARR_")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                for argv in (
                    ["--dry-run", "--json"],
                    ["--api-key", "k", "--path-map", "badmap", "--json"],
                    ["--api-key", "k", "--strike-threshold", "0", "--json"],
                    ["--api-key", "k", "--strike-decay-seconds", "0", "--json"],
                    ["--api-key", "k", "--orphan-min-age", "0", "--json"],
                ):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        code = sqr.main(argv)
                    self.assertEqual(code, 2, f"Expected exit 2 for {argv}")
                    err_obj = json.loads(out.getvalue())
                    self.assertFalse(err_obj["ok"])
                    self.assertIn("error", err_obj)


if __name__ == "__main__":
    unittest.main()
