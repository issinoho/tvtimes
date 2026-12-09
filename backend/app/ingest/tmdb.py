"""TMDB search + detail fetching, adapted from ``tvdinner.tmdb`` /
``tvdinner.movietitle``.

Design rules kept from tvdinner:
  * never send ``year`` as a hard search filter — pick the best candidate
    client-side after a title-only search
  * strip an exact ``(YYYY)`` suffix before searching
  * when the source has no year at all, fall back to one embedded as a
    trailing "(YYYY)" on the title, so a same-titled remake doesn't win on
    TMDB's popularity sort (e.g. "The Longest Yard (1974)" vs. the 2005 remake)
  * prefer a textless, widest backdrop and an English, non-SVG, widest logo
  * a genuine no-match is cacheable; a request failure is not

Upgrade over tvdinner: one ``/{movie|tv}/{id}?append_to_response=credits,images``
call gets genres, cast, crew and images together.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

_BASE = "https://api.themoviedb.org/3"
_IMG = "https://image.tmdb.org/t/p"
BACKDROP = f"{_IMG}/w1280"
POSTER = f"{_IMG}/w500"
LOGO = f"{_IMG}/w500"

_YEAR_RE = re.compile(r"[(\[]?((?:19|20)\d{2})[)\]]?")
_TRAILING_YEAR_RE = re.compile(r"\s*[(\[]((?:19|20)\d{2})[)\]]\s*$")
_SEGMENT_SPLIT_RE = re.compile(r"\s[-|·–—]\s")  # noqa: RUF001 - en/em dash separators are intentional
_STRIP = " -()[]"
_MAX_CAST = 8
# Same-titled films a yearless search weighs against the programme's own
# description (one details call each, so kept small).
_MAX_CANDIDATES = 4
_WORD_RE = re.compile(r"[^\w]+")


class TmdbError(Exception):
    """A request/parse failure — the caller must NOT cache a negative."""


# --- title parsing (ported from movietitle.py) ------------------------------


def guess_title_year(text: str) -> tuple[str, str | None]:
    match = _YEAR_RE.search(text)
    if match is None:
        return text.strip(), None
    before = text[: match.start()].strip(_STRIP)
    after = text[match.end() :].strip(_STRIP)
    return (before or after or text.strip(_STRIP)), match.group(1)


def title_search_candidates(title: str) -> list[str]:
    segments = [s.strip() for s in _SEGMENT_SPLIT_RE.split(title) if s.strip()]
    candidates = [segments[0], title] if len(segments) > 1 else [title]
    seen: set[str] = set()
    out: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def strip_embedded_year(title: str, year: str | None) -> str:
    if year and title.endswith(f"({year})"):
        return title[: -(len(year) + 3)].rstrip()
    return title


def guess_trailing_year(title: str) -> tuple[str, str | None]:
    """A year the source embedded as a trailing "(YYYY)"/"[YYYY]" on the
    title, e.g. "The Longest Yard (1974)" — the fallback used when the feed's
    own ``<date>`` is missing, so a same-titled remake doesn't win on TMDB's
    popularity-sorted search.

    Deliberately narrow: the year must be the last, parenthesised token, so a
    title that's bare digits ("1917") or ends in an unparenthesised one
    ("Blade Runner 2049") has nothing to match and is returned unchanged.
    """
    match = _TRAILING_YEAR_RE.search(title)
    if not match:
        return title, None
    stripped = title[: match.start()].rstrip()
    return (stripped or title), match.group(1)


# --- fetching -------------------------------------------------------------------


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


async def _get(client: httpx.AsyncClient, path: str, token: str, **params: str) -> Any:
    try:
        resp = await client.get(
            f"{_BASE}{path}", params=params, headers=_headers(token), timeout=10.0
        )
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TmdbError(f"TMDB {path} failed: {exc.__class__.__name__}") from exc


# Feed metadata routinely disagrees with TMDB's release year by a year or so
# (copyright vs. release, festival vs. wide). Within this window we trust the
# closest-year candidate; beyond it we fall back to TMDB's own ranking so a
# badly-wrong feed year can't drag the match to some obscure same-titled film.
_YEAR_TOLERANCE = 2


def _by_year(media_type: str, results: list[dict[str, Any]], want: int) -> dict[str, Any] | None:
    """The result closest to ``want``, if one is within ``_YEAR_TOLERANCE``."""
    date_field = "release_date" if media_type == "movie" else "first_air_date"
    dated = [
        (abs(int(str(r.get(date_field, ""))[:4]) - want), r)
        for r in results
        if str(r.get(date_field, ""))[:4].isdigit()
    ]
    if dated:
        diff, closest = min(dated, key=lambda t: t[0])  # ties keep TMDB's order
        if diff <= _YEAR_TOLERANCE:
            return closest
    return None


async def _results(
    client: httpx.AsyncClient, media_type: str, title: str, year: str | None, token: str
) -> tuple[str, str | None, list[dict[str, Any]]]:
    if not year:
        title, year = guess_trailing_year(title)
    query = strip_embedded_year(title, year)
    payload = await _get(client, f"/search/{media_type}", token, query=query)
    return query, year, payload.get("results") or []


async def search(
    client: httpx.AsyncClient, media_type: str, title: str, year: str | None, token: str
) -> dict[str, Any] | None:
    """Best result dict, or None for a genuine no-match. Raises TmdbError on a
    request failure."""
    _query, year, results = await _results(client, media_type, title, year, token)
    if not results:
        return None
    want = int(year) if year and year.isdigit() else None
    return (_by_year(media_type, results, want) if want is not None else None) or results[0]


def _fold(text: str) -> str:
    """Lower case, accents and punctuation gone, words single-spaced, padded
    with a space each side so ``in`` matches whole words only."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return f" {_WORD_RE.sub(' ', plain.casefold()).strip()} "


