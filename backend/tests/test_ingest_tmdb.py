from __future__ import annotations

import respx
from app.ingest.tmdb import (
    _best_backdrop,
    _best_logo,
    build_enrichment,
    corroboration,
    guess_title_year,
    guess_trailing_year,
    match,
    search,
    strip_embedded_year,
    title_search_candidates,
)
from httpx import AsyncClient, Response


def test_guess_title_year() -> None:
    assert guess_title_year("His Girl Friday (1940)") == ("His Girl Friday", "1940")
    # year first -> everything after it is returned; title_search_candidates trims it
    assert guess_title_year("1940 - His Girl Friday - Cary Grant") == (
        "His Girl Friday - Cary Grant",
        "1940",
    )
    assert guess_title_year("No year here") == ("No year here", None)


def test_guess_trailing_year() -> None:
    assert guess_trailing_year("The Longest Yard (1974)") == ("The Longest Yard", "1974")
    assert guess_trailing_year("The Longest Yard [1974]") == ("The Longest Yard", "1974")
    # no parens -> the number is part of the actual title, not a year to extract
    assert guess_trailing_year("1917") == ("1917", None)
    assert guess_trailing_year("Blade Runner 2049") == ("Blade Runner 2049", None)
    assert guess_trailing_year("2001: A Space Odyssey") == ("2001: A Space Odyssey", None)
    # a year elsewhere than the trailing position doesn't match either
    assert guess_trailing_year("1940 - His Girl Friday") == ("1940 - His Girl Friday", None)
    assert guess_trailing_year("No year here") == ("No year here", None)


def test_title_search_candidates() -> None:
    assert title_search_candidates("His Girl Friday - Cary Grant - ...") == [
        "His Girl Friday",
        "His Girl Friday - Cary Grant - ...",
    ]
    assert title_search_candidates("Mission: Impossible") == ["Mission: Impossible"]


def test_strip_embedded_year() -> None:
    assert strip_embedded_year("Confessions (1977)", "1977") == "Confessions"
    assert strip_embedded_year("Something (Else)", "1977") == "Something (Else)"


def test_best_backdrop_prefers_textless_then_width() -> None:
    images = {
        "backdrops": [
            {"file_path": "/en.jpg", "iso_639_1": "en", "width": 3000},
            {"file_path": "/textless.jpg", "iso_639_1": None, "width": 1280},
            {"file_path": "/textless-big.jpg", "iso_639_1": None, "width": 1920},
        ]
    }
    assert _best_backdrop(images, "/fallback.jpg") == "/textless-big.jpg"
    assert _best_backdrop({"backdrops": []}, "/fallback.jpg") == "/fallback.jpg"


def test_best_logo_prefers_english_non_svg() -> None:
    images = {
        "logos": [
            {"file_path": "/x.svg", "iso_639_1": "en", "width": 9000},
            {"file_path": "/fr.png", "iso_639_1": "fr", "width": 800},
            {"file_path": "/en.png", "iso_639_1": "en", "width": 500},
        ]
    }
    assert _best_logo(images) == "/en.png"
    assert _best_logo({"logos": [{"file_path": "/only.svg"}]}) is None


def test_build_enrichment_movie() -> None:
    result = {"id": 42, "vote_average": 7.84, "backdrop_path": "/b.jpg"}
    detail = {
        "id": 42,
        "title": "The Thing",
        "release_date": "1982-06-25",
        "overview": "A shape-shifter.",
        "tagline": "Man is the warmest place to hide.",
        "runtime": 109,
        "genres": [{"name": "Horror"}, {"name": "Sci-Fi"}],
        "credits": {
            "crew": [{"job": "Director", "name": "John Carpenter"}],
            "cast": [{"name": "Kurt Russell", "character": "MacReady"}, {"name": "Extra"}],
        },
        "images": {
            "backdrops": [{"file_path": "/big.jpg", "iso_639_1": None, "width": 3840}],
            "logos": [{"file_path": "/logo.png", "iso_639_1": "en", "width": 1000}],
        },
    }
    e = build_enrichment("movie", result, detail)
    assert e.tmdb_id == 42
    assert e.title == "The Thing"
    assert e.release_year == "1982"
    assert e.rating == 7.8
    assert e.runtime == 109
    assert e.director == "John Carpenter"
    assert e.genres == ["Horror", "Sci-Fi"]
    assert e.cast == [
        {"name": "Kurt Russell", "character": "MacReady"},
        {"name": "Extra", "character": ""},
    ]
    assert e.backdrop_url == "https://image.tmdb.org/t/p/w1280/big.jpg"
    assert e.logo_url == "https://image.tmdb.org/t/p/w500/logo.png"


