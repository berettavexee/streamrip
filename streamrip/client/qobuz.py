import asyncio
import base64
import hashlib
import logging
import re
import time
from collections import OrderedDict
from typing import List, Optional

import aiohttp

from ..config import Config
from ..exceptions import (
    AuthenticationError,
    IneligibleError,
    InvalidAppIdError,
    InvalidAppSecretError,
    MissingCredentialsError,
    NonStreamableError,
)
from .client import Client
from .downloadable import BasicDownloadable, Downloadable

logger = logging.getLogger("streamrip")

# Query parameters that carry a credential, are derived from one, or name the
# account. They reach
# log lines and error messages through the params dict; Qobuz takes the
# password and user_auth_token as URL query parameters, not a header.
_SECRET_PARAMS = frozenset(
    {"email", "user_id", "password", "user_auth_token", "request_sig"}
)


def _masked(params: dict) -> dict:
    """Copy request parameters with every credential replaced by "***".

    Args:
        params: Query parameters of a Qobuz API request.

    Returns:
        A copy that is safe to log or to put in an exception message.
    """
    return {k: "***" if k in _SECRET_PARAMS else v for k, v in params.items()}


QOBUZ_BASE_URL = "https://www.qobuz.com/api.json/0.2"

QOBUZ_FEATURED_KEYS = {
    "most-streamed",
    "recent-releases",
    "best-sellers",
    "press-awards",
    "ideal-discography",
    "editor-picks",
    "most-featured",
    "qobuzissims",
    "new-releases",
    "new-releases-full",
    "harmonia-mundi",
    "universal-classic",
    "universal-jazz",
    "universal-jeunesse",
    "universal-chanson",
}


class QobuzSpoofer:
    """Spoofs the information required to stream tracks from Qobuz."""

    def __init__(self, verify_ssl: bool = True):
        """Create a Spoofer."""
        self.seed_timezone_regex = (
            r'[a-z]\.initialSeed\("(?P<seed>[\w=]+)",window\.ut'
            r"imezone\.(?P<timezone>[a-z]+)\)"
        )
        # note: {timezones} should be replaced with every capitalized timezone joined by a |
        self.info_extras_regex = (
            r'name:"\w+/(?P<timezone>{timezones})",info:"'
            r'(?P<info>[\w=]+)",extras:"(?P<extras>[\w=]+)"'
        )
        self.app_id_regex = (
            r'production:{api:{appId:"(?P<app_id>\d{9})",appSecret:"(\w{32})'
        )
        self.session = None
        self.verify_ssl = verify_ssl

    async def get_app_id_and_secrets(self) -> tuple[str, list[str]]:
        assert self.session is not None
        async with self.session.get("https://play.qobuz.com/login") as req:
            login_page = await req.text()

        bundle_url_match = re.search(
            r'<script src="(/resources/\d+\.\d+\.\d+-[a-z]\d{3}/bundle\.js)"></script>',
            login_page,
        )
        assert bundle_url_match is not None
        bundle_url = bundle_url_match.group(1)

        async with self.session.get("https://play.qobuz.com" + bundle_url) as req:
            self.bundle = await req.text()

        match = re.search(self.app_id_regex, self.bundle)
        if match is None:
            raise Exception("Could not find app id.")

        app_id = str(match.group("app_id"))

        # get secrets
        seed_matches = re.finditer(self.seed_timezone_regex, self.bundle)
        secrets = OrderedDict()
        for match in seed_matches:
            seed, timezone = match.group("seed", "timezone")
            secrets[timezone] = [seed]

        """
        The code that follows switches around the first and second timezone.
        Qobuz uses two ternary (a shortened if statement) conditions that
        should always return false. The way Javascript's ternary syntax
        works, the second option listed is what runs if the condition returns
        false. Because of this, we must prioritize the *second* seed/timezone
        pair captured, not the first.
        """

        keypairs = list(secrets.items())
        secrets.move_to_end(keypairs[1][0], last=False)

        info_extras_regex = self.info_extras_regex.format(
            timezones="|".join(timezone.capitalize() for timezone in secrets),
        )
        info_extras_matches = re.finditer(info_extras_regex, self.bundle)
        for match in info_extras_matches:
            timezone, info, extras = match.group("timezone", "info", "extras")
            secrets[timezone.lower()] += [info, extras]

        for secret_pair in secrets:
            secrets[secret_pair] = base64.standard_b64decode(
                "".join(secrets[secret_pair])[:-44],
            ).decode("utf-8")

        vals: List[str] = list(secrets.values())
        if "" in vals:
            vals.remove("")

        secrets_list = vals

        return app_id, secrets_list

    async def __aenter__(self):
        from ..utils.ssl_utils import get_aiohttp_connector_kwargs

        # For the spoofer, always use SSL verification
        connector_kwargs = get_aiohttp_connector_kwargs(verify_ssl=True)
        connector = aiohttp.TCPConnector(**connector_kwargs)

        self.session = aiohttp.ClientSession(connector=connector, trust_env=True)
        return self

    async def __aexit__(self, *_):
        if self.session is not None:
            await self.session.close()
        self.session = None


