"""Storyboard generator — a native port of the user's Google Flow
"Storyboard Creator" custom tool.

Two-step pipeline (mirrors the Flow tool exactly):
  1. Gemini turns an idea (+ optional reference images) into N English visual
     prompts — one per scene.
  2. Each prompt is generated into an image (Nano Banana Pro / etc.) reusing
     the EXISTING image task pipeline (`_process_image_task`), which already
     does batch concurrency ("số luồng song song"), cooldown/jitter pacing,
     per-item retry and WebSocket streaming.

The same reference images are fed to BOTH steps (Gemini for prompt writing,
and the image generator as visual references for cross-scene consistency).

Step 1 uses the tool's own simple "storyboard artist" system instruction and
RedOne's own Gemini API key (separate quota from the Flow account). Step 2
runs through the Chrome-extension bridge like all other image generation —
so we keep full control of pacing, the real lever against 403/429.
"""
from __future__ import annotations
import json
import asyncio
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional, List

from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from pydantic import BaseModel

from ..config import OUTPUT_DIR, TaskStatus, GEMINI_IMAGE_PROMPT_CHAIN
from ..database import db
from ..queue_manager import queue
from ..services.gemini import generate_text, parse_prompt_list
from .image import (
    RefImageItem,
    _process_image_task,
    merge_and_order_refs,
    normalize_ref_items,
    normalize_ref_role,
)

log = logging.getLogger("redone.storyboard")
router = APIRouter(prefix="/api/storyboard", tags=["storyboard"])


class GenerateStoryboardRequest(BaseModel):
    idea: str = ""
    prompts: list[str]
    model: str = "nano_banana_3"
    aspect_ratio: str = "16:9"
    image_resolution: str = "2k"
    concurrent: int = 4
    task_name: Optional[str] = None
    flow_account_email: Optional[str] = None
    global_refs: Optional[list[RefImageItem]] = None
    per_scene_refs: Optional[list[list[RefImageItem]]] = None


# The Storyboard Creator tool's own (simple) system instruction — kept
# faithful. N is supplied per request in the user prompt, not hard-coded here.
STORYBOARD_SYSTEM_INSTRUCTION = (
    "Bạn là một chuyên gia kịch bản phân cảnh (storyboard artist). Dựa trên ý "
    "tưởng và các hình ảnh tham chiếu của người dùng, hãy tạo ra một chuỗi phân "
    "cảnh chi tiết, mạch lạc theo trình tự. Mỗi phân cảnh cần một mô tả hình ảnh "
    "bằng tiếng Anh (visual prompt) đủ chi tiết để làm prompt cho AI tạo ảnh — "
    "mô tả chủ thể, hành động, bối cảnh, ánh sáng, góc máy, phong cách. Nếu có "
    "ảnh tham chiếu, bám sát chủ thể/bối cảnh/phong cách của chúng để các cảnh "
    "đồng nhất. Trả về DUY NHẤT một mảng JSON gồm các chuỗi prompt tiếng Anh, "
    "không kèm giải thích."
)


def _prep_ref(src: Path) -> Path:
    """Downscale an oversized reference image to ≤1920px JPEG so BOTH steps
    upload fast — the Gemini prompt step (Files API) and the Flow image-gen
    step otherwise stall/time out on raw 17-19MB video frames. Small images
    (≤2MB) are left untouched. Never raises; returns the (possibly new) path."""
    try:
        if src.stat().st_size <= 2_000_000:
            return src
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
        w, h = img.size
        scale = min(1.0, 1920 / max(w, h))
        if scale < 1.0:
            img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
        out = src.with_suffix(".jpg")
        img.save(out, format="JPEG", quality=90, optimize=True)
        if out != src:
            try:
                src.unlink()
            except Exception:
                pass
        log.info(f"Storyboard ref shrunk: {src.name} → {out.name} ({out.stat().st_size // 1024}KB)")
        return out
    except Exception as e:
        log.warning(f"Storyboard ref shrink failed for {src.name}: {e}")
        return src