@respx.mock
async def test_search_prefers_the_year_embedded_in_the_title() -> None:
    """No <date> from the source, but the title itself says "(1974)" -- the
    1974 original must win over the far more popular 2005 remake, both
    titled identically by TMDB."""
    remake = {"id": 2005, "title": "The Longest Yard", "release_date": "2005-05-27"}
    original = {"id": 1974, "title": "The Longest Yard", "release_date": "1974-08-21"}
    route = respx.get(f"{'https://api.themoviedb.org/3'}/search/movie").mock(
        return_value=Response(200, json={"results": [remake, original]})
    )
    async with AsyncClient() as http:
        result = await search(http, "movie", "The Longest Yard (1974)", None, "tok")

    assert result is not None and result["id"] == 1974
    sent_query = dict(route.calls.last.request.url.params)["query"]
    assert sent_query == "The Longest Yard"  # the embedded year is stripped from the query


@respx.mock
async def test_search_without_any_year_signal_falls_back_to_first_result() -> None:
    """No <date> and no embedded year -> unchanged behaviour: TMDB's own
    relevance/popularity order wins (there's nothing left to disambiguate on)."""
    remake = {"id": 2005, "title": "The Longest Yard", "release_date": "2005-05-27"}
    original = {"id": 1974, "title": "The Longest Yard", "release_date": "1974-08-21"}
    respx.get(f"{'https://api.themoviedb.org/3'}/search/movie").mock(
        return_value=Response(200, json={"results": [remake, original]})
    )
    async with AsyncClient() as http:
        result = await search(http, "movie", "The Longest Yard", None, "tok")

    assert result is not None and result["id"] == 2005


@respx.mock
async def test_search_tolerates_an_off_by_one_feed_year() -> None:
    """The feed says 1973, TMDB's original is 1974 -- close enough to beat the
    2005 remake, which no exact-year match would have caught."""
    remake = {"id": 2005, "title": "The Longest Yard", "release_date": "2005-05-27"}
    original = {"id": 1974, "title": "The Longest Yard", "release_date": "1974-08-21"}
    respx.get(f"{'https://api.themoviedb.org/3'}/search/movie").mock(
        return_value=Response(200, json={"results": [remake, original]})
    )
    async with AsyncClient() as http:
        result = await search(http, "movie", "The Longest Yard", "1973", "tok")

    assert result is not None and result["id"] == 1974


@respx.mock
async def test_search_ignores_a_wildly_wrong_feed_year() -> None:
    """No candidate within the tolerance window -> fall back to TMDB's ranking,
    don't let a bad feed year pull the match somewhere random."""
    remake = {"id": 2005, "title": "The Longest Yard", "release_date": "2005-05-27"}
    original = {"id": 1974, "title": "The Longest Yard", "release_date": "1974-08-21"}
    respx.get(f"{'https://api.themoviedb.org/3'}/search/movie").mock(
        return_value=Response(200, json={"results": [remake, original]})
    )
    async with AsyncClient() as http:
        result = await search(http, "movie", "The Longest Yard", "1990", "tok")

    assert result is not None and result["id"] == 2005


def test_cache_key_falls_back_to_title_embedded_year() -> None:
    from app.services.tmdb import cache_key

    assert cache_key("The Longest Yard (1974)", None) == ("the longest yard", "1974")
    # an explicit year always wins over anything embedded in the title
    assert cache_key("The Longest Yard (1974)", "2005") == (
        "the longest yard (1974)",
        "2005",
    )
    assert cache_key("The Longest Yard", None) == ("the longest yard", "")


# --- yearless films: the programme's own description picks the match --------

_API = "https://api.themoviedb.org/3"
_PLUTO_DESC = (
    "Jerry Lewis directed, co-wrote and starred in this riotously funny movie that set "
    "a new standard for screen comedy and inspired the hit remake."
)
_NUTTY_1996 = {"id": 9327, "title": "The Nutty Professor", "release_date": "1996-06-28"}
_NUTTY_1963 = {"id": 18331, "title": "The Nutty Professor", "release_date": "1963-06-04"}
_NUTTY_2008 = {"id": 15000, "title": "The Nutty Professor", "release_date": "2008-11-25"}


def _people(director: str, *cast: str) -> dict[str, object]:
    return {
        "credits": {
            "crew": [{"job": "Director", "name": director}],
            "cast": [{"name": c} for c in cast],
        }
    }


