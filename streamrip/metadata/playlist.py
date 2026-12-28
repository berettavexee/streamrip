import logging
from dataclasses import dataclass

from .album import AlbumMetadata
from .track import TrackMetadata
from .util import safe_get, typed

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class PlaylistMetadata:
    name: str
    tracks: list[TrackMetadata] | list[str]

    @classmethod
    def from_qobuz(cls, resp: dict):
        logger.debug(resp)
        name = typed(resp["name"], str)
        tracks = []

        for i, track in enumerate(safe_get(resp, "tracks", "items", default=[])):
            meta = TrackMetadata.from_qobuz(
                AlbumMetadata.from_qobuz(track["album"]),
                track,
            )
            if meta is None:
                logger.error(
                    f"Track {i + 1} in playlist {name} not available for stream"
                )
                continue
            tracks.append(meta)

        if not tracks and resp.get("track_ids"):
            # Qobuz's playlist/get returns an empty "tracks" object since July
            # 2026; fall back to the id list from the track_ids extra. Each
            # track's metadata is fetched by PendingPlaylistTrack.resolve().
            return cls(name, [str(i) for i in resp["track_ids"]])

        return cls(name, tracks)

    @classmethod
    def from_deezer(cls, resp: dict):
        name = typed(resp["title"], str)
        tracks = [str(track["id"]) for track in resp["tracks"]]
        return cls(name, tracks)

    @classmethod
    def from_tidal(cls, resp: dict):
        name = typed(resp["title"], str)
        tracks = [str(track["id"]) for track in resp["tracks"]]
        return cls(name, tracks)

    def ids(self) -> list[str]:
        if len(self.tracks) == 0:
            return []
        if isinstance(self.tracks[0], str):
            return self.tracks  # type: ignore

        return [track.info.id for track in self.tracks]  # type: ignore

    @classmethod
    def from_resp(cls, resp: dict, source: str):
        if source == "qobuz":
            return cls.from_qobuz(resp)
        elif source == "deezer":
            return cls.from_deezer(resp)
        elif source == "tidal":
            return cls.from_tidal(resp)
        else:
            raise NotImplementedError(source)
