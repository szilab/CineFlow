"""Download target and selection contracts shared by the planner, indexer and clients."""

from copy import deepcopy
from datetime import date

from cineflow.utils.misc import exact_tv_coverage, release_episodes, release_seasons, sanitize_name


RELEASE_FIELDS = (
    'link', 'torrent', 'resolution', 'size', 'seeders', 'seasons', 'episode', 'episodes', 'complete',
    'torrent_hash', 'qbittorrent_status', 'transmission_status', 'selected_release', 'release_status',
    'uncovered_episodes',
)
PROVIDERS = ('tmdbid', 'imdbid', 'tvdbid')


def _provider_id(value) -> str | None:
    text = str(value or '').removeprefix('tt')
    if text.isascii() and text.isdecimal() and int(text) > 0:
        return str(int(text))
    return None


def media_identity(media: dict, kind: str) -> tuple | None:
    """Return a namespaced provider identity for an exact request."""
    for provider in PROVIDERS:
        if value := _provider_id(media.get(provider)):
            return kind, provider, value
    return None


def compare_provider_ids(first: dict, second: dict) -> str:
    """Classify a provider match and distinguish a conflicting record."""
    shared = [(_provider_id(first.get(key)), _provider_id(second.get(key))) for key in PROVIDERS]
    verified = [(left, right) for left, right in shared if left and right]
    if not any(left == right for left, right in verified):
        return 'unrelated'
    return 'match' if all(left == right for left, right in verified) else 'conflict'


def target_key(media: dict) -> tuple:
    """Identify the scope the indexer searched, even for legacy title-only requests."""
    target = media['download_target']
    kind = target['kind']
    identity = media_identity(media, kind) or (kind, sanitize_name(media.get('title')), str(media.get('year')))
    return (*identity, target.get('season'), tuple(target.get('episodes') or ()),
            target.get('exact', False), target.get('pack', False))


def without_release(media: dict) -> dict:
    """Take a snapshot of an item and discard all fields from a prior release."""
    return deepcopy({key: value for key, value in media.items() if key not in RELEASE_FIELDS})


def with_target(media: dict, kind: str, season: int | None = None, episodes: list | None = None,
                *, exact: bool = False, pack: bool = False) -> dict:
    """Resolve a new scope and invalidate any earlier selection."""
    item = without_release(media)
    item.pop('season', None)
    item.pop('wanted_episodes', None)
    target = {'kind': kind, 'exact': exact}
    if season is not None:
        item['season'] = target['season'] = season
    if episodes:
        target['episodes'] = sorted(set(episodes))
        item['wanted_episodes'] = list(target['episodes'])
    if pack:
        target['pack'] = True
    item['download_target'] = target
    return item


def with_release(media: dict, candidate: dict) -> dict:
    """Bind release data to the current target without replacing target coordinates."""
    item = without_release(media)
    release = {key: deepcopy(candidate[key]) for key in (*RELEASE_FIELDS, 'season') if key in candidate}
    item.update({key: value for key, value in release.items() if key != 'season'})
    item['selected_release'] = {'target': target_key(media), 'release': release}
    item['release_status'] = 'selected'
    return item


def eligible_coverage(media: dict, release: dict) -> bool:
    """Check parsed release coverage against the scope authorized by the target."""
    target = media['download_target']
    if target['kind'] == 'movie':
        return True
    season = target.get('season')
    if target.get('exact'):
        coverage = exact_tv_coverage(release.get('torrent'))
        if coverage is None or coverage[0] != season:
            return False
        return coverage[1] <= set(target['episodes']) if coverage[1] else bool(target.get('pack'))
    episodes = release_episodes(release)
    if episodes:
        return release.get('season') == season
    packs = release_seasons(release)
    return packs is None or season in packs


def selected_episodes(item: dict) -> set[int]:
    """Return exact coverage, expanding a verified season pack to its known episodes."""
    target = item['download_target']
    if target['kind'] == 'movie':
        return {0}
    release = item['selected_release']['release']
    coverage = exact_tv_coverage(release.get('torrent'))
    return coverage[1] if coverage and coverage[1] else set(target['episodes'])


def download_ready(media: dict) -> bool:
    """Validate selected data at the client boundary, preserving direct legacy feeds."""
    if 'download_target' not in media:
        return 'download_requests' not in media
    target = media['download_target']
    if 'download_requests' in media and not target.get('exact'):
        return False
    if target.get('season') != media.get('season') or target.get('episodes') != media.get('wanted_episodes'):
        return False
    selection = media.get('selected_release')
    if not selection or not media.get('link'):
        return False
    release = selection['release']
    return (selection['target'] == target_key(media) and media['link'] == release.get('link')
            and eligible_coverage(media, release))


def aired_catalog(media: dict, *, specials: bool = False) -> dict[int, set[int]]:
    """Return aired episode coordinates from a checked catalog."""
    today = date.today().isoformat()
    return {int(season): {item['number'] for item in record['episodes']
                          if item['air_date'] and item['air_date'] <= today}
            for season, record in media.get('tv_catalog', {}).items() if int(season) > 0 or specials}


def episode_intents(media: dict, have: set, watched: set, series_rule: str,
                    watched_percent: int, *, specials: bool = False) -> tuple[dict, set]:
    """Resolve which aired coordinates each favorite authorizes."""
    aired = aired_catalog(media, specials=specials)
    explicit_users = {origin['user'] for origin in media['download_requests'] if origin['type'] != 'Series'}
    next_season = _next_aired_season(aired, have, watched, watched_percent)
    authorized, whole_seasons = {}, set()
    for origin in media['download_requests']:
        season = origin.get('season')
        if origin['type'] == 'Series':
            if series_rule != 'next_season' or origin['user'] in explicit_users:
                continue
            season = next_season
        episodes = aired.get(season, set())
        if origin['type'] == 'Episode':
            episodes = episodes & {origin.get('episode')}
            if episodes and _conflicting_episode_id(media, season, origin):
                continue
        elif episodes:
            whole_seasons.add(season)
        for episode in episodes:
            authorized.setdefault(season, {}).setdefault(episode, set()).add(origin.get('activation'))
    return authorized, whole_seasons


def _conflicting_episode_id(media: dict, season: int, origin: dict) -> bool:
    catalog = media['tv_catalog']
    record = catalog.get(season) or catalog.get(str(season))
    expected = next((entry.get('tmdbid') for entry in record['episodes'] if entry['number'] == origin['episode']), None)
    actual = _provider_id(origin.get('tmdbid'))
    return bool(actual and _provider_id(expected) and actual != _provider_id(expected))


def _next_aired_season(aired: dict, have: set, watched: set, percent: int) -> int | None:
    regular = {pair for pair in have if pair[0] > 0}
    if not regular:
        return 1 if aired.get(1) else None
    latest = max(season for season, _ in regular)
    playable = {number for season, number in regular if season == latest}
    if aired.get(latest, set()) - playable:
        return latest
    count_watched = sum((latest, number) in watched for number in playable)
    return latest + 1 if count_watched * 100 >= percent * len(playable) and aired.get(latest + 1) else None
