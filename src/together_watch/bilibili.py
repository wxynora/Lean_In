from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.cookiejar import CookieJar
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .adapters import SourceSamplingFailure, sample_frames_with_refresh
from .models import MediaDescriptor, SamplePlan, SamplePurpose
from .prefetch import align_rolling_sample_plan


HOME_URL = "https://www.bilibili.com/"
API_BASE_URL = "https://api.bilibili.com"


@dataclass(frozen=True, slots=True)
class BilibiliStreams:
    video_urls: tuple[str, ...]
    audio_urls: tuple[str, ...]


def _stream_urls(stream: Mapping[str, Any]) -> tuple[str, ...]:
    candidates = [stream.get(key) for key in ("baseUrl", "base_url", "url")]
    for key in ("backupUrl", "backup_url"):
        backups = stream.get(key)
        if isinstance(backups, list):
            candidates.extend(backups)
        else:
            candidates.append(backups)
    return tuple(dict.fromkeys(
        url for url in candidates if isinstance(url, str) and url.startswith(("https://", "http://"))
    ))


def _video_score(stream: Mapping[str, Any]) -> tuple[bool, bool, int, int]:
    edges = [int(stream.get(edge) or 0) for edge in ("width", "height")]
    short_edge = min((edge for edge in edges if edge > 0), default=0)
    fits = 0 < short_edge <= 480
    codec = str(stream.get("codecs") or stream.get("codecid") or "").lower()
    avc = codec.startswith("avc") or codec in {"7", ""}
    return fits, avc, short_edge if fits else -short_edge, -int(stream.get("bandwidth") or 0)


def _terminal_frame(media: MediaDescriptor) -> tuple[int, int]:
    terminal = media.content_end_ms or media.duration_ms
    return terminal, max(0, terminal - 1000)


def bilibili_coverage_end(
    media: MediaDescriptor, plan: SamplePlan, *, covered_until_ms: int,
) -> int:
    """Advance confirmed rolling coverage to the logical end after the last usable frame."""
    terminal, last_frame = _terminal_frame(media)
    if (
        plan.purpose is SamplePurpose.ROLLING
        and plan.end_ms >= last_frame
        and covered_until_ms >= last_frame
    ):
        return max(covered_until_ms, terminal)
    return covered_until_ms


class BilibiliSource:
    """Resolve public Bilibili media for a host's existing frame and audio extractors."""

    def __init__(self, *, timeout: float | None = None) -> None:
        self.timeout = timeout
        self._cookies = CookieJar()
        self._opener = build_opener(HTTPCookieProcessor(self._cookies))

    def _open(self, url: str):
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": HOME_URL})
        try:
            return self._opener.open(request, timeout=self.timeout)
        except HTTPError as error:
            error.close()
            raise SourceSamplingFailure(
                f"Bilibili request failed: HTTP {error.code}",
                retryable=error.code not in {400, 404},
            ) from None
        except (URLError, TimeoutError) as error:
            raise SourceSamplingFailure("Bilibili request failed") from error

    def _data(self, path: str, params: Mapping[str, str | int]) -> dict[str, Any]:
        if not any(cookie.name == "buvid3" and not cookie.is_expired() for cookie in self._cookies):
            with self._open(HOME_URL):
                pass

        with self._open(f"{API_BASE_URL}{path}?{urlencode(params)}") as response:
            try:
                payload = json.load(response)
            except (UnicodeError, ValueError) as error:
                raise SourceSamplingFailure("Bilibili returned invalid JSON") from error
            except OSError as error:
                raise SourceSamplingFailure("Bilibili response could not be read") from error
        if not isinstance(payload, dict):
            raise SourceSamplingFailure("Bilibili returned an invalid response")
        code = payload.get("code")
        if code != 0:
            raise SourceSamplingFailure(
                f"Bilibili API returned code {code}",
                retryable=code not in {-400, -403, -404, 62002, 62004},
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise SourceSamplingFailure("Bilibili response did not contain data")
        return data

    def metadata(self, bvid: str) -> dict[str, Any]:
        return self._data("/x/web-interface/wbi/view", {"bvid": bvid})

    def resolve_streams(self, bvid: str, page: int) -> BilibiliStreams:
        metadata = self.metadata(bvid)
        pages = metadata.get("pages") or []
        part = next(
            (item for item in pages if isinstance(item, dict) and item.get("page") == page),
            {},
        )
        if page == 1 and not pages:
            part = metadata
        cid = part.get("cid")
        if not cid:
            raise SourceSamplingFailure("Bilibili part has no CID", retryable=False)
        data = self._data("/x/player/playurl", {
            "bvid": bvid, "cid": cid, "qn": 32, "fnval": 16, "fnver": 0, "fourk": 0,
        })
        dash = data.get("dash") or {}
        videos = [
            item for item in dash.get("video") or []
            if isinstance(item, dict) and _stream_urls(item)
        ]
        video_urls = _stream_urls(max(videos, key=_video_score)) if videos else ()
        direct = data.get("durl") or []
        if not video_urls and len(direct) == 1 and isinstance(direct[0], dict):
            video_urls = _stream_urls(direct[0])
        if not video_urls:
            raise SourceSamplingFailure("Bilibili returned no usable video stream")
        audio = [item for item in dash.get("audio") or [] if isinstance(item, dict)]
        audio_urls = next((
            urls
            for item in sorted(audio, key=lambda row: int(row.get("bandwidth") or 0))
            if (urls := _stream_urls(item))
        ), ())
        return BilibiliStreams(video_urls, audio_urls)

    def sample_frames(
        self,
        bvid: str,
        media: MediaDescriptor,
        plan: SamplePlan,
        *,
        extract_frame: Callable[[str, int], bytes],
        subtitle_cues_ms: Sequence[tuple[int, int]] = (),
    ) -> tuple[tuple[int, bytes], ...]:
        if plan.media_id != media.media_id:
            raise ValueError("sample plan belongs to another media item")
        aligned = align_rolling_sample_plan(plan, subtitle_cues_ms)
        last_frame = _terminal_frame(media)[1]
        targets = tuple(sorted({min(last_frame, at_ms) for at_ms in aligned.target_timestamps_ms}))
        if not targets:
            return ()
        return sample_frames_with_refresh(
            targets,
            resolve_stream_urls=lambda: self.resolve_streams(bvid, media.part_index).video_urls,
            extract_frame=extract_frame,
        )
