"""Jackett API consumer module."""

from dataclasses import replace
from datetime import date
from typing import List, Any
from cineflow.core.logger import log
from cineflow.utils.misc import (
    exact_tv_coverage, sort_data, fix_imdbid, sanitize_name, media_resolution,
    release_parsers, release_seasons, release_episodes,
)
from cineflow.core.bases.module import ConsumerBase
from cineflow.core.download import eligible_coverage, with_release, with_target, without_release
from cineflow.core.release_preferences import MODULE_LIMIT_KEYS, RESOLUTIONS, release_rank, resolve_preferences
from cineflow.core.schema import (
    ActionDefinition, Field, INPUT_DATA, LIMIT, ModuleDefinition, MUST_MATCH, consumer_actions,
)

# release filters of the module, shown and overridable on every 'get' step
RELEASE_FILTERS = ('min_seeders', 'resolution', 'size_limit_gb')


class Jackett(ConsumerBase):
    """
    Jackett API consumer module.

    Configuration:
        - url: Jackett base URL (e.g., http://localhost:9117/api/v2.0/indexers/all/results)
        - token: Jackett API key (required)
        - limit: safety cap of collected torrent results (default: 200)
        - kind: 'movie' (default) or 'tv', given by the flow
        - search_preference: release name preferences, given by the flow
        - season_pack_only: for 'tv', skip single-episode releases (default: true)

    Functions:
        - get: Collet most recent torrents
        - search: Search torrents for a given title.
    """

    CHECK_ENDPOINT = '/api/v2.0/indexers/all/results/torznab/api'
    CHECK_PARAMS = {'t': 'caps'}
    DEFINITION = ModuleDefinition(
        id='jackett', label='Jackett', category='indexer', connection_test=True,
        description="Torrent indexer proxy: recent releases and release search.",
        fields=(
            Field('url', 'url', 'URL', "Jackett base URL, e.g. http://jackett:9117.", required=True),
            Field('token', 'secret', 'API key', "Jackett API key.", required=True),
            LIMIT,
            Field('min_seeders', 'integer', 'Minimum seeders',
                  "Skip releases with fewer seeders; 0 means no limit.", minimum=0, step=True),
            Field('resolution', 'select', 'Resolution', "Keep only releases of this resolution.",
                  options=RESOLUTIONS, step=True),
            Field('size_limit_gb', 'number', 'Maximum size (GiB)',
                  "Skip larger releases; 0 means no limit.", minimum=0, step=True),
            Field('season_pack_only', 'boolean', 'Season packs only',
                  "For TV, skip single-episode releases when collecting releases or matching a series "
                  "without a chosen season. A chosen season still uses episodes when it has no pack.",
                  default=True, step=True),
        ),
        actions=(*(
            replace(action, overrides=RELEASE_FILTERS, role='release_source') if action.id == 'get'
            else replace(action, role='legacy_release') if action.id == 'enrich' else action
            for action in consumer_actions('Jackett', query=(
                          Field('include', 'string', 'Include words', "All words must be in the release name.",
                                advanced=True),
                          Field('exclude', 'string', 'Exclude words',
                                "Release names with these words are dropped.", advanced=True),
            ))
        ), ActionDefinition(
            'find_releases', 'Find releases', "Find eligible releases for the movie or chosen TV target.",
            input=INPUT_DATA, stage='filter', fields=(MUST_MATCH,), overrides=RELEASE_FILTERS, role='find_release',
        )),
    )

    def __init__(self, config: dict = None) -> None:
        super().__init__(config=config, required=['url', 'token'])
        self.cache_time = 3600
        self._policy = self.cfg('_release_policy')
        self._category = '2000' if self._kind == "movie" else '5000'
        release_mappings, release_transforms = release_parsers(kind=self._kind, source='Title')
        self._data_mappings = {
            **release_mappings,
            'link': ['Link', 'MagnetUri'],
            'size': ['Size'],
            'torrent': ['Title'],
            'seeders': ['Seeders'],
            'resolution': ['Title', 'CategoryDesc'],
            'imdbid': ['Imdb'],
        }
        self._data_transforms = {
            **release_transforms,
            'resolution': media_resolution,
            'imdbid': fix_imdbid,
            'size': lambda x: int(x) / (1024 * 1024 * 1024),
        }
        self.params = {
            'apikey': self.cfg('token'),
        }

    def get(self, query: Any = None) -> List[dict] | None:
        """Collect recent torrents from Jackett, at most ``limit``.

        Indexers answer one page per search (about 50-100 releases) and do not
        page further, so a search is joined by one with the current year added,
        which mostly returns other releases. The search is blank, or the
        ``include`` words of the query: a blank search only reaches the
        releases of the last day or two.
        """
        words, year = self._search_words(query), str(date.today().year)
        searches = [' '.join(words)] + ([] if year in words else [' '.join([*words, year])])
        results, seen = [], set()
        for keywords in searches:
            found = self._get_results(keywords=keywords)
            if found is None:
                return None
            for item in found:
                if (key := item.get('link') or item.get('torrent')) not in seen:
                    seen.add(key)
                    results.append(item)
        results.sort(key=lambda item: item.get('seeders') or 0, reverse=True)
        if query:
            results = self._apply_query(results=results, query=query)
        results = self._apply_search_pref(results)
        results = self._apply_size_limit(results=results)
        results = self._remove_duplicates(results)
        return results[:self._limit] if results else []

    def search(self, media: dict) -> dict:
        """Search torrents for the given title; a series with a ``season`` gets that season."""
        if not media.get('title') or (self._kind != 'tv' and not media.get('year')):
            log(f"Item missing required fields: {media}", level='DEBUG')
            return None
        if self._kind == 'tv' and isinstance(media.get('season'), int):
            return self._season_release(media)
        if match := self._match_result(media=media):
            return match
        if media.get('alttitle') != media.get('title'):
            if match := self._match_result(media=media, titlekey='alttitle'):
                return match
        return None

    def enrich(self, data: list[dict]) -> list[dict]:
        """Use the target contract when a planner has selected the download scope."""
        selected = []
        for item in data or []:
            if 'download_target' in item:
                selected.extend(self._find_target(item))
            elif 'download_requests' in item:
                raise ValueError("Choose what to download before looking up Jellyfin requests.")
            else:
                selected.extend(super().enrich([item]))
        return selected

    def find_releases(self, data: list[dict]) -> list[dict]:
        """Find fresh releases without inheriting release fields from earlier steps."""
        selected = []
        for item in data or []:
            if item.get('request_status') and 'download_target' not in item:
                selected.append(item)
                continue
            if 'download_target' not in item:
                if self.kind == 'tv' or 'download_requests' in item:
                    raise ValueError("Choose what to download before finding releases.")
                item = with_target(item, 'movie', exact=True)
            selected.extend(self._find_target(item, strict_lookup=True))
        return selected

    def _find_target(self, item: dict, strict_lookup: bool = False) -> list[dict]:
        clean = without_release(item)
        clean['release_policy'] = self._effective_policy()
        target = clean['download_target']
        try:
            match = (self._exact_release(clean) if target.get('exact')
                     else self._season_release(clean, fail_on_error=True))
        except ConnectionError:
            if strict_lookup or target.get('exact'):
                raise
            clean['release_status'] = 'lookup unavailable'
            return [] if self.cfg('must_match', default=False) else [clean]
        candidates = match if isinstance(match, list) else [match] if match else []
        if selected := [with_release(clean, candidate) for candidate in candidates
                        if candidate.get('link') and eligible_coverage(clean, candidate)]:
            if target.get('exact') and target.get('season') is not None:
                covered = set().union(*(exact_tv_coverage(item['torrent'])[1] or set(target['episodes'])
                                        for item in selected))
                if uncovered := sorted(set(target['episodes']) - covered):
                    for selection in selected:
                        selection['uncovered_episodes'] = uncovered
            return selected
        clean['release_status'] = 'no eligible release'
        return [] if self.cfg('must_match', default=False) else [clean]

    def _exact_release(self, media: dict) -> list[dict]:
        """Choose releases that fit a resolved request and its strict coverage."""
        target = media['download_target']
        season = target.get('season')
        results = []
        titles = dict.fromkeys((media.get('title'), media.get('alttitle')))
        for title in titles:
            search_title = sanitize_name(name=title)
            if not search_title:
                continue
            found = (self._season_results(search_title, season) if season is not None
                     else self._search_w_title(media, 'title' if title == media.get('title') else 'alttitle'))
            results.extend(self._eligible_results(found, media))
        if season is not None:
            results = self._search_missing_episodes(results, media)
        results = self._apply_search_pref(results)
        results.sort(key=lambda item: self._match_w_id(item, media, 'imdbid'), reverse=True)
        if season is None:
            return results[:1]
        return self._cover_episodes(results, set(target['episodes']))

    def _eligible_results(self, results: list | None, media: dict) -> list:
        if results is None:
            raise ConnectionError(f"Jackett lookup failed for '{media.get('title')}'.")
        return [item for item in results if item.get('link') and eligible_coverage(media, item)
                and self._matches_identity(item, media)]

    def _search_missing_episodes(self, found: list, media: dict) -> list:
        """Use episode-specific search terms when the indexer's season page omits them."""
        target = media['download_target']
        wanted = set(target['episodes'])
        coverage = [exact_tv_coverage(item['torrent'])[1] for item in found]
        prefer_pack = (self._policy or {}).get('pack_order') != 'episodes'
        if prefer_pack and any(not numbers for numbers in coverage):
            return found
        missing = wanted - set().union(*coverage)
        season = target['season']
        titles = dict.fromkeys(sanitize_name(name=media.get(key)) for key in ('title', 'alttitle'))
        for number in sorted(missing):
            for title in filter(None, titles):
                results = self._get_results(keywords=f"{title} S{season:02d}E{number:02d}", packs_only=False)
                eligible = self._eligible_results(results, media)
                matches = [item for item in self._apply_size_limit(eligible)
                           if number in exact_tv_coverage(item['torrent'])[1]]
                if matches:
                    found.extend(matches)
                    break
        return found

    def _matches_identity(self, item: dict, media: dict) -> bool:
        shared = [key for key in ('imdbid', 'tmdbid') if item.get(key) and media.get(key)]
        if shared:
            return all(self._match_w_id(item, media, key) for key in shared)
        return self._match_w_title(item, media) or self._match_w_title(item, media, 'alttitle')

    def _cover_episodes(self, candidates: list[dict], wanted: set[int]) -> list[dict]:
        packs = []
        episodes = []
        for item in candidates:
            _, covered = exact_tv_coverage(item['torrent'])
            if covered:
                episodes.append((covered, item))
            else:
                packs.append(item)
        prefer_episodes = (self._policy or {}).get('pack_order') == 'episodes'
        if packs and not prefer_episodes:
            return packs[:1]
        picks, covered = self._episode_plan(episodes, wanted)
        if packs and covered != wanted:
            return packs[:1]
        return picks or packs[:1]

    @staticmethod
    def _episode_plan(episodes: list, wanted: set[int]) -> tuple[list, set]:
        """Prefer complete, non-overlapping coverage while retaining release ranking."""
        distinct = {}
        for numbers, item in episodes:
            distinct.setdefault(frozenset(numbers), item)
        options = sorted(distinct, key=lambda group: -len(group))
        best, widest = [], set()
        for first in options:
            picks, covered = [distinct[first]], set(first)
            for group in options:
                if not group & covered:
                    covered.update(group)
                    picks.append(distinct[group])
            if len(covered) > len(widest):
                best, widest = picks, covered
            if widest == wanted:
                break
        return best, widest

    def _season_release(self, media: dict, *, fail_on_error: bool = False) -> dict | list[dict] | None:
        """Return the release(s) of one season of a series.

        Missing episodes of a season (``wanted_episodes``) get episode releases
        only. A whole season gets a single-season pack, else releases of its
        aired episodes, else the multi-season pack with the fewest extra seasons.
        """
        season, wanted = media['season'], media.get('wanted_episodes')
        for titlekey in ('title', 'alttitle'):
            if titlekey == 'alttitle' and media.get('alttitle') in (None, media.get('title')):
                break
            title = sanitize_name(name=media.get(titlekey))
            if not title or len(title) < 2:
                continue
            results = self._season_results(title, season)
            if results is None:
                if fail_on_error:
                    raise ConnectionError(f"Jackett lookup failed for '{media.get('title')}'.")
                return None
            if selection := self._season_option(results, media, season, wanted):
                return selection
            if wanted:
                continue
            # only when no single season and no episode exists: the pack with the fewest extra seasons
            several = [item for item in results
                       if (covered := release_seasons(item)) is None or (len(covered) > 1 and season in covered)]
            several.sort(key=lambda item: len(release_seasons(item) or range(1000)))
            if match := self.match(results=several, media=media):
                log(f"No single-season release of '{media.get('title')}' season {season}, "
                    f"using '{match.get('torrent')}'.")
                return match
        return None

    def _season_option(self, results: list, media: dict, season: int, wanted) -> list | dict | None:
        pack = None
        if not wanted:
            single = [item for item in results if release_seasons(item) == [season]]
            pack = self.match(results=single, media=media)
            if pack and (self._policy or {}).get('pack_order') != 'episodes':
                return pack
        aired = media.get('seasons_aired') or {}
        count = aired.get(season) or aired.get(str(season))
        episodes = wanted or (list(range(1, count + 1)) if count else None)
        picks = self._episode_releases(results, media, season, episodes)
        if pack and episodes and set(episodes) - set().union(*(release_episodes(item) for item in picks)):
            return pack
        return picks or pack

    def _season_results(self, title: str, season: int) -> list[dict] | None:
        """Return the releases of a series title, with a second search for the season's episodes."""
        releases = []
        seen = set()
        for keywords in (title, f"{title} S{season:02d}"):
            results = self._get_results(keywords=keywords, packs_only=False)
            if results is None:
                return None
            for item in self._apply_size_limit(results):
                if (key := item.get('link') or item.get('torrent')) not in seen:
                    seen.add(key)
                    releases.append(item)
        return self._apply_search_pref(releases)

    def _episode_releases(self, results: list, media: dict, season: int, episodes: list | None) -> list[dict]:
        """Return releases covering the episodes of a season, one release per episode (or episode range).

        Without a known episode list every episode found is taken. A release of
        one episode is preferred to one of several; then the search preference.
        """
        candidates = [item for item in results if item.get('season') == season and release_episodes(item)]
        if episodes is None:
            episodes = sorted({number for item in candidates for number in release_episodes(item)})
        picks, covered = [], set()
        for number in episodes:
            if number in covered:
                continue
            options = sorted((item for item in candidates if number in release_episodes(item)),
                             key=lambda item: len(release_episodes(item)))
            if match := self.match(results=options, media=media):
                picks.append(match)
                covered.update(release_episodes(match))
        if picks:
            log(f"Season {season} of '{media.get('title')}': {len(picks)} episode release(s).")
        return picks

    def _match_result(self, media: dict, titlekey: str = 'title'):
        results = self._search_w_title(media=media, titlekey=titlekey)
        if results is None:
            return None
        results = self._apply_search_pref(results)
        return self.match(results=results, media=media)

    def _search_w_title(self, media: dict, titlekey: str = 'title') -> List[dict] | None:
        title = sanitize_name(name=media.get(titlekey))
        if not title or len(title) < 2:
            return []
        if self._kind == 'tv':
            # series release names rarely carry the show year
            results = self._get_results(keywords=title)
            return None if results is None else self._apply_size_limit(results)
        results = self._get_results(keywords=f"{title} {media.get('year')}")
        if results is None:
            return None
        if results:
            return self._apply_size_limit(results)
        if len(title) < 3:
            title = f"{title} {media.get('year')}"
        results = self._get_results(keywords=title)
        if results is None:
            return None
        results = self._apply_size_limit(results)
        return results

    def _apply_search_pref(self, results: list) -> list:
        query_pref = list(self.cfg('search_preference', default=[]))
        return sorted(
            results,
            key=lambda result: release_rank(result, query_pref, self._policy),
            reverse=True,
        )

    def _effective_policy(self) -> dict:
        policy = self._policy or resolve_preferences({}, self.kind, self.cfg('search_preference', default=[]))
        applied = {field: self.cfg(module_key) for field, module_key in MODULE_LIMIT_KEYS.items()}
        return {**policy, 'limits': {**policy.get('limits', {}), **applied}}

    def _apply_size_limit(self, results: list) -> list:
        """Apply the release filters of the module: size limit, minimum seeders, resolution."""
        limit = float(self.cfg('size_limit_gb', default=0) or 0)
        if limit:
            # unknown size cannot be proven to fit the limit
            results = [r for r in results if r.get('size') is not None and r['size'] <= limit]
        if seeders := int(self.cfg('min_seeders', default=0) or 0):
            results = [r for r in results if (r.get('seeders') or 0) >= seeders]
        if resolution := self.cfg('resolution'):
            results = [r for r in results if r.get('resolution') == resolution]
        if self.kind == 'tv' and self._policy:
            limits = self._policy.get('limits', {})
            results = [item for item in results if self._fits_tv_size(item, limits)]
        return results

    @staticmethod
    def _fits_tv_size(item: dict, limits: dict) -> bool:
        key = 'max_episode_gib' if release_episodes(item) else 'max_season_pack_gib'
        cap = limits.get(key)
        size = item.get('size')
        return not cap or (size is not None and 0 < size <= cap)

    def _get_results(self, keywords: str = None, packs_only: bool = True) -> List[dict] | None:
        response = self._handler.get(
            endpoint="/api/v2.0/indexers/all/results",
            params={
                'Query': keywords,
                'Category[]': self._category,
            }
        )
        if not 200 <= response.status < 300:
            log(f"Jackett API error {response.status}.", level="ERROR")
            return None
        if (
            not isinstance(response.data, dict)
            or not isinstance(response.data.get('Results'), list)
        ):
            log("Invalid response from Jackett API.", level="ERROR")
            return None
        results = []
        sorted_items = sort_data(response.data.get('Results', []), param="Seeders", reverse=True)
        for item in sorted_items:
            if media := self.map(item=item):
                results.append(media)
        if packs_only and self._kind == 'tv' and self.cfg('season_pack_only', default=True):
            results = [item for item in results if item.get('episode') is None]
        return results

    def _parse_query(self, q: Any) -> tuple[str, Any]:
        """Return the ``include`` and ``exclude`` words of a query."""
        if not q:
            return '', False
        if isinstance(q, str):
            return q, False
        if isinstance(q, dict):
            return q.get('include', ''), q.get('exclude', False)
        log(f"Invalid query type: {type(q)}. Query must be a string or a dictionary. Skipp option!")
        return '', False

    def _search_words(self, query: Any) -> list[str]:
        """Return the words every collected release must contain, sent to the indexers."""
        include, exclude = self._parse_query(query)
        return [] if exclude is True else self._query_words(include)

    @staticmethod
    def _query_words(value: Any) -> list[str]:
        """Return lower-case filter words from a string or a list."""
        if isinstance(value, (list, tuple)):
            return [str(word).lower() for word in value if str(word).strip()]
        return [word.lower() for word in str(value or '').split()]

    def _apply_query(self, results: list, query: dict) -> list:
        """Filter results by the query.

        ``include`` words must all be present. ``exclude: true`` inverts the
        ``include`` filter; a string or list ``exclude`` value names words that
        must not be present, while ``include`` still applies.
        """
        include, exclude = self._parse_query(query)
        include_words = self._query_words(include)
        if exclude is True:
            exclude_words, include_words = include_words, []
        elif exclude:
            exclude_words = self._query_words(exclude)
        else:
            exclude_words = []
        if exclude_words:
            results = [
                r for r in results
                if all(word not in str(r.get('torrent', '')).lower() for word in exclude_words)
            ]
        if include_words:
            results = [
                r for r in results
                if all(word in str(r.get('torrent', '')).lower() for word in include_words)
            ]
        return results

    def _remove_duplicates(self, results: list) -> list:
        filtered = []
        seen_titles = set()
        for item in results:
            title_year = f"{item.get('title')} ({item.get('year')})"
            if self._kind == 'tv':
                title_year += f" S{item.get('season')}E{item.get('episode')}"
            if title_year not in seen_titles:
                filtered.append(item)
                seen_titles.add(title_year)
            else:
                log(f"Duplicate torrent found and removed: {item.get('torrent')}", level='DEBUG')
        return filtered
