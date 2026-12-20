"""Turning a feed into the sensor's entries."""

from __future__ import annotations

import aiohttp
import pytest
import yarl
from homeassistant.core import HomeAssistant
from multidict import CIMultiDict, CIMultiDictProxy
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.feed_entries.const import MAX_SIZE
from custom_components.feed_entries.feed import FeedClient, FeedError, NotAFeedError, parse, shown_url

from .conftest import ATOM, HTML, RSS, URL


def test_rss_entries_in_feedparsers_shape_with_iso_dates() -> None:
    feed = parse(RSS, 20)
    assert feed.title == "Example News"
    assert feed.link == "https://news.example.com/"
    assert feed.entries == [
        {
            "id": "1003",
            "title": "Third bulletin",
            "link": "https://news.example.com/3?mtm_campaign=rss&mtm_source=rss",
            "published": "2026-10-21T07:06:08+00:00",
        },
        # +0300 brought to UTC.
        {"id": "1002", "title": "Second bulletin", "link": "https://news.example.com/2", "published": "2026-10-14T18:26:22+00:00"},
        {"id": "1001", "title": "First bulletin", "link": "https://news.example.com/1", "published": "2026-10-13T18:37:18+00:00"},
    ]


def test_entries_are_cut_to_the_limit() -> None:
    assert [entry["id"] for entry in parse(RSS, 2).entries] == ["1003", "1002"]


def test_the_publishing_time_wins_over_the_update_time() -> None:
    body = ATOM.replace(
        b"<published>2026-09-01T10:00:00+02:00</published><updated>2026-09-01T10:00:00+02:00</updated>",
        b"<published>2026-09-01T10:00:00+02:00</published><updated>2026-09-20T10:00:00+02:00</updated>",
    )
    older = next(entry for entry in parse(body, 20).entries if entry["title"] == "Older post")
    assert older["published"] == "2026-09-01T08:00:00+00:00"


def test_an_entry_without_an_id_is_known_by_its_link_and_one_without_either_by_its_title() -> None:
    body = RSS.replace(b'<guid isPermaLink="false">1003</guid>', b"").replace(
        b'<link>https://news.example.com/2</link>\n<guid isPermaLink="false">1002</guid>', b""
    )
    assert [entry["id"] for entry in parse(body, 20).entries] == [
        "https://news.example.com/3?mtm_campaign=rss&mtm_source=rss",
        "Second bulletin",
        "1001",
    ]


def test_the_feeds_own_link_is_kept_only_as_a_web_address() -> None:
    assert parse(RSS.replace(b"<link>https://news.example.com/</link>", b"<link>/</link>"), 20).link is None
    assert parse(RSS.replace(b"<link>https://news.example.com/</link>", b"<link>mailto:news@example.com</link>"), 20).link is None


def test_atom_oldest_first_is_put_newest_first_and_an_update_time_stands_in_for_publishing() -> None:
    feed = parse(ATOM, 1)
    assert feed.title == "Example Blog"
    assert feed.entries == [
        {
            "id": "urn:example:newer",
            "title": "Newer post",
            "link": "https://blog.example.com/newer",
            "published": "2026-10-02T10:00:00+00:00",
        }
    ]


def test_an_entry_without_a_date_keeps_the_feeds_order() -> None:
    body = ATOM.replace(b"<updated>2026-10-02T10:00:00Z</updated></entry>", b"</entry>")
    entries = parse(body, 20).entries
    assert [entry["title"] for entry in entries] == ["Older post", "Newer post"]
    assert "published" not in entries[1]


def test_an_entry_without_a_title_or_a_link_is_left_out_and_one_without_a_title_is_titled_by_its_link() -> None:
    body = RSS.replace(b"<title>Third bulletin</title>", b"").replace(
        b"<item><title>Second bulletin</title><link>https://news.example.com/2</link>", b"<item>"
    )
    entries = parse(body, 20).entries
    assert [entry["title"] for entry in entries] == ["https://news.example.com/3?mtm_campaign=rss&mtm_source=rss", "First bulletin"]


def test_an_html_page_is_not_a_feed() -> None:
    with pytest.raises(NotAFeedError):
        parse(HTML, 20)


def test_an_entry_link_that_isnt_a_web_address_is_left_out() -> None:
    body = RSS.replace(b"<link>https://news.example.com/2</link>", b"<link>javascript:alert(1)</link>")
    entries = parse(body, 20).entries
    assert "link" not in entries[1]
    assert entries[1]["title"] == "Second bulletin"


def test_an_address_is_shown_without_its_login_and_query() -> None:
    assert shown_url("https://matti:secret@news.example.com:8443/feed.xml?token=abc") == "https://news.example.com:8443/feed.xml"


@pytest.mark.parametrize("url", ["https://matti:secret@news.example.com:99999/feed.xml", "https://[::1/feed.xml?token=abc"])
def test_an_address_urllib_cant_take_apart_is_shown_as_a_fixed_text(url: str) -> None:
    assert shown_url(url) == "an invalid address"


async def test_a_failure_doesnt_tell_the_feeds_secrets(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    url = f"{URL}?token=secret-token"
    aioclient_mock.get(url, status=500)
    with pytest.raises(FeedError) as raised:
        await FeedClient(hass, url).fetch()
    assert str(raised.value) == f"{URL} answered with status 500"


def _too_many_redirects(url: str) -> aiohttp.TooManyRedirects:
    info = aiohttp.RequestInfo(yarl.URL(url), "GET", CIMultiDictProxy(CIMultiDict()), yarl.URL(url))
    return aiohttp.TooManyRedirects(info, ())


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (lambda url: aiohttp.ClientConnectionError("Connection reset by peer"), "Connection reset by peer"),
        (_too_many_redirects, "TooManyRedirects"),
    ],
)
async def test_a_failure_isnt_chained_to_aiohttps_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, error, reason) -> None:
    url = "https://matti:secret@news.example.com/feed.xml?token=secret-token"
    aioclient_mock.get(url, exc=error(url))
    with pytest.raises(FeedError) as raised:
        await FeedClient(hass, url).fetch()
    assert str(raised.value) == f"https://news.example.com/feed.xml couldn't be reached: {reason}"
    # Home Assistant prints a chained error in the traceback, and aiohttp's holds the whole address.
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


async def test_a_body_too_large_for_a_feed_is_not_read(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(URL, content=b"<rss>" + b" " * MAX_SIZE)
    with pytest.raises(FeedError, match="larger than 5 MB"):
        await FeedClient(hass, URL).fetch()
