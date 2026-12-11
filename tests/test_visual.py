from __future__ import annotations

import unittest

from together_watch import (
    ClientCapabilities,
    ContextEnvelope,
    MediaDescriptor,
    PlaybackSnapshot,
    PlotChunk,
    SessionMode,
    VisualFrame,
    WatchCore,
    select_contact_sheet_panels,
)


def chunk(chunk_id: str, start_ms: int, end_ms: int) -> PlotChunk:
    return PlotChunk(
        chunk_id=chunk_id,
        session_id="watch-1",
        timeline_epoch=2,
        start_ms=start_ms,
        end_ms=end_ms,
        summary=chunk_id,
    )


class VisualPanelSelectionTest(unittest.TestCase):
    def test_cache_eviction_preserves_generation_and_delivery_until_seek(self) -> None:
        core = WatchCore()
        session = core.create_session(
            session_id="watch-1",
            media=MediaDescriptor("media-1", "bilibili_embed", "Demo", 100_000),
            mode=SessionMode(knowledge_mode="known"),
            capabilities=ClientCapabilities(playback_snapshot=True),
        )
        frames = (
            VisualFrame("a", session.session_id, session.media.media_id, 0, 10_000),
            VisualFrame("b", session.session_id, session.media.media_id, 0, 20_000),
        )
        visual = core.visual_status
        self.assertEqual(visual.status(session, (), generation_error="capture failed")[
            "generation_status"
        ], "failed")

        visual.record_generation(session, frames, now_ms=1_000)
        self.assertEqual(visual.status(session, frames)["delivery_status"], "pending")
        visual.record_delivery(session, timeline_epoch=0, now_ms=2_000)

        expired = visual.status(session, ())
        self.assertEqual(expired["count"], 0)
        self.assertEqual(expired["generation_status"], "ready")
        self.assertEqual(expired["delivery_status"], "delivered")
        self.assertTrue(expired["last_delivered_at"])

        applied = core.apply_snapshot(session.session_id, PlaybackSnapshot(
            media_id=session.media.media_id, playhead_ms=30_000, duration_ms=100_000,
            is_playing=False, playback_rate=1, timeline_epoch=1, snapshot_seq=1,
            captured_at="2026-12-11T00:00:00Z",
        ))
        self.assertTrue(applied.applied)
        visual.record_delivery(session, timeline_epoch=0, now_ms=3_000)
        after_seek = visual.status(session, frames)
        self.assertEqual(after_seek["count"], 0)
        self.assertEqual(after_seek["generation_status"], "pending")
        self.assertEqual(after_seek["delivery_status"], "pending")

    def test_selects_current_related_and_arrival_frames_without_duplicates(self) -> None:
        current = chunk("current", 35_000, 45_000)
        related = chunk("related", 5_000, 15_000)
        arrival = chunk("arrival", 60_000, 80_000)
        envelope = ContextEnvelope(
            session_id="watch-1",
            media_id="media-1",
            message_playhead_ms=40_000,
            reply_arrival_until_ms=100_000,
            story_background="",
            related_watched_chunks=(related,),
            current_chunks=(current,),
            reply_arrival_chunks=(arrival,),
            scheduled_future_chunks=(),
            timeline_epoch=2,
            visual_related_chunk_id="related",
        )
        frames = tuple(
            VisualFrame(
                frame_id=f"frame-{at_ms}",
                session_id="watch-1",
                media_id="media-1",
                timeline_epoch=2,
                at_ms=at_ms,
            )
            for at_ms in (10_000, 40_000, 70_000, 100_000)
        )

        panels = select_contact_sheet_panels(frames, envelope)

        self.assertEqual(
            [(panel.role, panel.frame.at_ms) for panel in panels],
            [("A", 40_000), ("B", 10_000), ("C", 70_000), ("D", 100_000)],
        )

    def test_rejects_frames_from_another_epoch_or_after_the_visible_boundary(self) -> None:
        envelope = ContextEnvelope(
            session_id="watch-1",
            media_id="media-1",
            message_playhead_ms=40_000,
            reply_arrival_until_ms=70_000,
            story_background="",
            related_watched_chunks=(),
            current_chunks=(),
            reply_arrival_chunks=(),
            scheduled_future_chunks=(),
            timeline_epoch=2,
        )
        frames = (
            VisualFrame("valid", "watch-1", "media-1", 2, 40_000),
            VisualFrame("stale", "watch-1", "media-1", 1, 60_000),
            VisualFrame("future", "watch-1", "media-1", 2, 80_000),
        )

        panels = select_contact_sheet_panels(frames, envelope)

        self.assertEqual({panel.frame.frame_id for panel in panels}, {"valid"})


if __name__ == "__main__":
    unittest.main()
