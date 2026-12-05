"""An in-memory Spotify web player API for tests: token handshake, pathfinder and spclient."""

from __future__ import annotations

import json
import urllib.parse

from segue.connectors.spotify_web import HASHES, OPERATIONS, totp

COOKIE = "c" * 60


def track_data(n: int) -> dict:
    return {
        "uri": f"spotify:track:t{n}", "name": f"Song {n}",
        "artists": {"items": [{"profile": {"name": f"Artist {n % 5}"}}]},
        "albumOfTrack": {"name": f"Album {n % 3}", "date": {"isoString": f"{1990 + n}-01-01T00:00:00Z"}},
        "trackDuration": {"totalMilliseconds": 180000 + n},
    }


class FakeSpotifyWeb:
    def __init__(self, user="me", now=1_800_000_000.0):
        self.user = user
        self.now = now
        self.secrets = {61: ',7/*F("rLJ2oxaKL^f+E1xvP@N'}  # versions Spotify still accepts
        self.bundle_secrets: dict[int, str] = {}  # what the web player bundle offers
        self.hashes = dict(HASHES)
        self.token_count = 0
        self.tokens: set[str] = set()
        self.clock = 0
        self.next_uid = 1
        self.next_pl = 1
        self.playlists: dict[str, dict] = {}
        self.library: list[str] = []
        self.liked: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.fail_ops: set[str] = set()
        self.isrcs: dict[str, str] = {}

    # Setup

    def add_playlist(self, name, tracks, owner=None, editable=None) -> str:
        pid = f"p{self.next_pl}"
        self.next_pl += 1
        owner = owner or self.user
        self.playlists[pid] = {"name": name, "description": "", "owner": owner,
                               "editable": owner == self.user if editable is None else editable, "items": []}
        self.library.append(pid)
        self._append(pid, [f"spotify:track:t{n}" for n in tracks])
        return pid

    def like(self, tracks):
        for n in tracks:
            self.clock += 1
            self.liked.insert(0, {"uri": f"spotify:track:t{n}", "added": self.clock})

    def tracks_of(self, pid) -> list[str]:
        return [i["uri"].rsplit(":t", 1)[1] for i in self.playlists[pid]["items"]]

    def _append(self, pid, uris):
        for uri in uris:
            self.clock += 1
            self.playlists[pid]["items"].append({"uid": f"u{self.next_uid}", "uri": uri, "added": self.clock})
            self.next_uid += 1

    # HTTP

    def __call__(self, method, url, headers, body):
        parsed = urllib.parse.urlparse(url)
        self.calls.append((method, parsed.netloc + parsed.path))
        q = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.netloc == "open.spotify.com":
            return self._web(parsed.path, q, headers)
        if parsed.netloc.startswith("open.spotifycdn.com"):
            js = "".join(f'{{secret:"{s}",version:{v}}},' for v, s in self.bundle_secrets.items())
            js += "".join(f'.l("{op}","query","{self.hashes[doc]}")' for op, doc in OPERATIONS.items())
            return 200, {}, js.encode()
        token = (headers.get("authorization") or "").removeprefix("Bearer ")
        if token not in self.tokens:
            return 401, {}, b'{"error":"expired"}'
        data = json.loads(body) if body else {}
        if parsed.netloc == "api-partner.spotify.com":
            return self._pathfinder(data)
        return self._spclient(method, parsed.path, data)

    def _web(self, path, q, headers):
        if path == "/":
            return 200, {}, b'<script src="https://open.spotifycdn.com/cdn/build/web-player/web-player.abc.js"></script>'
        if headers.get("Cookie") != f"sp_dc={COOKIE}":
            return self._json({"accessToken": "anon", "isAnonymous": True})
        if path == "/api/server-time":
            return self._json({"serverTime": int(self.now)})
        if path == "/api/token":
            version = int(q["totpVer"])
            if version not in self.secrets:
                return self._json({"error": "totpVerExpired"})
            if q["totp"] != totp(self.secrets[version], self.now):
                return self._json({"error": "badTotp"}, 400)
            self.token_count += 1
            token = f"tok{self.token_count}"
            self.tokens.add(token)
            return self._json({"accessToken": token, "isAnonymous": False,
                               "accessTokenExpirationTimestampMs": int(self.now * 1000) + 3_600_000})
        return 404, {}, b""

    def _pathfinder(self, body):
        op = body["operationName"]
        doc = OPERATIONS[op]
        if body["extensions"]["persistedQuery"]["sha256Hash"] != self.hashes[doc]:
            return self._json({"errors": [{"message": "PersistedQueryNotFound"}]})
        if op in self.fail_ops:
            return self._json({"errors": [{"message": "simulated failure"}]}, 500)
        v = body["variables"]
        handler = getattr(self, "_op_" + op)
        return self._json({"data": handler(v)})

    def _op_profileAttributes(self, v):
        return {"me": {"profile": {"username": self.user, "name": "Test User"}}}

    def _op_libraryV3(self, v):
        rows = [{"item": {"data": {"__typename": "Folder", "uri": "spotify:user:me:folder:1"}}}]
        for pid in self.library:
            pl = self.playlists[pid]
            rows.append({"item": {"data": {
                "__typename": "Playlist", "uri": f"spotify:playlist:{pid}", "name": pl["name"],
                "description": pl["description"], "ownerV2": {"data": {"username": pl["owner"]}},
                "currentUserCapabilities": {"canEditItems": pl["editable"]}}}})
        page = rows[v["offset"]:v["offset"] + v["limit"]]
        return {"me": {"libraryV3": {"items": page, "totalCount": len(rows)}}}

    def _op_fetchPlaylistContents(self, v):
        pl = self.playlists[v["uri"].rsplit(":", 1)[1]]
        rows = [{"uid": i["uid"], "addedAt": {"isoString": f"2026-01-01T00:00:{i['added']:02d}Z"},
                 "itemV2": {"data": track_data(int(i["uri"].rsplit(":t", 1)[1]))}} for i in pl["items"]]
        page = rows[v["offset"]:v["offset"] + v["limit"]]
        return {"playlistV2": {"name": pl["name"], "description": pl["description"],
                               "content": {"items": page, "totalCount": len(rows)}}}

    def _op_fetchLibraryTracks(self, v):
        rows = [{"addedAt": {"isoString": f"2026-01-01T00:00:{i['added']:02d}Z"},
                 "track": {"_uri": i["uri"], "data": track_data(int(i["uri"].rsplit(":t", 1)[1]))}}
                for i in self.liked]
        page = rows[v["offset"]:v["offset"] + v["limit"]]
        return {"me": {"library": {"tracks": {"items": page, "totalCount": len(rows)}}}}

    def _pid(self, v):
        return v["playlistUri"].rsplit(":", 1)[1]

    def _op_addToPlaylist(self, v):
        self._append(self._pid(v), v["playlistItemUris"])
        return {}

    def _op_removeFromPlaylist(self, v):
        pl = self.playlists[self._pid(v)]
        pl["items"] = [i for i in pl["items"] if i["uid"] not in set(v["uids"])]
        return {}

    def _op_moveItemsInPlaylist(self, v):
        pl = self.playlists[self._pid(v)]
        moving = [i for i in pl["items"] if i["uid"] in v["uids"]]
        rest = [i for i in pl["items"] if i["uid"] not in v["uids"]]
        pos = v["newPosition"]
        at = len(rest) if pos["moveType"] == "BOTTOM_OF_PLAYLIST" else next(
            n for n, i in enumerate(rest) if i["uid"] == pos["fromUid"])
        pl["items"] = rest[:at] + moving + rest[at:]
        return {}

    def _op_addToLibrary(self, v):
        self.like([int(u.rsplit(":t", 1)[1]) for u in v["libraryItemUris"] if u.startswith("spotify:track:")])
        return {}

    def _op_removeFromLibrary(self, v):
        for uri in v["libraryItemUris"]:
            if uri.startswith("spotify:playlist:"):
                self.library.remove(uri.rsplit(":", 1)[1])
            else:
                self.liked = [i for i in self.liked if i["uri"] != uri]
        return {}

    def _spclient(self, method, path, data):
        if path.startswith("/metadata/4/track/"):
            gid = int(path.rsplit("/", 1)[1], 16)
            alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
            track_id = ""
            while gid:
                gid, r = divmod(gid, 62)
                track_id = alphabet[r] + track_id
            isrc = self.isrcs.get(track_id)
            return self._json({"name": "x", "external_id": [{"type": "isrc", "id": isrc}] if isrc else []})
        if path == "/playlist/v2/playlist" and method == "POST":
            name = data["ops"][0]["updateListAttributes"]["newAttributes"]["values"]["name"]
            pid = f"p{self.next_pl}"
            self.next_pl += 1
            self.playlists[pid] = {"name": name, "description": "", "owner": self.user, "editable": True, "items": []}
            return self._json({"uri": f"spotify:playlist:{pid}", "revision": "r1"})
        if path.endswith("/rootlist") and method == "GET":
            return self._json({"revision": "root1"})
        if path.endswith("/rootlist/changes"):
            for op in data["deltas"][0]["ops"]:
                for item in op["add"]["items"]:
                    self.library.insert(0, item["uri"].rsplit(":", 1)[1])
            return self._json({})
        if path.startswith("/playlist/v2/playlist/"):
            pid = path.split("/")[4]
            if method == "GET":
                return self._json({"revision": "r1"})
            values = data["deltas"][0]["ops"][0]["updateListAttributes"]["newAttributes"]["values"]
            self.playlists[pid].update({k: v for k, v in values.items() if k in ("name", "description")})
            return self._json({})
        return 404, {}, b""

    @staticmethod
    def _json(data, status=200):
        return status, {"content-type": "application/json"}, json.dumps(data).encode()