def _result_title(result: dict[str, Any]) -> str:
    return str(result.get("title") or result.get("name") or "")


def corroboration(
    media_type: str, result: dict[str, Any], detail: dict[str, Any], hint: str
) -> int:
    """How many of a match's own facts the programme's text (its description
    and director) mentions: each director and top-billed cast member named in
    full, and the release year. 0 = nothing backs the match up."""
    text = _fold(hint)
    credits = detail.get("credits") or {}
    names = {
        c["name"]
        for c in credits.get("crew") or []
        if c.get("job") in ("Director", "Series Director") and c.get("name")
    }
    names |= {c["name"] for c in (credits.get("cast") or [])[:_MAX_CAST] if c.get("name")}
    # Full names only: "Cher" or "Bob" alone would match too much prose.
    score = sum(1 for n in names if " " in (f := _fold(n).strip()) and f" {f} " in text)
    date_field = "release_date" if media_type == "movie" else "first_air_date"
    year = str(detail.get(date_field) or result.get(date_field) or "")[:4]
    if year.isdigit() and f" {year} " in text:
        score += 1
    return score


@dataclass(slots=True)
class Match:
    result: dict[str, Any]
    detail: dict[str, Any]
    #: Backed by the programme itself: its year, or its description naming
    #: the film's people or year. False = TMDB's top hit for the title, a
    #: guess (the 1996 Nutty Professor for the 1963 one).
    confirmed: bool


async def match(
    client: httpx.AsyncClient,
    media_type: str,
    title: str,
    year: str | None,
    token: str,
    *,
    hint: str | None = None,
    pace: Callable[[], Awaitable[None]] | None = None,
) -> Match | None:
    """``search`` plus the details call, and for a programme with no year a
    look at every same-titled result: the one whose director, cast or year
    the ``hint`` (the programme's description and director) names wins.
    None for a genuine no-match; raises TmdbError on a request failure.
    ``pace`` is awaited before each request after the search."""

    async def detail_of(result: dict[str, Any]) -> dict[str, Any]:
        if pace is not None:
            await pace()
        return await details(client, media_type, int(result["id"]), token)

    query, year, results = await _results(client, media_type, title, year, token)
    if not results:
        return None
    want = int(year) if year and year.isdigit() else None
    if want is not None:
        if (by_year := _by_year(media_type, results, want)) is not None:
            return Match(by_year, await detail_of(by_year), confirmed=True)
        return Match(results[0], await detail_of(results[0]), confirmed=False)

    if not hint:
        return Match(results[0], await detail_of(results[0]), confirmed=False)
    wanted = _fold(query)
    same = [r for r in results if _fold(_result_title(r)) == wanted][:_MAX_CANDIDATES]
    if results[0] not in same:
        same = [results[0], *same][:_MAX_CANDIDATES]
    scored = []
    for r in same:
        d = await detail_of(r)
        scored.append((corroboration(media_type, r, d, hint), r, d))
    best = max(s for s, _r, _d in scored)
    winners = [(r, d) for s, r, d in scored if s == best]
    if best > 0 and len(winners) == 1:
        return Match(*winners[0], confirmed=True)
    _s, r, d = scored[0]  # results[0]: TMDB's own ranking
    return Match(r, d, confirmed=False)


