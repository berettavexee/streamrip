"""Tidal listings, searches and videos, against a fake API."""

import base64
import json
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from streamrip.client import tidal
from streamrip.client.tidal import TidalClient
from streamrip.config import Config

VIDEO_PLAYLIST = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=9000,CODECS="avc1,mp4a",RESOLUTION=1920x1080
high.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1000,CODECS="avc1,mp4a",RESOLUTION=640x360
low.m3u8
"""


@pytest.fixture
async def api(monkeypatch):
    """A Tidal client talking to a local server that pages ``api.listings``."""
    state = MagicMock(listings={}, requests=[])

    async def handle(request):
        path = request.path.removeprefix("/v1/")
        state.requests.append((path, dict(request.query)))
        if path == "master.m3u8":
            return web.Response(text=VIDEO_PLAYLIST)
        if path.endswith("playbackinfopostpaywall"):
            urls = {"urls": [str(srv.make_url("/v1/master.m3u8"))]}
            manifest = base64.b64encode(json.dumps(urls).encode()).decode()
            return web.json_response({"manifest": manifest})
        if path not in state.listings:
            return web.json_response({"id": 1, "numberOfTracks": 1})
        items = state.listings[path]
        if "filter" in request.query:
            items = state.listings["eps"]
        limit, offset = (int(request.query.get(k, 0)) for k in ("limit", "offset"))
        page = {"items": items[offset : offset + limit]}
        if state.send_total:
            page["totalNumberOfItems"] = len(items)
        return web.json_response(page)

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    srv = TestServer(app)
    await srv.start_server()
    base = str(srv.make_url("/v1"))
    monkeypatch.setattr(tidal.TidalClient._api_request, "__defaults__", (None, base))

    config = Config.defaults()
    config.session.downloads.requests_per_minute = 0
    config.session.tidal.user_id = "7"
    config.session.tidal.country_code = "FR"
    state.client = TidalClient(config)
    state.client.session = await state.client.get_session()
    yield state
    await state.client.session.close()
    await srv.close()


def _entries(n, start=0):
    return [
        {"type": "track", "item": {"id": i, "title": str(i)}}
        for i in range(start, start + n)
    ]


@pytest.mark.parametrize("send_total", [True, False])
@pytest.mark.parametrize("count", [0, 1, 100, 250])
async def test_every_favorite_is_returned(api, count, send_total):
    api.send_total = send_total
    api.listings["users/7/favorites/tracks"] = _entries(count)

    ids = await api.client.get_user_favorite_ids("tracks")

    assert ids == [str(i) for i in range(count)]


async def test_an_artist_discography_is_not_capped(api):
    api.listings["artists/1/albums"] = [{"id": i} for i in range(130)]
    api.listings["eps"] = [{"id": i} for i in range(1000, 1120)]

    artist = await api.client.get_metadata("1", "artist")

    ids = [album["id"] for album in artist["albums"]]
    assert ids == [*range(130), *range(1000, 1120)]


async def test_videos_do_not_push_tracks_off_the_last_page(api):
    """numberOfTracks leaves videos out, so it cannot tell how many pages exist."""
    videos = [{"type": "video", "item": {"id": -i}} for i in range(1, 101)]
    api.listings["albums/1/items"] = videos + _entries(1)

    album = await api.client.get_metadata("1", "album")

    assert [t["id"] for t in album["tracks"]] == [0]


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_search_returns_a_single_result(api, count):
    api.listings["search/albums"] = [{"id": i} for i in range(count)]
    pages = await api.client.search("album", "x")
    assert [i["id"] for p in pages for i in p["items"]] == list(range(count))


@pytest.mark.parametrize(("asked", "sent"), [(1, "1"), (10, "10"), (500, "100")])
async def test_search_sends_the_requested_limit(api, asked, sent):
    api.listings["search/tracks"] = _entries(3)
    await api.client.search("track", "x", limit=asked)
    assert api.requests[-1][1]["limit"] == sent


async def test_video_url_is_the_highest_resolution(api):
    url = await api.client.get_video_file_url("1")
    assert url.endswith("/v1/high.m3u8")
