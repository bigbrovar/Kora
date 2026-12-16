"""Lyrion Music Server (LMS) JSON-RPC client.

Pure standard library, no GTK imports, so it can be tested and reused on
its own. Every call blocks; the UI runs them on worker threads.
"""

import base64
import http.client
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field


class LMSError(Exception):
    pass


@dataclass
class Item:
    """One browsable or playable thing, whatever its source."""
    kind: str                 # artist album track genre year playlist plugin
    id: str
    title: str
    subtitle: str = ""
    art: str = ""             # absolute artwork URL, or ""
    playable: bool = False
    browsable: bool = False
    extra: dict = field(default_factory=dict)


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


FORMATS = {"flc": "FLAC", "mp3": "MP3", "ogg": "Ogg Vorbis", "ops": "Opus", "aac": "AAC",
           "mp4": "AAC", "alc": "Apple Lossless", "alcx": "Apple Lossless", "wav": "WAV",
           "aif": "AIFF", "wma": "WMA", "wvp": "WavPack", "ape": "Monkey's Audio",
           "mpc": "Musepack", "dsf": "DSD", "dff": "DSD", "pcm": "PCM"}

DETAIL_TAGS = "gGyesorTI"     # asked for on top of the usual tags to fill track_details()


def track_details(t):
    """The "about this song" fields of a track record from status or songinfo.
    Every one of them may be empty: it depends on the tags in the file and,
    for streams, on what the service reports."""
    genres = []
    for name in str(t.get("genres") or t.get("genre") or "").split(","):
        name = name.strip()
        if name and name not in genres and name.lower() != "no genre":
            genres.append(name)
    year = _int(t.get("year"))
    kind = str(t.get("type") or "").strip()
    rate, bits = _int(t.get("samplerate")), _int(t.get("samplesize"))
    quality = [FORMATS.get(kind.lower(), kind)]
    if rate:
        quality.append(f"{rate / 1000:g} kHz" + (f" / {bits} bit" if bits else ""))
    quality.append(str(t.get("bitrate") or "").strip())
    return {
        "genres": genres,
        "year": year if year > 0 else "",
        "album_id": str(t.get("album_id") or ""),
        "artist_id": str(t.get("artist_id") or "").split(",")[0].strip(),
        "coverid": str(t.get("coverid") or ""),
        "quality": " · ".join(q for q in quality if q and q != "0"),
    }


def discover(timeout=2.0):
    """Find LMS servers on the LAN with the Squeezebox UDP discovery packet."""
    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(timeout)
        packet = b"eIPAD\x00NAME\x00JSON\x00VERS\x00"
        for target in ("255.255.255.255", "127.0.0.1"):
            try:
                sock.sendto(packet, (target, 3483))
            except OSError:
                pass
        while True:
            try:
                data, addr = sock.recvfrom(1024)
            except (socket.timeout, OSError):
                break
            if not data.startswith(b"E"):
                continue
            info, pos = {}, 1
            while pos + 5 <= len(data):
                tag = data[pos:pos + 4].decode("ascii", "replace")
                size = data[pos + 4]
                info[tag] = data[pos + 5:pos + 5 + size].decode("utf-8", "replace")
                pos += 5 + size
            found[addr[0]] = {
                "name": info.get("NAME") or addr[0],
                "host": addr[0],
                "port": _int(info.get("JSON"), 9000),
                "version": info.get("VERS", ""),
            }
    finally:
        sock.close()
    # A server on this machine answers on loopback and on its LAN address.
    lan = {(s["name"], s["port"]) for s in found.values() if not s["host"].startswith("127.")}
    return [s for s in found.values()
            if not (s["host"].startswith("127.") and (s["name"], s["port"]) in lan)]


