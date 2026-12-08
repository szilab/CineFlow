"""TMDB API consumer class"""

from copy import deepcopy
from datetime import date
from typing import List, Any
from cineflow.core.logger import log
from cineflow.utils.misc import fix_imdbid
from cineflow.core.bases.module import ConsumerBase
from cineflow.core.schema import (
    ActionDefinition, Field, INPUT_DATA, LIMIT, ModuleDefinition, MUST_MATCH, consumer_actions,
)

INCLUDE_EPISODES = Field(
    'include_episodes', 'boolean', 'Include episode catalog',
    "Look up TV episode numbers and air dates for Jellyfin requests and catalog exports.", default=False,
)


class Tmdb(ConsumerBase):
    """
    TMDB API consumer module
    Configuration:
        - token: TMDB API token (required)
        - language: metadata language (default: en-US)
        - limit: safety cap of collected items (default: 200)

    Functions:
        - get: get media from TMDB API returns the list of media items
        - search: search for media in TMDB API return the matching item or None
    """

    # IMDb IDs of TMDb items never change, so their lookups can be kept for long.
    IMDB_CACHE_TIME = 30 * 86400
    CHECK_ENDPOINT = '/configuration'
    DEFINITION = ModuleDefinition(
        id='tmdb', label='TMDb', category='discovery', connection_test=True,
        description="The Movie Database: trending titles and metadata lookups.",
        fields=(
            Field('token', 'secret', 'API key', "TMDb API key (v3).", required=True),
            Field('language', 'string', 'Language', "Metadata language, e.g. en-US or hu-HU.",
                  default='en-US', step=True),
            LIMIT,
        ),
        actions=(*consumer_actions('TMDb'), ActionDefinition(
            'lookup_metadata', 'Look up metadata', "Find titles, artwork and provider IDs in TMDb.",
            input=INPUT_DATA, fields=(MUST_MATCH, INCLUDE_EPISODES), role='metadata',
        )),
    )

    def __init__(self, config: dict = None) -> None:
        """Initialize the TMDB consumer."""
        super().__init__(url="https://api.themoviedb.org/3", config=config, required=['token'])
        self.cache_time = 10800
        self.mappings = {
            'title': ['title', 'name'],
            'alttitle': ['original_title', 'original_name'],
            'year': ['release_date', 'first_air_date'],
            'kind': ['media_type'],
            'tmdbid': ['id'],
            'poster': ['poster_path'],
            'imdbid': ['imdb_id'],
        }
        self.transforms = {
            "year": lambda x: str(x)[0:4],
            "poster": lambda x: f"https://image.tmdb.org/t/p/original{x}",
            "imdbid": fix_imdbid,
        }
        self.params = {
            'api_key': self.cfg('token'),
            'language': self.cfg('language', 'en-US'),
        }
        self._force_upd_fields = ['title']

    def get(self, query: Any = None) -> List[dict] | None:
        """Collect weekly trending media from the TMDB API."""
        collected = []
        page = 1
        while len(collected) < self.limit and page <= 20:
            response = self._handler.get(endpoint=f"/trending/{self.kind}/week", params={'page': page})
            results = self._results(response=response, label=f"collecting page {page}")
            if results is None:
                return None
            if not results:
                break
            for item in results:
                media = self.map(item=item)
                if media and (not query or query in media.get('title')):
                    collected.append(self._with_imdbid(media))
                    if len(collected) >= self.limit:
                        break
            page += 1
        log(f"Collected {len(collected)} items from TMDB.")
        return collected

    def search(self, media: dict) -> dict:
        """Search for media in TMDB."""
        if media.get('tmdbid'):
            if match := self.match(results=self._search_w_tmdbid(tmdbid=media['tmdbid']), media=media):
                return self._with_seasons(self._with_imdbid(match))
        elif media.get('imdbid'):
            if match := self.match(results=self._search_w_imdbid(imdbid=media['imdbid']), media=media):
                return self._with_seasons(self._with_imdbid(match))
        for titlekey in ('title', 'alttitle'):
            if titlekey == 'alttitle' and media.get('alttitle') == media.get('title'):
                break
            if match := self.match(results=self._search_w_title(media=media, titlekey=titlekey), media=media):
                return self._with_seasons(self._with_imdbid(match))
        return None

    def lookup_metadata(self, data: list[dict]) -> list[dict]:
        """Look up media metadata without modifying a named input or attaching releases."""
        result = []
        for media in data or []:
            item = deepcopy(media)
            match = self._request_metadata(item) if 'download_requests' in item else self.search(item)
            if match:
                self._update(original=item, updates=match)
                if self.kind == 'tv' and self.cfg('include_episodes', default=False):
                    item['tv_catalog'] = self._episode_catalog(item['tmdbid'])
                result.append(item)
            elif not self.cfg('must_match', default=False):
                result.append(item)
        return result

    def _request_metadata(self, media: dict) -> dict | None:
        """Use verified provider IDs for Jellyfin requests."""
        if tmdb_id := media.get('tmdbid'):
            record = self._details(f"/{self.kind}/{tmdb_id}")
            if str(record.get('id')) != str(tmdb_id):
                raise ValueError("TMDb returned a different media ID.")
            return self._with_imdbid(self.map(record))
        imdbid = fix_imdbid(media.get('imdbid'))
        provider, value = ('imdb_id', f"tt{imdbid:07d}") if imdbid else ('tvdb_id', media.get('tvdbid'))
        if not value:
            return None
        record = self._details(f"/find/{value}", {'external_source': provider})
        results = record.get(f'{self.kind}_results')
        if isinstance(results, list) and len(results) == 1:
            return self._with_imdbid(self.map(results[0]))
        return None

    def _details(self, endpoint: str, params: dict | None = None) -> dict:
        response = self._handler.get(endpoint=endpoint, **({'params': params} if params else {}))
        if not 200 <= response.status < 300 or not isinstance(response.data, dict):
            raise ValueError(f"TMDb details unavailable for {endpoint}.")
        return response.data

    def _episode_catalog(self, tmdb_id) -> dict:
        """Read TV season details with verified numbers and known air dates."""
        summary = self._details(f"/tv/{tmdb_id}")
        seasons = summary.get('seasons')
        if str(summary.get('id')) != str(tmdb_id) or not isinstance(seasons, list):
            raise ValueError("TMDb returned an invalid series identity or season list.")
        numbers = [entry.get('season_number') for entry in seasons if isinstance(entry, dict)]
        valid_numbers = {number for number in numbers if type(number) is int and 0 <= number <= 99}
        catalog = {}
        for number in sorted(valid_numbers):
            entries = [entry for entry in seasons if isinstance(entry, dict) and entry.get('season_number') == number]
            if len(entries) != 1:
                log(f"TMDb series {tmdb_id} has conflicting entries for season {number}.", level='WARNING')
                continue
            season = self._details(f"/tv/{tmdb_id}/season/{number}")
            catalog[number] = self._catalog_season(season, number, entries[0].get('episode_count'))
        return catalog

    @staticmethod
    def _catalog_season(season: dict, number: int, expected) -> dict:
        raw = season.get('episodes')
        if season.get('season_number') != number or not isinstance(raw, list):
            raise ValueError(f"TMDb returned invalid episode details for season {number}.")
        episodes, duplicates = {}, set()
        for entry in raw:
            episode = entry.get('episode_number') if isinstance(entry, dict) else None
            if type(episode) is not int or not 1 <= episode <= 999 or entry.get('season_number') != number:
                log(f"TMDb season {number} has an episode with invalid coordinates.", level='WARNING')
                continue
            if episode in episodes:
                duplicates.add(episode)
                continue
            air_date = entry.get('air_date')
            try:
                air_date = date.fromisoformat(air_date).isoformat()
            except (TypeError, ValueError):
                air_date = None
            episodes[episode] = {'number': episode, 'name': entry.get('name'), 'air_date': air_date,
                                 'tmdbid': entry.get('id')}
        if duplicates:
            log(f"TMDb season {number} repeats episode numbers {sorted(duplicates)}.", level='WARNING')
        cleaned = [episodes[key] for key in sorted(episodes.keys() - duplicates)]
        return {'name': season.get('name'), 'episodes': cleaned,
                'complete': bool(cleaned) and len(cleaned) == len(raw) == expected
                and [entry['number'] for entry in cleaned] == list(range(1, expected + 1))}

    def _with_seasons(self, media: dict) -> dict:
        """Add the aired episode count of each season of a series (``seasons_aired``)."""
        if self.kind != 'tv' or not media.get('tmdbid'):
            return media
        response = self._handler.get(endpoint=f"/tv/{media['tmdbid']}")
        if aired := self.aired_seasons(response.data):
            media['seasons_aired'] = aired
        return media

    @staticmethod
    def aired_seasons(data: Any) -> dict[int, int]:
        """Return {season: aired episodes} from TMDb series details; specials are left out."""
        if not isinstance(data, dict):
            return {}
        last = data.get('last_episode_to_air') or {}
        last_season, last_episode = last.get('season_number'), last.get('episode_number')
        if not isinstance(last_season, int):
            return {}
        aired = {}
        for season in data.get('seasons') or []:
            number = season.get('season_number') if isinstance(season, dict) else None
            if not isinstance(number, int) or not 1 <= number <= last_season:
                continue
            count = last_episode if number == last_season and isinstance(last_episode, int) \
                else season.get('episode_count') or 0
            if count > 0:
                aired[number] = count
        return aired

    @staticmethod
    def _results(response, label: str) -> list | None:
        """Return the result list of a TMDB list response, or None on failure."""
        if not 200 <= response.status < 300:
            log(f"TMDB API error {response.status} while {label}.", level="ERROR")
            return None
        if not isinstance(response.data, dict) or not isinstance(response.data.get('results'), list):
            log(f"Invalid TMDB response while {label}.", level="ERROR")
            return None
        return response.data['results']

    def _search_w_tmdbid(self, tmdbid: str) -> list[dict]:
        """Look up media by its TMDB ID."""
        response = self._handler.get(endpoint=f"/{self.kind}/{tmdbid}")
        if response.data and response.data.get('id'):
            return [media] if (media := self.map(item=response.data)) else []
        return []

    def _search_w_imdbid(self, imdbid: Any) -> list[dict]:
        """Look up media by its IMDb ID."""
        if not (number := fix_imdbid(imdbid)):
            return []
        response = self._handler.get(
            endpoint=f"/find/tt{number:07d}", params={'external_source': 'imdb_id'},
        )
        if not isinstance(response.data, dict):
            return []
        results = []
        for item in response.data.get(f"{self.kind}_results") or []:
            if media := self.map(item=item):
                # the item was found through this IMDb ID
                results.append({**media, 'imdbid': number})
        return results

    def _search_w_title(self, media: dict, titlekey: str) -> list[dict] | None:
        """Search for media by title."""
        if not media.get(titlekey) or len(media.get(titlekey)) < 2:
            return None
        response = self._handler.get(endpoint=f"/search/{self.kind}", params={'query': media.get(titlekey)})
        if response.data and response.data.get('results'):
            return [item for item in map(self.map, response.data['results']) if item]
        return None

    def _with_imdbid(self, media: dict) -> dict:
        """Add the IMDb ID to a selected item when TMDB did not include it."""
        if not media.get('imdbid') and media.get('tmdbid'):
            if imdbid := self._get_imdbid(tmdb_id=media['tmdbid']):
                media['imdbid'] = imdbid
        return media

    def _get_imdbid(self, tmdb_id: Any) -> int | None:
        """Look up the IMDb ID of a TMDB item."""
        response = self._handler.get(
            endpoint=f"/{self.kind}/{tmdb_id}/external_ids", cache_time=self.IMDB_CACHE_TIME,
        )
        if isinstance(response.data, dict) and response.data.get('imdb_id'):
            return fix_imdbid(response.data['imdb_id'])
        return None