def _is_safe_output_file(raw_path: str) -> Optional[Path]:
    """Ensure a pre-existing server reference path lives inside OUTPUT_DIR."""
    try:
        base = OUTPUT_DIR.resolve()
        cand = Path(raw_path).resolve()
        cand.relative_to(base)
        if cand.is_file():
            return cand
    except Exception:
        return None
    return None


def _file_to_url(path: Path) -> str:
    try:
        rel = path.resolve().relative_to(OUTPUT_DIR.resolve()).as_posix()
        return f"/files/{rel}"
    except Exception:
        return ""


def _build_gemini_ref_note(ordered_refs: list[dict]) -> str:
    """Build role-aware reference image legend for Gemini Step 1 prompt writing."""
    if not ordered_refs:
        return ""
    has_explicit = any(normalize_ref_role(r.get("role")) != "auto" for r in ordered_refs)
    if not has_explicit:
        return (
            f"Có {len(ordered_refs)} ảnh tham chiếu đính kèm — bám sát "
            "phong cách/chủ thể/bối cảnh của chúng.\n\n"
        )
    role_desc = {
        "subject": "SUBJECT (chủ thể / nhân vật / sản phẩm chính — giữ nhất quán xuyên suốt các cảnh)",
        "scene": "SCENE (bối cảnh / không gian / phông nền)",
        "style": "STYLE (phong cách hình ảnh, bảng màu, ánh sáng, chất liệu)",
        "auto": "THAM CHIẾU CHUNG",
    }
    lines = [f"Có {len(ordered_refs)} ảnh tham chiếu đính kèm theo đúng thứ tự:"]
    for idx, r in enumerate(ordered_refs, start=1):
        role = normalize_ref_role(r.get("role"))
        lines.append(f"- Ảnh {idx}: {role_desc.get(role, 'THAM CHIẾU CHUNG')}")
    lines.append("Hãy bám sát đúng vai trò của từng ảnh tham chiếu khi viết mô tả từng phân cảnh.\n")
    return "\n".join(lines) + "\n"


async def _resolve_storyboard_refs(
    refs: List[UploadFile],
    ref_items_json: Optional[str],
    model: str,
) -> list[dict]:
    """Collect both pre-existing library refs (`ref_items_json`) and newly uploaded files (`refs`),
    shrinking oversized uploads in a worker thread and ordering [subject -> scene -> style -> auto]."""
    raw_items: list[dict] = []
    if ref_items_json:
        try:
            parsed = json.loads(ref_items_json)
            if isinstance(parsed, list):
                for entry in normalize_ref_items(parsed):
                    safe_p = _is_safe_output_file(entry["path"])
                    if safe_p:
                        raw_items.append({"path": str(safe_p), "role": entry["role"]})
        except Exception as e:
            log.warning(f"Invalid ref_items_json ignored: {e}")

    have_uploads = any(u and u.filename for u in (refs or []))
    if have_uploads:
        ref_dir = OUTPUT_DIR / "storyboard_refs" / uuid.uuid4().hex
        ref_dir.mkdir(parents=True, exist_ok=True)
        for up in refs:
            if up and up.filename:
                safe_name = Path(up.filename).name or f"ref_{uuid.uuid4().hex[:8]}.jpg"
                p = ref_dir / safe_name
                with p.open("wb") as f:
                    shutil.copyfileobj(up.file, f)
                p = await asyncio.to_thread(_prep_ref, p)
                raw_items.append({"path": str(p), "role": "auto"})

    return merge_and_order_refs(raw_items, None, model)


async def _run_storyboard_gemini(idea: str, count: int, ordered_refs: list[dict]) -> tuple[list[str], dict]:
    """Step 1: Ask Gemini to turn idea + labeled reference images into N English scene prompts."""
    ref_images_for_gemini = [Path(r["path"]) for r in ordered_refs if Path(r["path"]).exists()]
    ref_note = _build_gemini_ref_note(ordered_refs)
    user_prompt = (
        f"{ref_note}Ý tưởng: {idea or '(chỉ dựa trên ảnh tham chiếu)'}\n\n"
        f"Hãy tạo ĐÚNG {count} phân cảnh. Trả về DUY NHẤT một mảng JSON gồm "
        f"{count} chuỗi prompt tiếng Anh — mỗi chuỗi là 1 visual prompt hoàn "
        f"chỉnh. Không markdown, không giải thích, không key."
    )
    try:
        result = await generate_text(
            user_prompt,
            images=ref_images_for_gemini or None,
            system_instruction=STORYBOARD_SYSTEM_INSTRUCTION,
            model_chain=GEMINI_IMAGE_PROMPT_CHAIN,
            response_mime_type="application/json",
        )
    except Exception as e:
        raise HTTPException(500, f"Tạo kịch bản thất bại: {e}")

    prompts = parse_prompt_list(result["text"], count)
    if not prompts:
        raise HTTPException(500, "Model không trả về phân cảnh nào — thử lại.")
    return prompts, result


