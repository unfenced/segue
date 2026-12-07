"""A small local web server for the interface.

It listens on 127.0.0.1 only and serves the page plus a JSON API. Requests that change
anything must carry a token that's only in the page Segue served, and the Host header must
be Segue's own address, so other websites open in the browser can't call it.
"""

from __future__ import annotations

import json
import secrets
import threading
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import __version__, actions, analysis, backup, changes, dupes, matching, remote, select, sync
from ..changes import ChangeError
from ..connectors import qobuz, qobuz_probe, spotify_web, spotify_web_probe
from ..connectors.common import SecretFile
from ..formats import read_playlists
from ..remote import RemoteError
from ..sync import SyncError
from ..store import Store

STATIC = Path(__file__).parent / "static"
DEFAULT_PORT = 8790
SERVICES = ("qobuz", "spotify")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}


class App:
    """The API, independent of HTTP so tests can call it directly."""

    def __init__(self, db_path: Path, services=None):
        self.db_path = Path(db_path)
        self.lock = threading.Lock()
        self._services = services  # for tests: a function returning {name: service}
        self.job: dict | None = None  # the background job (matching, or reading for a sync), for progress
        self._stop = threading.Event()

    # Plumbing

    def store(self) -> Store:
        return Store(self.db_path)

    def services(self) -> dict:
        if self._services is not None:
            return self._services()
        found = {}
        session = SecretFile(self.db_path.parent / "qobuz.json")
        if session.load():
            found["qobuz"] = qobuz.QobuzService(qobuz.QobuzClient(session))
        session = SecretFile(self.db_path.parent / "spotify_web.json")
        if session.load():
            found["spotify"] = spotify_web.SpotifyWebService(spotify_web.SpotifyWebClient(session))
        return found

    @property
    def backup_folder(self) -> Path:
        return backup.default_folder(self.db_path)

    def handle(self, method: str, path: str, query: dict, body: dict) -> tuple[int, object]:
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")[1:]]  # drop "api"
        name = "_".join([method.lower()] + [p for p in parts if not p.isdigit()])
        args = [int(p) for p in parts if p.isdigit()]
        if args:
            name += "_"  # GET /api/playlists/5 -> get_playlists_(store, 5)
        handler = getattr(self, name, None)
        if handler is None:
            return 404, {"error": f"no such API: {method} {path}"}
        with self.lock:
            try:
                with self.store() as store:
                    return 200, handler(store, *args, query=query, body=body)
            except (ValueError, KeyError, ChangeError, RemoteError, SyncError, qobuz.QobuzError, spotify_web.SpotifyWebError) as e:
                return 400, {"error": e.args[0] if isinstance(e, KeyError) else str(e)}

    # Overview

    def get_state(self, store: Store, query, body):
        services = self._service_status(store)
        staged = changes.batches(store, ["staged"])
        undo_id, redo_id = changes.next_undo(store), changes.next_redo(store)
        undo = changes.get_batch(store, undo_id) if undo_id else None
        redo = changes.get_batch(store, redo_id) if redo_id else None
        return {
            "version": __version__,
            "mode": changes.apply_mode(store),
            "playlists": len(store.playlist_summaries()),
            "staged": len(staged),
            "undo": {"id": undo.id, "description": undo.description} if undo and changes.can_undo(store, undo) else None,
            "redo": {"id": redo.id, "description": redo.description} if redo else None,
            "services": services,
            "duplicates_configured": dupes.is_configured(store),
            "last_backup": backup.last_backup_time(store),
        }

    def _service_status(self, store: Store) -> dict:
        return {
            "qobuz": {"connected": "qobuz" in self.services(), "last_pull": remote.last_pull(store, "qobuz")},
            "spotify": {"connected": "spotify" in self.services(), "last_pull": remote.last_pull(store, "spotify")},
        }

    # Library

    def get_playlists(self, store: Store, query, body):
        summaries = store.playlist_summaries()
        all_ids = [s.id for s in summaries]
        same_name = {pid for group in select.name_groups(store, all_ids) for pid in group}
        inside = {small for small, _ in select.subsets(store, [s.id for s in summaries if s.kind != "liked"])}
        key = dupes.key_function(store, dupes.level(store))
        keep = dupes.keep(store)
        rows = []
        for s in summaries:
            state = store.playlist_state(s.id)
            rows.append({
                "id": s.id, "name": s.name, "kind": s.kind, "tracks": s.track_count,
                "service": s.source.service if s.source else "local",
                "same_name": s.id in same_name, "inside": s.id in inside,
                "dupes": len(dupes.duplicate_positions(state.entries, key, keep)) if s.kind != "followed" else 0,
            })
        return rows

    def get_playlists_(self, store: Store, pid: int, query, body):  # GET /api/playlists/<id>
        playlist = store.get_playlist(pid)
        state = store.playlist_state(pid)
        service = playlist.source.service if playlist.source else None
        refs: dict[int, dict] = {}
        ids = list({e.track_id for e in state.entries})
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for row in store.db.execute(
                f"SELECT track_id, service, url, matched_by FROM track_refs WHERE track_id IN ({','.join('?' * len(chunk))})",
                chunk):
                refs.setdefault(row["track_id"], {}).setdefault(
                    row["service"], {"url": row["url"], "matched_by": row["matched_by"]})
        tracks = []
        for position, (entry, stored) in enumerate(zip(playlist.entries, state.entries), start=1):
            t = entry.track
            tracks.append({
                "position": position, "title": t.title, "artists": t.artists, "album": t.album,
                "duration_ms": t.duration_ms, "added_at": entry.added_at, "release_date": t.release_date,
                "services": list(dict.fromkeys(r.service for r in t.refs)),
                "refs": refs.get(stored.track_id, {}),
                "on_service": service is None or service == "file" or t.ref(service) is not None,
            })
        return {"id": pid, "name": playlist.name, "kind": playlist.kind, "description": playlist.description,
                "service": service, "url": playlist.source.url if playlist.source else None, "tracks": tracks}

    def get_check(self, store: Store, query, body):
        return [{"title": f.title, "lines": f.lines, "action": f.action,
                 "line_actions": f.line_actions or [None] * len(f.lines)} for f in analysis.check(store)]

    # Actions

    def post_preview(self, store: Store, query, body):
        params = self._params(body)
        result = actions.preview(store, body["action"], params)
        result["mode"] = changes.apply_mode(store)
        return result

    def post_apply(self, store: Store, query, body):
        return actions.apply(store, body["action"], self._params(body), self.services(), self.backup_folder,
                             body.get("backup"))

    def _params(self, body: dict) -> dict:
        params = dict(body.get("params") or {})
        if body.get("action") == "restore":  # restore only from files in Segue's backups folder
            path = (self.backup_folder / Path(str(params.get("file", ""))).name).resolve()
            if path.parent != self.backup_folder.resolve() or not path.exists():
                raise ValueError("choose one of the backups listed")
            params["path"] = str(path)
        return params

    # The change log

    def get_pending(self, store: Store, query, body):
        staged = changes.batches(store, ["staged"])
        return {
            "batches": [{"id": b.id, "description": b.description, "lines": changes.describe_batch(store, b.id)}
                        for b in staged],
            "net": changes.describe_staged(store),
            "writes": remote.describe_pending(store, self.services()),
        }

    def get_history(self, store: Store, query, body):
        rows = changes.batches(store, ["staged", "committed", "undone"], limit=int(query.get("n", 50)))
        return [{"id": b.id, "description": b.description, "status": b.status, "mode": b.mode,
                 "when": (b.undone_at if b.status == "undone" else b.applied_at), "can_undo": changes.can_undo(store, b)}
                for b in rows]

    def post_commit(self, store: Store, query, body):
        return actions.commit(store, self.services(), self.backup_folder, body.get("backup"), bool(body.get("local")))

    def post_discard(self, store: Store, query, body):
        return {"discarded": changes.discard(store)}

    def post_undo(self, store: Store, query, body):
        return actions.undo(store, self.services(), self.backup_folder, body.get("backup"))

    def post_redo(self, store: Store, query, body):
        return actions.undo(store, self.services(), self.backup_folder, body.get("backup"), redo=True)

    # Backups

    def get_backups(self, store: Store, query, body):
        folder = self.backup_folder
        files = sorted(folder.glob("segue-backup-*.json"), reverse=True) if folder.exists() else []
        return [{"file": f.name, "when": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="minutes"),
                 "csv": f.with_suffix(".csv").name if f.with_suffix(".csv").exists() else None} for f in files]

    def get_backups_playlists(self, store: Store, query, body):
        path = (self.backup_folder / Path(query.get("file", "")).name)
        if not path.exists():
            raise ValueError("no such backup")
        return [{"name": p.name, "tracks": len(p.entries)} for p in read_playlists(path)]

    def post_backup(self, store: Store, query, body):
        return {"files": [str(p) for p in backup.write_backup(store, self.backup_folder)]}

    # Songs and matching

    def get_songs(self, store: Store, query, body):
        refs: dict[int, dict] = {}
        for row in store.db.execute("SELECT track_id, service, service_id, url, matched_by, score FROM track_refs"):
            refs.setdefault(row["track_id"], {}).setdefault(row["service"], {
                "id": row["service_id"], "url": row["url"], "matched_by": row["matched_by"], "score": row["score"]})
        counts = dict(store.db.execute(
            "SELECT e.track_id, COUNT(DISTINCT e.playlist_id) FROM playlist_entries e JOIN playlists p"
            " ON p.id = e.playlist_id WHERE p.kind != 'liked' GROUP BY e.track_id").fetchall())
        liked = {row[0] for row in store.db.execute(
            "SELECT DISTINCT e.track_id FROM playlist_entries e JOIN playlists p ON p.id = e.playlist_id"
            " WHERE p.kind = 'liked'")}
        suggested = {row[0] for row in store.db.execute("SELECT track_id FROM match_suggestions")}
        songs = []
        for row in store.db.execute("SELECT id, title, artists, album, duration_ms, release_date FROM tracks"):
            services = {k: v for k, v in refs.get(row["id"], {}).items() if k in SERVICES or k == "file"}
            if not services and row["id"] not in counts and row["id"] not in liked:
                continue  # left over from deleted playlists
            songs.append({"id": row["id"], "title": row["title"], "artists": json.loads(row["artists"]),
                          "album": row["album"], "duration_ms": row["duration_ms"], "release": row["release_date"],
                          "services": services, "playlists": counts.get(row["id"], 0),
                          "liked": row["id"] in liked, "suggested": row["id"] in suggested})
        return songs

    def get_matches_suggestions(self, store: Store, query, body):
        return matching.suggestions(store)

    def post_matches_decide(self, store: Store, query, body):
        matching.decide(store, int(body["track_id"]), body["service"], bool(body["accept"]))
        return {"ok": True}

    def post_match(self, store: Store, query, body):
        services = self.services()
        if not services:
            raise ValueError("connect Spotify or Qobuz first")
        return self._start_job("match", lambda st, progress: matching.run(st, services, progress, self._stop.is_set).__dict__)

    def _start_job(self, name: str, fn) -> dict:
        """Run ``fn(store, progress)`` in the background; its result ends up in GET /api/job."""
        if self.job and not self.job["finished"]:
            raise ValueError({"match": "matching", "sync": "reading for a sync"}[self.job["name"]] + " is already running")
        job = {"name": name, "stage": "Starting", "done": 0, "total": 0,
               "finished": False, "error": None, "result": None}
        self.job = job
        self._stop.clear()

        def progress(stage: str, done: int, total: int) -> None:
            job.update(stage=stage, done=done, total=total)

        def work() -> None:
            try:
                with Store(self.db_path) as job_store:
                    job["result"] = fn(job_store, progress)
            except Exception as e:  # report it in the interface rather than lose it
                job["error"] = str(e)
            finally:
                job["finished"] = True

        threading.Thread(target=work, name=f"segue-{name}", daemon=True).start()
        return job

    def get_job(self, store: Store, query, body):
        return self.job or {}

    def post_job_stop(self, store: Store, query, body):
        self._stop.set()
        return {"stopping": True}

    # Sync

    def _playlist_info(self, store: Store, pid: int | None) -> dict | None:
        state = store.playlist_state(pid) if pid else None
        if state is None:
            return None
        return {"id": pid, "name": state.name, "tracks": len(state.entries), "kind": state.kind,
                "service": sync.service_of(store, pid)}

    def get_sync(self, store: Store, query, body):
        rows = []
        for link in sync.links(store):
            rows.append({"id": link.id, "both": link.both, "last_synced": sync.last_synced(store, link.id),
                         "from": self._playlist_info(store, link.from_id), "from_service": link.from_service,
                         "to": self._playlist_info(store, link.to_id), "to_service": link.to_service})
        return {"main": sync.main_service(store), "links": rows, "connected": sorted(self.services()),
                "services": list(SERVICES), "staged": len(changes.batches(store, ["staged"]))}

    def get_sync_suggest(self, store: Store, query, body):
        return sync.suggest(store, query.get("main") or None)

    def post_sync_link(self, store: Store, query, body):
        made, errors = 0, []
        for item in body.get("links") or []:
            try:
                sync.add_link(store, int(item["from_id"]), int(item["to_id"]) if item.get("to_id") else None,
                              item.get("to_service") or None, bool(item.get("both")))
                made += 1
            except SyncError as e:
                errors.append(str(e))
        return {"linked": made, "errors": errors}

    def post_sync_unlink(self, store: Store, query, body):
        sync.remove_link(store, int(body["id"]))
        return {"ok": True}

    def post_sync_direction(self, store: Store, query, body):
        sync.set_both_ways(store, int(body["id"]), bool(body.get("both")))
        return {"ok": True}

    def post_sync_main(self, store: Store, query, body):
        sync.set_main_service(store, body.get("service", ""), SERVICES)
        return {"main": sync.main_service(store)}

    def post_sync_read(self, store: Store, query, body):
        """Read every service with links again and match new songs, in the background; then GET sync/plan."""
        if changes.staged_changes(store):
            raise ValueError("you have staged changes; commit or discard them before syncing")
        services = self.services()
        involved = sorted({s for l in sync.links(store) for s in (l.from_service, l.to_service)} & set(services))
        if not involved:
            raise ValueError("link some playlists first, and connect their services")

        def work(st: Store, progress) -> dict:
            pulled = {}
            for name in involved:
                progress(f"Reading your {services[name].display} library", 0, 0)
                r = remote.pull(st, services[name])
                pulled[name] = {"added": r.added, "updated": r.updated, "removed": r.removed}
            match = matching.run(st, services, progress, self._stop.is_set)
            return {"pulled": pulled, "match": match.__dict__}

        return self._start_job("sync", work)

    def get_sync_plan(self, store: Store, query, body):
        return [sync.to_dict(store, p) for p in sync.plan(store, set(self.services()))]

    def post_sync_apply(self, store: Store, query, body):
        return actions.sync_apply(store, self.services(), self.backup_folder, body.get("backup"),
                                  {int(i) for i in body.get("include") or []})

    # Settings

    def get_settings(self, store: Store, query, body):
        return {
            "apply_mode": changes.apply_mode(store), "duplicates": dupes.level(store), "keep": dupes.keep(store),
            "undo_limit": changes.undo_limit(store), "destinations": remote.destinations(store),
            "choices": {"apply_mode": {"safe": "Stage changes; undo freely; nothing is final until you commit",
                                       "auto": "Apply each change right away; the last few can still be undone"},
                        "duplicates": dupes.LEVEL_HELP, "keep": dupes.KEEP_HELP, "destinations": list(SERVICES)},
        }

    def post_settings(self, store: Store, query, body):
        setters = {"apply_mode": changes.set_apply_mode, "duplicates": dupes.set_level, "keep": dupes.set_keep,
                   "undo_limit": changes.set_undo_limit,
                   "destinations": lambda st, v: remote.set_destinations(st, ",".join(v), SERVICES)}
        for key, value in body.items():
            if key not in setters:
                raise ValueError(f"unknown setting {key!r}")
            setters[key](store, value)
        return self.get_settings(store, query, body)

    # Services

    def post_pull(self, store: Store, query, body):
        name = body.get("service", "qobuz")
        service = self.services().get(name)
        if service is None:
            raise ValueError(f"connect {name.capitalize()} first")
        r = remote.pull(store, service)
        return {"added": r.added, "updated": r.updated, "removed": r.removed, "unchanged": r.unchanged}

    def post_qobuz_connect(self, store: Store, query, body):
        session = qobuz.parse_session(body.get("raw", ""))
        client = qobuz.QobuzClient(session)
        me = client.me()
        client.playlists()
        if not session.get("user_id") and me.get("id"):
            session["user_id"] = str(me["id"])
        SecretFile(self.db_path.parent / "qobuz.json").save(session)
        return {"connected": True, "name": me.get("display_name") or me.get("login") or session.get("user_id")}

    def post_qobuz_disconnect(self, store: Store, query, body):
        return {"disconnected": SecretFile(self.db_path.parent / "qobuz.json").clear()}

    def post_spotify_connect(self, store: Store, query, body):
        session = {"sp_dc": spotify_web.parse_cookie(body.get("raw", ""))}
        me = spotify_web.SpotifyWebClient(session).me()
        SecretFile(self.db_path.parent / "spotify_web.json").save(session)
        return {"connected": True, "name": me.get("name") or me["username"]}

    def post_spotify_disconnect(self, store: Store, query, body):
        return {"disconnected": SecretFile(self.db_path.parent / "spotify_web.json").clear()}

    def post_spotify_probe(self, store: Store, query, body):
        service = self.services().get("spotify")
        if service is None:
            raise ValueError("connect Spotify first")
        checks = spotify_web_probe.probe(service.client, bool(body.get("write")))
        return {"checks": [c.__dict__ for c in checks], "summary": spotify_web_probe.summary(checks)}

    def post_qobuz_probe(self, store: Store, query, body):
        service = self.services().get("qobuz")
        if service is None:
            raise ValueError("connect Qobuz first")
        checks = qobuz_probe.probe(service.client, bool(body.get("write")))
        return {"checks": [c.__dict__ for c in checks], "summary": qobuz_probe.summary(checks)}