class QobuzClient(Client):
    source = "qobuz"
    max_quality = 4

    def __init__(self, config: Config):
        self.logged_in = False
        self._login_lock = asyncio.Lock()
        self.config = config
        self.rate_limiter = self.get_rate_limiter(
            config.session.downloads.requests_per_minute,
        )
        self.secret: Optional[str] = None
        # Sent by _api_request only. The session is shared with downloads,
        # covers and booklets, so credentials in its default headers would
        # reach the CDN and whatever host a booklet URL names.
        self._auth_headers: dict[str, str] = {}

    async def login(self):
        """User credentials require either a user token OR a user email & password.

        A hash of the password is stored in self.config.qobuz.password_or_token.
        This data as well as the app_id is passed to self._get_user_auth_token() to get
        the actual credentials for the user.
        """
        self.session = await self.get_session(
            verify_ssl=self.config.session.downloads.verify_ssl
        )
        try:
            c = self.config.session.qobuz
            if not c.email_or_userid or not c.password_or_token:
                raise MissingCredentialsError

            assert not self.logged_in, "Already logged in"

            if not c.app_id or not c.secrets:
                logger.info("App id/secrets not found, fetching")
                await self._refresh_app_id_and_secrets()

            # Qobuz rotates its app secret now and then. A stale app_id/secret
            # pair -- pinned in the config, or cached by an earlier run -- fails
            # with InvalidAppIdError or InvalidAppSecretError. Fetch a fresh
            # pair from the web player bundle and retry once before giving up.
            try:
                await self._attempt_login()
            except (InvalidAppIdError, InvalidAppSecretError) as e:
                logger.warning(
                    "Qobuz login failed (%s), refetching app id/secrets",
                    type(e).__name__,
                )
                self._auth_headers.pop("X-User-Auth-Token", None)
                await self._refresh_app_id_and_secrets()
                await self._attempt_login()

            self.logged_in = True
        except Exception:
            await self.session.close()
            raise

    async def _refresh_app_id_and_secrets(self):
        """Fetch a fresh app id and secrets from Qobuz's web bundle and save them.

        The pair is written back to the config file, so the next run starts
        from it instead of the stale one.
        """
        c = self.config.session.qobuz
        c.app_id, c.secrets = await self._get_app_id_and_secrets()
        f = self.config.file
        f.qobuz.app_id = c.app_id
        f.qobuz.secrets = c.secrets
        f.set_modified()

    async def _attempt_login(self):
        """Log in with the current app id/secrets and pick a working secret.

        Raises:
            AuthenticationError: When Qobuz rejects the user credentials.
            InvalidAppIdError: When Qobuz rejects the app id (HTTP 400).
            InvalidAppSecretError: When none of the secrets is accepted.
            IneligibleError: For a free account, which cannot download.
        """
        c = self.config.session.qobuz
        self._auth_headers["X-App-Id"] = str(c.app_id)

        if c.use_auth_token:
            params = {
                "user_id": c.email_or_userid,
                "user_auth_token": c.password_or_token,
                "app_id": str(c.app_id),
            }
        else:
            params = {
                "email": c.email_or_userid,
                "password": c.password_or_token,
                "app_id": str(c.app_id),
            }

        # Neither the params (password or token) nor the response (a fresh
        # user_auth_token, the account's e-mail) belong in a log or an error.
        method = "user_auth_token" if c.use_auth_token else "email/password"
        logger.debug("Logging in to Qobuz with %s", method)
        status, resp = await self._api_request("user/login", params)
        logger.debug("Qobuz login answered HTTP %d", status)

        if status == 401:
            raise AuthenticationError(f"Qobuz rejected the credentials ({method})")
        elif status == 400:
            raise InvalidAppIdError(f"Qobuz rejected app id {c.app_id}")
        elif status != 200:
            # A 5xx or an HTML error page: used to fail on resp["user"] with a
            # bare KeyError.
            raise AuthenticationError(
                f"Qobuz login failed: HTTP {status}, {resp.get('message', '')}"
            )

        logger.debug("Logged in to Qobuz")

        if not resp["user"]["credential"]["parameters"]:
            raise IneligibleError("Free accounts are not eligible to download tracks.")

        uat = resp["user_auth_token"]
        self._auth_headers["X-User-Auth-Token"] = uat

        self.secret = await self._get_valid_secret(c.secrets)

    async def get_metadata(self, item: str, media_type: str):
        if media_type == "label":
            return await self.get_label(item)

        c = self.config.session.qobuz
        params = {
            "app_id": str(c.app_id),
            f"{media_type}_id": item,
            # Do these matter?
            "limit": 500,
            "offset": 0,
        }

        extras = {
            "artist": "albums",
            # tracks may come back empty (July 2026 API change); track_ids is
            # the replacement. Request both so either response shape works.
            "playlist": "tracks,track_ids",
            "label": "albums",
            # Qobuz's album/get stopped inlining "tracks" (July 2026); request
            # the id list instead. Consumed by get_album_track_ids().
            "album": "track_ids",
        }

        if media_type in extras:
            params.update({"extra": extras[media_type]})

        logger.debug("request params: %s", params)

        epoint = f"{media_type}/get"

        status, resp = await self._api_request(epoint, params)

        if status != 200:
            raise NonStreamableError(
                f'Error fetching metadata. Message: "{resp["message"]}"',
            )

        return resp

    async def get_label(self, label_id: str) -> dict:
        c = self.config.session.qobuz
        page_limit = 500
        params = {
            "app_id": str(c.app_id),
            "label_id": label_id,
            "limit": page_limit,
            "offset": 0,
            "extra": "albums",
        }
        epoint = "label/get"
        status, label_resp = await self._api_request(epoint, params)
        if status != 200:
            raise NonStreamableError(f"Error fetching Qobuz label. Status: {status}")
        albums_count = label_resp["albums_count"]

        if albums_count <= page_limit:
            return label_resp

        requests = [
            self._api_request(
                epoint,
                {
                    "app_id": str(c.app_id),
                    "label_id": label_id,
                    "limit": page_limit,
                    "offset": offset,
                    "extra": "albums",
                },
            )
            for offset in range(page_limit, albums_count, page_limit)
        ]

        results = await asyncio.gather(*requests)
        items = label_resp["albums"]["items"]
        for status, resp in results:
            if status != 200:
                raise NonStreamableError(
                    f"Error fetching Qobuz label page. Status: {status}"
                )
            items.extend(resp["albums"]["items"])

        return label_resp

    async def search(self, media_type: str, query: str, limit: int = 500) -> list[dict]:
        if media_type not in ("artist", "album", "track", "playlist"):
            raise Exception(f"{media_type} not available for search on qobuz")

        params = {
            "query": query,
        }
        epoint = f"{media_type}/search"

        return await self._paginate(epoint, params, limit=limit)

    async def get_featured(self, query, limit: int = 500) -> list[dict]:
        params = {
            "type": query,
        }
        assert query in QOBUZ_FEATURED_KEYS, f'query "{query}" is invalid.'
        epoint = "album/getFeatured"
        return await self._paginate(epoint, params, limit=limit)

    async def get_user_favorites(
        self, media_type: str, limit: int | None = 500
    ) -> list[dict]:
        assert media_type in ("track", "artist", "album")
        params = {"type": f"{media_type}s"}
        epoint = "favorite/getUserFavorites"

        # The answer is keyed by the type asked for, not by the endpoint's name.
        return await self._paginate(epoint, params, limit=limit, key=f"{media_type}s")

    async def get_user_playlists(self, limit: int = 500) -> list[dict]:
        epoint = "playlist/getUserPlaylists"
        return await self._paginate(epoint, {}, limit=limit)

    async def get_user_favorite_ids(self, media_type: str) -> list[str]:
        """Return IDs of the authenticated user's favorited items.

        Args:
            media_type: One of "tracks", "albums", or "artists".

        Returns:
            List of item IDs as strings.

        Raises:
            ValueError: If media_type is not a supported type.
        """
        if media_type not in ("tracks", "albums", "artists"):
            raise ValueError(f"Unsupported Qobuz favorites type: {media_type!r}")
        singular = media_type.rstrip("s")  # "tracks" → "track", "artists" → "artist"
        pages = await self.get_user_favorites(singular, limit=None)
        ids: list[str] = []
        for page in pages:
            for item in page.get(media_type, {}).get("items", []):
                ids.append(str(item["id"]))
        return ids

    async def get_downloadable(self, item: str, quality: int) -> Downloadable:
        if self.secret is None or not self.logged_in:
            raise Exception("Not logged in to Qobuz")
        if not (1 <= quality <= 4):
            raise NonStreamableError(f"Invalid Qobuz quality {quality} (must be 1-4)")
        status, resp_json = await self._request_file_url(item, quality, self.secret)
        if status != 200:
            raise NonStreamableError(
                f"Error fetching Qobuz download URL. Status: {status}"
            )
        stream_url = resp_json.get("url")

        if stream_url is None:
            restrictions = resp_json["restrictions"]
            if restrictions:
                # Turn CamelCase code into a readable sentence
                words = re.findall(r"([A-Z][a-z]+)", restrictions[0]["code"])
                raise NonStreamableError(
                    words[0] + " " + " ".join(map(str.lower, words[1:])) + ".",
                )
            raise NonStreamableError

        return BasicDownloadable(
            self.session, stream_url, "flac" if quality > 1 else "mp3", source="qobuz"
        )

    async def _paginate(
        self,
        epoint: str,
        params: dict,
        limit: int | None = 500,
        key: str | None = None,
    ) -> list[dict]:
        """Paginate search results.

        params:
            limit: If None, all the results are yielded. Otherwise a maximum
            of `limit` results are yielded.
            key: The field of the response holding the results. Defaults to the
            plural of the endpoint's first component.

        Returns
        -------
            Generator that yields (status code, response) tuples
        """
        params.update({"limit": 500 if limit is None else limit})
        status, page = await self._api_request(epoint, params)
        if status != 200:
            raise NonStreamableError(f"Qobuz API error on {epoint}. Status: {status}")
        logger.debug("paginate: initial request made with status %d", status)
        # albums, tracks, etc.
        key = key or epoint.split("/")[0] + "s"
        items = page.get(key, {})
        total = items.get("total", 0)
        if limit is not None and limit < total:
            total = limit

        logger.debug("paginate: %d total items requested", total)

        if total == 0:
            logger.debug("Nothing found from %s epoint", epoint)
            return []

        limit = int(page.get(key, {}).get("limit", 500))
        offset = int(page.get(key, {}).get("offset", 0))

        logger.debug("paginate: from response: limit=%d, offset=%d", limit, offset)
        params.update({"limit": limit})

        pages = []
        requests = []
        pages.append(page)
        while (offset + limit) < total:
            offset += limit
            params.update({"offset": offset})
            requests.append(self._api_request(epoint, params.copy()))

        for status, resp in await asyncio.gather(*requests):
            if status != 200:
                raise NonStreamableError(
                    f"Qobuz API error on {epoint} (paginate). Status: {status}"
                )
            pages.append(resp)

        return pages

    async def _get_app_id_and_secrets(self) -> tuple[str, list[str]]:
        async with QobuzSpoofer(
            verify_ssl=self.config.session.downloads.verify_ssl
        ) as spoofer:
            return await spoofer.get_app_id_and_secrets()

    async def _test_secret(self, secret: str) -> Optional[str]:
        status, _ = await self._request_file_url("19512574", 4, secret)
        if status == 400:
            return None
        if status == 200 or status == 401:
            return secret
        logger.warning("Got status %d when testing secret", status)
        return None

    async def _get_valid_secret(self, secrets: list[str]) -> str:
        results = await asyncio.gather(
            *[self._test_secret(secret) for secret in secrets],
        )
        working_secrets = [r for r in results if r is not None]
        if len(working_secrets) == 0:
            raise InvalidAppSecretError(f"none of the {len(secrets)} app secrets works")

        return working_secrets[0]

    async def _request_file_url(
        self,
        track_id: str,
        quality: int,
        secret: str,
    ) -> tuple[int, dict]:
        quality = self.get_quality(quality)
        unix_ts = time.time()
        r_sig = f"trackgetFileUrlformat_id{quality}intentstreamtrack_id{track_id}{unix_ts}{secret}"
        # r_sig ends with the app secret in clear text: never log it.
        r_sig_hashed = hashlib.md5(r_sig.encode("utf-8")).hexdigest()
        params = {
            "request_ts": unix_ts,
            "request_sig": r_sig_hashed,
            "track_id": track_id,
            "format_id": quality,
            "intent": "stream",
        }
        return await self._api_request("track/getFileUrl", params)

    async def _api_request(self, epoint: str, params: dict) -> tuple[int, dict]:
        """Make a request to the API.
        returns: status code, json parsed response
        """
        url = f"{QOBUZ_BASE_URL}/{epoint}"
        logger.debug("api_request: endpoint=%s, params=%s", epoint, _masked(params))
        async with self.rate_limiter:
            async with self.session.get(
                url, params=params, headers=self._auth_headers
            ) as response:
                try:
                    return response.status, await response.json()
                except aiohttp.ContentTypeError:
                    # An HTML error page (a 502 from Qobuz's edge). aiohttp's
                    # exception quotes the full URL, query string included --
                    # the password or token on user/login. Report the status.
                    return response.status, {
                        "message": f"non-JSON response (HTTP {response.status})"
                    }

    @staticmethod
    def get_quality(quality: int):
        quality_map = (5, 6, 7, 27)
        if not (1 <= quality <= 4):
            raise NonStreamableError(f"Invalid Qobuz quality {quality} (must be 1-4)")
        return quality_map[quality - 1]
