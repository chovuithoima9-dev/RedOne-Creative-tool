"""Project Media Picker endpoints — browse & import existing images from
both local RedOne projects (Tạo Ảnh / Storyboard / Sửa ảnh AI) and live
Google Flow projects (`UpteDb` + `Zzl0ze`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..config import OUTPUT_DIR
from ..database import db
from .image import _pick_account

log = logging.getLogger("redone.project_media")
router = APIRouter(prefix="/api/project-media", tags=["project-media"])

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_FLOW_CACHE_DIR = OUTPUT_DIR / "flow_project_cache"


class ImportFlowMediaRequest(BaseModel):
    media_id: str
    download_url: Optional[str] = None
    name: Optional[str] = None
    prompt: Optional[str] = None
    flow_account_email: Optional[str] = None


def _file_to_url(path: Path) -> str:
    rel = path.resolve().relative_to(OUTPUT_DIR.resolve()).as_posix()
    return f"/files/{rel}"


def _scan_local_project_images(limit: int = 300) -> dict:
    """Collect local images from DB tasks (with prompts & task names) + disk folders."""
    base = OUTPUT_DIR.resolve()
    images: list[dict] = []
    seen_resolved: set[str] = set()
    projects_map: dict[int, dict] = {}

    # 1. Completed DB image / storyboard items first (rich metadata: prompt, task name, media_id)
    try:
        tasks = db.list_tasks(limit=120)
        for t in tasks:
            mode = (t.get("mode") or "").lower()
            if mode not in ("image", "storyboard"):
                continue
            tid = t["id"]
            tname = (t.get("name") or f"Task #{tid}").strip()
            items = db.get_task_items(tid)
            task_img_count = 0
            for it in items:
                raw_path = it.get("output_path")
                if not raw_path:
                    continue
                p = Path(raw_path)
                if not p.exists() or not p.is_file() or p.suffix.lower() not in _IMAGE_EXTS:
                    continue
                try:
                    rp = str(p.resolve())
                    url = _file_to_url(p)
                    st = p.stat()
                except Exception:
                    continue
                if rp in seen_resolved:
                    continue
                seen_resolved.add(rp)
                extra = {}
                try:
                    extra = json.loads(it.get("extra_json") or "{}")
                except Exception:
                    pass
                prompt = (it.get("prompt") or "").strip()
                images.append({
                    "id": f"local_{it['id']}",
                    "source": "local",
                    "category": "storyboard" if mode == "storyboard" else "generated",
                    "path": str(p),
                    "url": url,
                    "name": (prompt[:60] if prompt else p.name),
                    "prompt": prompt,
                    "task_id": tid,
                    "task_name": tname,
                    "media_id": extra.get("media_id"),
                    "mtime": st.st_mtime,
                })
                task_img_count += 1
            if task_img_count > 0:
                projects_map[tid] = {
                    "id": f"task:{tid}",
                    "name": tname,
                    "mode": mode,
                    "count": task_img_count,
                }
    except Exception as e:
        log.warning(f"DB scan for local project images failed: {e}")

    # 2. Additional disk folders: image_editor, image, uploaded_images, flow_project_cache
    extra_dirs = [
        (base / "image_editor", "edited", "Ảnh đã sửa (AI)"),
        (base / "image", "generated", "Tạo Ảnh"),
        (base / "uploaded_images", "uploaded", "Đã tải lên"),
    ]
    for folder, cat, label in extra_dirs:
        if not folder.exists() or not folder.is_dir():
            continue
        try:
            for p in folder.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in _IMAGE_EXTS:
                    continue
                rp = str(p.resolve())
                if rp in seen_resolved:
                    continue
                seen_resolved.add(rp)
                try:
                    st = p.stat()
                    url = _file_to_url(p)
                except Exception:
                    continue
                images.append({
                    "id": f"file_{abs(hash(rp))}",
                    "source": "local",
                    "category": cat,
                    "path": str(p),
                    "url": url,
                    "name": p.name,
                    "prompt": "",
                    "task_id": None,
                    "task_name": label,
                    "media_id": None,
                    "mtime": st.st_mtime,
                })
        except Exception as e:
            log.debug(f"Scan folder {folder} skipped: {e}")

    images.sort(key=lambda x: x.get("mtime") or 0, reverse=True)
    return {
        "projects": list(projects_map.values())[:40],
        "images": images[: max(1, min(limit, 500))],
    }


async def _open_flow_client(flow_account_email: Optional[str]):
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
    if not hasattr(client, "list_flow_project_images"):
        await client.close()
        raise HTTPException(400, "Chế độ hiện tại chưa hỗ trợ tải ảnh trực tiếp từ Google Flow Project.")
    await client.ensure_token()
    return acc, client


async def _ensure_flow_media_cached(
    media_id: str,
    download_url: Optional[str] = None,
    flow_account_email: Optional[str] = None,
) -> Path:
    clean_id = (media_id or "").strip()
    if not clean_id or not _UUID_RE.match(clean_id):
        raise HTTPException(400, "media_id không hợp lệ.")
    _FLOW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for ext in (".png", ".jpg", ".webp"):
        existing = _FLOW_CACHE_DIR / f"{clean_id}{ext}"
        if existing.exists() and existing.stat().st_size > 100:
            return existing

    acc, client = await _open_flow_client(flow_account_email)
    try:
        url = (download_url or "").strip()
        if not url:
            url = await client.get_download_url(clean_id, for_video=False) or ""
        if not url:
            raise HTTPException(404, "Không tìm thấy đường dẫn tải ảnh này trên Google Flow.")
        out_path = _FLOW_CACHE_DIR / f"{clean_id}.jpg"
        ok = await client.download_image(url, str(out_path))
        if not ok or not out_path.exists():
            raise HTTPException(502, "Tải ảnh từ Google Flow thất bại.")
        return out_path
    finally:
        await client.close()


@router.get("/local")
async def list_local_project_media(limit: int = 300):
    """List local images generated/edited/uploaded in RedOne projects."""
    return await asyncio.to_thread(_scan_local_project_images, limit)


@router.get("/flow")
async def list_flow_project_media(
    project_id: Optional[str] = None,
    flow_account_email: Optional[str] = None,
):
    """List Google Flow projects and images inside the active/selected project."""
    acc, client = await _open_flow_client(flow_account_email)
    try:
        projects = await client.list_flow_projects(limit=25)
        active_pid = (project_id or "").strip()
        if not active_pid:
            active_match = next((p["id"] for p in projects if p.get("is_active")), None)
            active_pid = active_match or (projects[0]["id"] if projects else "")
        images = await client.list_flow_project_images(active_pid) if active_pid else []

        items: list[dict] = []
        for img in images:
            mid = img["media_id"]
            dl = img.get("download_url") or ""
            q = urllib.parse.urlencode({
                "media_id": mid,
                "url": dl,
                "email": acc["email"],
            })
            items.append({
                "id": f"flow_{mid}",
                "source": "flow",
                "category": "flow",
                "media_id": mid,
                "workflow_id": img.get("workflow_id"),
                "project_id": img.get("project_id") or active_pid,
                "name": img.get("name") or f"Flow {mid[:8]}",
                "prompt": img.get("prompt") or "",
                "download_url": dl,
                "url": f"/api/project-media/flow-thumb?{q}",
                "width": img.get("width") or 0,
                "height": img.get("height") or 0,
                "mtime": img.get("ts") or 0,
                "task_name": next((p["name"] for p in projects if p["id"] == active_pid), "Google Flow"),
            })
        return {
            "ok": True,
            "account_email": acc["email"],
            "active_project_id": active_pid,
            "projects": projects,
            "images": items,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.exception("list_flow_project_media failed")
        raise HTTPException(500, str(e))
    finally:
        await client.close()


@router.get("/flow-thumb")
async def get_flow_media_thumb(
    media_id: str,
    url: Optional[str] = None,
    email: Optional[str] = None,
):
    """Serve a same-origin cached preview of a Google Flow project image (avoids CORS)."""
    path = await _ensure_flow_media_cached(media_id, download_url=url, flow_account_email=email)
    return FileResponse(str(path), headers={"Cache-Control": "public, max-age=3600"})


@router.post("/import-flow")
async def import_flow_media(body: ImportFlowMediaRequest):
    """Ensure a Google Flow project image is cached on disk so Tạo Video can use it directly."""
    path = await _ensure_flow_media_cached(
        body.media_id,
        download_url=body.download_url,
        flow_account_email=body.flow_account_email,
    )
    return {
        "ok": True,
        "media_id": body.media_id,
        "path": str(path),
        "url": _file_to_url(path),
        "name": (body.name or path.name)[:80],
        "prompt": (body.prompt or "").strip(),
    }
