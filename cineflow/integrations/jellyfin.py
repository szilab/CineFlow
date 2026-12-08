"""Jellyfin API consumer module."""

from typing import List, Any
from urllib.parse import quote
from cineflow.core.logger import log
from cineflow.core.bases.module import MediaServerBase
from cineflow.core.download import compare_provider_ids, episode_intents, media_identity, with_target
from cineflow.core.download_state import DownloadState, coverage_key, stable_key
from cineflow.core.schema import (
    ModuleDefinition, ActionDefinition, Field, LIMIT, MEDIA_SERVER_QUERY, INPUT_BOTH, INPUT_QUERY,
    INCLUDE_SPECIALS, consumer_actions,
)
from cineflow.utils.misc import fix_imdbid, plan_season
WATCHED_PERCENT = Field(
    'watched_percent', 'integer', 'Watched before the next season (%)',
    "Share of the latest season's episodes in the libraries that someone must have watched "
    "before the next season is downloaded.", default=75, minimum=1, maximum=100,
)
SERIES_FAVORITES = Field(
    'series_favorites', 'select', 'Series favorites', default='explicit_only',
    options=('explicit_only', 'next_season'), option_labels=('Explicit seasons and episodes only', 'Next season'),
)
REQUEST_LIBRARIES = Field(
    'parentLibrary', 'string', 'Request libraries', "Choose the CineFlow libraries whose favorites are requests.",
    choices='libraries', multiple=True, required=True,
)
REAL_LIBRARIES = Field(
    'parentLibrary', 'string', 'Real media libraries', "Choose libraries containing downloaded media.",
    choices='libraries', multiple=True, required=True,
)


