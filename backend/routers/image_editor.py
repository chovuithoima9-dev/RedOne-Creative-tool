"""Direct AI Image Editor endpoints (Google Flow CsdYNb object detection + Z9cAtf in-place edit + 8K Ultra upscale)."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from ..config import OUTPUT_DIR
from ..database import db
from ..ws_hub import hub
from .image import _pick_account

log = logging.getLogger("redone.image_editor")
router = APIRouter(prefix="/api/image/editor", tags=["image-editor"])

_ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_MAX_UPLOAD_BYTES = 30 * 1024 * 1024  # 30 MB


class EditorDetectRequest(BaseModel):
    media_id: Optional[str] = None
    item_id: Optional[int] = None
    workflow_id: Optional[str] = None
    flow_account_email: Optional[str] = None


class EditorApplyRequest(BaseModel):
    media_id: str
    workflow_id: Optional[str] = None
    mode: str = "prompt"  # "isolate" | "recolor" | "prompt"
    selected_objects: Optional[list[dict[str, Any]]] = None
    color_hex: Optional[str] = None
    prompt: str = ""
    aspect_ratio: str = "16:9"
    image_resolution: str = "2k"
    flow_account_email: Optional[str] = None


class EditorUpscale8kRequest(BaseModel):
    media_id: str
    resolution: str = "8k"  # "4k" | "8k"
    current_path: Optional[str] = None
    flow_account_email: Optional[str] = None


class EditorCommitRequest(BaseModel):
    item_id: int
    edited_path: str
    edited_media_id: Optional[str] = None
    edited_workflow_id: Optional[str] = None


def _editor_save_dir() -> Path:
    day = datetime.now().strftime("%Y-%m-%d")
    d = OUTPUT_DIR / "image_editor" / day
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_image_size(path: Path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return int(im.width), int(im.height)


def _infer_aspect_ratio(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "16:9"
    ratio = width / height
    candidates = [
        ("16:9", 16 / 9),
        ("4:3", 4 / 3),
        ("1:1", 1.0),
        ("3:4", 3 / 4),
        ("9:16", 9 / 16),
    ]
    return min(candidates, key=lambda pair: abs(pair[1] - ratio))[0]


def _file_to_url(path: Path) -> str:
    rel = path.resolve().relative_to(OUTPUT_DIR.resolve()).as_posix()
    return f"/files/{rel}"


def _read_tier_info(acc: dict) -> tuple[str, bool]:
    fresh = db.get_account(acc["id"]) if acc.get("id") else None
    tier = str((fresh or acc).get("tier") or "FREE").strip().upper()
    return tier, tier == "ULTRA"


async def _open_editor_client(flow_account_email: Optional[str]):
    acc = _pick_account(flow_account_email)
    if not acc:
        raise HTTPException(
            400,
            "Chưa kết nối tài khoản Google Flow. Hãy mở tab flow.google.com trên Chrome rồi thử lại.",
        )
    from ..services.flow_factory import make_flow_client, get_page_for_account
    page = await get_page_for_account(acc)
    client = make_flow_client(
        page=page,
        cookie_path=acc.get("cookie_path") or "",
        account_email=acc["email"],
    )
    if not hasattr(client, "detect_image_objects") or not hasattr(client, "edit_image"):
        await client.close()
        raise HTTPException(
            400,
            "Chỉnh sửa ảnh trực tiếp chỉ hỗ trợ chế độ kết nối Google Flow qua Chrome Extension.",
        )
    await client.ensure_token()
    return acc, client


@router.post("/upload")
async def editor_upload_image(
    file: UploadFile = File(...),
    flow_account_email: Optional[str] = Form(None),
):
    """Upload a local image from disk into Google Flow and prepare it for direct AI editing."""
    raw_name = (file.filename or "image.png").strip()
    ext = Path(raw_name).suffix.lower()
    if ext not in _ALLOWED_IMAGE_EXTS:
        raise HTTPException(400, "Chỉ hỗ trợ ảnh định dạng PNG, JPG, JPEG hoặc WEBP.")

    data = await file.read()
    if not data:
        raise HTTPException(400, "File ảnh trống.")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(400, "Ảnh quá lớn (tối đa 30MB).")

    out_path = _editor_save_dir() / f"upload_{uuid.uuid4().hex[:10]}{ext}"
    await asyncio.to_thread(out_path.write_bytes, data)
    try:
        width, height = await asyncio.to_thread(_read_image_size, out_path)
    except Exception:
        out_path.unlink(missing_ok=True)
        raise HTTPException(400, "File tải lên không phải ảnh hợp lệ.")

    acc, client = await _open_editor_client(flow_account_email)
    try:
        await client.preflight_session()
        media_id = await client.upload_image(str(out_path))
        tier, is_ultra = _read_tier_info(acc)
        return {
            "ok": True,
            "media_id": media_id,
            "workflow_id": None,
            "path": str(out_path),
            "url": _file_to_url(out_path),
            "width": width,
            "height": height,
            "aspect_ratio": _infer_aspect_ratio(width, height),
            "account_email": acc["email"],
            "tier": tier,
            "is_ultra": is_ultra,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.exception("editor_upload_image failed")
        raise HTTPException(500, str(e))
    finally:
        await client.close()


@router.post("/detect")
async def editor_detect_objects(body: EditorDetectRequest):
    """Scan an image for selectable objects (CsdYNb) and verify current account Ultra tier."""
    media_id = (body.media_id or "").strip()
    workflow_id = (body.workflow_id or "").strip() or None
    item_path: Optional[Path] = None
    target_email = body.flow_account_email

    if body.item_id is not None:
        item = db.get_item(body.item_id)
        if item:
            task = db.get_task(item.get("task_id"))
            if task and not target_email:
                target_email = task.get("flow_account_email")
            try:
                extra = json.loads(item.get("extra_json") or "{}")
            except Exception:
                extra = {}
            if not media_id and extra.get("media_id"):
                media_id = str(extra["media_id"])
            if not workflow_id and extra.get("workflow_id"):
                workflow_id = str(extra["workflow_id"])
            if item.get("output_path"):
                cand = Path(item["output_path"])
                if cand.exists():
                    item_path = cand

    acc, client = await _open_editor_client(target_email)
    try:
        await client.preflight_session()
        if not media_id:
            if item_path and item_path.exists():
                media_id = await client.upload_image(str(item_path))
                if body.item_id is not None:
                    item = db.get_item(body.item_id)
                    if item:
                        try:
                            ex = json.loads(item.get("extra_json") or "{}")
                        except Exception:
                            ex = {}
                        ex["media_id"] = media_id
                        db.update_item(body.item_id, extra_json=json.dumps(ex))
            else:
                raise HTTPException(400, "Không tìm thấy ảnh nguồn hoặc media_id để quét vật thể.")

        objects = await client.detect_image_objects(media_id, workflow_id=workflow_id)
        tier, is_ultra = _read_tier_info(acc)
        return {
            "ok": True,
            "media_id": media_id,
            "workflow_id": workflow_id,
            "objects": objects,
            "account_email": acc["email"],
            "tier": tier,
            "is_ultra": is_ultra,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.exception("editor_detect_objects failed")
        raise HTTPException(500, str(e))
    finally:
        await client.close()


@router.post("/apply")
async def editor_apply_edit(body: EditorApplyRequest):
    """Apply an in-place AI edit (isolate / recolor / prompt) and save result to outputs/image_editor/."""
    mode = (body.mode or "").strip().lower()
    if mode not in ("isolate", "recolor", "prompt"):
        raise HTTPException(400, "Chế độ chỉnh sửa không hợp lệ (chỉ hỗ trợ isolate, recolor, prompt).")

    acc, client = await _open_editor_client(body.flow_account_email)
    try:
        res = await client.edit_image(
            media_id=body.media_id,
            mode=mode,
            selected_objects=body.selected_objects,
            color_hex=body.color_hex,
            prompt=body.prompt,
            aspect_ratio=body.aspect_ratio or "16:9",
            workflow_id=body.workflow_id,
            image_resolution=body.image_resolution or "2k",
        )
        out_path = _editor_save_dir() / f"edit_{mode}_{uuid.uuid4().hex[:10]}.png"
        ok = await client.download_image(res["download_url"], str(out_path))
        if not ok:
            raise HTTPException(502, "Google Flow đã sửa ảnh xong nhưng tải file kết quả thất bại.")

        # Preserve PNG alpha channel for `isolate` (transparent background).
        if mode != "isolate" and db.get_setting("auto_remove_image_watermark", True):
            try:
                from ..services.watermark_video import remove_gemini_watermark_inplace
                await remove_gemini_watermark_inplace(out_path)
            except Exception as wm_err:
                log.warning(f"Bỏ qua xóa WM ảnh sửa ({out_path.name}): {wm_err}")

        try:
            width, height = await asyncio.to_thread(_read_image_size, out_path)
        except Exception:
            width, height = int(res.get("width") or 0), int(res.get("height") or 0)

        tier, is_ultra = _read_tier_info(acc)
        return {
            "ok": True,
            "media_id": res["media_id"],
            "workflow_id": res.get("workflow_id") or body.workflow_id,
            "path": str(out_path),
            "url": _file_to_url(out_path),
            "width": width,
            "height": height,
            "mode": mode,
            "account_email": acc["email"],
            "tier": tier,
            "is_ultra": is_ultra,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("editor_apply_edit failed")
        raise HTTPException(500, str(e))
    finally:
        await client.close()


async def _run_editor_upscale(body: EditorUpscale8kRequest, forced_res: Optional[str] = None) -> dict:
    res_low = (forced_res or body.resolution or "8k").strip().lower()
    if res_low not in ("4k", "8k"):
        raise HTTPException(400, "Độ phân giải nâng cấp chỉ hỗ trợ 4K hoặc 8K.")
    if not body.media_id:
        raise HTTPException(400, f"Thiếu media_id để nâng cấp {res_low.upper()}.")

    acc, client = await _open_editor_client(body.flow_account_email)
    try:
        await client.preflight_session()
        tier, is_ultra = _read_tier_info(acc)

        if res_low == "8k" and not is_ultra:
            raise HTTPException(
                403,
                f"Nâng cấp 8K yêu cầu tài khoản Google AI Ultra (tài khoản {acc['email']} đang ở gói {tier}).",
            )

        out_path = _editor_save_dir() / f"edit_{res_low}_{uuid.uuid4().hex[:10]}.jpg"
        res_data: Optional[dict] = None

        if res_low == "8k":
            res_data = await client.upscale_image(body.media_id, resolution="8k")
            url = res_data.get("download_url")
            if not url:
                raise HTTPException(502, "Google Flow không trả về đường dẫn tải ảnh 8K.")
            if not await client.download_image(url, str(out_path)):
                raise HTTPException(502, "Tải ảnh 8K từ Google Flow thất bại.")
        else:
            # 4K: prefer Google Flow server-side 4K on Ultra, fallback to local GPU 4K
            google_ok = False
            if is_ultra and hasattr(client, "_upscale_image_google"):
                try:
                    res_data = await client._upscale_image_google(body.media_id, "4k")
                    url = res_data.get("download_url")
                    if url and await client.download_image(url, str(out_path)):
                        google_ok = True
                except Exception as up_err:
                    log.warning(f"Editor Google 4K failed ({up_err}) — fallback to local GPU 4K")
            if not google_ok:
                safe_input: Optional[Path] = None
                if body.current_path:
                    cand = Path(body.current_path).resolve()
                    try:
                        cand.relative_to(OUTPUT_DIR.resolve())
                        if cand.exists() and cand.is_file():
                            safe_input = cand
                    except ValueError:
                        pass
                res_data = await client.upscale_image(body.media_id, resolution="4k", input_path=safe_input)
                raw = res_data.get("encoded_image")
                if not raw:
                    raise HTTPException(502, "Nâng cấp 4K thất bại.")
                await asyncio.to_thread(out_path.write_bytes, raw)

        if db.get_setting("auto_remove_image_watermark", True):
            try:
                from ..services.watermark_video import remove_gemini_watermark_inplace
                await remove_gemini_watermark_inplace(out_path)
            except Exception as wm_err:
                log.warning(f"Bỏ qua xóa WM ảnh {res_low.upper()} ({out_path.name}): {wm_err}")

        try:
            width, height = await asyncio.to_thread(_read_image_size, out_path)
        except Exception:
            width = int((res_data or {}).get("width") or (10880 if res_low == "8k" else 3840))
            height = int((res_data or {}).get("height") or (6120 if res_low == "8k" else 2160))

        return {
            "ok": True,
            "media_id": (res_data or {}).get("media_id") or body.media_id,
            "workflow_id": (res_data or {}).get("workflow_id"),
            "path": str(out_path),
            "url": _file_to_url(out_path),
            "width": width,
            "height": height,
            "resolution": res_low,
            "account_email": acc["email"],
            "tier": tier,
            "is_ultra": is_ultra,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception(f"editor_upscale ({res_low}) failed")
        raise HTTPException(500, str(e))
    finally:
        await client.close()


@router.post("/upscale")
async def editor_upscale(body: EditorUpscale8kRequest):
    """Upscale current edited image to 4K or 8K."""
    return await _run_editor_upscale(body)


@router.post("/upscale-8k")
async def editor_upscale_8k(body: EditorUpscale8kRequest):
    """Backward-compatible endpoint for native 8K Google Flow upscale."""
    return await _run_editor_upscale(body, forced_res="8k")


@router.post("/commit")
async def editor_commit_to_item(body: EditorCommitRequest):
    """Replace a gallery item's image with an edited version and broadcast live UI update."""
    item = db.get_item(body.item_id)
    if not item:
        raise HTTPException(404, "Không tìm thấy thẻ ảnh gốc.")

    src = Path(body.edited_path).resolve()
    out_root = OUTPUT_DIR.resolve()
    try:
        src.relative_to(out_root)
    except ValueError:
        raise HTTPException(400, "Đường dẫn ảnh chỉnh sửa không hợp lệ.")
    if not src.exists() or not src.is_file():
        raise HTTPException(404, "Không tìm thấy file ảnh đã chỉnh sửa trên máy.")

    # Copy into the original task's output folder (keeping a clean filename)
    dest = src
    if item.get("output_path"):
        orig_p = Path(item["output_path"])
        if orig_p.parent.exists():
            dest = orig_p.parent / f"{orig_p.stem}_edited_{uuid.uuid4().hex[:6]}{src.suffix or '.png'}"
            await asyncio.to_thread(shutil.copy2, src, dest)

    try:
        extra = json.loads(item.get("extra_json") or "{}")
    except Exception:
        extra = {}
    if body.edited_media_id:
        extra["media_id"] = body.edited_media_id
    if body.edited_workflow_id:
        extra["workflow_id"] = body.edited_workflow_id
    extra["edited"] = True

    try:
        width, height = await asyncio.to_thread(_read_image_size, dest)
    except Exception:
        width, height = 0, 0

    db.update_item(
        body.item_id,
        output_path=str(dest),
        extra_json=json.dumps(extra),
    )
    await hub.broadcast("item_completed", {
        "task_id": item["task_id"],
        "item_id": body.item_id,
        "output_path": str(dest),
        "kind": "image",
        "width": width,
        "height": height,
        "media_id": extra.get("media_id"),
        "workflow_id": extra.get("workflow_id"),
        "prompt": item.get("prompt", ""),
    })
    return {
        "ok": True,
        "item_id": body.item_id,
        "path": str(dest),
        "url": _file_to_url(dest),
        "media_id": extra.get("media_id"),
        "workflow_id": extra.get("workflow_id"),
        "width": width,
        "height": height,
    }