def _mock_nutty() -> None:
    respx.get(f"{_API}/search/movie").mock(
        return_value=Response(
            200,
            json={
                "results": [
                    _NUTTY_1996,
                    {"id": 1, "title": "Nutty Professor II: The Klumps"},
                    _NUTTY_1963,
                    _NUTTY_2008,
                ]
            },
        )
    )
    for film, people in (
        (_NUTTY_1996, _people("Tom Shadyac", "Eddie Murphy", "Jada Pinkett Smith")),
        (_NUTTY_1963, _people("Jerry Lewis", "Jerry Lewis", "Stella Stevens")),
        (_NUTTY_2008, _people("Paul Taylor", "Drake Bell")),
    ):
        respx.get(f"{_API}/movie/{film['id']}").mock(
            return_value=Response(200, json={**film, **people})
        )


@respx.mock
async def test_match_lets_a_yearless_description_pick_the_film() -> None:
    """Pluto's Classic Movies Channel sends the 1963 Nutty Professor with no
    year; TMDB's top hit is the 1996 remake. The description names Jerry
    Lewis, the 1963 film's director and star, so that one wins, confirmed."""
    _mock_nutty()
    async with AsyncClient() as http:
        found = await match(http, "movie", "The Nutty Professor", None, "tok", hint=_PLUTO_DESC)

    assert found is not None
    assert found.result["id"] == 18331 and found.detail["credits"]
    assert found.confirmed


@respx.mock
async def test_match_without_corroboration_is_tmdbs_top_hit_unconfirmed() -> None:
    _mock_nutty()
    async with AsyncClient() as http:
        vague = await match(
            http, "movie", "The Nutty Professor", None, "tok", hint="A chemistry teacher."
        )
        bare = await match(http, "movie", "The Nutty Professor", None, "tok")

    assert vague is not None and vague.result["id"] == 9327 and not vague.confirmed
    assert bare is not None and bare.result["id"] == 9327 and not bare.confirmed


@respx.mock
async def test_match_with_a_year_is_confirmed_unless_out_of_tolerance() -> None:
    _mock_nutty()
    async with AsyncClient() as http:
        dated = await match(http, "movie", "The Nutty Professor", "1963", "tok")
        wrong = await match(http, "movie", "The Nutty Professor", "1980", "tok")

    assert dated is not None and dated.result["id"] == 18331 and dated.confirmed
    assert wrong is not None and wrong.result["id"] == 9327 and not wrong.confirmed


@respx.mock
async def test_match_tie_falls_back_unconfirmed() -> None:
    """Two films both named in the description: nothing to choose between
    them, so TMDB's order stands and the match stays a guess."""
    _mock_nutty()
    hint = "Eddie Murphy remakes Jerry Lewis's comedy."
    async with AsyncClient() as http:
        found = await match(http, "movie", "The Nutty Professor", None, "tok", hint=hint)

    assert found is not None and found.result["id"] == 9327 and not found.confirmed


def test_corroboration_counts_full_names_and_the_year() -> None:
    detail = {
        **_NUTTY_1963,
        **_people("Jerry Lewis", "Jerry Lewis", "Stella Stevens", "Cher"),
    }
    assert corroboration("movie", _NUTTY_1963, detail, "Starring JERRY LEWIS.") == 1
    assert corroboration("movie", _NUTTY_1963, detail, "Lewis, 1963, with Stella Stevens") == 2
    # one-word names and partial words don't count
    assert corroboration("movie", _NUTTY_1963, detail, "Cher sings; Jerry Lewisham") == 0
    assert corroboration("movie", _NUTTY_1963, detail, "") == 0


def test_cache_key_keys_a_yearless_film_by_its_hint() -> None:
    from app.services.tmdb import cache_key, film_hint

    hint = film_hint(True, _PLUTO_DESC, None)
    key, year = cache_key("The Nutty Professor", None, hint)
    assert key == "the nutty professor" and year.startswith("~") and len(year) == 8
    assert cache_key("The Nutty Professor", None, "another film") != (key, year)
    # a year, given or in the title, still wins over the hint
    assert cache_key("The Nutty Professor", "1963", hint) == ("the nutty professor", "1963")
    assert cache_key("The Nutty Professor (1963)", None, hint)[1] == "1963"
    # series never get a hint: their descriptions change every episode
    assert film_hint(False, "An episode.", None) is None
    assert film_hint(True, None, None) is None
