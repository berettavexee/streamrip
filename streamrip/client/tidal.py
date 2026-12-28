import asyncio
import base64
import json
import logging
import shutil
import time
from json import JSONDecodeError
from xml.etree import ElementTree as ET

import aiohttp
import m3u8

from ..config import Config
from ..exceptions import NonStreamableError
from .client import Client
from .downloadable import TidalDashDownloadable, TidalDownloadable

logger = logging.getLogger("streamrip")

BASE = "https://api.tidalhifi.com/v1"
AUTH_URL = "https://auth.tidal.com/v1/oauth2"

CLIENT_ID = base64.b64decode("ZlgySnhkbW50WldLMGl4VA==").decode("iso-8859-1")
CLIENT_SECRET = base64.b64decode(
    "MU5tNUFmREFqeHJnSkZKYktOV0xlQXlLR1ZHbUlOdVhQUExIVlhBdnhBZz0=",
).decode("iso-8859-1")
AUTH = aiohttp.BasicAuth(login=CLIENT_ID, password=CLIENT_SECRET)
# The most items the API returns per request
PAGE_SIZE = 100

QUALITY_MAP = {
    0: "LOW",  # AAC 96kbps
    1: "HIGH",  # AAC 320kbps
    2: "LOSSLESS",  # 16/44.1 FLAC
    3: "HI_RES_LOSSLESS",  # 24-bit FLAC (replaces legacy MQA)
}


