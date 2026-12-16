"""Unit tests for Subject / Scene / Style reference roles in Tạo Ảnh & Storyboard."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.routers.image import (
    RefImageItem,
    StartImageRequest,
    build_role_guided_prompt,
    generate_image_item,
    merge_and_order_refs,
    ref_cap_for_model,
)
from backend.routers.storyboard import (
    GenerateStoryboardRequest,
    _build_gemini_ref_note,
    router as sb_router,
)


def test_merge_and_order_refs() -> None:
    assert ref_cap_for_model("nano_banana_3") == 14
    assert ref_cap_for_model("nano_banana_2") == 10
    assert ref_cap_for_model("nano_banana_pro") == 10

    # Merge global + row, deduplicate (row non-auto role overrides global auto), sort subject -> scene -> style -> auto
    global_refs = [
        {"path": "style1.png", "role": "style"},
        {"path": "shared.png", "role": "auto"},
        {"path": "auto1.png", "role": "auto"},
    ]
    row_refs = [
        {"path": "shared.png", "role": "subject"},
        {"path": "scene1.png", "role": "scene"},
        {"path": "subj2.png", "role": "subject"},
    ]
    merged = merge_and_order_refs(global_refs, row_refs, "nano_banana_3")
    assert [(m["path"], m["role"]) for m in merged] == [
        ("shared.png", "subject"),
        ("subj2.png", "subject"),
        ("scene1.png", "scene"),
        ("style1.png", "style"),
        ("auto1.png", "auto"),
    ]

    # Model cap enforcement: 14 for NB3, 10 for NB2.1
    many = [{"path": f"img_{i}.png", "role": "subject"} for i in range(20)]
    assert len(merge_and_order_refs(many, None, "nano_banana_3")) == 14
    assert len(merge_and_order_refs(many, None, "nano_banana_2")) == 10


def test_build_role_guided_prompt() -> None:
    # 1. All auto -> verbatim prompt, zero characters added
    verbatim = build_role_guided_prompt(
        "A cozy cafe in Paris",
        [{"path": "a.png", "role": "auto"}, {"path": "b.png", "role": "auto"}],
    )
    assert verbatim == "A cozy cafe in Paris"

    # 2. 1 Subject + 1 Scene + 1 Style
    guided = build_role_guided_prompt(
        "Woman drinking coffee",
        [
            {"path": "s.png", "role": "subject"},
            {"path": "sc.png", "role": "scene"},
            {"path": "st.png", "role": "style"},
        ],
    )
    assert "Image 1 is the SUBJECT" in guided
    assert "Image 2 is the SCENE" in guided
    assert "Image 3 is the STYLE" in guided
    assert guided.endswith("Woman drinking coffee")

    # 3. 2 Subjects + 1 Style
    guided2 = build_role_guided_prompt(
        "Friends walking",
        [
            {"path": "s1.png", "role": "subject"},
            {"path": "s2.png", "role": "subject"},
            {"path": "st.png", "role": "style"},
        ],
    )
    assert "Images 1 and 2 are the SUBJECT" in guided2
    assert "Image 3 is the STYLE" in guided2
    assert "SCENE" not in guided2


def test_storyboard_helpers_and_routes() -> None:
    note_plain = _build_gemini_ref_note([{"path": "a.png", "role": "auto"}])
    assert "1 ảnh tham chiếu" in note_plain and "SUBJECT" not in note_plain

    note_roles = _build_gemini_ref_note([
        {"path": "a.png", "role": "subject"},
        {"path": "b.png", "role": "scene"},
        {"path": "c.png", "role": "style"},
    ])
    assert "Ảnh 1: SUBJECT" in note_roles
    assert "Ảnh 2: SCENE" in note_roles
    assert "Ảnh 3: STYLE" in note_roles

    paths = {r.path for r in sb_router.routes}
    assert "/api/storyboard/start" in paths
    assert "/api/storyboard/plan-prompts" in paths
    assert "/api/storyboard/generate" in paths

    req = GenerateStoryboardRequest(
        idea="Perfume ad",
        prompts=["Scene 1", "Scene 2"],
        global_refs=[RefImageItem(path="a.png", role="subject")],
        per_scene_refs=[[RefImageItem(path="b.png", role="scene")], []],
    )
    assert len(req.prompts) == 2

    img_req = StartImageRequest(
        prompts=["P1", "P2"],
        reference_items=[RefImageItem(path="a.png", role="style")],
        per_prompt_reference_items=[[RefImageItem(path="b.png", role="subject")], []],
    )
    assert len(img_req.prompts) == 2


async def _run_generate_image_item_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p_subj = Path(tmp) / "subj.png"
        p_scene = Path(tmp) / "scene.png"
        p_style = Path(tmp) / "style.png"
        p_missing = Path(tmp) / "does_not_exist.png"
        for p in (p_subj, p_scene, p_style):
            p.write_bytes(b"\x89PNG\r\n\x1a\n")

        class FakeClient:
            def __init__(self) -> None:
                self.uploads: list[str] = []
                self.gen_calls: list[dict] = []

            async def upload_image(self, path: str) -> str:
                self.uploads.append(path)
                return f"mid_{Path(path).stem}"

            async def generate_image(self, **kwargs) -> dict:
                self.gen_calls.append(kwargs)
                return {
                    "media_id": "gen_mid_1",
                    "download_url": "https://flow.google.com/asb/fake=d",
                    "width": 1024,
                    "height": 1024,
                }

            async def download_image(self, url: str, out_path: str, raw_bytes=None) -> bool:
                Path(out_path).parent.mkdir(parents=True, exist_ok=True)
                Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\n")
                return True

        task = {
            "id": 9992,
            "name": "test_roles",
            "image_model": "nano_banana_3",
            "aspect_ratio": "1:1",
        }
        broadcast_events: list[tuple[str, dict]] = []

        async def _capture_broadcast(event: str, payload: dict) -> None:
            broadcast_events.append((event, payload))

        with (
            patch("backend.routers.image.db.update_item"),
            patch("backend.routers.image.db.update_task"),
            patch("backend.routers.image.db.get_task_items", return_value=[]),
            patch("backend.routers.image.db.get_setting", return_value=False),
            patch("backend.routers.image.hub.broadcast", side_effect=_capture_broadcast),
            patch("backend.routers.image.get_save_dir", return_value=Path(tmp) / "out"),
            patch("backend.services.hub_client.reserve", new=AsyncMock(return_value={"ok": True})),
            patch("backend.services.hub_client.commit_result", new=AsyncMock()),
        ):
            # Case 1: Role-guided refs with a missing file skipped -> indices stay 1, 2, 3 aligned
            c1 = FakeClient()
            item_roles = {
                "id": 101,
                "prompt": "Hero portrait in misty forest",
                "extra_json": json.dumps({
                    "image_resolution": "2k",
                    "reference_items": [
                        {"path": str(p_subj), "role": "subject"},
                        {"path": str(p_missing), "role": "subject"},
                        {"path": str(p_scene), "role": "scene"},
                        {"path": str(p_style), "role": "style"},
                    ],
                }),
            }
            ok = await generate_image_item(c1, task, item_roles)
            assert ok is True
            assert c1.gen_calls[0]["reference_images"] == ["mid_subj", "mid_scene", "mid_style"]
            sent_prompt = c1.gen_calls[0]["prompt"]
            assert "Image 1 is the SUBJECT" in sent_prompt
            assert "Image 2 is the SCENE" in sent_prompt
            assert "Image 3 is the STYLE" in sent_prompt
            assert sent_prompt.endswith("Hero portrait in misty forest")
            # UI broadcast MUST keep clean original prompt (not leak role header)
            completed = [p for ev, p in broadcast_events if ev == "item_completed"]
            assert completed[-1]["prompt"] == "Hero portrait in misty forest"

            # Case 2: Legacy extra_json with only reference_images -> untouched verbatim prompt
            c2 = FakeClient()
            item_legacy = {
                "id": 102,
                "prompt": "Simple sunset landscape",
                "extra_json": json.dumps({
                    "image_resolution": "1k",
                    "reference_images": [str(p_scene)],
                }),
            }
            ok = await generate_image_item(c2, task, item_legacy)
            assert ok is True
            assert c2.gen_calls[0]["reference_images"] == ["mid_scene"]
            assert c2.gen_calls[0]["prompt"] == "Simple sunset landscape"


if __name__ == "__main__":
    test_merge_and_order_refs()
    test_build_role_guided_prompt()
    test_storyboard_helpers_and_routes()
    asyncio.run(_run_generate_image_item_tests())
    print("OK: All Tạo Ảnh & Storyboard Subject/Scene/Style role tests passed!")
