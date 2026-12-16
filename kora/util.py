"""Thread helpers and the artwork cache."""

import traceback
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from gi.repository import Gdk, GLib

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="kora")
_art_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kora-art")


def _idle(fn, *args):
    def run():
        try:
            fn(*args)
        except Exception:  # never let a callback kill the idle source silently
            traceback.print_exc()
        return False
    GLib.idle_add(run)


def run_async(work, done=None, failed=None, pool=None):
    """Run work() on a thread; deliver the result or the exception on the
    GTK main loop."""
    def job():
        try:
            result = work()
        except Exception as exc:  # reported to the UI, not swallowed
            if failed is not None:
                _idle(failed, exc)
            else:
                traceback.print_exc()
            return
        if done is not None:
            _idle(done, result)
    (pool or _pool).submit(job)


def weak(method):
    """Wrap a bound method of a GObject so that connecting it to a signal
    does not keep the object alive. A page that hands self.method to one of
    its own child widgets is otherwise never freed: the child holds the
    callback, the callback holds the page, the page holds the child, and
    Python's garbage collector cannot see through the GTK side of that loop.

    This uses GObject's weak reference and not the weakref module: PyGObject
    frees and recreates the Python wrapper of a live widget at will, so a
    Python weakref to it dies almost at once."""
    ref = method.__self__.weak_ref()
    func = method.__func__

    def call(*args):
        obj = ref()
        return func(obj, *args) if obj is not None else None
    return call


def fmt_time(seconds):
    seconds = int(max(0, seconds or 0))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


class ArtCache:
    """In-memory LRU of decoded artwork, fetched and decoded off the main
    thread. Bounded by decoded size and not by count: a 500 px cover costs
    25 times what a 100 px thumbnail does."""

    def __init__(self, budget=64 * 1024 * 1024):
        self.budget = budget
        self.client = None
        self._textures = OrderedDict()     # url -> (texture, bytes)
        self._bytes = 0
        self._waiting = {}                 # url -> callbacks
        self._gen = 0

    def set_client(self, client):
        self.client = client
        self._gen += 1
        self._textures.clear()
        self._bytes = 0
        self._waiting.clear()

    def get(self, url):
        entry = self._textures.get(url)
        if entry is None:
            return None
        self._textures.move_to_end(url)
        return entry[0]

    def load(self, url, callback):
        """callback(texture_or_None) always runs on the main loop."""
        if not url or self.client is None:
            callback(None)
            return
        tex = self.get(url)
        if tex is not None:
            callback(tex)
            return
        if url in self._waiting:
            self._waiting[url].append(callback)
            return
        self._waiting[url] = [callback]
        client, gen = self.client, self._gen

        def work():
            # Nobody is waiting any more (the row scrolled away before a
            # worker got to it): skip the download altogether.
            if gen != self._gen or url not in self._waiting:
                return None
            return Gdk.Texture.new_from_bytes(GLib.Bytes.new(client.fetch(url)))
        run_async(work,
                  lambda tex: self._finish(gen, url, tex),
                  lambda _exc: self._finish(gen, url, None),
                  pool=_art_pool)

    def cancel(self, url, callback):
        """Withdraw a callback passed to load() that has not run yet."""
        waiting = self._waiting.get(url)
        if not waiting:
            return
        try:
            waiting.remove(callback)
        except ValueError:
            return
        if not waiting:
            del self._waiting[url]

    def _finish(self, gen, url, tex):
        if gen != self._gen:
            return
        if tex is not None and url not in self._textures:
            size = tex.get_width() * tex.get_height() * 4
            self._textures[url] = (tex, size)
            self._bytes += size
            while self._bytes > self.budget and len(self._textures) > 1:
                _url, (_tex, freed) = self._textures.popitem(last=False)
                self._bytes -= freed
        for cb in self._waiting.pop(url, []):
            cb(tex)