class LMSClient:
    def __init__(self, host, port=9000, user="", password="", timeout=10):
        self.host = host.strip()
        self.port = int(port or 9000)
        self.user = user or ""
        self.password = password or ""
        self.timeout = timeout
        self.base = f"http://{self.host}:{self.port}"
        self._local = threading.local()    # one kept-alive connection per thread

    # ---------------------------------------------------------------- plumbing

    def _auth(self):
        if not self.user:
            return {}
        token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        return {"Authorization": "Basic " + token}

    def _post(self, payload, headers):
        """POST to /jsonrpc.js on this thread's connection, which is kept open
        between calls: the player is polled about once a second, and a new TCP
        connection for every poll is wasted work on both machines."""
        for attempt in (0, 1):
            conn = getattr(self._local, "conn", None)
            reused = conn is not None
            if conn is None:
                conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
                self._local.conn = conn
            try:
                conn.request("POST", "/jsonrpc.js", body=payload, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
            except (http.client.HTTPException, OSError) as exc:
                self._local.conn = None
                conn.close()
                # The server closes idle connections. Finding that out on the
                # next call is normal: reconnect once. Anything else is real.
                dropped = isinstance(exc, (http.client.RemoteDisconnected,
                                           http.client.CannotSendRequest,
                                           BrokenPipeError, ConnectionResetError,
                                           ConnectionAbortedError))
                if reused and dropped and not attempt:
                    continue
                raise
            if resp.will_close:
                self._local.conn = None
                conn.close()
            return resp.status, data

    def close(self):
        """Close the calling thread's connection, if it has one open."""
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            conn.close()

    def request(self, player, *command):
        """Send one slim.request and return its result dict."""
        payload = json.dumps({
            "id": 1,
            "method": "slim.request",
            "params": [player or "", [c if isinstance(c, (int, float)) else str(c) for c in command]],
        }).encode()
        headers = {"Content-Type": "application/json"}
        headers.update(self._auth())
        try:
            status, data = self._post(payload, headers)
            if status == 401:
                raise LMSError("The server rejected the username or password")
            if status >= 400:
                raise LMSError(f"Server error {status}")
            body = json.loads(data.decode("utf-8", "replace"))
        except (http.client.HTTPException, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise LMSError(f"Cannot reach {self.host}:{self.port} ({reason})") from exc
        if not isinstance(body, dict):
            raise LMSError(f"Unexpected answer from {self.host}:{self.port}")
        if body.get("error"):
            raise LMSError(str(body["error"]))
        return body.get("result") or {}

    def fetch(self, url, timeout=15):
        """Download bytes (artwork). Credentials are only sent to the LMS host."""
        headers = self._auth() if url.startswith(self.base) else {}
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def abs_url(self, url):
        if not url:
            return ""
        if url.startswith(("http://", "https://")):
            return url
        return self.base + "/" + url.lstrip("/")

    def cover_url(self, art_id, size=300):
        return f"{self.base}/music/{art_id}/cover_{size}x{size}_o" if art_id not in (None, "") else ""

    def current_cover_url(self, player_id, stamp="", size=300):
        # The extra k= value only makes the URL unique per track for caching.
        return (f"{self.base}/music/current/cover_{size}x{size}_o"
                f"?player={urllib.parse.quote(str(player_id))}&k={urllib.parse.quote(str(stamp), safe='')}")

    def track_url(self, track_id):
        return f"{self.base}/music/{track_id}/download"

    # ------------------------------------------------------------------ server

    def server_status(self):
        r = self.request("", "serverstatus", 0, 100)
        players = []
        for p in r.get("players_loop") or []:
            players.append({
                "id": p.get("playerid", ""),
                "name": p.get("name", "Player"),
                "model": p.get("modelname") or p.get("model", ""),
                "connected": bool(_int(p.get("connected"), 1)),
                "power": bool(_int(p.get("power"), 1)),
            })
        return {
            "version": r.get("version", ""),
            "albums": _int(r.get("info total albums")),
            "artists": _int(r.get("info total artists")),
            "songs": _int(r.get("info total songs")),
            "scanning": bool(_int(r.get("rescan"))),
            "players": players,
        }

    def rescan(self):
        self.request("", "rescan")

    # ----------------------------------------------------------------- library

    @staticmethod
    def _filters(**kw):
        return [f"{k}:{v}" for k, v in kw.items() if v not in (None, "")]

    def artists(self, start, count, genre_id=None, search=None):
        r = self.request("", "artists", start, count,
                         *self._filters(genre_id=genre_id, search=search))
        items = [Item("artist", str(a.get("id")), a.get("artist", "Unknown artist"),
                      playable=True, browsable=True)
                 for a in r.get("artists_loop") or []]
        return items, _int(r.get("count"))

    def albums(self, start, count, artist_id=None, genre_id=None, year=None,
               sort="album", search=None):
        r = self.request("", "albums", start, count, "tags:aljyS", f"sort:{sort}",
                         *self._filters(artist_id=artist_id, genre_id=genre_id,
                                        year=year, search=search))
        items = []
        for a in r.get("albums_loop") or []:
            year_val = _int(a.get("year"))
            items.append(Item(
                "album", str(a.get("id")), a.get("album", "Unknown album"),
                subtitle=a.get("artist", ""),
                art=self.cover_url(a.get("artwork_track_id")),
                playable=True, browsable=True,
                extra={"year": year_val or "", "artist_id": a.get("artist_id")}))
        return items, _int(r.get("count"))

    def _track(self, t):
        duration = float(t.get("duration") or 0)
        art = self.abs_url(t.get("artwork_url")) or self.cover_url(t.get("coverid"), 100)
        return Item(
            "track", str(t.get("id")), t.get("title", "Unknown title"),
            subtitle=" · ".join(x for x in (t.get("artist"), t.get("album")) if x),
            art=art, playable=True,
            extra={"artist": t.get("artist", ""), "album": t.get("album", ""),
                   "duration": duration, "tracknum": _int(t.get("tracknum")),
                   "url": t.get("url", "")})

    def tracks(self, start, count, album_id=None, artist_id=None, genre_id=None,
               year=None, search=None, sort=None):
        if sort is None:
            sort = "tracknum" if album_id else ("albumtrack" if artist_id else "title")
        r = self.request("", "titles", start, count, "tags:adlcty", f"sort:{sort}",
                         *self._filters(album_id=album_id, artist_id=artist_id,
                                        genre_id=genre_id, year=year, search=search))
        return [self._track(t) for t in r.get("titles_loop") or []], _int(r.get("count"))

    def genres(self, start, count):
        r = self.request("", "genres", start, count)
        items = [Item("genre", str(g.get("id")), g.get("genre", "Unknown"),
                      playable=True, browsable=True)
                 for g in r.get("genres_loop") or []]
        return items, _int(r.get("count"))

    def years(self, start, count):
        r = self.request("", "years", start, count)
        items = [Item("year", str(y.get("year")), str(y.get("year") or "Unknown"),
                      playable=True, browsable=True)
                 for y in r.get("years_loop") or []]
        items.sort(key=lambda i: i.id, reverse=True)
        return items, _int(r.get("count"))

    def playlists(self, start, count, search=None):
        r = self.request("", "playlists", start, count, *self._filters(search=search))
        items = [Item("playlist", str(p.get("id")), p.get("playlist", "Playlist"),
                      playable=True, browsable=True)
                 for p in r.get("playlists_loop") or []]
        return items, _int(r.get("count"))

    def playlist_tracks(self, playlist_id, start, count):
        r = self.request("", "playlists", "tracks", start, count,
                         f"playlist_id:{playlist_id}", "tags:adlcKtyu")
        return [self._track(t) for t in r.get("playlisttracks_loop") or []], _int(r.get("count"))

    def search(self, term, limit=30):
        """Artists, albums and songs matching a term, in that order."""
        out = []
        artists, _ = self.artists(0, 10, search=term)
        for a in artists:
            a.subtitle = "Artist"
        out += artists
        albums, _ = self.albums(0, 20, search=term)
        for a in albums:
            a.subtitle = " · ".join(x for x in ("Album", a.subtitle) if x)
        out += albums
        tracks, _ = self.tracks(0, limit, search=term)
        out += tracks
        return out

    def song_info(self, track_id):
        """track_details() of one library track."""
        r = self.request("", "songinfo", 0, 100, f"track_id:{track_id}",
                         "tags:alc" + DETAIL_TAGS)
        info = {}
        for entry in r.get("songinfo_loop") or []:
            if isinstance(entry, dict):
                info.update(entry)
        return track_details(info)

    # ------------------------------------------- radio, apps, favorites (XMLBrowser)

    def _plugin_roots(self, command, loop):
        r = self.request("", command, 0, 200)
        items = []
        for p in r.get(loop) or []:
            cmd = p.get("cmd")
            if not cmd:
                continue
            items.append(Item("plugin", "", p.get("name", cmd), art=self.abs_url(p.get("icon")),
                              browsable=True,
                              extra={"cmd": cmd, "type": p.get("type", ""), "root": True}))
        return items, len(items)

    def radios(self, start=0, count=200):
        return self._plugin_roots("radios", "radioss_loop")

    def apps(self, start=0, count=200):
        return self._plugin_roots("apps", "appss_loop")

    def plugin_items(self, cmd, start, count, item_id=None, search=None, player=""):
        """Browse any XMLBrowser-style menu: radio, apps, favorites."""
        r = self.request(player, cmd, "items", start, count, "want_url:1",
                         *self._filters(item_id=item_id, search=search))
        items = []
        for e in r.get("loop_loop") or []:
            kind = e.get("type", "")
            has_items = bool(_int(e.get("hasitems")))
            audio = bool(_int(e.get("isaudio"))) or kind in ("audio", "playlist")
            items.append(Item(
                "plugin", str(e.get("id", "")), e.get("name") or e.get("title") or "",
                subtitle=e.get("line2") or e.get("subtext") or "",
                art=self.abs_url(e.get("image") or e.get("icon")),
                playable=audio,
                browsable=has_items or kind == "search",
                extra={"cmd": cmd, "type": kind, "url": e.get("url", "")}))
        return items, _int(r.get("count"), len(items))

    def favorites(self, start, count, item_id=None):
        return self.plugin_items("favorites", start, count, item_id=item_id)
