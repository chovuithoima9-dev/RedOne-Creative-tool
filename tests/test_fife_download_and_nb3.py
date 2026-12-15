"""Regression tests for Google Flow FIFE (`lh3.googleusercontent.com/asb/...`) downloads
and Nano Banana 3 (`HTrJv` live model resolver + static fallback).

Run:  python tests/test_fife_download_and_nb3.py
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services.flow_session import (
    FlowSession,
    normalize_fife_image_url,
    rewrite_asb_download_url,
)
from backend.config import (
    video_model_for,
    interpolation_model_for,
    r2v_model_for,
    cost_for_model_key,
)
from backend.services.flow_client_bridge import (
    BridgeFlowClient,
    parse_htrjv_image_models,
    parse_nzlxg_quota,
)
from backend.services import browser_bridge as bb_mod
from backend.services.error_messages import friendly_error


def test_normalize_fife_url() -> None:
    bare = "https://lh3.googleusercontent.com/asb/AEOJRHeToken123"
    assert normalize_fife_image_url(bare) == bare + "=s0"
    assert normalize_fife_image_url(bare + "=s0") == bare + "=s0"
    assert normalize_fife_image_url(bare + "=s512") == bare + "=s512"
    assert normalize_fife_image_url(bare, auth_index="2") == bare + "=s0?authuser=2"

    legacy = "https://flow-content.google/image/abc?Expires=123&Signature=xyz"
    assert normalize_fife_image_url(legacy, auth_index="2") == legacy

    assert rewrite_asb_download_url(bare) == "https://flow.google.com/asb/AEOJRHeToken123=d"
    assert rewrite_asb_download_url(bare, auth_index="2") == "https://flow.google.com/asb/AEOJRHeToken123=d?authuser=2"
    assert rewrite_asb_download_url(bare + "=s512", auth_index="2", suffix="=dv") == "https://flow.google.com/asb/AEOJRHeToken123=dv?authuser=2"
    assert rewrite_asb_download_url(legacy, auth_index="2") == legacy


def test_parse_htrjv_image_models() -> None:
    # Exact protobuf layout from Google Flow `XOb`/`ZOb`/`QOb`/`MOb`
    mock_htrjv = [
        [
            None, None, None, None,
            [],  # field 5 (video models)
            [    # field 6 (image models)
                [
                    "🍌 Nano Banana 3",
                    [["UPSAMPLER_E"], ["PAPER_VOLCANO_VERTEX"]],
                    True,
                    "nano-banana-3",
                    [["Nano Banana 3 (Preview)"]],
                ],
                [
                    "🍌 Nano Banana Pro",
                    [["GEM_PIX_2"]],
                    True,
                    "nano-banana-pro",
                    [],
                ],
                [
                    "Nano Banana 2.1",
                    [["BELUGA"]],
                    True,
                    "nano-banana-2-1",
                    [],
                ],
            ],
        ]
    ]
    parsed = parse_htrjv_image_models(mock_htrjv)
    assert parsed["nano banana 3"] == "PAPER_VOLCANO_VERTEX", parsed
    assert parsed["nano banana 3 preview"] == "PAPER_VOLCANO_VERTEX", parsed
    assert parsed["nano banana pro"] == "GEM_PIX_2", parsed
    assert parsed["nano banana 2.1"] == "BELUGA", parsed


async def test_fife_redirect_cookie_flow() -> None:
    """Verify FlowSession.download_media sends .google.com cookies on lh3.google.com redirect hop."""
    seen_requests: list[tuple[str, str]] = []
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200

    def handler(request: httpx.Request) -> httpx.Response:
        cookie_hdr = request.headers.get("cookie", "")
        seen_requests.append((str(request.url), cookie_hdr))
        # Candidate 1: same-origin flow.google.com/asb/...=d -> simulate 404 to test fallback to FIFE =s0 3-hop flow
        if request.url.host == "flow.google.com" and request.url.path.startswith("/asb/"):
            assert request.url.path.endswith("=d"), f"Expected =d, got {request.url}"
            assert "OSID=flow_osid" in cookie_hdr, f"Expected flow cookie, got {cookie_hdr}"
            return httpx.Response(404, content=b"not found")
        if request.url.host == "lh3.googleusercontent.com" and request.url.path.startswith("/asb/"):
            assert request.url.path.endswith("=s0"), f"Expected =s0, got {request.url}"
            # .google.com cookie MUST NOT leak to googleusercontent.com
            assert "SID=" not in cookie_hdr, f"Leaked SID to {request.url.host}: {cookie_hdr}"
            return httpx.Response(
                302,
                headers={"location": "https://lh3.google.com/rd-asb/step1=s0"},
            )
        if request.url.host == "lh3.google.com":
            # .google.com cookie MUST be sent to lh3.google.com
            if "SID=valid_sid" in cookie_hdr:
                return httpx.Response(
                    302,
                    headers={"location": "https://lh3.googleusercontent.com/rd-asb/authed=s0"},
                )
            return httpx.Response(
                302,
                headers={"location": "https://lh3.googleusercontent.com/rd-asb/unauthed=s0"},
            )
        if request.url.path.startswith("/rd-asb/authed"):
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(403, content=b"<html>Forbidden</html>", headers={"content-type": "text/html"})

    session = FlowSession(account_email="user@example.com")
    session.update_cookies_from_list([
        {"domain": ".google.com", "name": "SID", "value": "valid_sid", "path": "/"},
        {"domain": "flow.google.com", "name": "OSID", "value": "flow_osid", "path": "/"},
    ])

    orig_async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    try:
        httpx.AsyncClient = lambda *a, **kw: orig_async_client(
            *a, transport=transport, **{k: v for k, v in kw.items() if k != "http2"}
        )
        status, body, ct = await session.download_media("https://lh3.googleusercontent.com/asb/TEST123")
        assert status == 200, (status, ct)
        assert body == png_bytes
        assert ct == "image/png"
        assert len(seen_requests) == 4, seen_requests
    finally:
        httpx.AsyncClient = orig_async_client


async def test_bridge_download_image_retry_and_fallback() -> None:
    """Verify BridgeFlowClient.download_image refreshes cookies on 403 and falls back to ext with credentials=include."""
    client = BridgeFlowClient(page=None, account_email="test@example.com")
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x11" * 200

    class FakeSession:
        def __init__(self) -> None:
            self.auth_index = "0"
            self.cookie_str = "SID=old"
            self.calls = 0

        async def download_media(self, url: str, timeout_s: float = 60.0):
            self.calls += 1
            if self.calls == 1:
                return 403, b"<html>403</html>", "text/html"
            return 200, png_bytes, "image/png"

    fake_sess = FakeSession()

    async def fake_get_session():
        return fake_sess

    refreshed = []

    async def fake_refresh(sess):
        refreshed.append(True)
        return True

    client.get_flow_session = fake_get_session
    client._refresh_flow_cookies = fake_refresh

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.png"
        ok = await client.download_image("https://lh3.googleusercontent.com/asb/IMG1", str(out))
        assert ok is True
        assert out.read_bytes() == png_bytes
        assert fake_sess.calls == 2
        assert len(refreshed) == 1

    # Now test fallback to bridge.proxy_fetch_binary with credentials="include" + =s0
    class FailingSession:
        auth_index = "0"
        cookie_str = "SID=old"

        async def download_media(self, url: str, timeout_s: float = 60.0):
            return 403, b"<html>403</html>", "text/html"

    async def fake_get_failing_session():
        return FailingSession()

    client.get_flow_session = fake_get_failing_session
    bridge_calls = []
    orig_proxy_binary = bb_mod.bridge.proxy_fetch_binary

    async def fake_proxy_binary(**kw):
        bridge_calls.append(kw)
        return 200, png_bytes, {"content-type": "image/png"}

    bb_mod.bridge.proxy_fetch_binary = fake_proxy_binary
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "fallback.png"
            ok = await client.download_image("https://lh3.googleusercontent.com/asb/IMG2", str(out))
            assert ok is True
            assert out.read_bytes() == png_bytes
            assert len(bridge_calls) == 1
            assert bridge_calls[0]["credentials"] == "include"
            assert bridge_calls[0]["url"] == "https://flow.google.com/asb/IMG2=d"
    finally:
        bb_mod.bridge.proxy_fetch_binary = orig_proxy_binary


async def test_live_model_resolver_and_fallback() -> None:
    BridgeFlowClient._LIVE_IMAGE_MODELS.clear()
    client = BridgeFlowClient(page=None, account_email="nb3@example.com")
    rpc_calls = []

    async def fake_exec(rpc_id, inner_payload, source_path="/", timeout_ms=120000, recaptcha_action=""):
        rpc_calls.append(rpc_id)
        if rpc_id == "HTrJv":
            return {
                "status": 200,
                "rpc_result": [[None, None, None, None, [], [
                    ["Nano Banana 3", [["LIVE_NB3_KEY"]], True, "nb3", []],
                ]]],
                "error": None,
            }
        return {"status": 0, "rpc_result": None, "error": "unexpected"}

    client._execute_batchexecute = fake_exec
    key1 = await client._resolve_live_image_model("nano_banana_3")
    key2 = await client._resolve_live_image_model("nano_banana_3")
    assert key1 == "LIVE_NB3_KEY", key1
    assert key2 == "LIVE_NB3_KEY", key2
    assert rpc_calls == ["HTrJv"], f"Expected 1 cached HTrJv call, got {rpc_calls}"

    # Fallback check when HTrJv returns empty
    BridgeFlowClient._LIVE_IMAGE_MODELS.clear()
    client2 = BridgeFlowClient(page=None, account_email="fallback@example.com")

    async def fail_exec(*a, **kw):
        return {"status": 500, "rpc_result": None, "error": "err"}

    client2._execute_batchexecute = fail_exec
    assert await client2._resolve_live_image_model("nano_banana_3") is None
    assert client2.BOQ_IMAGE_MODEL_MAP["nano_banana_3"] == "BELUGA_THINKING_MED"


def test_auth_index_and_recaptcha_error() -> None:
    b = bb_mod.BrowserBridge()
    b.update_tab_state(
        status="ready",
        url="https://flow.google.com/u/2/?pli=1",
        email="user2@example.com",
    )
    b.update_tab_state(
        status="ready",
        url="https://flow.google.com/project/12345678-1234-1234-1234-1234567890ab",
        email="user0@example.com",
    )
    assert b.get_active_auth_index("user2@example.com") == "2"
    assert b.get_active_auth_index("user0@example.com") == "0"

    msg = friendly_error("grecaptcha.enterprise not loaded")
    assert "flow.google.com" in msg.lower(), msg
    assert "dự án" in msg.lower() or "project" in msg.lower(), msg


async def test_z9catf_ifxmud_lcey2c_nprqif_protocol() -> None:
    """Verify Dec 2026 Google Flow RPCs: Z9cAtf (2K + auto-downgrade), LcEY2c (8K), nprQif, iFxMud, as29s."""
    client = BridgeFlowClient(page=None, account_email="dec2026@example.com")
    client.project_id = "767fe43a-65c0-43d9-9208-d73b23a9ea02"
    BridgeFlowClient._LIVE_IMAGE_MODELS["dec2026@example.com"] = (
        9999999999.0,
        {"nano banana 3": "BELUGA_THINKING_MED", "nano banana 2.1": "BELUGA", "nano banana 2 lite": "HARBOR_SEAL"},
    )

    async def noop_ensure():
        return client.project_id

    async def noop_preflight():
        return None

    client.ensure_project_id = noop_ensure
    client.preflight_session = noop_preflight

    calls: list[tuple[str, list]] = []

    async def fake_exec(rpc_id, inner_payload, source_path="/", timeout_ms=120000, recaptcha_action=""):
        calls.append((rpc_id, inner_payload))
        if rpc_id == "Z9cAtf":
            cand = inner_payload[0][0]
            # Verify 18-element Nano Banana 3 2K layout on first call -> simulate Free-tier denial to test 1K downgrade
            if len(calls) == 1:
                assert len(cand) == 18 and cand[5] == "BELUGA_THINKING_MED" and cand[14] == 3 and cand[17] == 2, cand
                return {"status": 200, "rpc_result": None, "error": "PUBLIC_ERROR_MODEL_ACCESS_DENIED"}
            # Second call MUST have downgraded to res_code == 1
            assert len(cand) == 18 and cand[17] == 1, cand
            return {
                "status": 200,
                "rpc_result": [[["img-media-1", client.project_id, "wf-1", None, None, [[0, 0], None, None, None, None, None, [], None, [6], 1]]]],
                "error": None,
            }
        if rpc_id == "iFxMud":
            mid = inner_payload[0][0]
            if mid == "img-media-1":
                return {
                    "status": 200,
                    "rpc_result": [[["img-media-1", client.project_id, "wf-1", None, None, [[0, 0], None, None, None, None, None, [], None, [3], 1, "https://lh3.googleusercontent.com/asb/IMG_OK"], [[None, 12345, None, None, None, None, None, "p", 38, "", None, "", None, "https://lh3.googleusercontent.com/asb/IMG_OK", 3], None, [1376, 768]]]]],
                    "error": None,
                }
            if mid == "up8k-media-1":
                return {
                    "status": 200,
                    "rpc_result": [[["up8k-media-1", client.project_id, "wf-1", None, None, [[0, 0], None, None, None, None, None, [], None, [3], 1, "https://lh3.googleusercontent.com/asb/UP8K_OK"], [[None, None], None, [10880, 6120]]]]],
                    "error": None,
                }
            if mid == "vid-media-1":
                return {
                    "status": 200,
                    "rpc_result": [[["vid-media-1", client.project_id, "wf-v", None, None, [[0, 0], "p", None, None, None, None, [], None, [3], 1, None]]]],
                    "error": None,
                }
        if rpc_id == "LcEY2c":
            assert inner_payload[0] == "img-media-1" and inner_payload[1] == 3, inner_payload
            return {"status": 200, "rpc_result": [["up8k-media-1", client.project_id]], "error": None}
        if rpc_id == "nprQif":
            cand = inner_payload[0][0]
            assert cand[1] == "macaron_cookie_i2v_fl_6s", cand
            assert cand[4][1] == "start-id" and cand[5][1] == "end-id", cand
            assert inner_payload[2][1] == 1, inner_payload
            return {"status": 200, "rpc_result": [None, 51, [], [["vid-media-1", client.project_id]]], "error": None}
        if rpc_id == "as29s":
            assert inner_payload == ["vid-media-1", None, [1]], inner_payload
            return {"status": 200, "rpc_result": ["vid-media-1", client.project_id, "wf-v", None, None, [[0, 0], "p", None, None, None, None, [], None, [3], 1, "https://lh3.googleusercontent.com/asb/VID_OK"]], "error": None}
        return {"status": 500, "rpc_result": None, "error": f"unexpected {rpc_id}"}

    client._execute_batchexecute = fake_exec

    # 1) Z9cAtf + auto-downgrade 2K->1K + iFxMud poll
    img = await client.generate_image("a dog", model_key="nano_banana_3", aspect_ratio="16:9", image_resolution="2k")
    assert img["media_id"] == "img-media-1" and img["download_url"].endswith("IMG_OK") and img["width"] == 1376, img

    # 2) LcEY2c 8K upscale + iFxMud poll
    up = await client.upscale_image("img-media-1", resolution="8k")
    assert up["media_id"] == "up8k-media-1" and up["width"] == 10880 and up["height"] == 6120 and up["download_url"].endswith("UP8K_OK"), up

    # 3) nprQif First+Last Frame + iFxMud poll_status + as29s FIFE video URL
    vid_id = await client.generate_video(
        "a dog",
        reference_image="start-id",
        end_image="end-id",
        model_key="macaron_cookie_i2v_fl_6s",
        aspect_ratio="16:9",
        duration=6,
        video_mode="start_end_image",
    )
    assert vid_id == "vid-media-1"
    st = await client.poll_status(vid_id)
    assert st["state"] == "COMPLETED", st
    v_url = await client.get_download_url(vid_id, for_video=True)
    assert v_url == "https://lh3.googleusercontent.com/asb/VID_OK", v_url


def test_video_model_config_mappings() -> None:
    assert video_model_for("omni_flash", "t2v", 15) == "macaron_cookie_t2v_15s"
    assert video_model_for("omni_flash", "i2v", 6) == "macaron_cookie_i2v_6s"
    assert interpolation_model_for("omni_flash", 10) == "macaron_cookie_i2v_fl_10s"
    assert r2v_model_for("omni_flash", 8) == "macaron_cookie_r2v_8s"
    assert video_model_for("lite_lp", "t2v", 4) == "veo_3_1_t2v_lite_4s_low_priority"
    assert video_model_for("lite_lp", "i2v", 6) == "veo_3_1_i2v_s_lite_6s_low_priority"
    assert interpolation_model_for("lite", 6) == "veo_3_1_i2v_s_lite_6s_fl"
    assert interpolation_model_for("lite_lp", 8) == "veo_3_1_interpolation_lite_low_priority"
    assert cost_for_model_key("macaron_cookie_t2v_6s") == 18
    assert cost_for_model_key("macaron_cookie_t2v_15s") == 60
    assert cost_for_model_key("veo_3_1_t2v_lite_4s_low_priority") == 0


def test_nzlxg_ultra_tier_detection_and_preservation() -> None:
    # Real HAR / live samples:
    # ULTRA with 51 credits: [51, 2, 3, 3, null, 51, [ts, ns]]
    q_ultra_51 = parse_nzlxg_quota([51, 2, 3, 3, None, 51, [1798253830, 805000000]])
    assert q_ultra_51 == {"remainingCredits": 51, "tier": "ULTRA"}, q_ultra_51
    # ULTRA with only 5 credits left — MUST still be ULTRA (not downgraded to FREE!)
    q_ultra_5 = parse_nzlxg_quota([5, 2, 3, 3, None, 5, [1798253830, 805000000]])
    assert q_ultra_5 == {"remainingCredits": 5, "tier": "ULTRA"}, q_ultra_5
    # PRO SKU == 2
    q_pro = parse_nzlxg_quota([120, 1, 2, 2, None, 120])
    assert q_pro == {"remainingCredits": 120, "tier": "PRO"}, q_pro
    # FREE with 50 credits: [50, 3, 4, 1, null, 50, [ts, ns]]
    q_free = parse_nzlxg_quota([50, 3, 4, 1, None, 50, [1797396583, 287236000]])
    assert q_free == {"remainingCredits": 50, "tier": "FREE"}, q_free

    # BrowserBridge MUST NOT let heuristic DOM tab_tier="FREE" overwrite verified ULTRA
    b = bb_mod.BrowserBridge()
    b.update_tab_state("ready", "https://flow.google.com/u/2/project/abc", email="u@example.com", tier="FREE")
    b.set_verified_account_quota("u@example.com", "ULTRA", 5)
    assert b.get_active_account_tier() == "ULTRA"
    # Subsequent DOM poll reporting FREE must keep ULTRA intact
    b.update_tab_state("ready", "https://flow.google.com/u/2/project/abc", email="u@example.com", tier="FREE")
    assert b.get_active_account_tier() == "ULTRA"
    assert b.get_active_account_credits() == 5


async def test_direct_image_editor_csdynb_and_z9catf_modes() -> None:
    """Verify CsdYNb object detection + Z9cAtf isolate/recolor/prompt edits match HAR wire layouts."""
    client = BridgeFlowClient(page=None, account_email="editor@example.com")
    client.project_id = "767fe43a-65c0-43d9-9208-d73b23a9ea02"
    BridgeFlowClient._LIVE_IMAGE_MODELS["editor@example.com"] = (
        9999999999.0,
        {"nano banana 3": "BELUGA_THINKING_MED"},
    )

    async def noop_ensure():
        return client.project_id

    async def noop_preflight():
        return {"remainingCredits": 51, "tier": "ULTRA"}

    client.ensure_project_id = noop_ensure
    client.preflight_session = noop_preflight

    captured: list[tuple[str, list, str]] = []

    async def fake_exec(rpc_id, inner_payload, source_path="/", timeout_ms=120000, recaptcha_action=""):
        captured.append((rpc_id, inner_payload, source_path))
        if rpc_id == "CsdYNb":
            assert inner_payload == ["base-mid-1"]
            return {
                "status": 200,
                "rpc_result": [[
                    [[128, 137, 981, 638], "Dog", 3],
                    [[66, None, 347, 403], "Wooden fence", 4],
                ]],
                "error": None,
            }
        if rpc_id == "Z9cAtf":
            cand = inner_payload[0][0]
            assert len(cand) == 18, cand
            assert cand[2] == [["base-mid-1", None, None, None, 2]], cand[2]
            assert cand[7][4] == "wf-edit-1", cand[7]
            if cand[15] is not None and len(cand[15][0]) == 5:
                # Isolate mode
                assert cand[8] == [] and cand[14] is None and cand[15][0][4] == [], cand
                return {
                    "status": 200,
                    "rpc_result": [[["iso-mid-1", client.project_id, "wf-edit-1", None, None, [[0, 0], None, None, None, None, None, [], None, [6], 1]]]],
                    "error": None,
                }
            if cand[15] is not None and len(cand[15][0]) == 6:
                # Recolor mode
                assert cand[8] == [] and cand[14] == 3 and cand[15][0][5] == ["#7B0628"], cand
                return {
                    "status": 200,
                    "rpc_result": [[["rec-mid-1", client.project_id, "wf-edit-1", None, None, [[0, 0], None, None, None, None, None, [], None, [6], 1]]]],
                    "error": None,
                }
            # Prompt edit mode
            assert cand[15] is None and cand[14] == 3 and isinstance(cand[8], list), cand
            assert "golden hour" in cand[8][0][0][0], cand[8]
            return {
                "status": 200,
                "rpc_result": [[["prm-mid-1", client.project_id, "wf-edit-1", None, None, [[0, 0], None, None, None, None, None, [], None, [6], 1]]]],
                "error": None,
            }
        if rpc_id == "iFxMud":
            mid = inner_payload[0][0]
            return {
                "status": 200,
                "rpc_result": [[
                    [mid, client.project_id, "wf-edit-1", None, None,
                     [[0, 0], None, None, None, None, None, [], None, [3], 1, f"https://lh3.googleusercontent.com/asb/{mid}"],
                     [[None, 999], None, [2720, 1530]]],
                ]],
                "error": None,
            }
        return {"status": 500, "rpc_result": None, "error": f"unexpected {rpc_id}"}

    client._execute_batchexecute = fake_exec

    # 1) CsdYNb object detection (checks null -> 0 normalization + raw_box preservation)
    objs = await client.detect_image_objects("base-mid-1", workflow_id="wf-edit-1")
    assert len(objs) == 2
    assert objs[0]["label"] == "Dog" and objs[0]["box"] == [128, 137, 981, 638]
    assert objs[1]["label"] == "Wooden fence" and objs[1]["box"] == [66, 0, 347, 403] and objs[1]["raw_box"] == [66, None, 347, 403]

    # 2) Isolate subject to transparent PNG
    iso = await client.edit_image("base-mid-1", "isolate", selected_objects=[objs[0]], workflow_id="wf-edit-1")
    assert iso["media_id"] == "iso-mid-1" and iso["workflow_id"] == "wf-edit-1" and iso["width"] == 2720

    # 3) Recolor selected object
    rec = await client.edit_image("base-mid-1", "recolor", selected_objects=[objs[0]], color_hex="#7b0628", workflow_id="wf-edit-1")
    assert rec["media_id"] == "rec-mid-1" and rec["download_url"].endswith("rec-mid-1")

    # 4) Prompt edit
    prm = await client.edit_image("base-mid-1", "prompt", selected_objects=[objs[0]], prompt="golden hour sunlight", workflow_id="wf-edit-1")
    assert prm["media_id"] == "prm-mid-1" and prm["download_url"].endswith("prm-mid-1")


async def main() -> None:
    test_normalize_fife_url()
    test_parse_htrjv_image_models()
    test_nzlxg_ultra_tier_detection_and_preservation()
    await test_fife_redirect_cookie_flow()
    await test_bridge_download_image_retry_and_fallback()
    await test_live_model_resolver_and_fallback()
    test_auth_index_and_recaptcha_error()
    await test_z9catf_ifxmud_lcey2c_nprqif_protocol()
    await test_direct_image_editor_csdynb_and_z9catf_modes()
    test_video_model_config_mappings()
    print("OK: All Dec 2026 Google Flow protocol & Direct AI Image Editor tests passed!")


if __name__ == "__main__":
    asyncio.run(main())