class TidalClient(Client):
    """TidalClient."""

    source = "tidal"
    max_quality = 3

    def __init__(self, config: Config):
        self.logged_in = False
        self._login_lock = asyncio.Lock()
        self.global_config = config
        self.config = config.session.tidal
        self.rate_limiter = self.get_rate_limiter(
            config.session.downloads.requests_per_minute,
        )
        # Sent by _api_request only. The session is shared with downloads and
        # covers, so a token in its default headers would reach the CDN.
        self._auth_headers: dict[str, str] = {}

    async def login(self):
        self.session = await self.get_session(
            verify_ssl=self.global_config.session.downloads.verify_ssl
        )
        c = self.config
        if not c.access_token:
            raise Exception("Access token not found in config.")

        self.token_expiry = float(c.token_expiry)
        self.refresh_token = c.refresh_token

        if self.token_expiry - time.time() < 86400:  # 1 day
            await self._refresh_access_token()
        else:
            await self._login_by_access_token(c.access_token, c.user_id)

        self.logged_in = True

    async def get_metadata(self, item_id: str, media_type: str) -> dict:
        """Send a request to the api for information.

        :param item_id:
        :type item_id: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :rtype: dict
        """
        assert media_type in (
            "track",
            "album",
            "playlist",
            "video",
            "artist",
        ), media_type

        url = f"{media_type}s/{item_id}"
        item = await self._api_request(url)
        if media_type in ("playlist", "album"):
            entries = await self._get_all_items(f"{url}/items")

            # An album or playlist can list music videos alongside its tracks
            # (an iTunes-era deluxe edition, say: 23 tracks, 25 items). A video
            # has its own id space and 404s on /tracks/<id>, so treating it as
            # a track logged an error and a "failed download" for something
            # that was never an audio track -- one `rip repair` could not fix.
            item["tracks"] = [
                entry["item"]
                for entry in entries
                if entry.get("type", "track") != "video"
            ]
            skipped = len(entries) - len(item["tracks"])
            if skipped:
                logger.debug(
                    "TIDAL: skipping %d video item(s) in %s %s",
                    skipped,
                    media_type,
                    item_id,
                )
        elif media_type == "artist":
            logger.debug("filtering eps")
            albums, eps = await asyncio.gather(
                self._get_all_items(f"{url}/albums"),
                self._get_all_items(f"{url}/albums", {"filter": "EPSANDSINGLES"}),
            )
            item["albums"] = albums + eps
        elif media_type == "track":
            use_mp3 = (
                self.global_config.session.conversion.enabled
                and self.global_config.session.conversion.codec.upper() == "MP3"
            )

            coros: list = [self._api_request(f"tracks/{item_id!s}/contributors")]
            if self.config.fetch_lyrics:
                coros.insert(
                    0,
                    self._api_request(
                        f"tracks/{item_id!s}/lyrics", base="https://listen.tidal.com/v1"
                    ),
                )
            results: list[dict | BaseException] = await asyncio.gather(
                *coros, return_exceptions=True
            )

            if self.config.fetch_lyrics:
                lyrics_result, contributors_result = results[0], results[1]
                if isinstance(lyrics_result, Exception):
                    logger.warning(
                        "Failed to get lyrics for %s: %s", item_id, lyrics_result
                    )
                else:
                    if use_mp3:
                        item["lyrics"] = lyrics_result.get("lyrics") or ""  # type: ignore[union-attr]
                    else:
                        item["lyrics"] = (
                            lyrics_result.get("subtitles")
                            or lyrics_result.get("lyrics")
                            or ""  # type: ignore[union-attr]
                        )
            else:
                contributors_result = results[0]

            if isinstance(contributors_result, Exception):
                logger.debug(
                    "Could not fetch contributors for %s: %s",
                    item_id,
                    contributors_result,
                )
                item["contributors"] = []
            else:
                item["contributors"] = contributors_result.get("items", [])  # type: ignore[union-attr]

        logger.debug(item)
        return item

    async def search(self, media_type: str, query: str, limit: int = 100) -> list[dict]:
        """Search for a query.

        :param query:
        :type query: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :param limit: max is 100
        :type limit: int
        :rtype: dict
        """
        params = {
            "query": query,
            "limit": min(limit, PAGE_SIZE),
        }
        assert media_type in ("album", "track", "playlist", "video", "artist")
        resp = await self._api_request(f"search/{media_type}s", params=params)
        if resp["items"]:
            return [resp]
        return []

    async def get_user_favorite_ids(self, media_type: str) -> list[str]:
        """Return IDs of the authenticated user's favorited items.

        Args:
            media_type: One of "tracks", "albums", or "artists".

        Returns:
            List of item IDs as strings.

        Raises:
            Exception: If the user is not authenticated or the API call fails.
            ValueError: If media_type is not a supported type.
        """
        if media_type not in ("tracks", "albums", "artists"):
            raise ValueError(f"Unsupported Tidal favorites type: {media_type!r}")
        user_id = self.config.user_id
        if not user_id:
            raise Exception("Tidal user not authenticated — run `rip config --tidal`")
        entries = await self._get_all_items(f"users/{user_id}/favorites/{media_type}")
        return [str(entry["item"]["id"]) for entry in entries]

    async def _get_all_items(self, path: str, params: dict | None = None) -> list[dict]:
        """Fetch every page of a listing.

        Args:
            path: API path of the listing.
            params: Extra query parameters.

        Returns:
            The ``items`` of all pages, in order.
        """
        items: list[dict] = []
        offset = 0
        while True:
            resp = await self._api_request(path, {**(params or {}), "offset": offset})
            page = resp.get("items") or []
            items.extend(page)
            offset += PAGE_SIZE
            total = resp.get("totalNumberOfItems")
            # Without a total, a short page is the last one.
            if offset >= total if total is not None else len(page) < PAGE_SIZE:
                return items

    async def get_downloadable(self, track_id: str, quality: int):
        """Resolve the download URL for a Tidal track.

        Handles both the legacy BTS JSON manifest (application/vnd.tidal.bts)
        and the newer MPEG-DASH manifest (application/dash+xml) introduced when
        Tidal dropped MQA in favour of HI_RES_LOSSLESS.

        Args:
            track_id (str): The Tidal track ID.
            quality (int): Quality level (0=LOW, 1=HIGH, 2=LOSSLESS, 3=HI_RES_LOSSLESS).

        Returns:
            Downloadable: Ready-to-use downloadable object.

        Raises:
            NonStreamableError: If the track cannot be streamed at any quality.
            Exception: If manifest data is missing or malformed.
        """
        params = {
            "audioquality": QUALITY_MAP[quality],
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        resp = await self._api_request(
            f"tracks/{track_id}/playbackinfopostpaywall", params
        )
        logger.debug(resp)

        try:
            manifest_b64 = resp["manifest"]
        except KeyError:
            raise Exception(
                resp.get("userMessage", "Missing manifest in Tidal response")
            )

        manifest_mime = resp.get("manifestMimeType", "application/vnd.tidal.bts")

        if manifest_mime == "application/dash+xml":
            if quality > 2 and shutil.which("ffmpeg") is None:
                logger.warning(
                    "Tidal hi-res streams need FFmpeg, which is not installed: "
                    "downloading track %s in CD quality instead",
                    track_id,
                )
                return await self.get_downloadable(track_id, 2)
            manifest = self._parse_dash_manifest(manifest_b64)
            logger.debug(manifest)
            return TidalDashDownloadable(
                self.session, manifest["urls"], manifest["codecs"]
            )
        else:
            try:
                manifest = json.loads(base64.b64decode(manifest_b64).decode("utf-8"))
            except JSONDecodeError:
                if quality <= 0:
                    raise NonStreamableError(
                        f"Tidal track {track_id} is not streamable at any quality."
                    )
                logger.warning(
                    f"Failed to decode BTS manifest for {track_id}. Retrying with lower quality."
                )
                return await self.get_downloadable(track_id, quality - 1)

        logger.debug(manifest)
        urls = manifest.get("urls") or []
        if not urls:
            raise NonStreamableError(
                f"Tidal track {track_id}: manifest contains no stream URLs"
            )
        return TidalDownloadable(
            self.session,
            url=urls[0],
            codec=manifest["codecs"],
            encryption_key=None,  # MQA encryption abandoned by Tidal
            restrictions=manifest.get("restrictions"),
        )

    def _parse_dash_manifest(self, manifest_b64: str) -> dict:
        """Parse a base64-encoded MPEG-DASH XML manifest.

        Tidal switched from proprietary BTS JSON manifests to MPEG-DASH for
        HI_RES_LOSSLESS streams when they dropped MQA. This method extracts
        the segment URL list from the DASH SegmentTimeline. The initialization
        segment comes first: it holds the codec setup, without which the media
        segments cannot be decoded.

        Args:
            manifest_b64 (str): Base64-encoded DASH XML string from the API response.

        Returns:
            dict: A manifest-shaped dict with "urls" (every segment URL, in order)
                  and "codecs" keys.

        Raises:
            Exception: If the XML is malformed or required elements are missing.
        """
        try:
            manifest_xml = base64.b64decode(manifest_b64).decode("utf-8")
            root = ET.fromstring(manifest_xml)
        except ET.ParseError as e:
            raise Exception(f"Failed to parse DASH XML manifest: {e}")

        ns = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}

        representation = root.find(".//mpd:Representation", ns)
        if representation is None:
            raise Exception("No Representation found in DASH manifest")

        codecs = representation.get("codecs", "flac")

        segment_template = representation.find(".//mpd:SegmentTemplate", ns)
        if segment_template is None:
            raise Exception("No SegmentTemplate found in DASH manifest")

        media_template = segment_template.get("media")
        if media_template is None:
            raise Exception("No 'media' attribute in SegmentTemplate of DASH manifest")
        initialization = segment_template.get("initialization")
        if initialization is None:
            raise Exception("No initialization segment in DASH manifest")
        start_number = int(segment_template.get("startNumber", "1"))

        timeline = segment_template.find("mpd:SegmentTimeline", ns)
        if timeline is None:
            raise Exception("No SegmentTimeline found in DASH manifest")

        segment_urls = [initialization]
        segment_number = start_number
        for seg in timeline.findall("mpd:S", ns):
            repeat = int(seg.get("r", "0"))
            if repeat < 0:
                # "Until the end of the period": guessing would truncate the track.
                raise Exception("Open-ended SegmentTimeline in DASH manifest")
            # r=0 → 1 segment, r=N → N+1 segments
            for _ in range(repeat + 1):
                segment_urls.append(
                    media_template.replace("$Number$", str(segment_number))
                )
                segment_number += 1

        if len(segment_urls) == 1:
            raise Exception("Empty SegmentTimeline in DASH manifest")

        return {"urls": segment_urls, "codecs": codecs}

    async def get_video_file_url(self, video_id: str) -> str:
        """Get the HLS video stream url.

        The stream is downloaded using ffmpeg for now.

        :param video_id:
        :type video_id: str
        :rtype: str
        """
        params = {
            "videoquality": "HIGH",
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        resp = await self._api_request(
            f"videos/{video_id}/playbackinfopostpaywall", params=params
        )
        manifest = json.loads(base64.b64decode(resp["manifest"]).decode("utf-8"))
        urls = manifest.get("urls") or []
        if not urls:
            raise NonStreamableError(
                f"Tidal video {video_id}: manifest contains no stream URLs"
            )
        async with self.session.get(urls[0]) as stream_resp:
            stream_resp.raise_for_status()
            playlist = m3u8.loads(await stream_resp.text("utf-8"), uri=urls[0])

        variants = [p for p in playlist.playlists if p.stream_info.resolution]
        if not variants:
            raise NonStreamableError(f"Tidal video {video_id}: no video stream found")
        best = max(
            variants,
            key=lambda p: (p.stream_info.resolution, p.stream_info.bandwidth or 0),
        )
        return best.absolute_uri

    # ---------- Login Utilities ---------------

    async def _login_by_access_token(self, token: str, user_id: str):
        """Login using the access token.

        Used after the initial authorization.

        :param token: access token
        :param user_id: To verify that the user is correct
        """
        headers = {"authorization": f"Bearer {token}"}  # temporary
        async with self.session.get(
            "https://api.tidal.com/v1/sessions",
            headers=headers,
        ) as _resp:
            resp = await _resp.json()

        if resp.get("status", 200) != 200:
            raise Exception(f"Login failed {resp}")

        if str(resp.get("userId")) != str(user_id):
            raise Exception(f"User id mismatch {resp['userId']} v {user_id}")

        c = self.config
        c.user_id = resp["userId"]
        c.country_code = resp["countryCode"]
        c.access_token = token
        self._update_authorization_from_config()

    async def _get_login_link(self) -> str:
        data = {
            "client_id": CLIENT_ID,
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/device_authorization", data)

        if resp.get("status", 200) != 200:
            raise Exception(f"Device authorization failed {resp}")

        device_code = resp["deviceCode"]
        return f"https://{device_code}"

    def _update_authorization_from_config(self):
        self._auth_headers["authorization"] = f"Bearer {self.config.access_token}"

    async def _get_auth_status(self, device_code) -> tuple[int, dict[str, int | str]]:
        """Check if the user has logged in inside the browser.

        returns (status, authentication info)
        """
        data = {
            "client_id": CLIENT_ID,
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "scope": "r_usr+w_usr+w_sub",
        }
        logger.debug("Checking whether the device login was approved")
        resp = await self._api_post(f"{AUTH_URL}/token", data, AUTH)

        if "status" in resp and resp["status"] != 200:
            if resp["status"] == 400 and resp["sub_status"] == 1002:
                return 2, {}
            else:
                return 1, {}

        ret = {}
        ret["user_id"] = resp["user"]["userId"]
        ret["country_code"] = resp["user"]["countryCode"]
        ret["access_token"] = resp["access_token"]
        ret["refresh_token"] = resp["refresh_token"]
        ret["token_expiry"] = resp["expires_in"] + time.time()
        return 0, ret

    async def _refresh_access_token(self):
        """Refresh the access token given a refresh token.

        The access token expires in a week, so it must be refreshed.
        Requires a refresh token.
        """
        data = {
            "client_id": CLIENT_ID,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/token", data, AUTH)

        if resp.get("status", 200) != 200:
            raise Exception("Refresh failed")

        c = self.config
        c.access_token = resp["access_token"]
        c.token_expiry = resp["expires_in"] + time.time()
        self._update_authorization_from_config()

    async def _get_device_code(self) -> tuple[str, str]:
        """Get the device code that will be used to log in on the browser."""
        if not hasattr(self, "session"):
            self.session = await self.get_session()

        data = {
            "client_id": CLIENT_ID,
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/device_authorization", data)

        if resp.get("status", 200) != 200:
            raise Exception(f"Device authorization failed {resp}")

        return resp["deviceCode"], resp["verificationUriComplete"]

    # ---------- API Request Utilities ---------------

    async def _api_post(self, url, data, auth: aiohttp.BasicAuth | None = None) -> dict:
        """Post to the Tidal API. Status not checked!

        :param url:
        :param data:
        :param auth:
        """
        async with self.rate_limiter:
            async with self.session.post(url, data=data, auth=auth) as resp:
                return await resp.json()

    async def _api_request(self, path: str, params=None, base: str = BASE) -> dict:
        """Handle Tidal API requests.

        :param path:
        :type path: str
        :param params:
        :rtype: dict
        """
        params = {
            "limit": PAGE_SIZE,
            **(params or {}),
            "countryCode": self.config.country_code,
        }

        async with self.rate_limiter:
            async with self.session.get(
                f"{base}/{path}", params=params, headers=self._auth_headers
            ) as resp:
                if resp.status == 404:
                    logger.warning("TIDAL: item not found (404): %s", resp.url)
                    raise NonStreamableError("TIDAL: Track not found")
                resp.raise_for_status()
                return await resp.json()