async def _track_storyboard_created() -> None:
    try:
        from ..services import tracking as _tracking
        from ..services.oauth_auth import load_session as _load_sess
        _sess = _load_sess()
        _email = (_sess.get("email") or "") if _sess else ""
        if _email:
            await _tracking.track_event(_email, "storyboard_created")
    except Exception:
        pass


@router.post("/plan-prompts")
async def plan_storyboard_prompts(
    idea: str = Form(""),
    count: int = Form(4),
    model: str = Form("nano_banana_3"),
    ref_items_json: Optional[str] = Form(None),
    refs: List[UploadFile] = File(default=[]),
):
    """Step 1 of 2-step Storyboard mode: generate editable scene prompts with Gemini
    so the user can review/edit text and attach per-scene Subject/Scene/Style references."""
    idea = (idea or "").strip()
    count = max(1, int(count or 4))
    ordered_refs = await _resolve_storyboard_refs(refs, ref_items_json, model)
    if not idea and not ordered_refs:
        raise HTTPException(400, "Cần nhập ý tưởng hoặc thêm ảnh tham chiếu")

    prompts, result = await _run_storyboard_gemini(idea, count, ordered_refs)
    saved_refs = [
        {
            "path": r["path"],
            "url": _file_to_url(Path(r["path"])),
            "name": Path(r["path"]).name,
            "role": r["role"],
        }
        for r in ordered_refs
    ]
    return {
        "prompts": prompts,
        "saved_refs": saved_refs,
        "idea": idea,
        "model_used": result["model_used"],
        "fallback_log": result["fallback_log"],
    }


@router.post("/generate")
async def generate_storyboard_from_scenes(body: GenerateStoryboardRequest):
    """Step 2 of 2-step Storyboard mode: generate images for edited scene prompts,
    merging global_refs + per_scene_refs[i] with Subject/Scene/Style role guidance."""
    pairs: list[tuple[str, Optional[list]]] = []
    per_scene = body.per_scene_refs or []
    for i, raw_p in enumerate(body.prompts or []):
        clean_p = (raw_p or "").strip()
        if not clean_p:
            continue
        row_refs = per_scene[i] if i < len(per_scene) else None
        pairs.append((clean_p, row_refs))
    if not pairs:
        raise HTTPException(400, "Cần ít nhất 1 phân cảnh có nội dung prompt")

    idea = (body.idea or "").strip()
    concurrent = max(1, min(int(body.concurrent or 4), 8))
    clean_flow_acc = body.flow_account_email.strip().lower() if body.flow_account_email else None
    name = (body.task_name or "").strip() or f"storyboard_{int(time.time())}"
    raw_res = str(body.image_resolution or "2k").lower()
    safe_res = raw_res if raw_res in ("1k", "2k", "4k", "8k") else "2k"

    safe_global: list[dict] = []
    for it in normalize_ref_items(body.global_refs):
        sp = _is_safe_output_file(it["path"])
        if sp:
            safe_global.append({"path": str(sp), "role": it["role"]})

    await _track_storyboard_created()

    from ..services import hub_client
    task_id = db.create_task(
        name=name,
        mode="storyboard",
        image_model=body.model,
        aspect_ratio=body.aspect_ratio,
        concurrent=concurrent,
        total_count=len(pairs),
        status=TaskStatus.PENDING.value,
        user_email=hub_client.current_user_email(),
        idea=idea,
        flow_account_email=clean_flow_acc,
    )

    created_item_ids: list[int] = []
    prompts_out: list[str] = []
    for p, row_refs in pairs:
        safe_row: list[dict] = []
        for it in normalize_ref_items(row_refs):
            sp = _is_safe_output_file(it["path"])
            if sp:
                safe_row.append({"path": str(sp), "role": it["role"]})
        merged = merge_and_order_refs(safe_global, safe_row, body.model)
        extra: dict = {"image_resolution": safe_res}
        if merged:
            extra["reference_items"] = merged
            extra["reference_images"] = [r["path"] for r in merged]
        if idea:
            extra["idea"] = idea
        created_item_ids.append(db.add_task_item(task_id, p, extra=extra))
        prompts_out.append(p)

    position = await queue.enqueue("image", task_id, _process_image_task, flow_account_email=clean_flow_acc)
    log.info(
        f"Storyboard 2-step task {task_id}: {len(prompts_out)} scenes, model={body.model}, "
        f"concurrent={concurrent}, global_refs={len(safe_global)}"
    )
    return {
        "task_id": task_id,
        "name": name,
        "prompts": prompts_out,
        "item_ids": created_item_ids,
        "idea": idea,
        "queue_position": position,
        "queued": position > 0,
        "flow_account_email": clean_flow_acc,
    }


