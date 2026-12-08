"""Persistent Jellyfin favorite activations and download reservations."""

from contextlib import contextmanager
from hashlib import sha256
import json
import sqlite3
import time
from uuid import uuid4

from cineflow.core.download import media_identity
from cineflow.runtime import application_root


CLAIM_RECHECK = {'pending': 1800, 'unknown': 1800, 'accepted': 21600}


def stable_key(*parts) -> str:
    return sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def coverage_key(media: dict, kind: str, season: int | None, episode: int) -> str:
    identity = media_identity(media, kind)
    if not identity:
        raise ValueError("A tracked download requires a provider identity.")
    return stable_key(*identity, season, episode)


class DownloadState:
    """Keep request state outside the expiring HTTP cache."""

    def __init__(self, *, preview: bool = False) -> None:
        self.path = application_root() / 'downloads.sqlite3'
        self.preview = preview

    @contextmanager
    def _connect(self, *, write: bool = False):
        if self.preview and write:
            raise ValueError("A flow test cannot write download state.")
        if not write and not self.path.is_file():
            yield None
            return
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        uri = self.path.as_uri() + ('?mode=rwc' if write else '?mode=ro')
        conn = sqlite3.connect(uri, uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS favorites (
                        scope TEXT NOT NULL, item TEXT NOT NULL, activation TEXT NOT NULL UNIQUE,
                        PRIMARY KEY (scope, item)
                    );
                    CREATE TABLE IF NOT EXISTS fulfilled (
                        activation TEXT NOT NULL REFERENCES favorites(activation) ON DELETE CASCADE,
                        coverage TEXT NOT NULL, PRIMARY KEY (activation, coverage)
                    );
                    CREATE TABLE IF NOT EXISTS claims (
                        coverage TEXT PRIMARY KEY, batch TEXT NOT NULL, client TEXT NOT NULL,
                        locator TEXT NOT NULL, state TEXT NOT NULL, changed REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS claims_batch ON claims(batch);
                """)
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def observe(self, snapshots: dict[str, set[str]]) -> dict:
        """Apply complete, visible favorite snapshots and return the active generations."""
        if not snapshots:
            return {}
        with self._connect(write=not self.preview) as conn:
            if conn is None:
                return {}
            active = {}
            for scope, items in snapshots.items():
                known = dict(conn.execute("SELECT item, activation FROM favorites WHERE scope = ?", (scope,)))
                if not self.preview:
                    conn.executemany("DELETE FROM favorites WHERE scope = ? AND item = ?",
                                     ((scope, item) for item in known.keys() - items))
                    for item in items - known.keys():
                        known[item] = uuid4().hex
                        conn.execute("INSERT INTO favorites VALUES (?, ?, ?)", (scope, item, known[item]))
                active.update({(scope, item): known[item] for item in items & known.keys()})
            return active

    def fulfilled(self, activations: set[str]) -> dict[str, set[str]]:
        """Read which coordinates were already seen in a real library for each favorite."""
        if not activations:
            return {}
        with self._connect() as conn:
            if conn is None:
                return {}
            return {activation: {row[0] for row in conn.execute(
                "SELECT coverage FROM fulfilled WHERE activation = ?", (activation,))}
                for activation in activations}

    def record_owned(self, owned: dict[str, set[str]]) -> None:
        """Finish matching intents only after real-library evidence."""
        if not owned or self.preview:
            return
        with self._connect(write=True) as conn:
            for coverage, origins in owned.items():
                conn.executemany("""
                    INSERT OR IGNORE INTO fulfilled (activation, coverage)
                    SELECT activation, ? FROM favorites WHERE activation = ?
                """, ((coverage, activation) for activation in origins))
            conn.executemany("DELETE FROM claims WHERE coverage = ?", ((key,) for key in owned))

    def claims(self, keys) -> list[dict]:
        """Return distinct reservations intersecting the requested coordinates."""
        if not keys:
            return []
        with self._connect() as conn:
            if conn is None:
                return []
            marks = ','.join('?' for _ in keys)
            rows = conn.execute(f"""
                SELECT DISTINCT batch, client, locator, state, changed
                FROM claims WHERE coverage IN ({marks})
            """, tuple(keys))
            return [dict(row) for row in rows]

    def in_flight(self, keys: dict[int, str]) -> set[int]:
        """Suppress recent reservations and let older ones reach client reconciliation."""
        now = time.time()
        with self._connect() as conn:
            if conn is None:
                return set()
            active = set()
            for number, key in keys.items():
                row = conn.execute("SELECT state, changed FROM claims WHERE coverage = ?", (key,)).fetchone()
                if row and now - row['changed'] < CLAIM_RECHECK[row['state']]:
                    active.add(number)
            return active

    def reserve(self, required: dict[str, list], client: str, batch: str, locator: str) -> bool:
        """Reserve all coordinates atomically and verify that each still has an active favorite."""
        if not required:
            return False
        with self._connect(write=True) as conn:
            for coverage, activations in required.items():
                if conn.execute("SELECT 1 FROM claims WHERE coverage = ?", (coverage,)).fetchone():
                    return False
                if not self._still_authorized(conn, coverage, activations):
                    return False
            now = time.time()
            conn.executemany("INSERT INTO claims VALUES (?, ?, ?, ?, 'pending', ?)",
                             ((coverage, batch, client, locator, now) for coverage in required))
            return True

    @staticmethod
    def _still_authorized(conn, coverage: str, activations: list) -> bool:
        return any(conn.execute("""
            SELECT 1 FROM favorites f WHERE f.activation = ?
            AND NOT EXISTS (SELECT 1 FROM fulfilled WHERE activation = f.activation AND coverage = ?)
        """, (activation, coverage)).fetchone() for activation in activations)

    def submitted(self, batch: str, accepted: bool, locator: str) -> None:
        """Record the outcome without risking an immediate retry on an ambiguous response."""
        with self._connect(write=True) as conn:
            conn.execute("UPDATE claims SET state = ?, locator = ?, changed = ? WHERE batch = ?",
                         ('accepted' if accepted else 'unknown', locator, time.time(), batch))

    def reconcile(self, claim: dict, present: bool) -> None:
        """Refresh a confirmed reservation or remove it after confirmed absence."""
        match = (claim['batch'], claim['changed'])
        with self._connect(write=True) as conn:
            if present:
                conn.execute("UPDATE claims SET state = 'accepted', changed = ? WHERE batch = ? AND changed = ?",
                             (time.time(), *match))
            else:
                conn.execute("DELETE FROM claims WHERE batch = ? AND changed = ?", match)