def make_handler(app: App, token: str, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data) -> None:
            self._send(status, json.dumps(data).encode("utf-8"), "application/json")

        def _host_ok(self) -> bool:
            return self.headers.get("Host") in allowed_hosts  # blocks DNS-rebinding tricks

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "wrong host"})
            url = urllib.parse.urlparse(self.path)
            if url.path.startswith("/api/"):
                if self.headers.get("X-Segue-Token") != token:
                    return self._json(403, {"error": "missing token; reload the page"})
                query = dict(urllib.parse.parse_qsl(url.query))
                return self._json(*app.handle("GET", url.path, query, {}))
            name = "index.html" if url.path in ("/", "/index.html") else url.path.lstrip("/")
            file = (STATIC / name).resolve()
            if file.parent != STATIC.resolve() or not file.is_file():
                return self._send(404, b"not found", "text/plain")
            data = file.read_bytes()
            if name == "index.html":
                data = data.replace(b"__SEGUE_TOKEN__", token.encode("ascii"))
            self._send(200, data, TYPES.get(file.suffix, "application/octet-stream"))

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Segue-Token") != token:
                return self._json(403, {"error": "missing token; reload the page"})
            url = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(400, {"error": "bad JSON"})
            self._json(*app.handle("POST", url.path, {}, body if isinstance(body, dict) else {}))

    return Handler


def serve(db_path: Path, port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    token = secrets.token_urlsafe(24)
    app = App(db_path)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, token, port))
    except OSError:
        raise ValueError(f"port {port} is in use; is Segue already open? Or start it with --port") from None
    url = f"http://127.0.0.1:{port}/"
    print(f"Segue is running at {url}")
    print("Keep this window open while you use it. Close it (or press Ctrl+C) to stop Segue.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSegue stopped.")
    finally:
        server.server_close()