@router.post("/start")
async def start_storyboard(
    idea: str = Form(""),
    count: int = Form(4),
    model: str = Form("nano_banana_3"),        # nano_banana_3 | nano_banana_2 | nano_banana_lite | nano_banana_pro
    aspect_ratio: str = Form("16:9"),
    image_resolution: str = Form("2k"),        # "1k" | "2k" | "4k" | "8k"
    concurrent: int = Form(4),                 # "số luồng song song"
    task_name: Optional[str] = Form(None),
    flow_account_email: Optional[str] = Form(None),
    ref_items_json: Optional[str] = Form(None),
    refs: List[UploadFile] = File(default=[]),
):
    """1-step quick Storyboard: idea (+ optional labeled refs) → N scene prompts → N images."""
    idea = (idea or "").strip()
    clean_flow_acc = flow_account_email.strip().lower() if flow_account_email else None
    count = max(1, int(count or 4))
    concurrent = max(1, min(int(concurrent or 4), 8))

    ordered_refs = await _resolve_storyboard_refs(refs, ref_items_json, model)
    if not idea and not ordered_refs:
        raise HTTPException(400, "Cần nhập ý tưởng hoặc thêm ảnh tham chiếu")

    prompts, result = await _run_storyboard_gemini(idea, count, ordered_refs)
    await _track_storyboard_created()

    name = (task_name or "").strip() or f"storyboard_{int(time.time())}"
    from ..services import hub_client
    task_id = db.create_task(
        name=name,
        mode="storyboard",
        image_model=model,
        aspect_ratio=aspect_ratio,
        concurrent=concurrent,
        total_count=len(prompts),
        status=TaskStatus.PENDING.value,
        user_email=hub_client.current_user_email(),
        idea=idea,
        flow_account_email=clean_flow_acc,
    )
    extra_global: dict = {}
    if ordered_refs:
        extra_global["reference_items"] = ordered_refs
        extra_global["reference_images"] = [r["path"] for r in ordered_refs]
    raw_res = str(image_resolution or "2k").lower()
    extra_global["image_resolution"] = raw_res if raw_res in ("1k", "2k", "4k", "8k") else "2k"
    if idea:
        extra_global["idea"] = idea
    created_item_ids = [db.add_task_item(task_id, p, extra=extra_global) for p in prompts]

    position = await queue.enqueue("image", task_id, _process_image_task, flow_account_email=clean_flow_acc)
    log.info(
        f"Storyboard task {task_id}: {len(prompts)} scenes, model={model}, "
        f"concurrent={concurrent}, refs={len(ordered_refs)} (model_used={result['model_used']})"
    )
    return {
        "task_id": task_id,
        "name": name,
        "prompts": prompts,
        "item_ids": created_item_ids,
        "idea": idea,
        "model_used": result["model_used"],
        "fallback_log": result["fallback_log"],
        "queue_position": position,
        "queued": position > 0,
        "flow_account_email": clean_flow_acc,
    }
