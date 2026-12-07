#!/usr/bin/env python3
"""Unit tests for sonarr_queue_resolver.py."""

import datetime
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path

import sonarr_queue_resolver as sqr


class FakeClient:
    def __init__(
        self,
        parse_map: dict[str, dict],
        history_map: dict[str, dict] | None = None,
        queue_records: list[dict] | None = None,
        series_list: list[dict] | None = None,
    ) -> None:
        self.parse_map = parse_map
        self.history_map = history_map or {}
        self.queue_records = queue_records or []
        self.series_list = series_list or []
        self.deleted: list[str] = []
        self.posted: list[tuple[str, dict]] = []

    def get(self, path: str) -> dict | list:
        if path.startswith("/parse?title="):
            title = urllib.parse.unquote(path.split("title=", 1)[1])
            return self.parse_map[title]
        if path.startswith("/history?downloadId="):
            dl_id = urllib.parse.unquote(path.split("downloadId=", 1)[1])
            return self.history_map.get(dl_id, {"records": []})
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


if __name__ == "__main__":
    unittest.main()
