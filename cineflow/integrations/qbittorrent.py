"""qBittorrent WebAPI consumer module."""

from http.cookies import SimpleCookie
from urllib.parse import urlsplit, urlunsplit
from typing import Any, Dict, List
from cineflow.core.bases.module import TorrentClientBase
from cineflow.core.schema import (
    ModuleDefinition, ActionDefinition, Field, LIMIT, INPUT_QUERY, RENAME_FOLDERS,
    ADD_TORRENTS, DELETE_TORRENTS, MOVE_TORRENTS, TORRENT_QUERY,
    consumer_actions,
)
from cineflow.core.logger import log
from cineflow.utils.misc import release_parsers
from cineflow.utils.torrent import link_hash, magnet_hash


class QBittorrent(TorrentClientBase):
    """
    qBittorrent WebAPI consumer module.

    Configuration:
        - url: qBittorrent base URL (e.g., http://localhost:8080)
        - username: qBittorrent username (optional)
        - password: qBittorrent password (optional)
        - directory: download directory mapped to savepath (optional)
        - category: qBittorrent category (optional)
        - tags: qBittorrent tags (optional)
    """

    FORM_HEADERS = {'Content-Type': 'application/x-www-form-urlencoded'}
    DEFINITION = ModuleDefinition(
        id='qbittorrent', label='qBittorrent', category='download client', connection_test=True,
        description="qBittorrent BitTorrent client (WebAPI).",
        fields=(
            Field('url', 'url', 'URL', "qBittorrent WebUI URL, e.g. http://qbittorrent:8080.",
                  required=True),
            Field('username', 'string', 'Username'),
            Field('password', 'secret', 'Password'),
            Field('directory', 'string', 'Download directory',
                  "Download directory on the client's machine.", step=True),
            Field('category', 'string', 'Category', step=True, advanced=True),
            Field('tags', 'string', 'Tags', "Comma-separated tags.", step=True, advanced=True),
            LIMIT,
        ),
        actions=(
            ActionDefinition('get', 'Get torrents', "List the torrents of the client.",
                             input=INPUT_QUERY, query=TORRENT_QUERY, retrieval=True),
            ADD_TORRENTS,
            RENAME_FOLDERS,
            MOVE_TORRENTS,
            DELETE_TORRENTS,
            *consumer_actions('qBittorrent', query=TORRENT_QUERY)[1:4],
        ),
    )

    def __init__(self, config: dict = None) -> None:
        super().__init__(config=config)
        self.cache_time = 0
        self._handler.ok_statuses = {200, 201, 202, 204, 403, 409}
        self._handler.headers = {'Accept': 'application/json'}
        self._sid = None
        self._auth_cookies = {}
        self._headers = {'Referer': self._referer(), 'Origin': self._origin()}
        release_mappings, release_transforms = release_parsers(kind=self._kind, source='name', folder_names=True)
        self._data_mappings = {
            **release_mappings,
            'status': ['state'],
            'percent_done': ['progress'],
            'torrent_hash': ['hash'],
            'added': ['added_on'],
        }
        self._data_transforms = release_transforms
        # login happens on the first API request, not at construction time

    def get(self, query: Any = None) -> List[Dict] | None:
        """Get torrents from the qBittorrent API."""
        response = self._api_request('GET', 'api/v2/torrents/info')
        if response is None:
            log("Failed to retrieve torrents from qBittorrent API.", level='ERROR')
            return None
        if not isinstance(response, list):
            log(f"Invalid response from qBittorrent API: {response}", level='WARNING')
            return None
        if not response:
            log("No torrents found in qBittorrent.", level='WARNING')
            return []
        return self._map_torrents(items=response, query=query)[:self._limit]

    def _add_torrent(self, media: dict, params: dict) -> None:
        response = self._api_request('POST', 'api/v2/torrents/add', data=params, form=True)
        self._handle_response(media=media, response=response)

    def _claim_locator(self, params: dict, batch: str) -> str:
        if torrent_hash := magnet_hash(params['urls']):
            return torrent_hash
        tag = f"cineflow-{batch}"
        params['tags'] = ','.join(filter(None, (params.get('tags'), tag)))
        return f"tag:{tag}"

    def _claim_present(self, locator: str) -> bool | None:
        by_tag = locator.startswith('tag:')
        query = f"tag={locator[4:]}" if by_tag else f"hashes={locator}"
        result = self._api_request('GET', f'api/v2/torrents/info?{query}')
        if not isinstance(result, list) or any(not isinstance(torrent, dict) for torrent in result):
            return None
        if not result:
            return False
        if by_tag:
            tags = {tag.strip() for row in result for tag in str(row.get('tags', '')).split(',')}
            return True if locator[4:] in tags else None
        return True if any(str(row.get('hash')).lower() == locator.lower() for row in result) else None

    def check_connection(self) -> dict:
        """Test the WebAPI login and a version request."""
        version = self._api_request('GET', 'api/v2/app/version')
        if version is None:
            return {'ok': False, 'message': 'qBittorrent WebAPI request failed.'}
        return {'ok': True, 'message': f'Connected to qBittorrent {version}.'}

    def _prepare_params(self, media: dict) -> dict | None:
        """Prepare qBittorrent torrent-add form parameters."""
        link = media.get('link')
        if not link:
            log(f"Item '{media.get('title')}' is missing torrent link.", level='WARNING')
            media['qbittorrent_status'] = 'invalid_link'
            return None
        if not link.startswith(('magnet:', 'http://', 'https://')):
            log(f"Unsupported torrent link: {link}", level='ERROR')
            media['qbittorrent_status'] = 'invalid_link'
            return None

        params = {'urls': link}
        if directory := self._download_directory(media):
            params['savepath'] = directory
        if self.cfg('category'):
            params['category'] = self.cfg('category')
        if self.cfg('tags'):
            params['tags'] = self.cfg('tags')
        return params

    def _handle_response(self, media: dict, response: Any) -> None:
        """Handle the response from a qBittorrent add request."""
        if response is None:
            log(f"Failed to add torrent '{media.get('title')}' to qBittorrent.", level='ERROR')
            media['qbittorrent_status'] = 'error'
        elif str(response).lower() == 'ok.':
            log(f"Torrent '{media.get('title')}' added successfully to qBittorrent.", level='MSG')
            media['qbittorrent_status'] = 'added'
        elif str(response).lower() == 'fails.':
            log(f"Failed to add torrent '{media.get('title')}' to qBittorrent.", level='ERROR')
            media['qbittorrent_status'] = 'error'
        elif isinstance(response, dict) and response.get('success_count', 0) > 0:
            log(
                f"Torrent '{media.get('title')}' added successfully to qBittorrent.",
                level='MSG'
            )
            media['qbittorrent_status'] = 'added'
        elif isinstance(response, dict) and response.get('pending_count', 0) > 0:
            log(f"Torrent '{media.get('title')}' accepted by qBittorrent.", level='MSG')
            media['qbittorrent_status'] = 'added'
        elif isinstance(response, dict) and response.get('failure_count', 0) > 0:
            log(
                f"Failed to add torrent '{media.get('title')}' to qBittorrent: {response}",
                level='ERROR'
            )
            media['qbittorrent_status'] = 'error'
        else:
            log(
                f"Unexpected qBittorrent add response for '{media.get('title')}': {response}",
                level='ERROR'
            )
            media['qbittorrent_status'] = 'error'

    def _torrent_hash(self, media: dict) -> str | None:
        """Return the info hash of the item's torrent, read from its link when unknown."""
        if not media.get('torrent_hash') and (torrent_hash := link_hash(media.get('link'))):
            media['torrent_hash'] = torrent_hash
        return media.get('torrent_hash')

    def _torrent_state(self, torrent_hash: str) -> dict | None:
        """Return the hash, save path and file names of a torrent."""
        info = self._api_request('GET', f'api/v2/torrents/info?hashes={torrent_hash}')
        if not isinstance(info, list) or not info or not isinstance(info[0], dict):
            return None
        files = self._api_request('GET', f'api/v2/torrents/files?hash={torrent_hash}')
        if not isinstance(files, list):
            return None
        return {
            'id': torrent_hash,
            'directory': info[0].get('save_path') or '',
            'files': [item.get('name') for item in files if isinstance(item, dict)],
        }

    def _torrent_locations(self) -> list[tuple[str, str]] | None:
        """Return the save path and content path of every torrent."""
        info = self._api_request('GET', 'api/v2/torrents/info')
        if not isinstance(info, list):
            return None
        return [(item.get('save_path') or '', item.get('content_path') or '')
                for item in info if isinstance(item, dict)]

    def _rename_root(self, state: dict, root: str, target: str) -> bool:
        """Rename the root folder on the disk; the torrent name stays."""
        response = self._api_response(
            'POST', 'api/v2/torrents/renameFolder',
            data={'hash': state['id'], 'oldPath': root, 'newPath': target}, form=True,
        )
        return response is not None and response.status == 200

    def _remove_torrent(self, state: dict, delete_files: bool) -> bool:
        """Remove the torrent, with its data when ``delete_files``."""
        response = self._api_response(
            'POST', 'api/v2/torrents/delete',
            data={'hashes': state['id'], 'deleteFiles': 'true' if delete_files else 'false'}, form=True,
        )
        return response is not None and response.status == 200

    def _move_content(self, state: dict, location: str) -> bool:
        """Move the torrent data into ``location``."""
        response = self._api_response(
            'POST', 'api/v2/torrents/setLocation', data={'hashes': state['id'], 'location': location}, form=True,
        )
        return response is not None and response.status == 200

    def _api_request(
        self, method: str, endpoint: str, data: dict = None, form: bool = False
    ) -> Any | None:
        """Make an authenticated qBittorrent WebAPI request; return the response data."""
        response = self._api_response(method=method, endpoint=endpoint, data=data, form=form)
        return None if response is None else response.data

    def _api_response(self, method: str, endpoint: str, data: dict = None, form: bool = False):
        """Make an authenticated qBittorrent WebAPI request with one 403 re-login retry."""
        if self.cfg('username', default=None) and not self._sid:
            try:
                self._login()
            except ValueError as exc:
                log(str(exc), level='ERROR')
                return None
        for attempt in range(2):
            response = self._send_request(method=method, endpoint=endpoint, data=data, form=form)
            if response.status != 403:
                break
            if attempt == 0 and self.cfg('username', default=None):
                log("qBittorrent session expired; attempting one re-login.", level='WARNING')
                try:
                    self._login()
                except ValueError as exc:
                    log(str(exc), level='ERROR')
                    return None
                continue
            log(f"qBittorrent request forbidden for '{endpoint}'.", level='ERROR')
            return None
        if response.status == 0:
            return None
        return response

    def _send_request(self, method: str, endpoint: str, data: dict = None, form: bool = False):
        """Dispatch a request through RequestHandler."""
        kwargs = {'cookies': self._cookies(), 'headers': self._headers}
        if form:
            kwargs['files'] = self._multipart_fields(data=data or {})
            data = {}
        if method == 'GET':
            return self._handler.get(endpoint=endpoint, **kwargs)
        if method == 'POST':
            return self._handler.post(endpoint=endpoint, data=data or {}, **kwargs)
        raise ValueError(f"Unsupported qBittorrent request method: {method}")

    def _login(self) -> None:
        """Authenticate with qBittorrent and store the session cookie."""
        response = self._handler.post(
            endpoint='api/v2/auth/login',
            data={
                'username': self.cfg('username'),
                'password': self.cfg('password', default=''),
            },
            headers={**self._headers, **self.FORM_HEADERS},
        )
        login_data = response.data
        if response.status == 204 and login_data is None:
            login_data = 'Ok.'
        if (
            response.status not in {200, 204}
            or login_data != 'Ok.'
        ):
            raise ValueError(f"Failed to authenticate with qBittorrent: {response.status}")
        auth_cookies = self._response_cookies(response=response)
        session_cookie = self._session_cookie(cookies=auth_cookies)
        if not session_cookie:
            raise ValueError(f"Failed to authenticate with qBittorrent: {response.status}")
        self._sid = session_cookie
        self._auth_cookies = auth_cookies
        log("qBittorrent session cookie retrieved.")

    def _cookies(self) -> dict:
        """Return the current qBittorrent session cookies."""
        return self._auth_cookies.copy()

    def _referer(self) -> str:
        """Return a same-origin Referer value for qBittorrent WebAPI requests."""
        parsed = urlsplit(self._url)
        if not parsed.scheme or not parsed.netloc:
            return self._url.rstrip('/') + '/'
        path = parsed.path.rstrip('/') + '/' if parsed.path else '/'
        return urlunsplit((parsed.scheme, parsed.netloc, path, '', ''))

    def _origin(self) -> str:
        """Return a same-origin Origin value for qBittorrent WebAPI requests."""
        parsed = urlsplit(self._url)
        if not parsed.scheme or not parsed.netloc:
            return self._url.rstrip('/')
        return urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))

    def _multipart_fields(self, data: dict) -> dict:
        """Return multipart form fields for qBittorrent torrent-add requests."""
        return {key: (None, str(value)) for key, value in data.items() if value is not None}

    def _response_cookies(self, response) -> dict:
        """Return response cookies from requests or raw Set-Cookie headers."""
        cookies = dict(response.cookies or {})
        cookie_header = response.headers.get('Set-Cookie') if response.headers else None
        if not cookie_header:
            return cookies
        cookie = SimpleCookie()
        cookie.load(cookie_header)
        for key, morsel in cookie.items():
            cookies[key] = morsel.value
        return cookies

    def _session_cookie(self, cookies: dict) -> str | None:
        """Return a qBittorrent session cookie value from known SID cookie names."""
        for key, value in cookies.items():
            if key == 'SID' or key.startswith('QBT_SID'):
                return value
        return None
