"""The Now Playing panel: slides up over the browser when the artwork in the
player bar is clicked. Large cover, what is known about the song, and links
to Wikipedia for the artist, the album and the genre.

It costs nothing while closed: the window only calls update() when the panel
is open, and Wikipedia is only asked about what is actually shown."""

from gi.repository import Adw, GLib, Gtk, Pango

from . import wiki
from .lms import Item
from .pages import Cover, _flat_button
from .util import run_async


def _heading(text):
    label = Gtk.Label(label=text, xalign=0)
    label.add_css_class("heading")
    return label


class NowPlaying(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self._key = None          # what is on show: (player, track, title, artist, album)
        self._links = {}          # (kind, name) -> button that opens its Wikipedia page
        self._urls = {}           # (kind, name) -> resolved page URL
        self.add_css_class("background")

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Now Playing"))
        close = Gtk.Button(icon_name="go-down-symbolic", tooltip_text="Close (Esc)")
        close.connect("clicked", lambda _b: win.show_now_playing(False))
        header.pack_start(close)
        self.close_btn = close
        self.append(header)

        self.cover = Cover(280)
        self.cover.set_valign(Gtk.Align.START)
        self.title = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                               wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=28)
        self.title.add_css_class("title-2")
        self.artist = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=32)
        self.artist.add_css_class("title-4")
        self.album = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                               wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=36)
        self.album.add_css_class("kora-dim")
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.START)
        left.append(self.cover)
        self.title.set_margin_top(12)
        for label in (self.title, self.artist, self.album):
            left.append(label)

        # About the artist: the opening lines of the Wikipedia article.
        self.about_title = _heading("")
        self.about_text = Gtk.Label(xalign=0, wrap=True, selectable=True,
                                    wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.about_link = Gtk.Label(xalign=0, use_markup=True)
        self.about_link.add_css_class("kora-small")
        self.about = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False)
        for widget in (self.about_title, self.about_text, self.about_link):
            self.about.append(widget)

        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.rows.add_css_class("boxed-list")
        self.nothing = Adw.StatusPage(icon_name="audio-x-generic-symbolic",
                                      title="Nothing playing", visible=False)
        self.nothing.add_css_class("compact")
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, hexpand=True,
                        valign=Gtk.Align.START)
        right.append(self.rows)
        right.append(self.about)

        # Side by side in a wide window, stacked in a narrow one (the window's
        # breakpoints flip the orientation).
        self.columns = Gtk.Box(spacing=32, margin_top=24, margin_bottom=32,
                               margin_start=18, margin_end=18)
        self.columns.append(left)
        self.columns.append(right)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self.columns)
        body.append(self.nothing)
        scroller = Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=980, child=body), vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.append(scroller)

        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        keys.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string("Escape"),
            Gtk.CallbackAction.new(lambda *_a: win.close_now_playing())))
        self.add_controller(keys)

    # ----------------------------------------------------------------- update

    def update(self, player, st):
        """Show the track in st. Cheap to call on every poll: it only does
        something when the track changes."""
        has_track = bool(st["count"]) and bool(st["title"])
        key = (player.id, st["track_id"], st["title"], st["artist"], st["album"]) if has_track else ()
        if key == self._key:
            return
        self._key = key
        self.columns.set_visible(has_track)
        self.nothing.set_visible(not has_track)
        self.about.set_visible(False)
        self._links, self._urls = {}, {}
        if not has_track:
            self.nothing.set_description(player.name)
            self.cover.show_art(self.win.art, "")
            self._fill(st, {})
            return
        self.title.set_label(st["title"])
        self.artist.set_label(st["artist"])
        self.artist.set_visible(bool(st["artist"]))
        self.album.set_label(st["album"])
        self.album.set_visible(bool(st["album"]))
        art = st["art"].replace("cover_300x300_o", "cover_500x500_o")
        self.cover.show_art(self.win.art, art)

        details = st.get("details")
        self._fill(st, details or {})
        track_id = st["track_id"]
        client = self.win.client
        if details is None and client is not None and track_id and not track_id.startswith("-"):
            # The built-in output keeps its own queue and does not carry the
            # genre and the rest: ask the server once per track.
            def loaded(info):
                if key == self._key:
                    self._fill(st, info)
            run_async(lambda: client.song_info(track_id), loaded,
                      lambda _exc: None)
        if st["artist"]:
            self._look_up("artist", st["artist"], key)
        if st["album"]:
            self._look_up("album", st["album"], key, artist=wiki.lead_artist(st["artist"]))

    def _fill(self, st, details):
        """(Re)build the fact rows."""
        self.rows.remove_all()
        self._links = {}
        artist, album = st["artist"], st["album"]
        if artist:
            library = None
            if details.get("artist_id"):
                library = Item("artist", details["artist_id"], wiki.lead_artist(artist),
                               playable=True, browsable=True)
            self._row("Artist", artist, ("artist", artist), library)
        if album:
            library = None
            if details.get("album_id"):
                art = ""
                if self.win.client is not None:
                    art = self.win.client.cover_url(details.get("coverid"))
                library = Item("album", details["album_id"], album, subtitle=artist, art=art,
                               playable=True, browsable=True,
                               extra={"year": details.get("year") or ""})
            self._row("Album", album, ("album", album), library)
        for genre in (details.get("genres") or [])[:4]:
            self._row("Genre", genre, ("genre", genre))
            self._look_up("genre", genre, self._key)
        if details.get("year"):
            self._row("Year", str(details["year"]))
        if details.get("quality"):
            self._row("Format", details["quality"])
        self.rows.set_visible(self.rows.get_first_child() is not None)

    def _row(self, label, value, link=None, library=None):
        row = Adw.ActionRow(title=label, subtitle=GLib.markup_escape_text(value))
        row.add_css_class("property")
        row.set_subtitle_selectable(True)
        win = self.win
        if library is not None:
            show = _flat_button("folder-music-symbolic", "Show in the library")
            show.connect("clicked", lambda _b: win.show_in_library(library))
            row.add_suffix(show)
        if link is not None:
            kind, name = link
            button = Gtk.Button(label="Wikipedia", valign=Gtk.Align.CENTER,
                                tooltip_text=f"Look up {name} on Wikipedia")
            button.add_css_class("flat")
            button.url = self._urls.get(link) or wiki.search_url(
                name if kind != "genre" else f"{name} music")
            button.connect("clicked", lambda b: win.open_uri(b.url))
            row.add_suffix(button)
            self._links[link] = button
        self.rows.append(row)

    # -------------------------------------------------------------- Wikipedia

    def _look_up(self, kind, name, key, artist=""):
        """Swap the plain search link for the real article when there is one."""
        if (kind, name) in self._urls:
            return
        names = [name]
        if kind == "artist" and wiki.lead_artist(name) not in names:
            names.append(wiki.lead_artist(name))

        def work():
            for candidate in names:
                found = wiki.lookup(kind, candidate, artist)
                if found is not None:
                    return found
            return None

        def found(page):
            if key != self._key or page is None:
                return
            self._urls[(kind, name)] = page["url"]
            button = self._links.get((kind, name))
            if button is not None:
                button.url = page["url"]
                button.set_tooltip_text(f"{page['title']} on Wikipedia")
            if kind == "artist":
                self.about_title.set_label(f"About {page['title']}")
                self.about_text.set_label(page["extract"])
                self.about_link.set_markup(
                    f'<a href="{GLib.markup_escape_text(page["url"])}">Read more on Wikipedia</a>')
                self.about.set_visible(True)
        run_async(work, found, lambda _exc: None)
