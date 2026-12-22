"""API credentials must reach the service's API only, never a download host.

Audio, covers and booklets are fetched with the client's shared session. The
credentials used to sit in that session's default headers, so every CDN -- and
any host a booklet URL named or redirected to -- received them.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from streamrip.client import qobuz, tidal
from streamrip.client.downloadable import BasicDownloadable
from streamrip.client.qobuz import QobuzClient
from streamrip.client.tidal import TidalClient
from streamrip.config import Config
from streamrip.qobuz_backfill import _download_pdf

TOKEN = "S3CRET-token"
CREDENTIAL_HEADERS = {"authorization", "x-user-auth-token", "x-app-id"}


@pytest.fixture
async def server():
    """An HTTP server recording the headers of every request, by path."""
    seen: list[tuple[str, str, dict]] = []

    async def handle(request):
        headers = {k.lower(): v for k, v in request.headers.items()}
        seen.append((request.method, request.path, headers))
        if request.path.startswith("/api/user/login"):
            return web.json_response(
                {
                    "user": {"credential": {"parameters": {"x": 1}}},
                    "user_auth_token": TOKEN,
                }
            )
        if request.path.startswith("/api"):
            return web.json_response({"items": []})
        return web.Response(body=b"%PDF-1.4 body")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    srv = TestServer(app)
    await srv.start_server()
    srv.seen = seen
    yield srv
    await srv.close()


def _config():
    config = Config.defaults()
    config.session.downloads.requests_per_minute = 0
    return config


async def _qobuz(server, monkeypatch):
    monkeypatch.setattr(qobuz, "QOBUZ_BASE_URL", str(server.make_url("/api")))
    config = _config()
    q = config.session.qobuz
    q.email_or_userid, q.password_or_token = "user@example.com", "hash"
    q.app_id, q.secrets = "123456789", ["secret"]
    client = QobuzClient(config)
    client._get_valid_secret = AsyncMock(return_value="secret")
    await client.login()
    await client._api_request("album/get", {})
    return client


async def _tidal(server, monkeypatch):
    client = TidalClient(_config())
    client.session = await client.get_session()
    client.config.access_token = TOKEN
    client.config.country_code = "FR"
    client._update_authorization_from_config()
    await client._api_request("albums/1", base=str(server.make_url("/api")))
    return client


@pytest.mark.parametrize("make_client", [_qobuz, _tidal])
async def test_credentials_go_to_the_api_only(
    server, monkeypatch, tmp_path, make_client
):
    client = await make_client(server, monkeypatch)
    try:
        # The API call made after login is authenticated...
        assert TOKEN in str(server.seen[-1][2])

        # ...and nothing fetched with the same session is.
        server.seen.clear()
        url = str(server.make_url("/cdn/file"))
        downloadable = BasicDownloadable(client.session, url, "flac")
        await downloadable.size()
        await downloadable.download(str(tmp_path / "a.flac"), lambda _: None)
        await _download_pdf(client.session, url, str(tmp_path / "b.pdf"))
    finally:
        await client.session.close()

    assert [method for method, _, _ in server.seen] == ["HEAD", "GET", "GET"]
    for _, _, headers in server.seen:
        assert not CREDENTIAL_HEADERS & headers.keys()
        assert TOKEN not in str(headers)


async def test_qobuz_relogin_drops_the_stale_token(monkeypatch):
    """The retry with a fresh app id must not send the previous user token."""
    client = QobuzClient(_config())
    q = client.config.session.qobuz
    q.email_or_userid, q.password_or_token = "u", "p"
    q.app_id, q.secrets = "1", ["s"]
    client.get_session = AsyncMock(return_value=MagicMock(close=AsyncMock()))
    client._refresh_app_id_and_secrets = AsyncMock()
    tokens = []

    async def attempt():
        tokens.append(client._auth_headers.get("X-User-Auth-Token"))
        if len(tokens) == 1:
            client._auth_headers["X-User-Auth-Token"] = TOKEN
            raise qobuz.InvalidAppSecretError("stale")

    client._attempt_login = attempt
    await client.login()

    assert tokens == [None, None]


def test_tidal_module_keeps_its_session_free_of_credentials():
    client = tidal.TidalClient(_config())
    client.session = MagicMock(headers={})
    client.config.access_token = TOKEN

    client._update_authorization_from_config()

    assert client.session.headers == {}
    assert client._auth_headers == {"authorization": f"Bearer {TOKEN}"}
