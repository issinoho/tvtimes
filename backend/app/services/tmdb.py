"""TMDB token management, the enrichment cache, and hero assembly."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import decrypt, encrypt
from app.ingest import tmdb as client
from app.ingest.tmdb import TmdbError
from app.ingest.xmltv import normalize_name
from app.logging import get_logger
from app.models.epg import Programme
from app.models.source import Channel
from app.models.tenant import Tenant
from app.models.tmdb import MediaType, TmdbEnrichment

_log = get_logger("services.tmdb")

CACHE_TTL = timedelta(days=30)
_WINDOW_FUTURE = timedelta(days=7)
_MAX_PER_REFRESH = 250

# Gentle client-side pacing (TMDB tolerates ~50/s; one worker, be nice).
_MIN_INTERVAL = 0.06
_last_call = 0.0
_pace_lock = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(UTC)


# --- token ---------------------------------------------------------------------


async def set_token(session: AsyncSession, tenant_id: uuid.UUID, raw_token: str) -> None:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise ValueError("unknown tenant")
    tenant.tmdb_token_encrypted = encrypt(raw_token.strip())


async def clear_token(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is not None:
        tenant.tmdb_token_encrypted = None


async def token_for(session: AsyncSession, tenant_id: uuid.UUID) -> str | None:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or not tenant.tmdb_token_encrypted:
        return None
    try:
        return decrypt(tenant.tmdb_token_encrypted)
    except ValueError:  # pragma: no cover - key rotation
        return None


async def token_looks_valid(raw_token: str) -> bool:
    """A cheap /authentication ping so the Settings UI can confirm the key."""
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            resp = await c.get(
                "https://api.themoviedb.org/3/authentication",
                headers={"Authorization": f"Bearer {raw_token.strip()}"},
            )
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


# --- enrichment cache --------------------------------------------------------


async def _paced() -> None:
    global _last_call
    async with _pace_lock:
        loop = asyncio.get_running_loop()
        wait = _MIN_INTERVAL - (loop.time() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = loop.time()


def cache_key(title: str, year: str | None, hint: str | None = None) -> tuple[str, str]:
    """The (query_key, query_year) a programme maps to in ``tmdb_enrichment``.
    Shared with ``services.epg`` and ``services.exports`` so they join on the
    same key; for a programme, use ``programme_key``.

    Falls back to a year embedded in the title itself (e.g. "The Longest
    Yard (1974)") when the source's own ``<date>`` is missing — see
    ``app.ingest.tmdb.guess_trailing_year``. ``client.search`` applies the
    same fallback, so the two stay in step.

    With no year at all, a film's ``hint`` (``film_hint``) picks the match
    (``client.match``), so the hint is part of the key: ``~`` and 7 hex
    digits of its hash, where the year would go. Two channels showing
    different films of one title then get a row each."""
    if not year:
        title, year = client.guess_trailing_year(title)
    if not year and hint:
        year = "~" + hashlib.sha1(hint.encode()).hexdigest()[:7]
    return normalize_name(title)[:300], (year or "")


def film_hint(is_movie: bool, description: str | None, director: str | None) -> str | None:
    """The text a yearless film's TMDB match is checked against: its
    description and director. None for series (their descriptions change
    every episode) and for a film with neither."""
    if not is_movie:
        return None
    return "\n".join(t for t in (description, director) if t) or None


def programme_key(p: Programme) -> tuple[str, str]:
    return cache_key(p.title, p.year, film_hint(p.is_movie, p.description, p.director))


async def _lookup(
    session: AsyncSession, media: MediaType, key: str, year_key: str
) -> TmdbEnrichment | None:
    row: TmdbEnrichment | None = await session.scalar(
        select(TmdbEnrichment).where(
            TmdbEnrichment.media_type == media,
            TmdbEnrichment.query_key == key,
            TmdbEnrichment.query_year == year_key,
        )
    )
    return row


async def enrich_one(
    session: AsyncSession,
    *,
    media_type: MediaType,
    title: str,
    year: str | None,
    token: str,
    http: httpx.AsyncClient,
    hint: str | None = None,
    force: bool = False,
) -> TmdbEnrichment | None:
    """Return a fresh cache row for ``title``, fetching from TMDB on a miss.
    Returns None only on a hard request failure (never cached). ``hint``:
    ``film_hint``, for a yearless film."""
    key, year_key = cache_key(title, year, hint)
    row = await _lookup(session, media_type, key, year_key)
    if row is not None and not force and _now() - row.fetched_at < CACHE_TTL:
        return row

    try:
        await _paced()
        found = await client.match(
            http, media_type.value, title, year, token, hint=hint, pace=_paced
        )
    except TmdbError as exc:
        _log.warning("tmdb.fetch_failed", title=title, error=str(exc))
        return None

    if row is None:
        row = TmdbEnrichment(media_type=media_type, query_key=key, query_year=year_key)
        session.add(row)
    row.fetched_at = _now()

    if found is None:
        row.negative = True
        row.confirmed = False
        row.tmdb_id = None
        return row

    e = client.build_enrichment(media_type.value, found.result, found.detail)
    row.negative = False
    row.confirmed = found.confirmed
    row.tmdb_id = e.tmdb_id
    row.title = e.title
    row.release_year = e.release_year
    row.overview = e.overview
    row.tagline = e.tagline
    row.rating = e.rating
    row.runtime = e.runtime
    row.director = e.director
    row.genres = e.genres
    row.cast = list(e.cast)
    row.backdrop_url = e.backdrop_url
    row.poster_url = e.poster_url
    row.logo_url = e.logo_url
    return row


# --- background window pass -------------------------------------------------


async def enrich_epg_window(session: AsyncSession, tenant_id: uuid.UUID, token: str) -> int:
    """Warm the cache for distinct titles airing in the next week."""
    now = _now()
    rows = await session.scalars(
        select(Programme)
        .where(
            Programme.tenant_id == tenant_id,
            Programme.start_utc >= now - timedelta(hours=6),
            Programme.start_utc <= now + _WINDOW_FUTURE,
        )
        .order_by(Programme.start_utc)
    )
    seen: set[tuple[str, str, str]] = set()
    done = 0
    async with httpx.AsyncClient() as http:
        for p in rows:
            media = MediaType.movie if p.is_movie else MediaType.tv
            hint = film_hint(p.is_movie, p.description, p.director)
            key, year_key = cache_key(p.title, p.year, hint)
            sig = (media.value, key, year_key)
            if not key or sig in seen:
                continue
            seen.add(sig)
            await enrich_one(
                session,
                media_type=media,
                title=p.title,
                year=p.year,
                token=token,
                http=http,
                hint=hint,
            )
            done += 1
            if done >= _MAX_PER_REFRESH:
                break
            if done % 25 == 0:
                await session.flush()
    _log.info("tmdb.window_enriched", tenant_id=str(tenant_id), titles=done)
    return done


# --- hero --------------------------------------------------------------------


async def art_for(session: AsyncSession, programme: Programme) -> str | None:
    """A poster (else backdrop) URL for ``programme`` from the enrichment cache,
    or None if it was never enriched or matched nothing. Always a stable
    ``https://image.tmdb.org`` URL — safe to hand to a notifier as an
    attachment. No freshness check (a slightly stale image URL is fine) and it
    never triggers a fetch."""
    media = MediaType.movie if programme.is_movie else MediaType.tv
    key, year_key = programme_key(programme)
    row = await _lookup(session, media, key, year_key)
    if row is None or row.negative:
        return None
    return row.poster_url or row.backdrop_url


@dataclass(slots=True)
class Hero:
    programme: Programme
    channel: Channel
    enrichment: TmdbEnrichment | None
    tmdb_connected: bool
    enriching: bool


async def hero_for(
    session: AsyncSession, tenant_id: uuid.UUID, programme_id: uuid.UUID
) -> Hero | None:
    programme = await session.get(Programme, programme_id)
    if programme is None or programme.tenant_id != tenant_id:
        return None
    channel = await session.get(Channel, programme.channel_id)
    if channel is None:
        return None

    token = await token_for(session, tenant_id)
    media = MediaType.movie if programme.is_movie else MediaType.tv
    key, year_key = programme_key(programme)
    row = await _lookup(session, media, key, year_key)
    fresh = row is not None and _now() - row.fetched_at < CACHE_TTL
    return Hero(
        programme=programme,
        channel=channel,
        enrichment=row if fresh else None,
        tmdb_connected=token is not None,
        enriching=token is not None and not fresh,
    )


async def artwork_for(
    session: AsyncSession, programmes: Sequence[Programme]
) -> dict[uuid.UUID, str]:
    """Cached artwork URL per programme id, for the programmes that have one.

    One query for the whole batch, and **cache-only**: a programme with no
    enrichment row is simply absent from the result. That is the point --
    callers are list endpoints rendering dozens of rows at once, and making
    them trigger enrichment would turn one page load into dozens of TMDB
    fetches. The cache is warmed ahead of time by ``enrich_epg_window``.

    Backdrops first: these are used as a wash behind wide, short cards, which
    a 16:9 backdrop fills and a 2:3 poster does not. Poster is the fallback so
    a row TMDB matched but has no backdrop for still gets something.

    Unlike ``hero_for`` this ignores ``CACHE_TTL``. A month-old backdrop is
    still the right image, and it is decoration rather than data -- dropping
    it on expiry would blank the card for no gain, and the warm-up refreshes
    rows anyway.
    """
    if not programmes:
        return {}
    keyed = {
        p.id: (MediaType.movie if p.is_movie else MediaType.tv, *programme_key(p))
        for p in programmes
    }
    rows = await session.scalars(
        select(TmdbEnrichment).where(
            TmdbEnrichment.query_key.in_({key for _m, key, _y in keyed.values()}),
            TmdbEnrichment.negative.is_(False),
        )
    )
    art = {(r.media_type, r.query_key, r.query_year): r.backdrop_url or r.poster_url for r in rows}
    return {pid: url for pid, k in keyed.items() if (url := art.get(k)) is not None}


@dataclass(slots=True, frozen=True)
class FilmArt:
    poster_url: str | None
    release_year: str | None
    confirmed: bool


async def film_art(
    session: AsyncSession, keys: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], FilmArt]:
    """Cached TMDB poster, year and confidence per film, keyed by
    ``programme_key``, for the keys TMDB matched.

    For the XMLTV export: a film's own ``<icon>`` from the source is often a
    frame grab, where players (radiotimes, tvdinner) show it in a portrait
    poster slot; and a source that sends no year leaves the title bare.
    ``confirmed`` says whether the match can be trusted over the source.
    Cache-only and TTL-blind, like ``artwork_for``: one query, and the
    warm-up (``enrich_epg_window``) is what fills the cache.
    """
    wanted = set(keys)
    wanted.discard(("", ""))
    if not wanted:
        return {}
    rows = await session.scalars(
        select(TmdbEnrichment).where(
            TmdbEnrichment.media_type == MediaType.movie,
            TmdbEnrichment.query_key.in_({key for key, _y in wanted}),
            TmdbEnrichment.negative.is_(False),
        )
    )
    return {
        (r.query_key, r.query_year): FilmArt(r.poster_url, r.release_year, r.confirmed)
        for r in rows
        if (r.query_key, r.query_year) in wanted
    }


async def enrich_programme(
    session: AsyncSession, tenant_id: uuid.UUID, programme_id: uuid.UUID
) -> None:
    """On-demand single enrichment (queued when a hero is opened cold)."""
    programme = await session.get(Programme, programme_id)
    if programme is None or programme.tenant_id != tenant_id:
        return
    token = await token_for(session, tenant_id)
    if token is None:
        return
    media = MediaType.movie if programme.is_movie else MediaType.tv
    async with httpx.AsyncClient() as http:
        await enrich_one(
            session,
            media_type=media,
            title=programme.title,
            year=programme.year,
            token=token,
            http=http,
            hint=film_hint(programme.is_movie, programme.description, programme.director),
        )
