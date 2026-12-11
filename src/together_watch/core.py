from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

from .actions import create_danmaku_action, validate_danmaku_action
from .adapters import PlotRecallAdapter
from .context import build_context_envelope
from .models import (
    ActionValidation,
    ClientCapabilities,
    ContextEnvelope,
    DanmakuAction,
    MediaDescriptor,
    PlaybackSnapshot,
    PlotChunk,
    RiskEvent,
    ReplyLatencyProfile,
    SessionMode,
    SnapshotApplyResult,
    WatchSession,
)
from .recall import Bm25PlotRecall
from .timeline import (
    ReplyLatencyTracker,
    TimelineTracker,
    advance_through_cached_intervals,
    cached_interval_at,
    merge_cached_intervals,
    scheduled_future_until_ms,
)
from .visual import VisualStatusTracker


class WatchCoreError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _RetainedAnalysis:
    media: MediaDescriptor
    chunks: tuple[PlotChunk, ...]
    risks: tuple[RiskEvent, ...]
    coverage: tuple[tuple[int, int], ...]
    knowledge_card: dict[str, Any]
    subtitle_reference: dict[str, Any]


class WatchCore:
    def __init__(self, *, recall: PlotRecallAdapter | None = None) -> None:
        self._recall = recall or Bm25PlotRecall()
        self._reply_latencies = ReplyLatencyTracker()
        self.visual_status = VisualStatusTracker()
        self._sessions: dict[str, WatchSession] = {}
        self._timelines: dict[str, TimelineTracker] = {}
        self._chunks: dict[str, list[PlotChunk]] = {}
        self._risks: dict[str, list[RiskEvent]] = {}
        self._coverage: dict[str, tuple[tuple[int, int], ...]] = {}
        self._analysis_references: dict[str, dict[str, dict[str, Any]]] = {}
        self._retained_analysis: dict[tuple[str, str], _RetainedAnalysis] = {}
        self._creation_keys: dict[str, tuple[tuple[object, ...], str]] = {}
        self._consumed_action_ids: set[str] = set()

    def create_session(
        self,
        *,
        media: MediaDescriptor,
        mode: SessionMode,
        capabilities: ClientCapabilities,
        session_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WatchSession:
        if not capabilities.playback_snapshot:
            raise WatchCoreError("playback_snapshot capability is required")
        normalized_key = str(idempotency_key or "").strip()
        creation_fingerprint: tuple[object, ...] = (media, mode, capabilities)
        if normalized_key and normalized_key in self._creation_keys:
            previous_fingerprint, previous_session_id = self._creation_keys[normalized_key]
            if previous_fingerprint != creation_fingerprint:
                raise WatchCoreError("idempotency_key was reused with different session data")
            return self.get_session(previous_session_id)
        resolved_session_id = session_id or f"watch_{uuid4().hex}"
        if resolved_session_id in self._sessions:
            raise WatchCoreError("session_id already exists")
        session = WatchSession(
            session_id=resolved_session_id,
            media=media,
            mode=mode,
            capabilities=capabilities,
        )
        self._sessions[resolved_session_id] = session
        self._timelines[resolved_session_id] = TimelineTracker(media.media_id)
        self._chunks[resolved_session_id] = []
        self._risks[resolved_session_id] = []
        self._coverage[resolved_session_id] = ()
        self._analysis_references[resolved_session_id] = {
            "knowledge_card": {},
            "subtitle_reference": {},
        }
        if normalized_key:
            self._creation_keys[normalized_key] = (
                creation_fingerprint,
                resolved_session_id,
            )
        return session

    def get_session(self, session_id: str) -> WatchSession:
        try:
            return self._sessions[session_id]
        except KeyError as exc:
            raise WatchCoreError("unknown session") from exc

    def start_session(self, session_id: str) -> WatchSession:
        session = self.get_session(session_id)
        session.started = True
        return session

    def apply_snapshot(
        self,
        session_id: str,
        snapshot: PlaybackSnapshot,
    ) -> SnapshotApplyResult:
        session = self.get_session(session_id)
        if snapshot.is_playing and not session.started:
            return SnapshotApplyResult(False, "session_not_started")
        if snapshot.duration_ms != session.media.duration_ms:
            return SnapshotApplyResult(False, "duration_mismatch")
        previous_epoch = session.snapshot.timeline_epoch if session.snapshot is not None else None
        result = self._timelines[session_id].apply(snapshot)
        if result.applied:
            session.snapshot = snapshot
            if previous_epoch is not None and snapshot.timeline_epoch != previous_epoch:
                self._reuse_completed_results(session_id, snapshot.timeline_epoch)
        return result

    def record_analysis_coverage(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
    ) -> tuple[tuple[int, int], ...]:
        session = self.get_session(session_id)
        if start_ms < 0 or end_ms <= start_ms or end_ms > session.media.duration_ms:
            raise WatchCoreError("analysis coverage is outside media bounds")
        self._coverage[session_id] = merge_cached_intervals(
            (*self._coverage[session_id], (start_ms, end_ms))
        )
        return self._coverage[session_id]

    def reusable_coverage_at(
        self,
        session_id: str,
        *,
        position_ms: int,
    ) -> tuple[int, int] | None:
        self.get_session(session_id)
        return cached_interval_at(self._coverage[session_id], position_ms)

    def next_uncovered_ms(self, session_id: str, *, position_ms: int) -> int:
        self.get_session(session_id)
        return advance_through_cached_intervals(self._coverage[session_id], position_ms)

    def _reuse_completed_results(self, session_id: str, timeline_epoch: int) -> None:
        chunks_by_key: dict[tuple[object, ...], PlotChunk] = {}
        for chunk in self._chunks[session_id]:
            key = (
                chunk.start_ms,
                chunk.end_ms,
                chunk.summary,
                chunk.dialogue_summary,
                chunk.tags,
                chunk.characters,
            )
            chunks_by_key[key] = chunk
        for chunk in chunks_by_key.values():
            if chunk.timeline_epoch == timeline_epoch:
                continue
            base_id = chunk.chunk_id.split("@epoch:", 1)[0]
            self._chunks[session_id].append(
                replace(
                    chunk,
                    chunk_id=f"{base_id}@epoch:{timeline_epoch}",
                    timeline_epoch=timeline_epoch,
                )
            )

        risks_by_key: dict[tuple[object, ...], RiskEvent] = {}
        for risk in self._risks[session_id]:
            key = (
                risk.warn_at_ms,
                risk.start_ms,
                risk.end_ms,
                risk.severity,
                risk.categories,
            )
            risks_by_key[key] = risk
        for risk in risks_by_key.values():
            if risk.timeline_epoch == timeline_epoch:
                continue
            base_id = risk.risk_id.split("@epoch:", 1)[0]
            self._risks[session_id].append(
                replace(
                    risk,
                    risk_id=f"{base_id}@epoch:{timeline_epoch}",
                    timeline_epoch=timeline_epoch,
                )
            )

    def add_plot_chunks(self, session_id: str, chunks: Sequence[PlotChunk]) -> None:
        session = self.get_session(session_id)
        for chunk in chunks:
            if chunk.session_id != session.session_id:
                raise WatchCoreError("plot chunk belongs to another session")
            if chunk.end_ms > session.media.duration_ms:
                raise WatchCoreError("plot chunk exceeds media duration")
        existing = {
            (chunk.timeline_epoch, chunk.chunk_id): chunk
            for chunk in self._chunks[session_id]
        }
        existing.update({(chunk.timeline_epoch, chunk.chunk_id): chunk for chunk in chunks})
        self._chunks[session_id] = list(existing.values())

    def add_risk_events(self, session_id: str, risks: Sequence[RiskEvent]) -> None:
        session = self.get_session(session_id)
        for risk in risks:
            if risk.session_id != session.session_id:
                raise WatchCoreError("risk event belongs to another session")
            if risk.end_ms > session.media.duration_ms:
                raise WatchCoreError("risk event exceeds media duration")
        existing = {
            (risk.timeline_epoch, risk.risk_id): risk
            for risk in self._risks[session_id]
        }
        existing.update({(risk.timeline_epoch, risk.risk_id): risk for risk in risks})
        self._risks[session_id] = list(existing.values())

    def set_analysis_references(
        self,
        session_id: str,
        *,
        knowledge_card: Mapping[str, Any] | None = None,
        subtitle_reference: Mapping[str, Any] | None = None,
    ) -> None:
        self.get_session(session_id)
        self._analysis_references[session_id] = {
            "knowledge_card": deepcopy(dict(knowledge_card or {})),
            "subtitle_reference": deepcopy(dict(subtitle_reference or {})),
        }

    def analysis_references(self, session_id: str) -> dict[str, dict[str, Any]]:
        self.get_session(session_id)
        return deepcopy(self._analysis_references[session_id])

    def retain_viewing_analysis(self, viewing_id: str, session_id: str) -> int | None:
        clean_viewing_id = str(viewing_id or "").strip()
        if not clean_viewing_id:
            raise WatchCoreError("viewing_id is required")
        session = self.get_session(session_id)
        references = self._analysis_references[session_id]
        retained = _RetainedAnalysis(
            media=session.media,
            chunks=self._canonical_chunks(session_id),
            risks=self._canonical_risks(session_id),
            coverage=self._coverage[session_id],
            knowledge_card=deepcopy(references["knowledge_card"]),
            subtitle_reference=deepcopy(references["subtitle_reference"]),
        )
        has_analysis = bool(
            retained.chunks
            or retained.risks
            or retained.coverage
            or retained.knowledge_card
            or retained.subtitle_reference
        )
        if not has_analysis:
            return None
        self._retained_analysis[(clean_viewing_id, session.media.part_key)] = retained
        return max((end_ms for _, end_ms in retained.coverage), default=0)

    def restore_viewing_analysis(self, viewing_id: str, session_id: str) -> bool:
        clean_viewing_id = str(viewing_id or "").strip()
        if not clean_viewing_id:
            raise WatchCoreError("viewing_id is required")
        session = self.get_session(session_id)
        retained = self._retained_analysis.get((clean_viewing_id, session.media.part_key))
        if retained is None:
            return False
        if self._media_cache_identity(retained.media) != self._media_cache_identity(session.media):
            raise WatchCoreError("saved analysis belongs to another media revision")
        timeline_epoch = session.snapshot.timeline_epoch if session.snapshot is not None else 0
        self._chunks[session_id] = [
            replace(
                chunk,
                chunk_id=chunk.chunk_id.split("@epoch:", 1)[0],
                session_id=session_id,
                timeline_epoch=timeline_epoch,
            )
            for chunk in retained.chunks
        ]
        self._risks[session_id] = [
            replace(
                risk,
                risk_id=risk.risk_id.split("@epoch:", 1)[0],
                session_id=session_id,
                timeline_epoch=timeline_epoch,
            )
            for risk in retained.risks
        ]
        self._coverage[session_id] = retained.coverage
        self._analysis_references[session_id] = {
            "knowledge_card": deepcopy(retained.knowledge_card),
            "subtitle_reference": deepcopy(retained.subtitle_reference),
        }
        return True

    def _canonical_chunks(self, session_id: str) -> tuple[PlotChunk, ...]:
        unique: dict[tuple[object, ...], PlotChunk] = {}
        for chunk in self._chunks[session_id]:
            key = (
                chunk.start_ms,
                chunk.end_ms,
                chunk.summary,
                chunk.dialogue_summary,
                chunk.tags,
                chunk.characters,
            )
            unique[key] = chunk
        return tuple(sorted(unique.values(), key=lambda item: (item.start_ms, item.end_ms)))

    def _canonical_risks(self, session_id: str) -> tuple[RiskEvent, ...]:
        unique: dict[tuple[object, ...], RiskEvent] = {}
        for risk in self._risks[session_id]:
            key = (
                risk.warn_at_ms,
                risk.start_ms,
                risk.end_ms,
                risk.severity,
                risk.categories,
            )
            unique[key] = risk
        return tuple(sorted(unique.values(), key=lambda item: (item.warn_at_ms, item.start_ms)))

    @staticmethod
    def _media_cache_identity(media: MediaDescriptor) -> tuple[str, str, str]:
        revision = media.local_media.media_revision if media.local_media is not None else ""
        return media.media_id, media.part_key, revision

    def build_context(
        self,
        session_id: str,
        *,
        recent_user_messages: str | Sequence[str] = (),
        story_background: str = "",
    ) -> ContextEnvelope:
        session = self.get_session(session_id)
        if not session.started:
            raise WatchCoreError("session is not started")
        snapshot = session.snapshot
        if snapshot is None:
            raise WatchCoreError("session has no playback snapshot")
        active_chunks = [
            chunk
            for chunk in self._chunks[session_id]
            if chunk.timeline_epoch == snapshot.timeline_epoch
        ]
        watched = [chunk for chunk in active_chunks if chunk.end_ms <= snapshot.playhead_ms]
        related = self._recall.recall(recent_user_messages, watched)
        reply_latency = self._reply_latencies.profile(session_id)
        return build_context_envelope(
            session_id=session_id,
            snapshot=snapshot,
            mode=session.mode,
            chunks=active_chunks,
            related_watched_chunks=related,
            story_background=story_background,
            reply_latency=reply_latency,
        )

    def record_reply_latency(
        self,
        session_id: str,
        *,
        job_id: str,
        latency_ms: int,
        source: str = "gateway_first_visible",
        observed_at_ms: int | None = None,
    ) -> ReplyLatencyProfile:
        self.get_session(session_id)
        return self._reply_latencies.record(
            session_id=session_id,
            job_id=job_id,
            latency_ms=latency_ms,
            source=source,
            observed_at_ms=observed_at_ms,
        )

    def reply_latency_profile(self, session_id: str) -> ReplyLatencyProfile:
        self.get_session(session_id)
        return self._reply_latencies.profile(session_id)

    def upcoming_risks(self, session_id: str) -> tuple[RiskEvent, ...]:
        session = self.get_session(session_id)
        snapshot = session.snapshot
        if snapshot is None:
            return ()
        until_ms = scheduled_future_until_ms(snapshot)
        risks = [
            risk
            for risk in self._risks[session_id]
            if risk.timeline_epoch == snapshot.timeline_epoch
            and risk.end_ms >= snapshot.playhead_ms
            and risk.warn_at_ms <= until_ms
        ]
        return tuple(sorted(risks, key=lambda risk: (risk.warn_at_ms, risk.start_ms)))

    def prepare_danmaku(
        self,
        session_id: str,
        *,
        target_ms: int,
        text: str,
    ) -> tuple[DanmakuAction, ActionValidation]:
        session = self.get_session(session_id)
        if not session.mode.danmaku_enabled:
            raise WatchCoreError("danmaku is disabled")
        action = create_danmaku_action(session, target_ms=target_ms, text=text)
        if action.action_id in self._consumed_action_ids:
            return action, ActionValidation(False, "duplicate_action")
        validation = validate_danmaku_action(session, action)
        return action, validation

    def consume_action(self, action: DanmakuAction) -> None:
        self._consumed_action_ids.add(action.action_id)
