"""Per-kind release policy precedence, ranking and strict limits."""

from types import SimpleNamespace
from unittest.mock import Mock

from cineflow.core.release_preferences import preference_issues, release_rank, resolve_preferences
from cineflow.core.runner import Flow
from cineflow.core.validation import validate_flow
from cineflow.integrations.jackett import Jackett


CONFIG = {
    "default": {"rank": [{"field": "word", "value": "HUN"}], "limits": {"min_seeders": 3}},
    "movie": {"rank": [{"field": "resolution", "value": "2160p"}]},
    "tv": {"rank": [{"field": "codec", "value": "HEVC"}], "prefer_smaller": True,
           "limits": {"max_season_pack_gib": 20}},
}


def test_release_policy_overrides_shared_fields_and_can_clear_inherited_rank() -> None:
    policy = resolve_preferences({**CONFIG, "tv": {**CONFIG["tv"], "rank": []}}, "tv", ["HDR"])
    assert policy["rank"] == []
    assert policy["limits"] == {"min_seeders": 3, "max_season_pack_gib": 20}
    assert policy["from"]["rank"] == "tv"
    assert policy["from"]["limits.min_seeders"] == "default"
    legacy = resolve_preferences({}, "movie", ["HDR"])
    assert legacy["rank"] == [{"field": "word", "value": "HDR"}]


def test_mixed_flow_resolves_each_kind_and_honors_step_and_environment(monkeypatch) -> None:
    step = {"name": "Get", "module": "jackett", "action": "get",
            "config": {"url": "http://jackett.invalid", "token": "fixture", "min_seeders": 4}}
    flow = Flow("preferences.yaml", definition={"kind": "both", "release_preferences": CONFIG, "steps": [step]})
    movie = flow._load_module(step)
    assert movie.cfg("min_seeders") == 4
    assert movie._policy["rank"] == CONFIG["movie"]["rank"]
    flow.run_kind = "tv"
    monkeypatch.setenv("JACKETT_MIN_SEEDERS", "6")
    tv = flow._load_module(step)
    assert tv.cfg("min_seeders") == 6
    assert tv._policy["rank"] == CONFIG["tv"]["rank"]
    assert tv._policy["prefer_smaller"]


def test_preferences_rank_supported_traits_with_unknowns_and_fallback() -> None:
    movie = resolve_preferences(CONFIG, "movie", [])
    tv = resolve_preferences(CONFIG, "tv", [])
    large = {"torrent": "Film.2020.2160p.x264", "size": 30}
    small = {"torrent": "Film.2020.1080p.x265", "size": 4}
    unknown = {"torrent": "Film.2020", "size": 1}
    assert release_rank(large, [], movie) > release_rank(small, [], movie)
    assert release_rank(small, [], tv) > release_rank(unknown, [], tv)
    assert release_rank(small, [], tv) > release_rank({**small, "size": 5}, [], tv)
    assert release_rank(small, [], tv) > release_rank({**small, "size": None}, [], tv)
    h264 = resolve_preferences({"movie": {"rank": [{"field": "codec", "value": "h264"}]}}, "movie", [])
    assert release_rank(large, [], h264) > release_rank(unknown, [], h264)


def test_jackett_tv_size_restrictions_apply_to_whole_pack_and_episode_release() -> None:
    prefs = {"tv": {"limits": {"max_episode_gib": 3, "max_season_pack_gib": 20}}}
    client = Jackett(config={"kind": "tv", "url": "http://jackett.invalid", "token": "fixture",
                             "_release_policy": resolve_preferences(prefs, "tv", [])})
    client._handler = SimpleNamespace(get=Mock(return_value=SimpleNamespace(status=200, data={"Results": [
        {"Title": "Dark.S04.1080p", "Link": "https://indexer.invalid/p", "Size": 21 * 1024 ** 3, "Seeders": 10},
        {"Title": "Dark.S04E01.1080p", "Link": "https://indexer.invalid/e1", "Size": 3 * 1024 ** 3, "Seeders": 10},
        {"Title": "Dark.S04E02.1080p", "Link": "https://indexer.invalid/e2", "Size": 4 * 1024 ** 3, "Seeders": 10},
        {"Title": "Dark.S04E03.1080p", "Link": "https://indexer.invalid/e3", "Seeders": 10},
    ]})))
    result = client.search({"title": "Dark", "season": 4, "seasons_aired": {4: 3}})
    assert [item["torrent"] for item in result] == ["Dark.S04E01.1080p"]


def test_preference_errors_are_reported_at_exact_field_and_block_runtime() -> None:
    broken = {"tv": {"limits": {"max_episode_gib": float("nan")},
                     "rank": [{"field": "codec", "value": "missing"}]}}
    expected = {
        ("release_preferences", "tv", "limits", "max_episode_gib"),
        ("release_preferences", "tv", "rank", 0, "value"),
    }
    assert {issue.path for issue in preference_issues(broken)} == expected
    flow = {"name": "Test", "release_preferences": broken, "steps": [{"module": "tools", "action": "data_import"}]}
    assert expected <= {issue.path for issue in validate_flow(flow)}
    assert not Flow("preferences.yaml", definition=flow).valid
