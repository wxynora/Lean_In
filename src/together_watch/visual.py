from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from .models import ContextEnvelope, PlotChunk, VisualFrame, VisualPanel, WatchSession


def _current_epoch(session: WatchSession) -> int:
    return session.snapshot.timeline_epoch if session.snapshot is not None else 0


def _current_frames(
    session: WatchSession, live_frames: Sequence[VisualFrame],
) -> dict[str, VisualFrame]:
    return {
        frame.frame_id: frame
        for frame in live_frames
        if (frame.session_id, frame.media_id, frame.timeline_epoch)
        == (session.session_id, session.media.media_id, _current_epoch(session))
    }


def _epoch_timestamp(event: tuple[int, int] | None, epoch: int) -> str:
    if event is None or event[0] != epoch:
        return ""
    return datetime.fromtimestamp(event[1] / 1000, UTC).isoformat()


class VisualStatusTracker:
    """Separate the host's live frame cache from generation and delivery history."""

    def __init__(self) -> None:
        self._generated: dict[str, tuple[int, int]] = {}
        self._delivered: dict[str, tuple[int, int]] = {}

    def record_generation(
        self, session: WatchSession, live_frames: Sequence[VisualFrame], *, now_ms: int,
    ) -> None:
        if len(_current_frames(session, live_frames)) >= 2:
            event = (_current_epoch(session), now_ms)
            self._generated[session.session_id] = max(
                self._generated.get(session.session_id, event), event,
            )

    def record_delivery(
        self, session: WatchSession, *, timeline_epoch: int, now_ms: int,
    ) -> None:
        if timeline_epoch == _current_epoch(session):
            event = (timeline_epoch, now_ms)
            self._delivered[session.session_id] = max(
                self._delivered.get(session.session_id, event), event,
            )

    def status(
        self,
        session: WatchSession,
        live_frames: Sequence[VisualFrame],
        *,
        generation_error: str = "",
    ) -> dict[str, str | int]:
        epoch = _current_epoch(session)
        positions = [frame.at_ms for frame in _current_frames(session, live_frames).values()]
        generated_at = _epoch_timestamp(self._generated.get(session.session_id), epoch)
        delivered_at = _epoch_timestamp(self._delivered.get(session.session_id), epoch)
        error = generation_error if not generated_at else ""
        return {
            "count": len(positions),
            "covered_from_ms": min(positions, default=0),
            "covered_until_ms": max(positions, default=0),
            "generation_status": "ready" if generated_at else "failed" if error else "pending",
            "generation_ready_at": generated_at,
            "delivery_status": "delivered" if delivered_at else "pending",
            "last_delivered_at": delivered_at,
            "error": error,
        }


def _chunk_midpoint(chunk: PlotChunk) -> int:
    return max(0, (chunk.start_ms + chunk.end_ms) // 2)


def _current_target(envelope: ContextEnvelope) -> int:
    if envelope.current_chunks:
        return min(
            envelope.message_playhead_ms,
            _chunk_midpoint(envelope.current_chunks[-1]),
        )
    return envelope.message_playhead_ms


def _related_target(envelope: ContextEnvelope) -> int:
    if envelope.related_watched_chunks:
        selected = next(
            (
                chunk
                for chunk in envelope.related_watched_chunks
                if chunk.chunk_id == envelope.visual_related_chunk_id
            ),
            envelope.related_watched_chunks[-1],
        )
        return _chunk_midpoint(selected)
    return max(0, envelope.message_playhead_ms - 15_000)


def _arrival_target(envelope: ContextEnvelope) -> int:
    if envelope.reply_arrival_chunks:
        return min(
            envelope.reply_arrival_until_ms,
            _chunk_midpoint(envelope.reply_arrival_chunks[-1]),
        )
    return envelope.reply_arrival_until_ms


def _nearest(
    frames: Sequence[VisualFrame],
    target_ms: int,
    *,
    used_ids: set[str],
    max_distance_ms: int | None,
) -> VisualFrame | None:
    available = [frame for frame in frames if frame.frame_id not in used_ids]
    if not available:
        return None
    selected = min(
        available,
        key=lambda frame: (abs(frame.at_ms - target_ms), frame.at_ms, frame.frame_id),
    )
    if max_distance_ms is not None and abs(selected.at_ms - target_ms) > max_distance_ms:
        return None
    return selected


def select_contact_sheet_panels(
    frames: Sequence[VisualFrame],
    envelope: ContextEnvelope,
) -> tuple[VisualPanel, ...]:
    """Select four deduplicated plot-aware frames for a host-built contact sheet."""

    eligible = tuple(
        sorted(
            (
                frame
                for frame in frames
                if frame.session_id == envelope.session_id
                and frame.media_id == envelope.media_id
                and frame.timeline_epoch == envelope.timeline_epoch
                and frame.at_ms <= envelope.reply_arrival_until_ms
            ),
            key=lambda frame: (frame.at_ms, frame.frame_id),
        )
    )
    targets = (
        ("A", "当前剧情", _current_target(envelope), 35_000),
        ("B", "相关已观看片段", _related_target(envelope), None),
        ("C", "预计抵达剧情", _arrival_target(envelope), 35_000),
        ("D", "预计回复抵达", envelope.reply_arrival_until_ms, 35_000),
    )
    selected: list[VisualPanel] = []
    used_ids: set[str] = set()
    for role, purpose, target_ms, max_distance_ms in targets:
        frame = _nearest(
            eligible,
            target_ms,
            used_ids=used_ids,
            max_distance_ms=max_distance_ms,
        )
        if frame is None:
            continue
        used_ids.add(frame.frame_id)
        selected.append(VisualPanel(role=role, purpose=purpose, frame=frame))
    return tuple(selected)