async def details(
    client: httpx.AsyncClient, media_type: str, tmdb_id: int, token: str
) -> dict[str, Any]:
    data: dict[str, Any] = await _get(
        client, f"/{media_type}/{tmdb_id}", token, append_to_response="credits,images"
    )
    return data


def _best_backdrop(images: dict[str, Any], fallback: str | None) -> str | None:
    backdrops = images.get("backdrops") or []
    if not backdrops:
        return fallback
    textless = [b for b in backdrops if b.get("iso_639_1") is None]
    best = max(textless or backdrops, key=lambda b: b.get("width") or 0)
    return best.get("file_path") or fallback


def _best_logo(images: dict[str, Any]) -> str | None:
    logos = [
        logo
        for logo in (images.get("logos") or [])
        if not str(logo.get("file_path")).endswith(".svg")
    ]
    if not logos:
        return None
    english = [logo for logo in logos if logo.get("iso_639_1") == "en"]
    path = max(english or logos, key=lambda logo: logo.get("width") or 0).get("file_path")
    return path if isinstance(path, str) else None


@dataclass(slots=True)
class Enrichment:
    tmdb_id: int
    title: str
    release_year: str | None
    overview: str | None
    tagline: str | None
    rating: float | None
    runtime: int | None
    director: str | None
    genres: list[str] = field(default_factory=list)
    cast: list[dict[str, str]] = field(default_factory=list)
    backdrop_url: str | None = None
    poster_url: str | None = None
    logo_url: str | None = None


def build_enrichment(media_type: str, result: dict[str, Any], detail: dict[str, Any]) -> Enrichment:
    date_field = "release_date" if media_type == "movie" else "first_air_date"
    year_raw = str(detail.get(date_field) or result.get(date_field) or "")[:4]
    crew = (detail.get("credits") or {}).get("crew") or []
    directors = [
        c["name"] for c in crew if c.get("job") in ("Director", "Series Director") and c.get("name")
    ]
    cast_raw = ((detail.get("credits") or {}).get("cast") or [])[:_MAX_CAST]
    images = detail.get("images") or {}
    vote = detail.get("vote_average") or result.get("vote_average")
    backdrop = _best_backdrop(images, result.get("backdrop_path"))
    logo = _best_logo(images)
    poster = detail.get("poster_path") or result.get("poster_path")
    name = (
        detail.get("title") or detail.get("name") or result.get("title") or result.get("name") or ""
    )

    return Enrichment(
        tmdb_id=int(detail.get("id") or result["id"]),
        title=str(name),
        release_year=year_raw if year_raw.isdigit() else None,
        overview=(detail.get("overview") or result.get("overview") or None),
        tagline=(detail.get("tagline") or None),
        rating=round(float(vote), 1) if isinstance(vote, int | float) and vote else None,
        runtime=(detail.get("runtime") or (detail.get("episode_run_time") or [None])[0]),
        director=", ".join(directors) or None,
        genres=[g["name"] for g in (detail.get("genres") or []) if g.get("name")],
        cast=[
            {"name": c["name"], "character": c.get("character") or ""}
            for c in cast_raw
            if c.get("name")
        ],
        backdrop_url=f"{BACKDROP}{backdrop}" if backdrop else None,
        poster_url=f"{POSTER}{poster}" if poster else None,
        logo_url=f"{LOGO}{logo}" if logo else None,
    )
