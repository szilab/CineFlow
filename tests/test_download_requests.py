"""Selective requests, catalog refresh and persisted download coverage."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cineflow.core import download_state
from cineflow.core.download import episode_intents, with_release, with_target
from cineflow.core.download_state import DownloadState, coverage_key
from cineflow.core.runner import Flow
from cineflow.core.validation import dependency_issues
from cineflow.integrations.jackett import Jackett
from cineflow.integrations.jellyfin import Jellyfin
from cineflow.integrations.qbittorrent import QBittorrent
from cineflow.integrations.tmdb import Tmdb
from cineflow.integrations.transmission import Transmission
from cineflow.internal.library import Library
from cineflow.internal.tools import Tools
from cineflow.utils.misc import exact_tv_coverage

SERIES = {"Id": "series", "Type": "Series", "Name": "Dark", "ProductionYear": 2017, "ProviderIds": {"Tmdb": "7"}}
OWNED = {**SERIES, "Id": "owned-series"}
MOVIE = {**SERIES, "Id": "movie", "Type": "Movie"}
FAVORITE = {"IsFavorite": True}


def reply(data, status=200):
    return SimpleNamespace(status=status, data=data)


def favorite_season(number):
    return {"Type": "Season", "IndexNumber": number, "Id": f"season-{number}",
            "SeriesId": "series", "UserData": FAVORITE}


def favorite_episode(number):
    return {"Type": "Episode", "ParentIndexNumber": 4, "IndexNumber": number, "Id": f"episode-{number}",
            "SeriesId": "series", "UserData": FAVORITE}


def catalog(numbers, future=()):
    aired = (date.today() - timedelta(days=1)).isoformat()
    upcoming = (date.today() + timedelta(days=30)).isoformat()
    return {"complete": True, "episodes": [
        {"number": number, "air_date": upcoming if number in future else aired, "name": f"Episode {number}"}
        for number in numbers
    ]}


def jellyfin(favorites, real, *, kind="tv", preview=False, page_size=1):
    client = Jellyfin(config={"kind": kind, "url": "http://jellyfin.invalid", "token": "fixture",
                              "_preview": preview, "series_favorites": "next_season"})
    client._get_libraries = Mock(return_value={"Requests": "dummy", "Media": "real"})
    client._get_users = Mock(return_value={"Anna": "u1", "Bob": "u2"})

    def get(endpoint, params):
        if endpoint == "/UserViews":
            return reply({"Items": [{"Id": "dummy"}, {"Id": "real"}]})
        if endpoint.endswith("/Episodes"):
            records = real.get((endpoint.split("/")[2], params["UserId"]), [])
        elif params["ParentId"] == "real":
            records = real.get(params["UserId"], [])
        elif params.get("IsFavorite"):
            records = favorites[params["UserId"]]
        else:
            assert params["Ids"] == "series"
            records = [SERIES]
        index = params["StartIndex"]
        return reply({"Items": records[index:index + page_size], "TotalRecordCount": len(records), "StartIndex": index})

    client._handler = SimpleNamespace(get=Mock(side_effect=get))
    return client


def discover(service):
    items = service.get_requests({"parentLibrary": "Requests", "allUsers": True})
    return [{**item, "tv_catalog": {1: catalog([1]), 4: catalog([1, 2, 3, 4])}} for item in items]


def indexer(*names, kind="tv"):
    service = Jackett(config={"url": "http://jackett.invalid", "token": "fixture", "kind": kind})
    service._handler = SimpleNamespace(get=Mock(return_value=reply({"Results": [
        {"Title": name, "MagnetUri": f"magnet:?xt=urn:btih:{number:040x}", "Seeders": 10}
        for number, name in enumerate(names, 1)
    ]})))
    return service


def test_s04_favorite_suppresses_same_users_series_rule_and_tracks_requests() -> None:
    favorites = {"u1": [{**SERIES, "UserData": FAVORITE}, favorite_season(4)], "u2": [favorite_episode(2)]}
    server = jellyfin(favorites, {})
    source, = discover(server)
    assert {(item["type"], item["user"]) for item in source["download_requests"]} == {
        ("Series", "u1"), ("Season", "u1"), ("Episode", "u2"),
    }
    target, = server.plan_download([source], {"parentLibrary": "Media"})
    assert target["download_target"] == {"kind": "tv", "season": 4, "episodes": [1, 2, 3, 4],
                                         "exact": True, "pack": True}
    assert len(target["authorized_by"][2]) == 2
    release, = indexer("Dark.S01-S04.1080p", "Dark.S04.1080p").find_releases([target])
    assert release["torrent"] == "Dark.S04.1080p"
    assert all(query.kwargs["params"]["ParentId"] != "real" for query in server._handler.get.call_args_list
               if query.kwargs["params"].get("IsFavorite"))


def test_episode_favorites_only_use_releases_inside_the_outstanding_set() -> None:
    favorites = {"u1": [favorite_episode(2), favorite_episode(4)], "u2": []}
    server = jellyfin(favorites, {})
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    releases = indexer("Dark.S04.1080p", "Dark.S04E01-E03.1080p", "Dark.S04E04.1080p").find_releases([target])
    assert [item["torrent"] for item in releases] == ["Dark.S04E04.1080p"]
    waiting, = indexer("Dark.Complete.1080p", "Dark.S04.1080p").find_releases([target])
    assert "link" not in waiting
    assert waiting["release_status"] == "no eligible release"
    together, = indexer("Dark.S04E02E04.1080p").find_releases([target])
    assert together["torrent"] == "Dark.S04E02E04.1080p"
    assert exact_tv_coverage("Dark.S04E02E04.1080p") == (4, {2, 4})
    assert exact_tv_coverage("Dark.S04E02-E04E05.1080p") is None


def test_exact_episode_lookup_tries_an_episode_term_when_the_season_page_omits_it() -> None:
    target = with_target({"title": "Dark", "tmdbid": 7}, "tv", 4, [2], exact=True)
    service = indexer("Dark.S04E02.1080p")
    episode_result = service._handler.get.return_value
    service._handler.get.side_effect = lambda endpoint, params: (
        episode_result if params["Query"] == "Dark S04E02" else reply({"Results": []})
    )
    release, = service.find_releases([target])
    assert release["torrent"] == "Dark.S04E02.1080p"
    assert service._handler.get.call_args_list[-1].kwargs["params"]["Query"] == "Dark S04E02"


def test_partial_season_uses_real_copies_and_never_counts_dummy_items() -> None:
    actual = {"Type": "Episode", "ParentIndexNumber": 4, "IndexNumber": 1, "IndexNumberEnd": 2}
    real = {"u1": [OWNED], "u2": [{**OWNED, "Id": "other"}],
            ("owned-series", "u1"): [{**actual, "Id": "real-1"}],
            ("other", "u2"): [{**actual, "Id": "real-2", "IndexNumber": 3, "IndexNumberEnd": 3},
                              {**actual, "Id": "dummy-ep", "IndexNumber": 4, "IndexNumberEnd": 4,
                               "IsPlaceHolder": True, "LocationType": "FileSystem"}]}
    server = jellyfin({"u1": [favorite_season(4)], "u2": []}, real)
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    assert target["download_target"]["episodes"] == [4]
    assert "pack" not in target["download_target"]


def test_fulfilled_episode_stays_satisfied_until_favorite_reappears() -> None:
    favorite = favorite_episode(2)
    favorites = {"u1": [favorite], "u2": []}
    owned_episode = {**favorite, "Id": "owned-episode"}
    real = {"u1": [OWNED], ("owned-series", "u1"): [owned_episode]}
    server = jellyfin(favorites, real)
    source, = discover(server)
    old = source["download_requests"][0]["activation"]
    ready, = server.plan_download([source], {"parentLibrary": "Media"})
    assert "download_target" not in ready
    real.clear()
    still_done, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    assert "download_target" not in still_done
    favorites["u1"] = []
    assert discover(server) == []
    favorites["u1"] = [favorite]
    source, = discover(server)
    assert source["download_requests"][0]["activation"] != old
    target, = server.plan_download([source], {"parentLibrary": "Media"})
    assert target["wanted_episodes"] == [2]


def test_incomplete_favorite_snapshot_never_clears_existing_activations() -> None:
    favorites = {"u1": [favorite_episode(2), favorite_episode(4)], "u2": []}
    server = jellyfin(favorites, {})
    first, = discover(server)
    original = server._handler.get.side_effect

    def interrupted(endpoint, params):
        if params.get("IsFavorite") and params["StartIndex"] == 1:
            return reply({"Items": [], "TotalRecordCount": 2})
        return original(endpoint, params)

    server._handler.get.side_effect = interrupted
    with pytest.raises(ValueError, match="incomplete"):
        discover(server)
    server._handler.get.side_effect = original
    current, = discover(server)
    assert current["download_requests"] == first["download_requests"]


def test_test_mode_plans_without_creating_journal_and_rejects_overlapping_libraries() -> None:
    server = jellyfin({"u1": [favorite_episode(2)], "u2": []}, {}, preview=True)
    source = discover(server)
    assert not DownloadState().path.exists()
    plan, = server.plan_download(source, {"parentLibrary": "Media"})
    assert plan["wanted_episodes"] == [2]
    assert not DownloadState().path.exists()
    with pytest.raises(ValueError, match="overlap"):
        server.plan_download(source, {"parentLibrary": "Requests"})


def test_future_and_special_episodes_need_explicit_eligible_coordinates() -> None:
    media = {"tv_catalog": {0: catalog([1]), 4: catalog([1, 2], future=[2])}, "download_requests": [
        {"type": "Season", "season": 0, "user": "u1", "activation": "a"},
        {"type": "Episode", "season": 4, "episode": 2, "user": "u1", "activation": "b"},
    ]}
    assert episode_intents(media, set(), set(), "explicit_only", 75) == ({}, set())
    assert episode_intents(media, set(), set(), "explicit_only", 75, specials=True) == ({0: {1: {"a"}}}, {0})


@pytest.mark.parametrize("client_type, method", [(QBittorrent, "_api_request"), (Transmission, "_rpc_request")])
def test_overlapping_runs_and_restart_submit_one_torrent(client_type, method) -> None:
    server = jellyfin({"u1": [favorite_episode(2)], "u2": []}, {})
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    chosen, = indexer("Dark.S04E02.1080p").find_releases([target])
    clients = [client_type(config={"url": "http://client.invalid", "kind": "tv"}) for _ in range(2)]
    send = Mock(return_value={"success_count": 1, "torrent-added": {"hashString": "1".zfill(40)}})
    for client in clients:
        setattr(client, method, send)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda client: client.put([deepcopy(chosen)]), clients))
    assert send.call_count == 1
    pending, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    assert "download_target" not in pending and pending["in_flight_episodes"] == [2]
    reopened = DownloadState()
    claims = reopened.claims([coverage_key(chosen, "tv", 4, 2)])
    assert claims[0]["state"] == "accepted"


def test_ambiguous_client_response_requires_known_absence_before_retry(monkeypatch) -> None:
    server = jellyfin({"u1": [favorite_episode(2)], "u2": []}, {})
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    chosen, = indexer("Dark.S04E02.1080p").find_releases([target])
    client = QBittorrent(config={"url": "http://client.invalid", "kind": "tv"})
    send = Mock(side_effect=[None, None, [], "Ok."])
    client._api_request = send
    clock = SimpleNamespace(time=lambda: 1000)
    monkeypatch.setattr(download_state, "time", clock)
    monkeypatch.setattr("cineflow.core.bases.module.time", clock)
    client.put([deepcopy(chosen)])
    client.put([deepcopy(chosen)])
    assert [call.args[0] for call in send.call_args_list] == ["POST"]
    clock.time = lambda: 3000
    client.put([deepcopy(chosen)])
    assert [call.args[0] for call in send.call_args_list] == ["POST", "GET"]
    client.put([deepcopy(chosen)])
    assert [call.args[0] for call in send.call_args_list] == ["POST", "GET", "GET", "POST"]


def test_favorite_removed_between_planning_and_submission_revokes_reservation() -> None:
    favorites = {"u1": [favorite_episode(2)], "u2": []}
    server = jellyfin(favorites, {})
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    chosen, = indexer("Dark.S04E02.1080p").find_releases([target])
    favorites["u1"].clear()
    assert discover(server) == []
    client = QBittorrent(config={"url": "http://client.invalid", "kind": "tv"})
    client._api_request = Mock()
    client.put([chosen])
    client._api_request.assert_not_called()


def test_movie_favorite_has_exact_movie_target_and_ignores_nonmatching_id() -> None:
    server = jellyfin({"u1": [{**MOVIE, "UserData": FAVORITE}], "u2": []}, {}, kind="movie")
    target, = server.plan_download(discover(server), {"parentLibrary": "Media"})
    assert target["download_target"] == {"kind": "movie", "exact": True}
    service = indexer("Dark.2017.2160p", "Dark.2017.1080p", kind="movie")
    raw = service._handler.get.return_value.data["Results"]
    raw[0]["Imdb"] = "tt1234567"
    chosen, = service.find_releases([{**target, "imdbid": 7654321}])
    assert chosen["torrent"] == "Dark.2017.1080p"


def test_catalog_migrates_in_place_and_extends_without_replacing_existing_files(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EXPORT_DIRECTORY", str(tmp_path))
    library = Library(config={"kind": "tv", "directory": "Requests"})
    library._create_poster = Mock(return_value=None)
    media = {"title": "Dark", "year": 2017, "tmdbid": 7, "poster": "fixture"}
    library.put([media])
    base = tmp_path / "Requests" / "Dark (2017) [tmdbid-7]"
    original = base / "Season 01" / "Dark S01E01.mkv"
    mtime = original.stat().st_mtime_ns
    library.export_catalog([{**media, "tv_catalog": {1: catalog([1]), 4: catalog([1, 2], future=[2])}}])
    season = base / "Season 04"
    episode_path = season / "Dark S04E01.disc"
    assert episode_path.is_file()
    first_episode = episode_path.stat().st_mtime_ns
    assert not (season / "Dark S04E02.disc").exists()
    assert original.stat().st_mtime_ns == mtime
    assert not original.with_suffix(".disc").exists()
    library.export_catalog([{**media, "title": "Localized", "tv_catalog": {4: catalog([1, 2])}}])
    assert (season / "Dark S04E02.disc").is_file()
    assert episode_path.stat().st_mtime_ns == first_episode
    library._handler._max_item_count = 0
    library._handler.cleanup()
    assert not library._handler.remove(base.name)
    assert original.is_file()
    assert len(library.get()) == 1


def test_metadata_fetches_numbered_episode_catalog_without_mutating_named_inputs() -> None:
    service = Tmdb(config={"kind": "tv", "token": "fixture", "include_episodes": True})
    raw_summary = {"id": 7, "name": "Dark", "seasons": [{"season_number": 4, "episode_count": 3}],
                   "imdb_id": "tt1234567"}
    raw_episodes = {"season_number": 4, "episodes": [
        {"season_number": 4, "episode_number": 1, "air_date": "2020-01-01"},
        {"season_number": 4, "episode_number": 2, "air_date": "invalid"},
        {"season_number": 4, "episode_number": 2, "air_date": "2020-01-02"},
    ]}
    service._handler = SimpleNamespace(get=Mock(side_effect=lambda endpoint: reply(
        raw_summary if endpoint == "/tv/7" else raw_episodes)))
    source = {"title": "Old name", "tmdbid": 7, "download_requests": []}
    enriched, = service.lookup_metadata([source])
    assert enriched["title"] == "Dark" and source["title"] == "Old name"
    assert [row["number"] for row in enriched["tv_catalog"][4]["episodes"]] == [1]
    assert enriched["tv_catalog"][4]["complete"] is False


def test_preflight_and_runner_check_the_actual_named_target_input() -> None:
    steps = [
        {"name": "Favorites", "module": "jellyfin", "action": "get_requests",
         "input": {"query": {"parentLibrary": "Requests"}}},
        {"name": "Metadata", "module": "tmdb", "action": "lookup_metadata", "input": "previous",
         "config": {"include_episodes": True}},
        {"name": "Target", "module": "jellyfin", "action": "plan_download",
         "input": {"data": "previous", "query": {"parentLibrary": "Media"}}},
        {"name": "Releases", "module": "jackett", "action": "find_releases", "input": "{{Favorites}}"},
        {"name": "Add", "module": "transmission", "action": "put", "input": "{{Target}}"},
    ]
    assert not Flow("fixture.yaml", definition={"kind": "both", "steps": steps}).valid
    assert {issue.path[1] for issue in dependency_issues(steps, "both")} == {3, 4}
    steps[3]["input"] = "{{Target}}"
    steps[4]["input"] = "{{Releases}}"
    assert Flow("fixture.yaml", definition={"kind": "both", "steps": steps}).valid


def test_merge_preserves_targets_and_origin_provenance() -> None:
    item = {"title": "Dark", "kind": "tv", "tmdbid": 7, "download_requests": [{"item": "season"}]}
    another = {**item, "download_requests": [{"item": "episode"}]}
    merged, = Tools().remove_duplicates([item, another])
    assert len(merged["download_requests"]) == 2
    assert len(item["download_requests"]) == 1
    target = with_target(merged, "tv", 4, [2, 3], exact=True)
    e2 = with_release(target, {"season": 4, "episode": 2, "link": "one"})
    e3 = with_release(target, {"season": 4, "episode": 3, "link": "two"})
    assert len(Tools().remove_duplicates([e2, e3, e2])) == 2


def test_both_passes_run_the_ordered_selective_workflow_and_keep_named_inputs(monkeypatch) -> None:
    states = {
        "movie": jellyfin({"u1": [{**MOVIE, "UserData": FAVORITE}], "u2": []}, {}, kind="movie"),
        "tv": jellyfin({"u1": [favorite_episode(2)], "u2": []}, {}),
    }
    releases = {"movie": indexer("Dark.2017.2160p", kind="movie"), "tv": indexer("Dark.S04E02.1080p")}
    for position, service in enumerate(releases.values(), 1):
        service._handler.get.return_value.data["Results"][0]["MagnetUri"] = f"magnet:?xt=urn:btih:{position:040x}"
    client = QBittorrent(config={"url": "http://client.invalid"})
    send = Mock(return_value="Ok.")
    client._api_request = send
    metadata = SimpleNamespace(lookup_metadata=lambda data: [
        {**item, "tv_catalog": {4: catalog([1, 2])}} for item in data
    ])
    steps = [
        {"name": "Favorites", "module": "jellyfin", "action": "get_requests",
         "input": {"query": {"parentLibrary": "Requests", "allUsers": True}}},
        {"name": "Metadata", "module": "tmdb", "action": "lookup_metadata", "input": "{{Favorites}}",
         "config": {"include_episodes": True}},
        {"name": "Targets", "module": "jellyfin", "action": "plan_download",
         "input": {"data": "{{Metadata}}", "query": {"parentLibrary": "Media"}}},
        {"name": "Releases", "module": "jackett", "action": "find_releases", "input": "{{Targets}}"},
        {"name": "Add", "module": "qbittorrent", "action": "put", "input": "{{Releases}}"},
    ]
    flow = Flow("fixture.yaml", definition={"kind": "both", "steps": steps})
    monkeypatch.setattr(flow, "_load_module", lambda step: {
        "jellyfin": states[flow.run_kind], "tmdb": metadata, "jackett": releases[flow.run_kind], "qbittorrent": client,
    }[step["module"]])
    assert flow.execute() == "success"
    assert [call.kwargs["data"]["urls"].rsplit(":", 1)[1] for call in send.call_args_list] == [
        str(number).zfill(40) for number in (1, 2)
    ]
    assert "tv_catalog" not in flow._outputs["Favorites"][0]
    assert "link" not in flow._outputs["Targets"][0]
    assert flow._outputs["Releases"][0]["torrent"] == "Dark.S04E02.1080p"
    assert "qbittorrent_status" not in flow._outputs["Releases"][0]
    assert flow._outputs["Add"][0]["qbittorrent_status"] == "added"