class Jellyfin(MediaServerBase):
    """
    Jellyfin API consumer module.

    Configuration:
        - url: Jellyfin base URL (e.g., http://localhost:8096)
        - token: Jellyfin API key (required)
        - kind: 'movie' (default) or 'tv' to query series, given by the flow

    Functions:
        - search: Search media for a given title.
    """

    ID_KEY = 'jellyfinid'
    LIBRARY_KEY = 'ParentId'
    ITEM_TYPES = {'movie': 'Movie', 'tv': 'Series'}
    CHECK_ENDPOINT = '/System/Info'
    DEFINITION = ModuleDefinition(
        id='jellyfin', label='Jellyfin', category='media server', connection_test=True,
        description="Jellyfin media server: libraries, favorites and played state.",
        fields=(
            Field('url', 'url', 'URL', "Jellyfin base URL, e.g. http://jellyfin:8096.", required=True),
            Field('token', 'secret', 'API key', "Jellyfin API key.", required=True),
            LIMIT,
            Field('ignore.users', 'list', 'Ignored users', "User names left out of queries.",
                  advanced=True),
        ),
        actions=(*consumer_actions('Jellyfin', query=(
            *MEDIA_SERVER_QUERY,
            Field('isFavorite', 'boolean', 'Favorites only'),
            Field('isPlayed', 'boolean', 'Played'),
            # one dropdown in the GUI: the first user, every user or one user
            Field('allUsers', 'boolean', 'All users', "Query every user.", hidden=True),
            Field('userName', 'string', 'User', "Whose items to query; without a choice the first user.",
                  choices='users', all_key='allUsers'),
        )), ActionDefinition(
            'next_season', 'Next season to download',
            "For TV series: season 1 of a series not in the libraries yet, the missing aired episodes "
            "of the latest season, or the season after it once enough of it is watched by anyone. "
            "Other series are dropped.",
            input=INPUT_BOTH, fields=(WATCHED_PERCENT,), role='next_season',
            query=tuple(spec for spec in MEDIA_SERVER_QUERY if spec.key in ('parentLibrary', 'isInverse')),
        ), ActionDefinition(
            'get_requests', 'Jellyfin download favorites',
            "Collect movie, season and episode favorites from the selected request libraries.",
            input=INPUT_QUERY, retrieval=True, role='favorite_requests',
            query=(REQUEST_LIBRARIES, Field('allUsers', 'boolean', 'All users', hidden=True),
                   Field('userName', 'string', 'Users', "Choose users, or use the first user by default.",
                         choices='users', multiple=True, all_key='allUsers')),
        ), ActionDefinition(
            'plan_download', 'Choose what to download',
            "Resolve favorite requests using aired episodes and the real media libraries.",
            input=INPUT_BOTH, role='plan_download', query=(REAL_LIBRARIES,),
            fields=(SERIES_FAVORITES, WATCHED_PERCENT, INCLUDE_SPECIALS),
        )),
    )

    def __init__(self, config: dict = None) -> None:
        super().__init__(config=config, required=['url', 'token'])
        self.rate_limit = 0
        self.cache_time = 0
        self.mappings = {
            'title': ['Name'],
            'alttitle': ['OriginalTitle'],
            'year': ['ProductionYear', 'PremiereDate'],
            'jellyfinid': ['Id'],
            'tmdbid': ['ProviderIds'],
            'imdbid': ['ProviderIds'],
            'tvdbid': ['ProviderIds'],
        }
        self.transforms = {
            "year": lambda x: str(x)[0:4],
            "tmdbid": lambda x: dict(x).get('Tmdb'),
            "imdbid": fix_imdbid,
            "tvdbid": lambda x: dict(x).get('Tvdb'),
        }
        self.params = {
            "ApiKey": self.cfg("token")
        }
        # users and libraries are loaded on first use, not at construction time
        self._user_list = None
        self._library_list = None

    def _users(self) -> dict:
        """Return the Jellyfin users, loading them on first use."""
        if self._user_list is None:
            self._user_list = self._get_users()
        return self._user_list

    def _libraries(self) -> dict:
        """Return the Jellyfin libraries, loading them on first use."""
        if self._library_list is None:
            self._library_list = self._get_libraries()
        return self._library_list

    def get_requests(self, query: dict | None = None) -> list[dict]:
        """Read favorite snapshots with user, library and exact favorite provenance."""
        libraries = self._scoped_libraries(query)
        users = self._get_users()
        selection = query.get('userName')
        if selection and not query.get('allUsers'):
            names = selection if isinstance(selection, list) else [selection]
            if any(name not in users for name in names):
                raise ValueError("A selected user no longer exists in Jellyfin.")
            selected = {name: users[name] for name in names}
        else:
            selected = users if query.get('allUsers') else dict(list(users.items())[:1])
        scopes = self._visible_scopes(set(libraries), selected)
        user_names = {user: name for name, user in selected.items()}
        snapshots, grouped = {}, {}
        item_types = 'Series,Season,Episode' if self.kind == 'tv' else 'Movie'
        server = stable_key(self._url.rstrip('/'))
        for library, user in scopes:
            scope = stable_key(server, library, user, self.kind)
            rows = self._paged_items('/Items', {
                **self._item_params(library, user, item_types), 'IsFavorite': 'true', 'EnableUserData': 'true',
            })
            if any((row.get('UserData') or {}).get('IsFavorite') is not True for row in rows):
                raise ValueError("Jellyfin returned a non-favorite in the favorites snapshot.")
            snapshots[scope] = {row['Id'] for row in rows}
            for media, origin in self._favorite_items(rows, library, user):
                identity = media_identity(media, self.kind) or ('jellyfin', media['jellyfinid'])
                item = grouped.setdefault(identity, {**media, 'kind': self.kind, 'request_libraries': list(libraries),
                                                     'request_server': server, 'download_requests': []})
                item['download_requests'].append({**origin, 'scope': scope, 'user_name': user_names[user],
                                                  'library_name': libraries[library]})
        journal = DownloadState(preview=self.cfg('_preview', default=False))
        activations = journal.observe(snapshots)
        for item in grouped.values():
            for origin in item['download_requests']:
                scope = origin.pop('scope')
                origin['activation'] = activations.get((scope, origin['item']))
        return list(grouped.values())

    def _favorite_items(self, rows: list, library: str, user: str):
        """Pair direct favorite records with their parent media in the same library."""
        top = self.ITEM_TYPES[self.kind]
        parents = {row['Id']: row for row in rows if row.get('Type') == top}
        unresolved = sorted({row['SeriesId'] for row in rows if row.get('Type') in ('Season', 'Episode')
                             and isinstance(row.get('SeriesId'), str)} - parents.keys())
        for index in range(0, len(unresolved), 100):
            found = self._paged_items('/Items', {
                **self._item_params(library, user, top), 'Ids': ','.join(unresolved[index:index + 100]),
            })
            parents.update({row['Id']: row for row in found if row.get('Type') == top})
        for row in rows:
            kind = row.get('Type')
            if kind not in (top, 'Season', 'Episode'):
                raise ValueError("Jellyfin returned an unexpected item type in the favorites snapshot.")
            parent = parents.get(row['Id'] if kind == top else row.get('SeriesId'))
            if not parent or not (media := self.map(parent)):
                log(f"Jellyfin favorite {row['Id']} has no verified parent in the request library.", level='WARNING')
                continue
            origin = {'type': kind, 'user': user, 'item': row['Id'], 'library': library}
            if kind in ('Season', 'Episode'):
                season = row.get('IndexNumber' if kind == 'Season' else 'ParentIndexNumber')
                number = row.get('IndexNumber') if kind == 'Episode' else None
                if type(season) is not int or not 0 <= season <= 99 or (
                    kind == 'Episode' and (type(number) is not int or not 1 <= number <= 999
                                           or row.get('IndexNumberEnd', number) not in (None, number))
                ):
                    log(f"Jellyfin favorite {row['Id']} has ambiguous episode coordinates.", level='WARNING')
                    yield media, {**origin, 'invalid_coordinates': True}
                    continue
                provider_ids = row.get('ProviderIds') or {}
                origin.update(season=season, episode=number, tmdbid=provider_ids.get('Tmdb'))
            yield media, origin

    def plan_download(self, data: list[dict], query: dict | None = None) -> list[dict]:
        """Resolve scoped requests against complete aired and owned episode data."""
        if not data:
            return []
        libraries = self._scoped_libraries(query)
        server = stable_key(self._url.rstrip('/'))
        for item in data:
            if 'download_requests' not in item:
                raise ValueError("Choose what to download needs Jellyfin favorite requests.")
            if item.get('request_server') == server and libraries.keys() & set(item['request_libraries']):
                raise ValueError("Request libraries and real media libraries overlap.")
        scopes = self._visible_scopes(set(libraries), self._get_users(), require_all=True)
        top = self.ITEM_TYPES[self.kind]
        real_media = [(raw, user) for library, user in scopes for raw in self._paged_items(
            '/Items', self._item_params(library, user, top)) if raw.get('Type') == top and self._is_playable(raw)]
        mapped = [(raw, self.map(raw), user) for raw, user in real_media]
        journal = DownloadState(preview=self.cfg('_preview', default=False))
        plans = []
        for item in data:
            if not media_identity(item, self.kind):
                plans.append({**item, 'request_status': 'unverified provider identity'})
                continue
            candidates = [(raw, user, compare_provider_ids(item, media)) for raw, media, user in mapped]
            if any(relation == 'conflict' for _, _, relation in candidates):
                plans.append({**item, 'request_status': 'conflicting provider IDs in the real library'})
                continue
            matching = [(raw, user) for raw, user, relation in candidates if relation == 'match']
            plans.extend(self._plan_item(item, matching, journal))
        return plans

    def _plan_item(self, item: dict, matches: list, journal: DownloadState) -> list[dict]:
        if self.kind == 'movie':
            wanted = {None: {0: {origin.get('activation') for origin in item['download_requests']}}}
            have, full_seasons = ({(None, 0)} if matches else set()), set()
        else:
            if 'tv_catalog' not in item:
                return [{**item, 'request_status': 'verified aired episode data is unavailable'}]
            have, watched = self._real_episode_state(matches)
            wanted, full_seasons = episode_intents(
                item, have, watched, self.cfg('series_favorites', SERIES_FAVORITES.default),
                self.cfg('watched_percent', WATCHED_PERCENT.default),
                specials=self.cfg('include_specials', default=False),
            )
        plans = [self._plan_scope(item, season, numbers, have, season in full_seasons, journal)
                 for season, numbers in wanted.items()]
        return plans or [{**item, 'request_status': 'no aired episodes authorized by these favorites'}]

    def _plan_scope(self, item: dict, season: int | None, requests: dict, have: set,
                    full_season: bool, journal: DownloadState) -> dict:
        keys = {number: coverage_key(item, self.kind, season, number) for number in requests}
        present = {number for number in keys if (season, number) in have}
        journal.record_owned({keys[number]: requests[number] - {None} for number in present})
        fulfilled = journal.fulfilled(set().union(*requests.values()) - {None})
        inflight = journal.in_flight(keys)
        outstanding = {
            number: sorted(activation for activation in origins if activation is not None
                           and keys[number] not in fulfilled.get(activation, set()))
            for number, origins in requests.items()
            if number not in present and number not in inflight
            and any(keys[number] not in fulfilled.get(origin, set()) for origin in origins)
        }
        if not outstanding:
            return {**item, 'request_status': 'already owned, fulfilled or in flight',
                    'request_season': season, 'in_flight_episodes': sorted(inflight)}
        record = item.get('tv_catalog', {}).get(season) or item.get('tv_catalog', {}).get(str(season))
        pack = bool(full_season and record and record['complete'] and
                    set(outstanding) == {entry['number'] for entry in record['episodes']})
        plan = with_target(item, self.kind, season, list(outstanding) if season is not None else None,
                           exact=True, pack=pack)
        plan.update(authorized_by=outstanding, request_status='ready for release lookup')
        return plan

    def _real_episode_state(self, matches: list) -> tuple[set, set]:
        have, watched = set(), set()
        for record, user in matches:
            endpoint = f"/Shows/{quote(record['Id'], safe='')}/Episodes"
            episodes = self._paged_items(endpoint, {'UserId': user, 'EnableUserData': 'true', 'Fields': 'Path'})
            for episode in episodes:
                if episode.get('Type') != 'Episode' or not self._is_playable(episode):
                    continue
                coordinates = self._episode_coordinates(episode)
                if not coordinates:
                    raise ValueError("A playable Jellyfin episode has unverified season or episode numbering.")
                have.update(coordinates)
                if (episode.get('UserData') or {}).get('Played'):
                    watched.update(coordinates)
        return have, watched

    @staticmethod
    def _episode_coordinates(episode: dict) -> set:
        season, start = episode.get('ParentIndexNumber'), episode.get('IndexNumber')
        end = episode.get('IndexNumberEnd') or start
        if type(season) is int and 0 <= season <= 99 and type(start) is int and type(end) is int:
            if 1 <= start <= end <= 999:
                return {(season, number) for number in range(start, end + 1)}
        return set()

    @staticmethod
    def _is_playable(item: dict) -> bool:
        return (item.get('LocationType') != 'Virtual' and item.get('IsPlaceHolder') is not True
                and not str(item.get('Path') or '').lower().endswith('.disc'))

    def _scoped_libraries(self, query: dict | None) -> dict[str, str]:
        selected = query.get('parentLibrary') if isinstance(query, dict) else None
        names = selected if isinstance(selected, list) else [selected] if selected else []
        if not names or not all(isinstance(name, str) for name in names):
            raise ValueError("Select the Jellyfin libraries explicitly.")
        libraries = self._get_libraries()
        if any(not libraries.get(name) for name in names):
            raise ValueError("A selected Jellyfin library no longer exists.")
        return {libraries[name]: name for name in names}

    def _visible_scopes(self, libraries: set, users: dict, *, require_all: bool = False) -> list:
        scopes = []
        for user in dict.fromkeys(users.values()):
            data = self._checked_get('/UserViews', {'UserId': user, 'IncludeHidden': 'true'})
            visible = {row['Id'] for row in self._checked_items(data)}
            scopes.extend((library, user) for library in sorted(libraries & visible))
        if not scopes or (require_all and libraries - {library for library, _ in scopes}):
            raise ValueError("The selected users cannot see the required Jellyfin libraries.")
        return scopes

    @staticmethod
    def _item_params(library: str, user: str, item_types: str) -> dict:
        return {'ParentId': library, 'UserId': user, 'IncludeItemTypes': item_types, 'Recursive': 'true',
                'Fields': 'ProviderIds,OriginalTitle,Path', 'EnableImages': 'false'}

    def _paged_items(self, endpoint: str, params: dict) -> list:
        rows, seen, expected = [], set(), None
        while expected is None or len(rows) < expected:
            offset = len(rows)
            data = self._checked_get(endpoint, {
                **params, 'StartIndex': offset, 'Limit': 200, 'EnableTotalRecordCount': 'true',
            })
            page = self._checked_items(data)
            total = data.get('TotalRecordCount')
            ids = {row['Id'] for row in page}
            if type(total) is not int or total < offset + len(page) or (expected is not None and total != expected) \
                    or (not page and offset < total) or len(ids) != len(page) or ids & seen:
                raise ValueError(f"Jellyfin returned an incomplete or changing item list from {endpoint}.")
            expected = total
            rows.extend(page)
            seen.update(ids)
        return rows

    def _checked_get(self, endpoint: str, params: dict) -> dict:
        response = self._handler.get(endpoint=endpoint, params=params)
        if not 200 <= response.status < 300 or not isinstance(response.data, dict):
            raise ValueError(f"Jellyfin request to {endpoint} failed with HTTP {response.status}.")
        return response.data

    @staticmethod
    def _checked_items(data: dict) -> list:
        rows = data.get('Items')
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get('Id'), str)
                                             or not row['Id'] for row in rows):
            raise ValueError("Jellyfin returned an invalid item list.")
        return rows

    def next_season(self, data: List[dict], query: Any = None) -> List[dict]:
        """Keep the TV series with a season to download and set that ``season`` on them.

        When only some aired episodes of that season are missing, they are
        listed in ``wanted_episodes``; otherwise the whole season is wanted.

        The series are looked up in the queried libraries (e.g. every library
        except the CineFlow ones); an episode counts as watched when any user
        watched it. Failures stop the step instead of choosing a season blindly.
        """
        if not data:
            return []
        if self._kind != 'tv':
            log("'Next season' only works on TV series; the items are passed on unchanged.", level='WARNING')
            return data
        query = {**(query if isinstance(query, dict) else {}), 'allUsers': True}
        series = self._collect(query=query)
        if series is None:
            raise ValueError("Failed to query the Jellyfin series, no season is chosen.")
        users = list(self._users().values())
        if not users:
            raise ValueError("No Jellyfin users to read the watched state from.")
        percent = self.cfg('watched_percent', default=WATCHED_PERCENT.default)
        chosen = []
        for media in data:
            found = self.match(results=series, media=media)
            have, watched = self._episode_state(found['jellyfinid'], users) if found else (set(), set())
            plan = plan_season(have, watched, media.get('seasons_aired'), percent)
            if plan is None:
                log(f"No season of '{media.get('title')}' to download now.")
                continue
            season, missing = plan
            item = with_target(media, 'tv', season, missing)
            if missing:
                log(f"Season {season} of '{media.get('title')}' misses episodes {missing}.")
            else:
                log(f"Season {season} of '{media.get('title')}' is next.")
            chosen.append(item)
        return chosen

    def _episode_state(self, series_id: str, users: List[str]) -> tuple[set, set]:
        """Return the (season, episode) pairs of a series in the library and those watched by anyone."""
        have, watched = set(), set()
        answered = 0
        for user in users:
            response = self._handler.get(
                endpoint=f"/Shows/{series_id}/Episodes", params={'UserId': user, 'Fields': 'UserData'},
            )
            if response.status == 404:
                # a user without access to the series' library cannot see it; the others still count
                log(f"Jellyfin series {series_id} is not visible to user {user}, skipped.", level='INFO')
                continue
            if response.status == 0 or response.status >= 400 or not isinstance(response.data, dict):
                raise ValueError(f"Failed to query the episodes of Jellyfin series {series_id}: HTTP {response.status}")
            answered += 1
            for episode in response.data.get('Items') or []:
                season, number = episode.get('ParentIndexNumber'), episode.get('IndexNumber')
                # specials and "missing" (virtual) episodes are not in the library
                if not isinstance(season, int) or not isinstance(number, int) or season < 1 \
                        or not self._is_playable(episode):
                    continue
                have.add((season, number))
                if (episode.get('UserData') or {}).get('Played'):
                    watched.add((season, number))
        if users and not answered:
            raise ValueError(f"Failed to query the episodes of Jellyfin series {series_id}: HTTP 404 for every user")
        return have, watched

    def field_choices(self, source: str) -> list[str] | None:
        """Return the user names besides the library names."""
        if source == 'users':
            return sorted(self._users())
        return super().field_choices(source)

    def _parse_query(self, query: Any) -> dict:
        if isinstance(query, dict) and query.get("isInverse") and query.get("perUser"):
            raise ValueError("Cannot set both 'isInverse' and 'perUser' in one query.")
        return super()._parse_query(query)

    def _inverse_query(self, query: dict) -> dict:
        """Compare against the full library of the same users."""
        return {key: query[key] for key in ("allUsers", "userName") if query.get(key)}

    def _query_user_ids(self, query: dict) -> List[dict]:
        users = self._users()
        if not query or not isinstance(query, dict):
            return [next(iter(users.values()))] if users else [None]
        if query.get("allUsers"):
            del query["allUsers"]
            user_ids = list(users.values())
            if not user_ids:
                raise ValueError("No users found in Jellyfin, skip the rest.")
            return user_ids
        if query.get("userName"):
            if query.get("userName") not in users:
                raise ValueError(f"User '{query['userName']}' not found in Jellyfin.")
            user_name = query["userName"]
            del query["userName"]
            return [users.get(user_name)]
        return [next(iter(users.values()))] if users else [None]

    def _get_items(self, query: dict = None) -> List[dict] | None:
        results = []
        for u in self._query_user_ids(query=query):
            params = {
                "fields": "OriginalTitle,ParentId,ProviderIds",
                "Recursive": "true",
                **(query if isinstance(query, dict) else {}),
            }
            if self._kind:
                params["includeItemTypes"] = self.ITEM_TYPES[self._kind]
            params = {k: v for k, v in params.items() if v is not None and v != ""}
            response = self._handler.get(
                endpoint=f"/Users/{u}/Items" if u else "/Items",
                params=params,
            )
            if response.status == 0 or response.status >= 400:
                log(f"Jellyfin API error {response.status} for query: {params}", level="ERROR")
                return None
            if not response.data or not response.data.get('Items'):
                continue
            results.extend(response.data.get('Items'))
        return [self.map(item=item) for item in results]

    def _inverse_items(
        self, query_items: List[dict], query: dict = None
    ) -> List[dict] | None:
        all_items = self._get_items(query=query or {})
        if all_items is None:
            log("Failed to query the Jellyfin library for inverse calculation.", level="ERROR")
            return None
        query_ids = {
            str(item['jellyfinid']) for item in query_items if item.get('jellyfinid')
        }
        return [
            item for item in all_items
            if item.get('jellyfinid') and str(item['jellyfinid']) not in query_ids
        ]

    def _get_users(self):
        response = self._handler.get(
            endpoint="/Users",
        )
        if response.status == 0 or response.status >= 400:
            raise ValueError(f"Failed to query Jellyfin users: HTTP {response.status}")
        if not response.data or len(response.data) == 0:
            raise ValueError("No users found in Jellyfin")
        user_list = {}
        for user in response.data:
            if user.get("Name") in self.cfg('ignore.users', []):
                log(f"Ignoring user '{user.get('Name')}'.")
                continue
            user_list.update({
                user.get("Name"): user.get("Id"),
            })
        return user_list

    def _get_libraries(self) -> List[dict]:
        response = self._handler.get(
            endpoint="/Library/VirtualFolders",
        )
        if response.status == 0 or response.status >= 400:
            raise ValueError(f"Failed to query Jellyfin libraries: HTTP {response.status}")
        if not response.data or len(response.data) == 0:
            raise ValueError("No libraries found in Jellyfin")
        library_list = {}
        for library in response.data:
            library_list.update({
                library["Name"]: library["ItemId"],
            })
        return library_list
