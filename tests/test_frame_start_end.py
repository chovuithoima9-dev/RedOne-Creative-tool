"""Unit tests for per-prompt Start + End Frame (Frames mode) video generation."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from backend.config import interpolation_model_for, video_model_for
from backend.routers.content import (
    StartTaskRequest,
    _build_content_item_extra,
    generate_content_item,
)


def test_interpolation_model_keys() -> None:
    assert interpolation_model_for("lite_lp", 4) == "veo_3_1_i2v_s_lite_4s_fl_low_priority"
    assert interpolation_model_for("lite_lp", 6) == "veo_3_1_i2v_s_lite_6s_fl_low_priority"
    assert interpolation_model_for("lite_lp", 8) == "veo_3_1_interpolation_lite_low_priority"
    assert interpolation_model_for("lite", 6) == "veo_3_1_i2v_s_lite_6s_fl"
    assert interpolation_model_for("omni_flash", 8) == "macaron_cookie_i2v_fl_8s"
    assert interpolation_model_for("omni_flash", 10) == "macaron_cookie_i2v_fl_10s"
    # Omni 1.2 Flash FL only exists up to 10s in Google Flow HTrJv — 15s must clamp to 10s
    assert interpolation_model_for("omni_flash", 15) == "macaron_cookie_i2v_fl_10s"


def test_build_content_item_extra() -> None:
    # 1. Start + End (distinct images)
    ex = _build_content_item_extra("i2v", "start_image", False, "a.jpg", "b.jpg", 0)
    assert ex == {"reference_image": "a.jpg", "end_image": "b.jpg", "video_mode": "start_end_image"}

    # 2. Start only (End empty, Loop off)
    ex = _build_content_item_extra("i2v", "start_image", False, "a.jpg", None, 1)
    assert ex == {"reference_image": "a.jpg", "video_mode": "start_image"}

    # 3. Start + Loop ON (End empty)
    ex = _build_content_item_extra("i2v", "start_image", True, "a.jpg", None, 2)
    assert ex == {"reference_image": "a.jpg", "video_mode": "start_end_image", "loop": True}

    # 4. End without Start -> HTTP 400
    try:
        _build_content_item_extra("i2v", "start_image", False, None, "b.jpg", 2)
        raise AssertionError("Expected HTTPException(400) when end_ref set without start_ref")
    except HTTPException as exc:
        assert exc.status_code == 400
        assert "#3" in exc.detail

    # 5. Ingredients mode ignores end_ref
    ex = _build_content_item_extra("i2v", "components", True, "a.jpg", "b.jpg", 0)
    assert ex == {"reference_image": "a.jpg", "video_mode": "components"}

    # 6. T2V ignores both
    ex = _build_content_item_extra("t2v", "start_image", True, "a.jpg", "b.jpg", 0)
    assert ex == {}

    # 7. Mixed batch Pydantic validation (None slots allowed)
    req = StartTaskRequest(
        mode="i2v",
        prompts=["p1", "p2", "p3"],
        reference_images=["a.jpg", "c.jpg", None],
        end_images=["b.jpg", None, None],
        video_mode="start_image",
        loop=False,
    )
    assert req.reference_images == ["a.jpg", "c.jpg", None]
    assert req.end_images == ["b.jpg", None, None]


async def _run_generate_item_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p_start = Path(tmp) / "start.jpg"
        p_end = Path(tmp) / "end.jpg"
        p_start.write_bytes(b"\xff\xd8\xff\xd9")
        p_end.write_bytes(b"\xff\xd8\xff\xd9")

        class FakeClient:
            def __init__(self) -> None:
                self.uploads: list[str] = []
                self.gen_calls: list[dict] = []

            async def upload_image(self, path: str) -> str:
                self.uploads.append(path)
                return f"media_{Path(path).stem}"

            async def generate_video(self, **kwargs) -> str:
                self.gen_calls.append(kwargs)
                return "wf_123"

            async def wait_for_completion(self, wf: str) -> dict:
                return {"state": "COMPLETE", "media_id": "vid_999"}

            async def download_to(self, media_id: str, out_path: str) -> bool:
                Path(out_path).parent.mkdir(parents=True, exist_ok=True)
                Path(out_path).write_bytes(b"mp4")
                return True

        task = {
            "id": 9991,
            "name": "test_frame_fl",
            "quality": "lite_lp",
            "aspect_ratio": "16:9",
            "duration": 6,
        }

        with (
            patch("backend.routers.content.db.update_item"),
            patch("backend.routers.content.db.update_task"),
            patch("backend.routers.content.db.get_task_items", return_value=[]),
            patch("backend.routers.content.hub.broadcast", new=AsyncMock()),
            patch("backend.routers.content.get_save_dir", return_value=Path(tmp) / "out"),
            patch("backend.services.hub_client.reserve", new=AsyncMock(return_value={"ok": True})),
            patch("backend.services.hub_client.commit_result", new=AsyncMock()),
        ):
            # Case A: Distinct Start + End -> 2 uploads + interpolation model + both media_ids
            c1 = FakeClient()
            item_fl = {
                "id": 1,
                "prompt": "dog running from garden to beach",
                "extra_json": json.dumps({
                    "reference_image": str(p_start),
                    "end_image": str(p_end),
                    "video_mode": "start_end_image",
                }),
            }
            ok = await generate_content_item(c1, task, item_fl)
            assert ok is True
            assert len(c1.uploads) == 2
            assert c1.gen_calls[0]["reference_image"] == "media_start"
            assert c1.gen_calls[0]["end_image"] == "media_end"
            assert c1.gen_calls[0]["video_mode"] == "start_end_image"
            assert c1.gen_calls[0]["model_key"] == "veo_3_1_i2v_s_lite_6s_fl_low_priority"

            # Case B: Same file as Start & End -> only 1 upload (deduplicated) + both media_ids equal
            c2 = FakeClient()
            item_same = {
                "id": 2,
                "prompt": "loop clip",
                "extra_json": json.dumps({
                    "reference_image": str(p_start),
                    "end_image": str(p_start),
                    "video_mode": "start_end_image",
                }),
            }
            ok = await generate_content_item(c2, task, item_same)
            assert ok is True
            assert len(c2.uploads) == 1
            assert c2.gen_calls[0]["reference_image"] == "media_start"
            assert c2.gen_calls[0]["end_image"] == "media_start"
            assert c2.gen_calls[0]["video_mode"] == "start_end_image"

            # Case C: Start only (no end_image, loop=False) -> start_image mode, end_image=None
            c3 = FakeClient()
            item_start_only = {
                "id": 3,
                "prompt": "start frame only",
                "extra_json": json.dumps({
                    "reference_image": str(p_start),
                    "video_mode": "start_image",
                }),
            }
            ok = await generate_content_item(c3, task, item_start_only)
            assert ok is True
            assert len(c3.uploads) == 1
            assert c3.gen_calls[0]["reference_image"] == "media_start"
            assert c3.gen_calls[0]["end_image"] is None
            assert c3.gen_calls[0]["video_mode"] == "start_image"
            assert c3.gen_calls[0]["model_key"] == video_model_for("lite_lp", "i2v", 6)


if __name__ == "__main__":
    test_interpolation_model_keys()
    test_build_content_item_extra()
    asyncio.run(_run_generate_item_tests())
    print("OK: All Start/End Frame (Frames mode) tests passed!")
