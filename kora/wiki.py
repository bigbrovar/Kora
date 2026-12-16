"""Wikipedia lookups for the Now Playing panel.

Pure standard library, no GTK imports. lookup() blocks on the network and is
meant to be called from a worker thread.

A name alone is ambiguous (Genesis, Prince, Kora...), so lookup() asks for a
handful of likely page titles in one request and only accepts a page whose
opening lines read like the right kind of thing. When nothing convincing
comes back the caller falls back to search_url(), which needs no request.
"""

import json
import re
import urllib.parse
import urllib.request
from functools import lru_cache

from . import __version__

LANG = "en"
USER_AGENT = f"Kora/{__version__} (desktop music player for Lyrion Music Server)"

# kind -> (page titles to try, in order; words one of which must appear early on)
KINDS = {
    "artist": (
        ("{name}", "{name} (band)", "{name} (musician)", "{name} (singer)",
         "{name} (rapper)", "{name} (group)", "{name} (composer)", "{name} (DJ)"),
        r"music|singer|band|rapper|songwriter|composer|vocalist|orchestra|ensemble|choir|duo|trio"
        r"|quartet|DJ|disc jockey|record producer|pianist|guitarist|drummer|bassist|violinist"
        r"|saxophonist|trumpeter|conductor"),
    "album": (
        ("{name} ({artist} album)", "{name} (album)", "{name} (EP)", "{name}"),
        r"album|EP|extended play|soundtrack|mixtape|compilation|recording"),
    "genre": (
        ("{name} music", "{name} (music)", "{name} (genre)", "{name}"),
        r"music|genre"),
}
NOBODY = {"", "various artists", "various", "unknown", "unknown artist", "no artist",
          "unknown album", "no album"}


def search_url(text):
    """A Wikipedia search for text. Goes straight to the page on an exact match."""
    return (f"https://{LANG}.wikipedia.org/wiki/Special:Search?search="
            + urllib.parse.quote(text.strip()))


def lead_artist(name):
    """The first artist of a credit such as "A feat. B" or "A, B"."""
    return re.split(r"\s*(?:,|;|/|\bfeat\.?\s|\bft\.?\s|\bfeaturing\s)", name, maxsplit=1,
                    flags=re.IGNORECASE)[0].strip()


def _shorten(text, limit=700):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:stop + 1] if stop > limit // 3 else cut.rstrip() + "…"


def pick(kind, titles, artist, answer):
    """Choose a page from a MediaWiki query answer; None if none convinces."""
    query = (answer or {}).get("query") or {}
    moved = {}
    for step in ("normalized", "redirects"):
        for entry in query.get(step) or []:
            moved[entry.get("from")] = entry.get("to")
    pages = {p.get("title"): p for p in query.get("pages") or []}
    words = re.compile(r"\b(?:" + KINDS[kind][1] + r")", re.IGNORECASE)
    for title in titles:
        for _hop in range(4):               # follow normalisation, then redirects
            if title not in moved:
                break
            title = moved[title]
        page = pages.get(title)
        if not page or page.get("missing") or page.get("invalid"):
            continue
        if "disambiguation" in (page.get("pageprops") or {}):
            continue
        extract = (page.get("extract") or "").strip()
        opening = extract[:400]
        if not extract or not words.search(opening):
            continue
        # An album title on its own says little: insist that the artist is named.
        if kind == "album" and artist and artist.lower() not in opening.lower():
            continue
        url = page.get("fullurl") or (f"https://{LANG}.wikipedia.org/wiki/"
                                      + urllib.parse.quote(title.replace(" ", "_")))
        return {"title": page.get("title", title), "url": url, "extract": _shorten(extract)}
    return None


@lru_cache(maxsize=256)
def lookup(kind, name, artist="", timeout=8):
    """{"title", "url", "extract"} for an artist, album or genre, or None.
    Raises OSError when Wikipedia cannot be reached (and that is not cached)."""
    name = " ".join(name.replace("|", " ").split())
    artist = " ".join(artist.replace("|", " ").split())
    if name.lower() in NOBODY:
        return None
    titles = []
    for pattern in KINDS[kind][0]:
        if "{artist}" in pattern and not artist:
            continue
        title = pattern.format(name=name, artist=artist)
        if title not in titles:
            titles.append(title)
    params = urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": 2, "redirects": 1,
        "prop": "extracts|info|pageprops", "exintro": 1, "explaintext": 1, "exlimit": "max",
        "inprop": "url", "ppprop": "disambiguation", "titles": "|".join(titles)})
    req = urllib.request.Request(f"https://{LANG}.wikipedia.org/w/api.php?{params}",
                                 headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        try:
            answer = json.loads(resp.read().decode("utf-8", "replace"))
        except ValueError:
            return None
    return pick(kind, tuple(titles), artist, answer)
