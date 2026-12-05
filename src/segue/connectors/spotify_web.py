"""Spotify through the web player's own API, signed in with your ``sp_dc`` cookie.

No developer app and no Premium: Segue talks to Spotify the way open.spotify.com does.
This is unofficial and against Spotify's developer terms, and it can break when Spotify
changes its web player; see docs/spotify.md.

How it works (following SongMirror, MIT, which has verified these calls against Spotify):

- **Login token.** ``open.spotify.com/api/token`` exchanges the ``sp_dc`` cookie for a
  short-lived token. It wants a one-time code (TOTP) made from a secret that ships in the
  web player and rotates; the scheme and seed secrets come from SpotifyScraper (MIT). When
  Spotify retires them, Segue reads the current ones from the web player itself.
- **Reads and most changes** use the web player's GraphQL API ("pathfinder"), which takes
  persisted-query hashes that also rotate; Segue re-reads those from the web player when
  Spotify says one is unknown.
- **Creating and renaming** playlists use the web player's playlist service (spclient).

Every playlist entry has its own ``uid``, so entries are removed and moved exactly.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import struct
import time
import urllib.parse
from collections.abc import Callable

from ..model import Playlist, PlaylistEntry, ServiceRef, Track
from .common import SecretFile, Transport, urllib_transport
from .entries import EntryService

SERVICE = "spotify"
LIKED_ID = "@liked"
LIKED_NAME = "Spotify Liked Songs"
WEB = "https://open.spotify.com"
PATHFINDER = "https://api-partner.spotify.com/pathfinder/v2/query"
SPCLIENT = "https://spclient.wg.spotify.com"
APP_VERSION = "1.2.95.312.gda5d7e47"  # sent as spotify-app-version; a slightly old one still works
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) " \
             "Chrome/141.0.0.0 Safari/537.36"
PAUSE = 0.3

# (version, secret), newest first. From SpotifyScraper's auth/totp.py; refreshed from the
# web player when Spotify answers "totpVerExpired".
TOTP_SECRETS: tuple[tuple[int, str], ...] = (
    (61, ',7/*F("rLJ2oxaKL^f+E1xvP@N'),
    (60, 'OmE{ZA.J^":0FG\\\\Uz?[@WW'),
    (59, "{iOFn;4}<1PFYKPV?5{%u14]M>/V0hDH"),
)

# Persisted-query hashes per GraphQL document (from SongMirror; refreshed when stale).
# Operations that share a document share a hash.
HASHES = {
    "playlist_mut": "47b2a1234b17748d332dd0431534f22450e9ecbb3d5ddcdacbd83368636a0990",
    "playlist_read": "a65e12194ed5fc443a1cdebed5fabe33ca5b07b987185d63c72483867ad13cb4",
    "profile": "b197b5adb4b761690f76ad9d9fb278c14c14e7331f357c04a56e7001af7106e0",
    "library": "390c78e5b951029bad359785e69b07b536a509c581cbcd0aded5e5067f187455",
    "library_tracks": "087278b20b743578a6262c2b0b4bcd20d879c503cc359a2285baf083ef944240",
    "library_mut": "1ad0d40b3c09660d818b9e770eb1e84745dfbe941df159a64f8772b6fa2bfc3a",
}
OPERATIONS = {
    "addToPlaylist": "playlist_mut", "removeFromPlaylist": "playlist_mut", "moveItemsInPlaylist": "playlist_mut",
    "fetchPlaylistContents": "playlist_read", "fetchPlaylist": "playlist_read",
    "profileAttributes": "profile", "libraryV3": "library", "fetchLibraryTracks": "library_tracks",
    "addToLibrary": "library_mut", "removeFromLibrary": "library_mut",
}
MUTATIONS = {"playlist_mut", "library_mut"}
BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


class SpotifyWebError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Spotify said {status}: {message}")
        self.status = status
        self.message = message


# The login cookie

def parse_cookie(raw: str) -> str:
    """The ``sp_dc`` value from what the user pasted: the bare value, ``sp_dc=…``, a Cookie
    header, or a copied request ("Copy as cURL")."""
    raw = (raw or "").strip()
    if m := re.search(r"sp_dc=([A-Za-z0-9_\-]+)", raw):
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_\-]{40,}", raw):
        return raw
    raise ValueError("couldn't find the sp_dc cookie in what you pasted (see docs/spotify.md)")


# One-time codes for the token exchange

def totp_key(secret: str) -> bytes:
    """The HMAC key the web player derives from a secret: XOR each character with index % 33 + 9."""
    return "".join(str(ord(ch) ^ (i % 33 + 9)) for i, ch in enumerate(secret)).encode()


def totp(secret: str, seconds: float) -> str:
    counter = int(seconds) // 30
    digest = hmac.new(totp_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % 1_000_000).zfill(6)


# The client

class SpotifyWebClient:
    def __init__(self, session: SecretFile | dict, transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self._file = session if isinstance(session, SecretFile) else None
        self.session = (session.load() if isinstance(session, SecretFile) else dict(session)) or {}
        if not self.session.get("sp_dc"):
            raise SpotifyWebError(401, "not connected; run: segue spotify connect")
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self._token: tuple[str, float] | None = None

    # HTTP

    def _http(self, method: str, url: str, headers: dict | None = None, body=None) -> tuple[int, dict, bytes]:
        headers = {"User-Agent": USER_AGENT, **(headers or {})}
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        for attempt in range(4):
            status, response_headers, raw = self.transport(method, url, headers, data)
            if status == 429 or (status >= 500 and method == "GET"):
                if attempt < 3:
                    self.sleep(min(float(response_headers.get("retry-after") or 2 ** attempt), 30))
                    continue
            return status, response_headers, raw
        return status, response_headers, raw

    def _json(self, raw: bytes):
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return {}

    def _remember(self, **values) -> None:
        self.session.update(values)
        if self._file:
            self._file.save(self.session)

    # The login token

    def token(self) -> str:
        if self._token and self._token[1] - 60 > self.clock():
            return self._token[0]
        cookie = {"Cookie": f"sp_dc={self.session['sp_dc']}"}
        status, _, raw = self._http("GET", f"{WEB}/api/server-time", cookie)
        server_time = int(self._json(raw).get("serverTime") or self.clock())
        for attempt in range(2):
            expired = False
            for version, secret in self._secrets():
                now = self.clock()
                query = urllib.parse.urlencode({
                    "reason": "init", "productType": "web-player", "totp": totp(secret, now),
                    "totpServer": totp(secret, server_time), "totpVer": version,
                })
                status, _, raw = self._http("GET", f"{WEB}/api/token?{query}", cookie)
                body = self._json(raw)
                if body.get("error") == "totpVerExpired" or body.get("totpVerExpired") is True:
                    expired = True
                    continue
                if body.get("accessToken") and not body.get("isAnonymous", False):
                    expires = int(body.get("accessTokenExpirationTimestampMs") or 0) / 1000 or self.clock() + 1800
                    self._token = (body["accessToken"], expires)
                    return body["accessToken"]
                if body.get("isAnonymous"):
                    raise SpotifyWebError(401, "Spotify didn't accept the sp_dc cookie: it may have expired or "
                                               "you signed out. Copy a fresh one and run: segue spotify connect")
                raise SpotifyWebError(status, "the token exchange failed")
            if expired and attempt == 0 and self._refresh_secrets():
                continue
            break
        raise SpotifyWebError(401, "Spotify retired the codes Segue uses to sign in, and Segue couldn't read the "
                                   "new ones from the web player. Update Segue, or report it.")

    def _secrets(self) -> list[tuple[int, str]]:
        stored = [tuple(pair) for pair in self.session.get("totp_secrets") or []]
        return sorted(set(stored) | set(TOTP_SECRETS), key=lambda p: -p[0])

    def _bundle(self) -> str:
        _, _, raw = self._http("GET", WEB + "/", {"Cookie": f"sp_dc={self.session['sp_dc']}"})
        page = raw.decode("utf-8", "replace")
        urls = set(re.findall(r"https://open\.spotifycdn\.com/cdn/build/web-player/[^\"']+\.js", page))
        return "".join(self._http("GET", url)[2].decode("utf-8", "replace") for url in sorted(urls))

    def _refresh_secrets(self) -> bool:
        try:
            pairs = re.findall(r"""secret:(['"])(.*?)\1,version:(\d+)""", self._bundle())
        except Exception:
            return False
        if not pairs:
            return False
        self._remember(totp_secrets=[[int(v), s] for _, s, v in pairs])
        return True

    def _refresh_hashes(self) -> bool:
        try:
            bundle = self._bundle()
        except Exception:
            return False
        found = {}
        for op, doc in OPERATIONS.items():
            if m := re.search(rf'"{op}","(?:mutation|query)","([a-f0-9]{{64}})"', bundle):
                found[doc] = m.group(1)
        if found:
            self._remember(hashes={**self.session.get("hashes", {}), **found})
        return bool(found)

    def _hash(self, doc: str) -> str:
        return (self.session.get("hashes") or {}).get(doc) or HASHES[doc]

    # The web player's APIs

    def _headers(self) -> dict:
        return {"authorization": f"Bearer {self.token()}", "app-platform": "WebPlayer",
                "spotify-app-version": APP_VERSION, "Origin": WEB, "Referer": WEB + "/",
                "Content-Type": "application/json;charset=UTF-8", "Accept": "application/json"}

    def query(self, operation: str, variables: dict) -> dict:
        """Run one GraphQL operation; refreshes a stale token or hash once each."""
        doc = OPERATIONS[operation]
        refreshed_token = refreshed_hash = False
        for _ in range(3):
            body = {"variables": variables, "operationName": operation,
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": self._hash(doc)}}}
            status, _, raw = self._http("POST", PATHFINDER, self._headers(), body)
            data = self._json(raw)
            if status == 401 and not refreshed_token:
                self._token, refreshed_token = None, True
                continue
            errors = data.get("errors") or []
            if any("PersistedQueryNotFound" in str(e) for e in errors) and not refreshed_hash:
                refreshed_hash = True
                if self._refresh_hashes():
                    continue
            if status == 403:
                raise SpotifyWebError(403, f"Spotify refused {operation}; is this playlist yours?")
            if status >= 400:
                raise SpotifyWebError(status, f"{operation} failed")
            if errors:
                raise SpotifyWebError(400, f"{operation}: {str(errors)[:200]}")
            if doc in MUTATIONS:
                self.sleep(PAUSE)
            return data.get("data") or {}
        raise SpotifyWebError(401, f"{operation} failed after refreshing the login")

    def playlist_service(self, method: str, path: str, body=None) -> dict:
        headers = {"authorization": f"Bearer {self.token()}", "Content-Type": "application/json;charset=UTF-8",
                   "Accept": "application/json"}
        status, _, raw = self._http(method, f"{SPCLIENT}{path}", headers, body)
        if status == 401:
            self._token = None
            headers["authorization"] = f"Bearer {self.token()}"
            status, _, raw = self._http(method, f"{SPCLIENT}{path}", headers, body)
        if status >= 400:
            raise SpotifyWebError(status, f"the playlist service refused {method} {path.split('?')[0]}")
        if method != "GET":
            self.sleep(PAUSE)
        return self._json(raw)

    # Reading

    def me(self) -> dict:
        profile = ((self.query("profileAttributes", {}).get("me") or {}).get("profile") or {})
        if not profile.get("username"):
            raise SpotifyWebError(401, "couldn't read your Spotify account from the cookie session")
        return profile

    def playlists(self) -> list[dict]:
        rows, offset = [], 0
        while True:
            library = ((self.query("libraryV3", {
                "filters": ["Playlists"], "order": "Alphabetical", "textFilter": None, "features": [],
                "limit": 100, "offset": offset, "flatten": True, "expandedFolders": None, "folderUri": None,
                "includeFoldersWhenFlattening": True,
            }).get("me") or {}).get("libraryV3") or {})
            items = library.get("items") or []
            total = int(library.get("totalCount") or 0)
            for row in items:
                data = (row.get("item") or {}).get("data") or {}
                uri = str(data.get("uri") or (row.get("item") or {}).get("_uri") or "")
                if data.get("__typename") != "Playlist" or not uri.startswith("spotify:playlist:"):
                    continue  # folders and deleted ("NotFound") rows
                owner = (data.get("ownerV2") or {}).get("data") or {}
                rows.append({
                    "id": uri.rsplit(":", 1)[1], "name": data.get("name") or "",
                    "description": data.get("description") or "",
                    "owner": owner.get("username") or owner.get("id"),
                    "editable": bool((data.get("currentUserCapabilities") or {}).get("canEditItems")),
                })
            offset += len(items)
            if not items or offset >= total:
                return rows

    def playlist_items(self, playlist_id: str) -> tuple[dict, list[dict]]:
        """The playlist's details and every entry (track rows only), in order."""
        items, offset, details = [], 0, {}
        while True:
            data = self.query("fetchPlaylistContents", {"uri": f"spotify:playlist:{playlist_id}",
                                                       "offset": offset, "limit": 100})
            playlist = data.get("playlistV2") or {}
            if not details:
                owner = (playlist.get("ownerV2") or {}).get("data") or {}
                capabilities = playlist.get("currentUserCapabilities")
                details = {"name": playlist.get("name"), "description": playlist.get("description"),
                           "owner": owner.get("username") or owner.get("id"),
                           "editable": None if capabilities is None else bool(capabilities.get("canEditItems"))}
            content = playlist.get("content") or {}
            page = content.get("items") or []
            items.extend(page)
            offset += len(page)
            if not page or offset >= int(content.get("totalCount") or 0):
                return details, [i for i in items if _track_uri(i).startswith("spotify:track:")]

    def liked(self) -> list[dict]:
        items, offset = [], 0
        while True:
            page = (((self.query("fetchLibraryTracks", {"offset": offset, "limit": 50}).get("me") or {})
                     .get("library") or {}).get("tracks") or {})
            rows = page.get("items") or []
            for row in rows:
                track = row.get("track") or {}
                data = dict(track.get("data") or {})
                data["uri"] = data.get("uri") or track.get("_uri") or ""
                items.append({"itemV2": {"data": data}, "addedAt": row.get("addedAt") or {}})
            offset += len(rows)
            if not rows or offset >= int(page.get("totalCount") or 0):
                return [i for i in items if _track_uri(i).startswith("spotify:track:")]

    def isrc(self, track_id: str) -> str | None:
        """A track's ISRC, from the web player's track metadata (one request per track)."""
        gid = 0
        for ch in track_id:
            gid = gid * 62 + BASE62.index(ch)
        data = self.playlist_service("GET", f"/metadata/4/track/{gid:032x}?market=from_token")
        for ext in data.get("external_id") or []:
            if isinstance(ext, dict) and str(ext.get("type", "")).lower() == "isrc" and ext.get("id"):
                return str(ext["id"]).upper()
        return None

    # Changing

    def add(self, playlist_id: str, track_ids: list[str]) -> None:
        for start in range(0, len(track_ids), 100):
            self.query("addToPlaylist", {
                "playlistUri": f"spotify:playlist:{playlist_id}",
                "playlistItemUris": [f"spotify:track:{t}" for t in track_ids[start:start + 100]],
                "newPosition": {"moveType": "BOTTOM_OF_PLAYLIST", "fromUid": None},
            })

    def remove(self, playlist_id: str, uids: list[str]) -> None:
        for start in range(0, len(uids), 100):
            self.query("removeFromPlaylist", {"playlistUri": f"spotify:playlist:{playlist_id}",
                                              "uids": uids[start:start + 100]})

    def move(self, playlist_id: str, uids: list[str], before_uid: str | None) -> None:
        position = ({"moveType": "BEFORE_UID", "fromUid": before_uid} if before_uid
                    else {"moveType": "BOTTOM_OF_PLAYLIST", "fromUid": None})
        self.query("moveItemsInPlaylist", {"playlistUri": f"spotify:playlist:{playlist_id}", "uids": uids,
                                           "newPosition": position})

    def create(self, name: str) -> str:
        body = {"ops": [{"kind": 6, "updateListAttributes": {"newAttributes": {
            "values": {"name": name, "formatAttributes": [], "pictureSize": []}, "noValue": []}}}]}
        created = self.playlist_service("POST", "/playlist/v2/playlist", body)
        uri = created.get("uri") or ""
        if not uri.startswith("spotify:playlist:"):
            raise SpotifyWebError(500, "Spotify didn't say which playlist it created")
        # File it in your library, like the web player does.
        user = self.me()["username"]
        rootlist = f"/playlist/v2/user/{urllib.parse.quote(user)}/rootlist"
        revision = self.playlist_service("GET", rootlist).get("revision")
        self.playlist_service("POST", rootlist + "/changes", {
            "baseRevision": revision, "wantResultingRevisions": False, "wantSyncResult": False, "nonces": [],
            "deltas": [{"ops": [{"kind": 2, "add": {"items": [{"uri": uri}], "addFirst": True}}]}],
        })
        return uri.rsplit(":", 1)[1]

    def update(self, playlist_id: str, name: str | None = None, description: str | None = None) -> None:
        values = {k: v for k, v in (("name", name), ("description", description)) if v is not None}
        path = f"/playlist/v2/playlist/{playlist_id}"
        revision = self.playlist_service("GET", path).get("revision")
        self.playlist_service("POST", path + "/changes", {
            "baseRevision": revision, "wantResultingRevisions": False, "wantSyncResult": False, "nonces": [],
            "deltas": [{"ops": [{"kind": 6, "updateListAttributes": {"newAttributes": {
                "values": values, "noValue": []}}}]}],
        })

    def remove_from_library(self, uris: list[str]) -> None:
        """Unlike tracks, or delete (unfollow) playlists."""
        for start in range(0, len(uris), 50):
            self.query("removeFromLibrary", {"libraryItemUris": uris[start:start + 50]})

    def add_to_library(self, uris: list[str]) -> None:
        for start in range(0, len(uris), 50):
            self.query("addToLibrary", {"libraryItemUris": uris[start:start + 50]})


def _track_uri(item: dict) -> str:
    return str(((item.get("itemV2") or {}).get("data") or {}).get("uri") or "")


# Spotify data as Segue data

def to_entry(item: dict) -> PlaylistEntry:
    data = (item.get("itemV2") or {}).get("data") or {}
    track_id = _track_uri(item).rsplit(":", 1)[1]
    artists = [(a.get("profile") or {}).get("name") for a in ((data.get("artists") or {}).get("items") or [])]
    album = data.get("albumOfTrack") or {}
    released = ((album.get("date") or {}).get("isoString") or "")[:10] or None
    track = Track(
        title=data.get("name") or "",
        artists=[a for a in artists if a],
        album=album.get("name"),
        duration_ms=(data.get("trackDuration") or data.get("duration") or {}).get("totalMilliseconds"),
        release_date=released,
        refs=[ServiceRef(SERVICE, track_id, f"https://open.spotify.com/track/{track_id}")],
    )
    return PlaylistEntry(track, (item.get("addedAt") or {}).get("isoString") or None, item.get("uid"))


class SpotifyWebService(EntryService):
    """What pull and commit need from Spotify, in Segue's terms."""

    name = SERVICE
    display = "Spotify"
    liked_id = LIKED_ID

    def __init__(self, client: SpotifyWebClient):
        self.client = client
        self._me: str | None = None
        self._summaries: dict[str, dict] | None = None

    def wait(self) -> None:
        self.client.sleep(1.5)

    def my_id(self) -> str:
        if self._me is None:
            self._me = self.client.me()["username"]
        return self._me

    def read_library(self) -> list[Playlist]:
        result = [self.read_playlist(p["id"], summary=p) for p in self.client.playlists()]
        result.append(self.read_liked())
        return result

    def read_playlist(self, remote_id: str, summary: dict | None = None) -> Playlist:
        if remote_id == LIKED_ID:
            return self.read_liked()
        details, items = self.client.playlist_items(remote_id)
        info = summary or details
        if not info.get("owner") or info.get("editable") is None:
            # Ownership isn't in this answer: look the playlist up in the library list.
            if self._summaries is None:
                self._summaries = {p["id"]: p for p in self.client.playlists()}
            known = self._summaries.get(remote_id, {"owner": self.my_id(), "editable": True})
            info = {**info, "owner": known["owner"], "editable": known["editable"]}
        mine = info.get("owner") == self.my_id()
        kind = "created" if mine else ("collaborative" if info.get("editable") else "followed")
        return Playlist(
            name=info.get("name") or details.get("name") or "",
            entries=[to_entry(item) for item in items],
            description=info.get("description") or details.get("description") or None,
            source=ServiceRef(SERVICE, remote_id, f"https://open.spotify.com/playlist/{remote_id}"),
            kind=kind,
        )

    def read_liked(self) -> Playlist:
        return Playlist(LIKED_NAME, [to_entry(i) for i in self.client.liked()],
                        source=ServiceRef(SERVICE, LIKED_ID), kind="liked")

    # Hooks for the shared edit-in-place logic

    def _items(self, remote_id: str) -> tuple[dict, list[tuple[str, str]]]:
        details, items = self.client.playlist_items(remote_id)
        return details, [(str(i.get("uid")), _track_uri(i).rsplit(":", 1)[1]) for i in items]

    def _create(self, name: str, description: str) -> str:
        remote_id = self.client.create(name)
        if description:
            self.client.update(remote_id, description=description)
        return remote_id

    def _update(self, remote_id: str, name: str, description: str) -> None:
        self.client.update(remote_id, name=name, description=description)

    def _delete(self, remote_id: str, kind: str) -> None:
        self.client.remove_from_library([f"spotify:playlist:{remote_id}"])

    def _remove_entries(self, remote_id: str, handles: list[str]) -> None:
        self.client.remove(remote_id, handles)

    def _append(self, remote_id: str, track_ids: list[str]) -> None:
        self.client.add(remote_id, track_ids)

    def _move(self, remote_id: str, handles: list[str], index: int, before: str | None) -> None:
        self.client.move(remote_id, handles, before)

    def isrc(self, track_id: str) -> str | None:
        return self.client.isrc(track_id)

    def _favorite(self, track_ids: list[str]) -> None:
        self.client.add_to_library([f"spotify:track:{t}" for t in track_ids])

    def _unfavorite(self, track_ids: list[str]) -> None:
        self.client.remove_from_library([f"spotify:track:{t}" for t in track_ids])
