"""BridgeFlowClient — FlowClient that routes ALL Google calls through
the Chrome extension bridge instead of Playwright.

Why
===
A request fired by Playwright is "from a freshly-spun, never-used-before
Chromium under automation control" — Google's bot detector picks up on
this and starts handing out 403 on reCAPTCHA tokens. Once flagged, the
same browser context gets 403 for ~10-15 minutes.

A request fired from inside the user's REAL Chrome (via the extension's
`chrome.scripting.executeScript({world: 'MAIN'})` + `fetch(url, {credentials: 'include'})`)
carries:
  - the user's real session cookies
  - the user's real browser fingerprint
  - tab history Google has seen interactively for hours

→ Google treats the call as "user did something" not "bot ran a script".
403s drop to near-zero (proven in production).

Architecture
============
BridgeFlowClient subclasses FlowClient and overrides ONLY the methods
that touch Playwright internals (`self._page.evaluate(...)`,
`self._page.request.post(...)`, etc.). The high-level methods
(`generate_video`, `upload_image`, `wait_for_completion`, etc.) stay
inherited unchanged because they build their payloads + call
`_browser_sandbox_request()` — which we now route through the bridge.

This keeps the public API 100% identical to FlowClient so routers
(content.py, image.py, long_video.py) don't need to know which client
they got.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random as _rand
import re
import time
from pathlib import Path
from typing import Any, Optional

from .flow_client import (
    FlowClient,
    SessionDeadError,
    _shrink_image_for_upload,
)
from ..config import (
    AISANDBOX_BASE,
    X_CLIENT_DATA,
    X_BROWSER_VALIDATION,
    MAX_RETRY_COUNT,
)
from .browser_bridge import bridge, BridgeExtensionOfflineError, BridgeTimeoutError

log = logging.getLogger("redone.flow_bridge")


def _map_flow_tier(paygate: Optional[str], service: Optional[str],
                   sku: Optional[str]) -> str:
    """Map Google Flow /v1/credits tier fields → friendly label.

    `userPaygateTier` is the clearest ladder: TIER_TWO = Google AI Ultra,
    TIER_ONE = Google AI Pro, else (TIER_ZERO/UNSPECIFIED/missing) = Free.
    Confirmed on a real ULTRA account (2026-06): userPaygateTier=
    PAYGATE_TIER_TWO, serviceTier=SERVICE_TIER_ADVANCED, sku=G1_TIER2.
    serviceTier/sku are only used as a fallback when paygate is absent.
    """
    pg = (paygate or "").upper()
    sv = (service or "").upper()
    sk = (sku or "").upper()
    if "TIER_TWO" in pg:
        return "ULTRA"
    if "TIER_ONE" in pg:
        return "PRO"
    if pg:                       # any other explicit paygate value = free
        return "FREE"
    # Fallback when userPaygateTier missing — infer from serviceTier / sku.
    if "ADVANCED" in sv or "TIER2" in sk:
        return "ULTRA"
    if "PRO" in sv or "TIER1" in sk:
        return "PRO"
    return "FREE"


def parse_nzlxg_quota(rpc_result: Any) -> Optional[dict]:
    """Parse Google Flow BOQ `nzlxg` quota response into `{"remainingCredits": int, "tier": str}`.

    Verified against live HAR & runtime captures:
      - ULTRA (51 credits): `[51, 2, 3, 3, null, 51, [ts, ns]]` -> `rpc_result[3] == 3` (SKU ULTRA)
      - ULTRA (5 credits):  `[5, 2, 3, 3, null, 5, [ts, ns]]`   -> `rpc_result[3] == 3` (SKU ULTRA)
      - FREE (50 credits):  `[50, 3, 4, 1, null, 50, [ts, ns]]` -> `rpc_result[3] == 1` (SKU FREE)
    """
    data = rpc_result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return None
    if not isinstance(data, list) or not data:
        return None

    credits = int(data[0]) if isinstance(data[0], (int, float)) else 0
    raw_str = json.dumps(data)
    tier = "FREE"
    if "TIER_TWO" in raw_str or "ADVANCED" in raw_str or "TIER2" in raw_str:
        tier = "ULTRA"
    elif len(data) >= 4 and data[3] in (1, 2, 3):
        tier = {1: "FREE", 2: "PRO", 3: "ULTRA"}[int(data[3])]
    elif len(data) >= 2 and data[1] == 2:
        tier = "ULTRA"
    elif len(data) >= 2 and data[1] == 1:
        tier = "PRO"
    elif credits >= 500:
        tier = "ULTRA"

    return {"remainingCredits": credits, "tier": tier}


def _normalize_model_label(label: str) -> str:
    """Strip emojis/punctuation and lowercase for matching Flow MODEL_CONFIG display names."""
    cleaned = re.sub(r"[^a-zA-Z0-9.\s]+", " ", str(label or ""))
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def parse_htrjv_image_models(rpc_result: Any) -> dict[str, str]:
    """Parse Google Flow `HTrJv` (MODEL_CONFIG) RPC response into `{normalized_name: wire_key}`.

    Protobuf field layout confirmed from live `AiSandboxAngularFrontend` (`XOb`/`ZOb`/`QOb`/`MOb`):
      - rpc_result[0]    = tOb (model config root)
      - tOb[5]           = image model families (field 6, list of QOb)
      - fam[0]           = displayName (e.g. "Nano Banana 3", "Nano Banana Pro")
      - fam[1]           = usages (field 2, list of MOb), where usage[0] is the wire key for ogiZ0b
      - fam[3]           = family id (field 4)
      - fam[4]           = aliases (field 5, list of [alias_str])
    """
    if not isinstance(rpc_result, list) or not rpc_result:
        return {}
    root = rpc_result[0]
    if not isinstance(root, list) or len(root) <= 5 or not isinstance(root[5], list):
        return {}

    out: dict[str, str] = {}
    # Process enabled families (fam[2] is truthy) before disabled/sunset ones so
    # active aliases (e.g. Nano Banana 3 aliasing sunset Nano Banana Pro) win.
    ordered_fams = sorted(
        (f for f in root[5] if isinstance(f, list) and len(f) >= 2),
        key=lambda f: 0 if (len(f) > 2 and f[2]) else 1,
    )
    for fam in ordered_fams:
        display_name = fam[0] if isinstance(fam[0], str) else ""
        usages = fam[1] if isinstance(fam[1], list) else []
        wire_key = ""
        for usage in usages:
            if isinstance(usage, list) and usage and isinstance(usage[0], str) and usage[0]:
                if "UPSAMPLER" in usage[0].upper():
                    continue
                wire_key = usage[0]
                break
        if not wire_key:
            continue

        for raw_name in (display_name, fam[3] if len(fam) > 3 and isinstance(fam[3], str) else ""):
            norm = _normalize_model_label(raw_name)
            if norm and norm not in out:
                out[norm] = wire_key
        if len(fam) > 4 and isinstance(fam[4], list):
            for alias_entry in fam[4]:
                alias_str = (
                    alias_entry[0]
                    if isinstance(alias_entry, list) and alias_entry and isinstance(alias_entry[0], str)
                    else (alias_entry if isinstance(alias_entry, str) else "")
                )
                norm = _normalize_model_label(alias_str)
                if norm and norm not in out:
                    out[norm] = wire_key
    return out


class BridgeFlowClient(FlowClient):
    """FlowClient variant where every Google call goes through the
    Chrome extension bridge. See module docstring for rationale.

    Public API matches FlowClient exactly — drop-in replacement.
    """

    # Persistent verified project_id per account
    _ACTIVE_PROJECT_IDS: dict[str, str] = {}
    _FAILED_PROJECT_IDS: set[str] = set()

    # Class-level upload cache across all BridgeFlowClient instances and tasks:
    # Key: (project_id, resolved_path, mtime, size) -> media_id
    _UPLOAD_CACHE: dict[tuple, str] = {}
    _UPLOAD_LOCKS: dict[tuple, asyncio.Lock] = {}
    # Cached live image model catalog from HTrJv: account_email -> (fetched_ts, {norm_label: wire_key})
    _LIVE_IMAGE_MODELS: dict[str, tuple[float, dict[str, str]]] = {}
    _LIVE_MODELS_TTL_S: float = 1800.0
    _COOKIE_DOMAINS: list[str] = [
        "flow.google.com",
        ".google.com",
        "accounts.google.com",
        ".labs.google",
        ".googleusercontent.com",
    ]

    def __init__(self, page=None, cookie_path: str = "", account_email: str = ""):
        # We pass page=None to the parent; everything that touches
        # self._page is overridden in this subclass.
        super().__init__(page=None, cookie_path=cookie_path, account_email=account_email)
        # Cache last-known user agent for use in headers (bridge fills it
        # in from the real Chrome on first proxy_fetch — until then we
        # use a sensible default).
        self._ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
        )
        self.TRPC = "https://flow.google.com/fx/api/trpc"
        active_p = bridge.get_active_project_id()
        if active_p and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS:
            BridgeFlowClient._ACTIVE_PROJECT_IDS[account_email] = active_p
            self.project_id = active_p
        else:
            cached_p = BridgeFlowClient._ACTIVE_PROJECT_IDS.get(account_email)
            if cached_p and cached_p not in BridgeFlowClient._FAILED_PROJECT_IDS:
                self.project_id = cached_p
        # NOTE: no per-account proxy here — in bridge mode every Google call
        # (including download_video/download_image) executes inside the user's
        # real Chrome tab, so the egress IP is Chrome's, not this process's.
        # Per-account proxying is impossible by construction: all accounts
        # share one browser.
        # Per-account error tracking (G-Labs #5)
        self._consecutive_errors: int = 0
        self._consecutive_403_count: int = 0
        self._last_request_status: str = "ok"
        self._total_errors: int = 0
        self._total_success: int = 0
        self._token_lock = asyncio.Lock()
        self._flow_session = None

    def _record_success(self) -> None:
        """Mark a successful API call."""
        self._consecutive_errors = 0
        self._consecutive_403_count = 0
        self._last_request_status = "ok"
        self._total_success += 1

    def _record_error(self, error_type: str = "unknown") -> None:
        """Mark a failed API call and trigger session commands if needed."""
        self._consecutive_errors += 1
        self._total_errors += 1
        self._last_request_status = error_type
        if "403" in error_type:
            self._consecutive_403_count += 1

    def get_health_stats(self) -> dict:
        """Return per-account health metrics."""
        return {
            "email": self._account_email,
            "consecutive_errors": self._consecutive_errors,
            "consecutive_403": self._consecutive_403_count,
            "last_status": self._last_request_status,
            "total_errors": self._total_errors,
            "total_success": self._total_success,
            "should_disable": self._consecutive_errors >= 10,
        }

    async def get_flow_session(self):
        """Ensure an authenticated FlowSession exists for this client."""
        if self._flow_session is None:
            from .flow_session import FlowSession
            ua = bridge.get_user_agent() or self._ua
            self._flow_session = FlowSession(
                account_email=self._account_email,
                user_agent=ua,
            )
        else:
            live_ua = bridge.get_user_agent()
            if live_ua:
                self._flow_session.user_agent = live_ua
        tab_auth_idx = bridge.get_active_auth_index(self._account_email)
        if tab_auth_idx and tab_auth_idx != self._flow_session.auth_index:
            log.info(
                f"[{self._account_email}] Syncing FlowSession auth_index: "
                f"{self._flow_session.auth_index} -> {tab_auth_idx}"
            )
            self._flow_session.auth_index = tab_auth_idx
            self._flow_session.at_token = None  # force CSRF match for this /u/N/ account
        if not self._flow_session.cookie_str:
            await self._refresh_flow_cookies(self._flow_session)
        return self._flow_session

    async def _refresh_flow_cookies(self, session) -> bool:
        """Pull fresh Google/Flow cookies from the Chrome extension into `session`."""
        cookie_res = await bridge.get_cookies(
            self._COOKIE_DOMAINS,
            account_email=self._account_email,
        )
        cookies = cookie_res.get("cookies", []) if isinstance(cookie_res, dict) else []
        if cookies:
            session.update_cookies_from_list(cookies)
            return True
        return False

    async def _execute_batchexecute(
        self,
        rpc_id: str,
        inner_payload: Any,
        source_path: str = "/",
        timeout_ms: int = 120000,
        recaptcha_action: str = "",
    ) -> dict:
        """Execute batchexecute RPC.

        Architecture:
        - Generation RPCs (ogiZ0b, eb1hJf, YhhmEf, SPrCad, maseQ) require a fresh reCAPTCHA
          Enterprise token minted in Chrome and MUST be submitted natively from the Chrome
          tab via bridge.batch_execute so Chrome's TLS session, HTTP/2 connection, and
          x-client-data headers are preserved.

          When ``recaptcha_action`` is set, the extension mints the token **inline**
          inside the same executeScript call that sends the request, preventing
          Google Code 7 PUBLIC_ERROR_UNUSUAL_ACTIVITY caused by context mismatch.

        - Administrative RPCs (jHPbke, nzlxg, UpteDb, jwpduf) do not require reCAPTCHA and run
          instantaneously (~200ms) in Python FlowSession without interrupting tab focus.
        """
        # G-Labs Studio Architecture:
        # All batchexecute RPCs are dispatched directly from Python FlowSession (httpx HTTP/2).
        # When a generation RPC requires a reCAPTCHA Enterprise token (or contains __MINT_RECAPTCHA__),
        # Python asks the Chrome extension to harvest a fresh token from the open flow.google.com tab,
        # injects the token into inner_payload, and dispatches the RPC cleanly via Python.
        has_recaptcha_placeholder = isinstance(inner_payload, (list, dict, str)) and "__MINT_RECAPTCHA__" in json.dumps(inner_payload)
        if recaptcha_action or has_recaptcha_placeholder:
            action = recaptcha_action or "IMAGE_GENERATION"
            log.info(f"[{self._account_email}] Harvesting reCAPTCHA token via Chrome tab (action={action})...")
            rc_token = await self.get_recaptcha_token(action=action)
            if not rc_token:
                log.warning(f"[{self._account_email}] Failed to harvest reCAPTCHA token for {rpc_id}")
                return {"status": 0, "rpc_result": None, "error": f"reCAPTCHA harvest failed: grecaptcha not ready (action={action})", "chunks": []}

            p_str = json.dumps(inner_payload) if not isinstance(inner_payload, str) else inner_payload
            if "__MINT_RECAPTCHA__" in p_str:
                p_str = p_str.replace('"__MINT_RECAPTCHA__"', json.dumps(rc_token))
                inner_payload = json.loads(p_str)
                log.info(f"[{self._account_email}] reCAPTCHA token injected into inner_payload (len={len(rc_token)})")

        # Run directly via Python FlowSession (httpx)
        try:
            session = await self.get_flow_session()

            # Fast-track CSRF bootstrap from active tab WIZ_global_data if not yet bootstrapped
            if not session.at_token:
                try:
                    dom_res = await bridge.batch_execute("DEBUG_DOM", {}, account_email=self._account_email)
                    r_dom = dom_res.get("rpc_result", {})
                    if r_dom.get("at"):
                        session.at_token = r_dom["at"]
                        session.build_label = r_dom.get("bl") or session.build_label
                        session.session_id = r_dom.get("fSid") or session.session_id
                        session.last_bootstrap_ts = asyncio.get_event_loop().time()
                        log.info(f"[{self._account_email}] Fast-populated FlowSession CSRF token from active tab: {session.at_token[:15]}...")
                except Exception as ex:
                    log.debug(f"Fast-populating CSRF token from tab failed: {ex}")

            res = await session.execute(
                rpc_id=rpc_id,
                inner_payload=inner_payload,
                source_path=source_path,
                timeout_ms=timeout_ms,
            )
            err = res.get("error")
            rpc_res = res.get("rpc_result")

            # Clean success
            if res.get("status") == 200 and not err and rpc_res is not None:
                return res

            # If session error (e.g. cookie expired / 401 / 400), try refreshing cookies once
            if res.get("status") in (400, 401):
                log.info(f"[{self._account_email}] Refreshing cookies from bridge for {rpc_id}...")
                if await self._refresh_flow_cookies(session):
                    await session.bootstrap(force=True)
                    res = await session.execute(
                        rpc_id=rpc_id,
                        inner_payload=inner_payload,
                        source_path=source_path,
                        timeout_ms=timeout_ms,
                    )
                    return res

            return res
        except Exception as e:
            log.error(f"[{self._account_email}] FlowSession execution failed for {rpc_id}: {e}")
            return {"status": 0, "rpc_result": None, "error": str(e), "chunks": []}

    # ── Auth / token ────────────────────────────────────────────────

    async def _do_get_token(self):
        """Authenticate for Google Flow BOQ cookie mode.

        Google deprecated `labs.google/fx/api/auth/session` (HTTP 410 Gone) in favor of
        `flow.google.com` BOQ cookie + CSRF authentication. Fast-path straight to
        BOQ_COOKIE_AUTH whenever a live Chrome extension bridge is connected.
        """
        if bridge.is_extension_live():
            if not bridge.is_ready_extension_live(self._account_email) and not bridge.is_ready_extension_live():
                raise SessionDeadError(
                    self._account_email,
                    "Chưa thấy tab flow.google.com đã đăng nhập trong Chrome. "
                    "Mở https://flow.google.com, đăng nhập Google rồi thử lại.",
                )
            self._token = "BOQ_COOKIE_AUTH"
            return

        raise SessionDeadError(
            self._account_email,
            "Extension 'RedOne Auth Helper' chưa kết nối. Mở Chrome có cài extension "
            "+ tab flow.google.com đã đăng nhập rồi thử lại.",
        )

    async def renew_token(self, bad_token: Optional[str] = None):
        """Force a fresh /fx/api/auth/session."""
        async with self._get_token_lock():
            # If a concurrent task already successfully renewed the token, reuse it!
            if bad_token and self._token != bad_token:
                log.info(f"[{self._account_email}] (bridge) token already renewed by another task.")
                return

            log.info(f"[{self._account_email}] (bridge) renewing token...")
            self._token = None


            # _do_get_token, NOT ensure_token: we already hold _token_lock and
            # ensure_token() takes the SAME lock. asyncio.Lock isn't reentrant,
            # so calling it here waits on ourselves forever — no timeout, no
            # error, the batch's gather() simply never returns. Fires on the
            # first 403 of a run and freezes the whole task.
            await self._do_get_token()

    # ── Sandbox HTTP calls (route via bridge) ───────────────────────

    async def _browser_sandbox_request(
        self, endpoint: str, payload: dict, is_text_plain: bool = False,
    ) -> dict:
        """Replacement for the Playwright-based version. Calls
        aisandbox-pa endpoint via bridge.proxy_fetch — runs inside the
        user's flow.google.com tab so cookies + fingerprint are real.
        """
        await self.ensure_token()
        token = self._token or ""
        url = f"{AISANDBOX_BASE}/{endpoint.lstrip('/')}"
        body_json = json.dumps(payload, ensure_ascii=False)

        ct = "text/plain;charset=UTF-8" if is_text_plain else "application/json"
        for attempt in range(1, MAX_RETRY_COUNT + 1):
            try:
                # Match the original Playwright _browser_sandbox_request JS
                # exactly: ONLY Authorization + Content-Type. Adding x-client-data
                # or x-browser-validation triggers an additional CORS preflight
                # header check that aisandbox-pa rejects → "Failed to fetch".
                # The browser context (labs.google tab) supplies its own
                # x-client-data when needed via Chrome's network stack.
                r = await bridge.proxy_fetch(
                    url=url,
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": ct,
                    },
                    body=body_json,
                    response_mode="json",
                    timeout_ms=120000,
                    account_email=self._account_email,
                )
            except BridgeExtensionOfflineError as e:
                return {"error": str(e)}
            except BridgeTimeoutError as e:
                log.warning(f"(bridge) {endpoint} attempt {attempt} timeout: {e}")
                if attempt < MAX_RETRY_COUNT:
                    await asyncio.sleep(2 * attempt)
                    continue
                return {"error": str(e)}

            if r.get("error"):
                log.warning(f"(bridge) {endpoint} attempt {attempt}: {r['error']}")
                if attempt < MAX_RETRY_COUNT:
                    await asyncio.sleep(2 * attempt)
                    continue
                return {"error": r["error"]}

            status = r.get("status", 0)

            # 401/403 → renew token and retry. After max retries on 401,
            # session is dead.
            if status in (401, 403) and attempt < MAX_RETRY_COUNT:
                body = r.get("body")
                err_text = ""
                if isinstance(body, dict):
                    err_text = json.dumps(body, ensure_ascii=False)[:200]
                elif isinstance(body, str):
                    err_text = body[:200]
                else:
                    err_text = r.get("body_text", "")[:200]
                log.warning(f"(bridge) {endpoint}: HTTP {status}: {err_text[:100]}")
                # reCAPTCHA-flavored 403 — track + don't bother renewing token,
                # surface the error so circuit breaker can handle.
                low = err_text.lower()
                if "recaptcha" in low or "unusual_activity" in low:
                    self._record_error(f"403_recaptcha")
                    return {"error": f"HTTP {status}", "text": err_text}
                self._record_error(f"{status}")
                try:
                    await self.renew_token(token)
                except SessionDeadError:
                    raise
                token = self._token or ""
                await asyncio.sleep(1)
                continue

            # Persistent 401 → session dead
            if status == 401 and attempt >= MAX_RETRY_COUNT:
                body = r.get("body")
                err_text = json.dumps(body)[:200] if isinstance(body, dict) else str(body)[:200]
                low = err_text.lower()
                if "missing required authentication" in low or "unauthenticated" in low:
                    raise SessionDeadError(
                        self._account_email,
                        "Google trả 401 nhiều lần — session chết, login lại.",
                    )

            if 200 <= status < 300:
                self._record_success()
                body = r.get("body")
                if isinstance(body, dict):
                    return body
                # Body was returned as plain text (not JSON) — caller
                # expecting dict gets back wrapped text for them to handle.
                return {"text": (r.get("body_text") or "")[:2000]}

            # Other HTTP errors
            body = r.get("body")
            err_text = json.dumps(body)[:300] if isinstance(body, dict) else (
                r.get("body_text") or str(body)
            )[:300]
            log.warning(f"(bridge) {endpoint} HTTP {status}: {err_text}")
            if attempt < MAX_RETRY_COUNT and status >= 500:
                await asyncio.sleep(2 * attempt)
                continue
            return {"error": f"HTTP {status}", "text": err_text}

        return {"error": "Max retries exceeded"}

    async def _sandbox_request(
        self, endpoint: str, payload, method: str = "POST",
    ) -> dict:
        """Same as _browser_sandbox_request — historically the Playwright
        FlowClient had two paths (httpx + browser fetch), but with the
        bridge everything goes through the user's tab."""
        if not isinstance(payload, (str, bytes)):
            payload_dict = payload if isinstance(payload, dict) else {}
        else:
            try:
                payload_dict = json.loads(payload)
            except Exception:
                payload_dict = {}
        return await self._browser_sandbox_request(endpoint, payload_dict)

    # ── reCAPTCHA via bridge ────────────────────────────────────────

    FLOW_RECAPTCHA_SITE_KEY = "6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV"

    async def _persist_verified_quota(self, quota: dict) -> None:
        """Persist authoritative `nzlxg` tier & credits to bridge cache, DB, and WS clients."""
        email = (self._account_email or "").strip().lower()
        tier = str(quota.get("tier") or "FREE").upper()
        credits = quota.get("remainingCredits")
        if not email or tier not in ("ULTRA", "PRO", "FREE"):
            return
        try:
            bridge.set_verified_account_quota(
                email,
                tier,
                int(credits) if isinstance(credits, (int, float)) else None,
            )
        except Exception:
            pass
        try:
            from ..database import db
            from ..ws_hub import hub
            acc = db.get_account_by_email(email)
            if not acc:
                return
            updates: dict[str, Any] = {}
            if (acc.get("tier") or "").upper() != tier:
                updates["tier"] = tier
            if isinstance(credits, (int, float)) and acc.get("credit") != int(credits):
                updates["credit"] = int(credits)
            if updates:
                db.update_account(acc["id"], **updates)
                await hub.broadcast("account_updated", {
                    "id": acc["id"],
                    "email": email,
                    "tier": updates.get("tier", acc.get("tier")),
                    "credit": updates.get("credit", acc.get("credit")),
                    "enabled": bool(acc.get("enabled")),
                })
        except Exception as e:
            log.debug(f"[{email}] persist verified quota skipped: {e}")

    async def preflight_session(self) -> Optional[dict]:
        """Execute preflight RPC `nzlxg` matching Google Flow Angular frontend.
        Also parses & persists authoritative quota/tier (ULTRA/PRO/FREE).
        """
        try:
            source_path = f"/project/{self.project_id}" if self.project_id else "/"
            log.info(f"[{self._account_email}] (BOQ) preflight session (nzlxg) for project={self.project_id}...")
            r = await self._execute_batchexecute(
                rpc_id="nzlxg",
                inner_payload=[],
                source_path=source_path,
                timeout_ms=15000,
            )
            if r.get("status") == 200 and not r.get("error"):
                quota = parse_nzlxg_quota(r.get("rpc_result"))
                if quota:
                    await self._persist_verified_quota(quota)
                    return quota
        except Exception as e:
            log.warning(f"[{self._account_email}] (BOQ) preflight nzlxg warning: {e}")
        return None

    async def get_recaptcha_token(self, action: str = "VIDEO_GENERATION") -> str:
        """Harvest reCAPTCHA token from the user's real Chrome using Google Flow's official sitekey."""
        log.info(f"[{self._account_email}] (bridge) harvesting reCAPTCHA action={action}...")
        try:
            token = await bridge.harvest_recaptcha(
                site_key=self.FLOW_RECAPTCHA_SITE_KEY,
                action=action,
                account_email=self._account_email,
                project_id=self.project_id or "",
            )
        except BridgeExtensionOfflineError as e:
            log.warning(f"(bridge) reCAPTCHA: {e}")
            return ""
        except (BridgeTimeoutError, RuntimeError) as e:
            log.warning(f"(bridge) reCAPTCHA harvest failed: {e}")
            self._recaptcha_fail_count += 1
            return ""
        log.info(f"[{self._account_email}] (bridge) got token: {token[:20]}...")
        self._recaptcha_fail_count = 0
        return token

    # ── tRPC API (via bridge) ───────────────────────────────────────

    async def _api(self, procedure: str, payload, method: str = "POST") -> dict:
        """tRPC API — also via bridge so cookies are valid for
        labs.google domain."""
        await self.ensure_token()
        token = self._token or ""
        # tRPC is on labs.google (same-origin from labs.google tab) so
        # we can keep cookies + minimal headers. No x-client-data etc.
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            if method.upper() == "GET":
                import urllib.parse
                inp = json.dumps({"json": payload})
                url = f"{self.TRPC}/{procedure}?input={urllib.parse.quote(inp)}"
                r = await bridge.proxy_fetch(
                    url=url, method="GET", headers=headers,
                    response_mode="json", timeout_ms=30000,
                    account_email=self._account_email,
                )
            else:
                url = f"{self.TRPC}/{procedure}"
                body = json.dumps({"json": payload})
                r = await bridge.proxy_fetch(
                    url=url, method="POST", headers=headers, body=body,
                    response_mode="json", timeout_ms=30000,
                    account_email=self._account_email,
                )
            status = r.get("status", 0)
            body = r.get("body")
            if 200 <= status < 300 and isinstance(body, dict):
                return body
            return {"error": status, "text": (r.get("body_text") or "")[:500]}
        except Exception as e:
            return {"error": str(e)}

    # ── Credits check (BOQ batchexecute) ─────────────────────────────

    async def check_credits(self) -> Optional[dict]:
        """Check remaining credits via batchexecute RPC `nzlxg` and bridge tab state.

        Returns {"remainingCredits": N, "tier": "FREE|PRO|ULTRA"} on success.
        """
        try:
            r = await self._execute_batchexecute(
                rpc_id="nzlxg",
                inner_payload=[],
                source_path="/",
                timeout_ms=20000,
            )
            status = r.get("status", 0)
            rpc_result = r.get("rpc_result")
            err = r.get("error")
            if status != 200 or err:
                log.warning(f"(bridge) check_credits: status={status} error={err}")
                # Fallback to bridge tab state if extension detected credits/tier
                ext_credits = bridge.get_active_account_credits()
                ext_tier = bridge.get_active_account_tier()
                if ext_credits is not None:
                    return {"remainingCredits": ext_credits, "tier": ext_tier}
                return {"error": f"HTTP {status}: {err}"}

            quota = parse_nzlxg_quota(rpc_result)
            if quota:
                # Authoritative `nzlxg` response (especially SKU at index 3) wins.
                # Only fall back to extension DOM badge if nzlxg said FREE while DOM explicitly saw ULTRA/PRO.
                if quota["tier"] == "FREE":
                    ext_tier = bridge.get_active_account_tier()
                    if ext_tier in ("ULTRA", "PRO"):
                        quota["tier"] = ext_tier
                await self._persist_verified_quota(quota)
                return quota
            log.warning(f"(bridge) check_credits: unexpected result: {rpc_result}")
            return {"error": "Unexpected credits response format"}
        except Exception as e:
            log.error(f"(bridge) check_credits error: {e}")
            return {"error": str(e)}

    # ── Project resolution (Auto-discovery & initialization) ─────────

    async def fetch_user_projects(self) -> list[str]:
        """Fetch existing project IDs for this account using BOQ RPC UpteDb."""
        try:
            active_p = bridge.get_active_project_id()
            source_path = f"/project/{active_p}" if (active_p and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS) else "/"
            r = await self._execute_batchexecute(
                rpc_id="UpteDb",
                inner_payload=["projects/*", 21, None, None, None, None, [1]],
                source_path=source_path,
                timeout_ms=15000,
            )
            rpc_result = r.get("rpc_result")
            log.info(
                f"[{self._account_email}] UpteDb response: status={r.get('status')} "
                f"error={r.get('error')} rpc_result_type={type(rpc_result)} "
                f"rpc_result_preview={str(rpc_result)[:300]} "
                f"blacklisted={list(BridgeFlowClient._FAILED_PROJECT_IDS)[:5]}"
            )
            if isinstance(rpc_result, list) and len(rpc_result) > 0 and isinstance(rpc_result[0], list):
                projects = []
                for item in rpc_result[0]:
                    if isinstance(item, list) and len(item) > 0 and isinstance(item[0], str):
                        pid = item[0]
                        if pid not in BridgeFlowClient._FAILED_PROJECT_IDS:
                            projects.append(pid)
                log.info(f"[{self._account_email}] Discovered {len(projects)} existing valid Google Flow project(s)")
                return projects
        except Exception as e:
            log.warning(f"[{self._account_email}] fetch_user_projects failed: {e}")
        return []

    async def list_flow_projects(self, limit: int = 21) -> list[dict]:
        """List Google Flow projects with names and cover thumbnails via BOQ RPC `UpteDb`."""
        try:
            active_p = bridge.get_active_project_id(self._account_email)
            source_path = (
                f"/project/{active_p}"
                if (active_p and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS)
                else "/"
            )
            r = await self._execute_batchexecute(
                rpc_id="UpteDb",
                inner_payload=["projects/*", max(1, min(limit, 40)), None, 3, None, None, [1]],
                source_path=source_path,
                timeout_ms=20000,
            )
            rpc_result = r.get("rpc_result")
            if not isinstance(rpc_result, list) or not rpc_result or not isinstance(rpc_result[0], list):
                return []
            out: list[dict] = []
            for item in rpc_result[0]:
                if not isinstance(item, list) or not item or not isinstance(item[0], str):
                    continue
                pid = item[0]
                if len(pid) != 36:
                    continue
                meta = item[1] if len(item) > 1 and isinstance(item[1], list) else []
                name = str(meta[0]) if meta and isinstance(meta[0], str) else f"Project {pid[:8]}"
                ts = 0
                if len(meta) > 2 and isinstance(meta[2], list) and meta[2] and isinstance(meta[2][0], (int, float)):
                    ts = int(meta[2][0])
                thumb = meta[3] if len(meta) > 3 and isinstance(meta[3], str) and meta[3].startswith("http") else None
                out.append({
                    "id": pid,
                    "name": name,
                    "ts": ts,
                    "thumb_url": thumb,
                    "is_active": pid == active_p,
                })
            return out
        except Exception as e:
            log.warning(f"[{self._account_email}] list_flow_projects failed: {e}")
            return []

    @staticmethod
    def _extract_flow_images_from_zzl0ze(rpc_result: Any, fallback_project_id: str = "") -> list[dict]:
        """Recursively extract image media entries from a BOQ `Zzl0ze` project response.

        Distinguishes images from videos/voices using verified protobuf layout:
          - Image entry: `[uuid, proj, wf, None, None, meta_list, img_blk_list]` (slot 6 is list)
          - Video entry: slot 6 is None, slot 7 is list
          - Voice entry: `[id, 3, name, ...]` with `.wav` URL
        """
        uuid_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
        found: dict[str, dict] = {}

        def _record(entry: list, title_hint: str = "") -> None:
            if len(entry) < 7 or not isinstance(entry[0], str) or not uuid_re.match(entry[0]):
                return
            img_blk = entry[6]
            if not isinstance(img_blk, list):
                return
            if len(entry) > 7 and isinstance(entry[7], list) and not img_blk:
                return
            mid = entry[0]
            proj_id = entry[1] if isinstance(entry[1], str) else fallback_project_id
            wf_id = entry[2] if isinstance(entry[2], str) else None
            meta = entry[5] if isinstance(entry[5], list) else []

            ts = 0
            if meta and isinstance(meta[0], list) and meta[0] and isinstance(meta[0][0], (int, float)):
                ts = int(meta[0][0])

            dl_url = meta[10] if len(meta) > 10 and isinstance(meta[10], str) and meta[10].startswith("http") else None
            prompt = title_hint or ""
            width, height = 0, 0
            if len(img_blk) > 0 and isinstance(img_blk[0], list):
                gen = img_blk[0]
                if not prompt and len(gen) > 7 and isinstance(gen[7], str) and gen[7].strip():
                    prompt = gen[7].strip()
                if not dl_url and len(gen) > 13 and isinstance(gen[13], str) and gen[13].startswith("http"):
                    dl_url = gen[13]
            if not dl_url and len(img_blk) > 5 and isinstance(img_blk[5], list) and img_blk[5]:
                if isinstance(img_blk[5][0], str) and img_blk[5][0].startswith("http"):
                    dl_url = img_blk[5][0]
            if len(img_blk) > 2 and isinstance(img_blk[2], list) and len(img_blk[2]) >= 2:
                if isinstance(img_blk[2][0], (int, float)) and isinstance(img_blk[2][1], (int, float)):
                    width, height = int(img_blk[2][0]), int(img_blk[2][1])

            prev = found.get(mid)
            if prev is None or (dl_url and not prev.get("download_url")) or (prompt and not prev.get("prompt")):
                found[mid] = {
                    "media_id": mid,
                    "project_id": proj_id,
                    "workflow_id": wf_id,
                    "name": (prompt or f"Flow {mid[:8]}")[:80],
                    "prompt": prompt,
                    "download_url": dl_url,
                    "width": width,
                    "height": height,
                    "ts": ts,
                }

        def _walk(node: Any, depth: int = 0) -> None:
            if depth > 10 or not isinstance(node, list) or not node:
                return
            if (
                len(node) >= 4
                and isinstance(node[0], str)
                and uuid_re.match(node[0])
                and isinstance(node[1], int)
                and isinstance(node[3], list)
            ):
                if node[1] == 1:
                    title = node[2] if isinstance(node[2], str) else ""
                    _record(node[3], title_hint=title)
                return
            if (
                len(node) >= 7
                and isinstance(node[0], str)
                and uuid_re.match(node[0])
                and isinstance(node[5], list)
                and isinstance(node[6], list)
            ):
                _record(node)
                return
            for child in node:
                if isinstance(child, list):
                    _walk(child, depth + 1)

        _walk(rpc_result)
        return sorted(found.values(), key=lambda x: x.get("ts") or 0, reverse=True)

    async def list_flow_project_images(self, project_id: Optional[str] = None) -> list[dict]:
        """List existing images in a Google Flow project via BOQ RPC `Zzl0ze`."""
        pid = (project_id or "").strip() or await self.ensure_project_id()
        if not pid:
            return []
        try:
            r = await self._execute_batchexecute(
                rpc_id="Zzl0ze",
                inner_payload=[f"projects/{pid}", None, None, None, [1]],
                source_path=f"/project/{pid}",
                timeout_ms=25000,
            )
            rpc_result = r.get("rpc_result")
            if r.get("status") != 200 or r.get("error") or rpc_result is None:
                log.warning(f"[{self._account_email}] Zzl0ze failed for project={pid}: status={r.get('status')} err={r.get('error')}")
                return []
            images = self._extract_flow_images_from_zzl0ze(rpc_result, fallback_project_id=pid)
            log.info(f"[{self._account_email}] Zzl0ze project={pid}: extracted {len(images)} images")
            return images
        except Exception as e:
            log.warning(f"[{self._account_email}] list_flow_project_images failed: {e}")
            return []

    async def create_project(self, display_name: str = "Flow Project") -> Optional[str]:
        """Create a new Google Flow project via jHPbke RPC (G-Labs architecture)."""
        import datetime
        now_str = datetime.datetime.now().strftime("%b %d - %H:%M")
        name = f"{display_name} ({now_str})"
        inner = ["projects/*", [None, [name]], [None, 22]]
        try:
            sess = await self.get_flow_session()
            res = await sess.execute("jHPbke", inner, source_path="/")
            rpc_result = res.get("rpc_result")
            if rpc_result and isinstance(rpc_result, list) and len(rpc_result) > 0:
                new_pid = rpc_result[0]
                log.info(f"[{self._account_email}] Created new Flow project via jHPbke: {new_pid}")
                BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = new_pid
                self.project_id = new_pid
                return new_pid
        except Exception as e:
            log.warning(f"[{self._account_email}] create_project jHPbke error: {e}")
        return None

    async def _handle_project_error(self, status: int, err: Any) -> None:
        """Mark current project_id as rejected, invalidate cache, and re-resolve."""
        bad_proj = self.project_id
        err_str = str(err)
        # UNUSUAL_ACTIVITY / [7] is rate-limit / captcha check.
        # DO NOT blacklist project, DO NOT create new project, DO NOT navigate the tab.
        if "UNUSUAL_ACTIVITY" in err_str or "[7]" in err_str or "[7," in err_str or "PERMISSION_DENIED" in err_str:
            log.warning(f"[{self._account_email}] Error 7 (UNUSUAL_ACTIVITY) detected: {err}. Keeping active project in tab.")
            active_p = bridge.get_active_project_id()
            if active_p:
                self.project_id = active_p
            return

        if "PROJECT_NOT_FOUND" in err_str or "[5]" in err_str or "[5," in err_str:
            if bad_proj:
                log.warning(f"[{self._account_email}] Blacklisting not-found project {bad_proj} (status={status}, err={err})")
                BridgeFlowClient._FAILED_PROJECT_IDS.add(bad_proj)
            BridgeFlowClient._ACTIVE_PROJECT_IDS.pop(self._account_email, None)
            await self.ensure_project_id(force_refresh=True)
            return

        active_p = bridge.get_active_project_id()
        if active_p:
            self.project_id = active_p

    async def ensure_project_id(self, force_refresh: bool = False) -> str:
        """Ensure self.project_id points to a VALID, existing project in Google Flow.
        
        Resolution order (G-Labs Studio architecture):
        1. ACTIVE TAB CHECK: If Chrome tab is open to a project (/project/<id>), use it immediately.
        2. Check memory cache (_ACTIVE_PROJECT_IDS) unless force_refresh.
        3. Auto-discover the user's existing projects via UpteDb RPC.
        4. Create fresh project directly via RPC jHPbke (G-Labs style).
        NEVER force tab navigation or reload!
        """
        active_email = bridge.get_active_account_email()
        if active_email and active_email.lower() != self._account_email.lower():
            log.info(
                f"Aligning client account from {self._account_email} to active Flow tab account: {active_email}"
            )
            self._account_email = active_email
            self.project_id = ""

        # 1. Active tab check (Chrome tab URL) — HIGHEST PRIORITY
        active_tab_proj = bridge.get_active_project_id()
        if active_tab_proj:
            BridgeFlowClient._FAILED_PROJECT_IDS.discard(active_tab_proj)
            BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = active_tab_proj
            self.project_id = active_tab_proj
            log.info(f"[{self._account_email}] Using active project from Chrome tab: {active_tab_proj}")
            return active_tab_proj

        # 2. Check memory cache
        cached = BridgeFlowClient._ACTIVE_PROJECT_IDS.get(self._account_email)
        if not force_refresh and cached and cached not in BridgeFlowClient._FAILED_PROJECT_IDS:
            self.project_id = cached
            return self.project_id

        # 3. RPC UpteDb check (Google Cloud source of truth for user's real projects)
        projects = await self.fetch_user_projects()
        valid_projects = [p for p in projects if p not in BridgeFlowClient._FAILED_PROJECT_IDS]
        if valid_projects:
            latest_proj = valid_projects[0]
            BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = latest_proj
            self.project_id = latest_proj
            log.info(f"[{self._account_email}] Auto-selected latest Google Flow project: {latest_proj}")
            return latest_proj

        # 4. Provision new project directly via RPC jHPbke (G-Labs style)
        log.info(f"[{self._account_email}] No projects found. Creating new project via jHPbke...")
        try:
            new_pid = await self.create_project("Flow Project")
            if new_pid:
                return new_pid
        except Exception as e:
            log.warning(f"[{self._account_email}] create_project failed: {e}")

        # Fallback to verified project
        fallback_pid = "d9ec99ab-368b-49e4-b641-e74719742745"
        self.project_id = self.project_id or fallback_pid
        return self.project_id


    async def upload_image(self, image_path: str | Path) -> str:
        """Upload image to Google Flow via batchexecute maseQ RPC and return media_id.

        Cached + deduplicated: the same file is uploaded ONCE per project.
        Concurrent callers serialize on a per-file lock to prevent duplicate uploads.
        """
        p = Path(image_path).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Image not found: {image_path}")

        await self.ensure_project_id()

        try:
            stt = p.stat()
            cache_key = (self.project_id, str(p), int(stt.st_mtime), stt.st_size)
        except OSError:
            cache_key = (self.project_id, str(p), 0, 0)

        # 1. Fast path: cache hit
        cached_id = BridgeFlowClient._UPLOAD_CACHE.get(cache_key)
        if cached_id:
            log.info(f"[{self._account_email}] (BOQ) Upload cache hit: {p.name} → {cached_id}")
            return cached_id

        # 2. Per-file lock to serialize concurrent uploads in parallel batches
        lock = BridgeFlowClient._UPLOAD_LOCKS.get(cache_key)
        if lock is None:
            lock = asyncio.Lock()
            BridgeFlowClient._UPLOAD_LOCKS[cache_key] = lock

        async with lock:
            # Recheck after acquiring lock
            cached_id = BridgeFlowClient._UPLOAD_CACHE.get(cache_key)
            if cached_id:
                log.info(f"[{self._account_email}] (BOQ) Upload cache hit (post-lock): {p.name} → {cached_id}")
                return cached_id

            media_id = await self._upload_image_raw(p)
            if not media_id:
                raise ValueError(f"Failed to upload reference image: {p.name}")

            BridgeFlowClient._UPLOAD_CACHE[cache_key] = media_id
            updated_key = (self.project_id, str(p), cache_key[2], cache_key[3])
            BridgeFlowClient._UPLOAD_CACHE[updated_key] = media_id
            return media_id

    async def _upload_image_raw(self, path: "Path") -> Optional[str]:
        """Upload image to Flow via batchexecute RPC `maseQ`.

        Returns the media_id (UUID string) from the response, or raises ValueError.
        """
        await self.ensure_project_id()
        import uuid as _uuid
        raw, mime = await asyncio.to_thread(_shrink_image_for_upload, path)
        b64 = base64.b64encode(raw).decode("utf-8")

        # reCAPTCHA token minted inline by extension (prevents UNUSUAL_ACTIVITY)
        client_ctx = [
            None, 22, None, None, None,
            self.project_id,
            None, None, None, None,
            ["__MINT_RECAPTCHA__", 1],
        ]

        uuid1 = str(_uuid.uuid4()).upper()
        uuid2 = str(_uuid.uuid4()).upper()

        inner_payload = [
            client_ctx,
            b64,
            mime,
            1,
            None, None, None, None,
            path.name,
            None,
            uuid1,
            uuid2,
        ]

        log.info(f"[{self._account_email}] (BOQ) Uploading ref image {path.name} ({len(raw)} bytes, {mime})...")
        r = await self._execute_batchexecute(
            rpc_id="maseQ",
            inner_payload=inner_payload,
            source_path=f"/project/{self.project_id}",
            timeout_ms=60000,
            recaptcha_action="UPLOAD_IMAGE",
        )

        rpc_result = r.get("rpc_result")
        err = r.get("error")
        status = r.get("status", 0)

        if status == 400 or (err and ("UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err))):
            await self._handle_project_error(status, err)

        if not rpc_result or not isinstance(rpc_result, list) or not rpc_result[0]:
            err = err or "Unknown upload failure"
            log.error(f"[{self._account_email}] (BOQ) Upload failed: {err}")
            raise ValueError(f"Upload ảnh tham chiếu lỗi: {err}")

        active_p = r.get("active_project_id")
        if active_p and active_p != self.project_id and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS:
            BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = active_p
            self.project_id = active_p

        media_id = rpc_result[0][0]
        log.info(f"[{self._account_email}] (BOQ) Upload OK: {path.name} → {media_id}")
        return media_id

    # ── Image gen (BOQ batchexecute `ogiZ0b`) ────────────────────────

    # Model name mapping for batchexecute (fallback when live HTrJv lookup is unavailable)
    BOQ_IMAGE_MODEL_MAP = {
        "nano_banana_3": "BELUGA_THINKING_MED",
        "nano_banana_pro": "GEM_PIX_2",
        "nano_banana_2": "BELUGA",
        "nano_banana_2_1": "BELUGA",
        "nano_banana_lite": "HARBOR_SEAL",
        "nano_banana_2_lite": "HARBOR_SEAL",
        "paper_volcano": "BELUGA_THINKING_MED",
        "paper_volcano_vertex": "PAPER_VOLCANO_VERTEX",
        "beluga_thinking_med": "BELUGA_THINKING_MED",
        "beluga": "BELUGA",
        "harbor_seal": "HARBOR_SEAL",
        "narwhal": "BELUGA",
        "gem_pix_2": "GEM_PIX_2",
        "imagen_4": "IMAGEN_3_5",
        "imagen_3_5": "IMAGEN_3_5",
        "imagen_3": "IMAGEN_3",
        "imagen_3_fast": "IMAGEN_3_FAST",
    }

    _LIVE_MODEL_DISPLAY_TARGETS: dict[str, tuple[str, ...]] = {
        "nano_banana_3": ("nano banana 3",),
        "nano_banana_pro": ("nano banana pro",),
        "nano_banana_2": ("nano banana 2.1", "nano banana 2"),
        "nano_banana_2_1": ("nano banana 2.1",),
        "nano_banana_lite": ("nano banana 2 lite", "nano banana lite"),
        "nano_banana_2_lite": ("nano banana 2 lite",),
    }

    async def _resolve_live_image_model(self, m_key_lower: str) -> Optional[str]:
        """Query Google Flow's live MODEL_CONFIG (`HTrJv`) once per account and resolve
        the exact wire key for `m_key_lower` (prevents breakages when Google rotates
        codenames like Nano Banana 3 -> PAPER_VOLCANO_VERTEX / etc.)."""
        targets = self._LIVE_MODEL_DISPLAY_TARGETS.get(m_key_lower)
        if not targets:
            return None

        acct = (self._account_email or "").lower()
        cached = BridgeFlowClient._LIVE_IMAGE_MODELS.get(acct)
        now = time.time()
        live_map: dict[str, str]
        if cached and (now - cached[0]) < BridgeFlowClient._LIVE_MODELS_TTL_S:
            live_map = cached[1]
        else:
            live_map = {}
            try:
                r = await self._execute_batchexecute(
                    rpc_id="HTrJv",
                    inner_payload=[],
                    source_path="/",
                    timeout_ms=15000,
                )
                if r.get("status") == 200 and r.get("rpc_result") is not None:
                    live_map = parse_htrjv_image_models(r["rpc_result"])
                    if live_map:
                        log.info(f"[{self._account_email}] Live HTrJv image models: {live_map}")
                        BridgeFlowClient._LIVE_IMAGE_MODELS[acct] = (now, live_map)
            except Exception as e:
                log.debug(f"[{self._account_email}] HTrJv model lookup skipped: {e}")

        for target in targets:
            if target in live_map:
                return live_map[target]
        return None

    # Aspect ratio → numeric code used in batchexecute (_.PI & _.HSa in Google bundle)
    # SQUARE: 1, PORTRAIT (9:16): 2, LANDSCAPE (16:9): 3, PORTRAIT_3_4: 4, LANDSCAPE_4_3: 5
    BOQ_ASPECT_RATIO_MAP = {
        "1:1": 1,
        "9:16": 2,
        "16:9": 3,
        "3:4": 4,
        "4:3": 5,
    }

    async def generate_image(
        self,
        prompt: str,
        model_key: str = "nano_banana_3",
        aspect_ratio: str = "1:1",
        reference_images: list[str] | None = None,
        seed: int | None = None,
        candidate_count: int = 1,
        image_resolution: str = "1k",
        thinking_level: int | None = None,
    ) -> dict:
        """Generate an image using Google Flow's new async BOQ RPC `Z9cAtf` + `iFxMud` polling.

        Supports text-to-image, reference images (up to 14 on Nano Banana 3),
        and native 1K / 2K resolution on `BELUGA_THINKING_MED`.
        Returns dict with keys: media_id, download_url, seed, width, height
        """
        import random as _rand
        import uuid as _uuid

        if seed is None:
            seed = _rand.randint(100000000, 2147483647)

        await self.ensure_project_id()

        # Resolve local reference image paths via maseQ RPC directly (Zero DOM)
        resolved_refs = []
        for p in (reference_images or []):
            if p and Path(str(p)).exists():
                try:
                    ref_id = await self.upload_image(p)
                    resolved_refs.append(ref_id)
                except Exception as up_err:
                    log.warning(f"[{self._account_email}] Failed to upload ref image {p}: {up_err}")
            elif p:
                resolved_refs.append(str(p))
        reference_images = resolved_refs

        m_key_lower = model_key.lower() if isinstance(model_key, str) else ""
        live_model = await self._resolve_live_image_model(m_key_lower)
        model_name = live_model or self.BOQ_IMAGE_MODEL_MAP.get(
            m_key_lower,
            model_key if model_key in (
                "BELUGA_THINKING_MED", "BELUGA_THINKING_LOW", "BELUGA_THINKING_HIGH",
                "PAPER_VOLCANO_VERTEX", "PAPER_VOLCANO", "GEM_PIX_2", "BELUGA",
                "HARBOR_SEAL", "IMAGEN_3_5", "IMAGEN_3", "IMAGEN_3_FAST",
            ) else "BELUGA_THINKING_MED"
        )
        if model_name == "NARWHAL":
            model_name = "BELUGA"
        ar_code = self.BOQ_ASPECT_RATIO_MAP.get(aspect_ratio, 3)
        res_code = 2 if str(image_resolution or "1k").lower() == "2k" else 1

        # Preflight session to match Google Flow Angular frontend (nzlxg)
        await self.preflight_session()

        RECAPTCHA_PLACEHOLDER = "__MINT_RECAPTCHA__"

        # Build reference images array for index 2: [["<media_id>", null, null, null, 1], ...]
        ref_arr = None
        if reference_images:
            ref_arr = [[ref_id, None, None, None, 1] for ref_id in reference_images]

        prompt_arr = [[[prompt]]]
        count = max(1, min(candidate_count, 4))

        def _build_payload(curr_res_code: int, first_seed: int) -> list:
            ctx = [
                None, 22, None, None, None,
                self.project_id,
                None, None, None, None,
                [RECAPTCHA_PLACEHOLDER, 1],
            ]
            cands = []
            for i in range(count):
                c_seed = first_seed if i == 0 else _rand.randint(100000000, 2147483647)
                c_batch = str(_uuid.uuid4()).upper()
                c_op = str(_uuid.uuid4()).upper()
                cand: list = [
                    None, None, ref_arr, c_seed, ar_code, model_name, None,
                    ctx,
                    prompt_arr,
                    None, None, None,
                    c_batch, c_op,
                ]
                # Exact Z9cAtf wire layout verified from flow.google.com.har (Dec 2026):
                # - BELUGA_THINKING_MED (Nano Banana 3): [..., thinking_level, null, null, res_code(1=1K, 2=2K)]
                # - BELUGA (Nano Banana 2.1):            [..., thinking_level(4=high)]
                # - HARBOR_SEAL / others:                14 elements
                if model_name == "BELUGA_THINKING_MED":
                    t_lvl = thinking_level if thinking_level is not None else 3
                    cand.extend([t_lvl, None, None, curr_res_code])
                elif model_name == "BELUGA":
                    t_lvl = thinking_level if thinking_level is not None else 4
                    cand.append(t_lvl)
                cands.append(cand)
            return [cands, None, ctx, [str(_uuid.uuid4()).upper()]]

        inner_payload = _build_payload(res_code, seed)
        source_path = f"/project/{self.project_id}"

        log.info(
            f"[{self._account_email}] (BOQ Z9cAtf) Generating image: model={model_name}, "
            f"res={'2K' if res_code == 2 and model_name == 'BELUGA_THINKING_MED' else '1K'}, "
            f"seed={seed}, refs={len(reference_images or [])}, project={self.project_id}"
        )

        # Retry loop
        result = None
        for attempt in range(5):
            if attempt > 0:
                await asyncio.sleep(_rand.uniform(1.5, 3.0))
                await self.preflight_session()
                seed = _rand.randint(100000000, 2147483647)
                inner_payload = _build_payload(res_code, seed)
                source_path = f"/project/{self.project_id}"

            try:
                r = await self._execute_batchexecute(
                    rpc_id="Z9cAtf",
                    inner_payload=inner_payload,
                    source_path=source_path,
                    timeout_ms=120000,
                    recaptcha_action="IMAGE_GENERATION",
                )
            except BridgeExtensionOfflineError as e:
                raise ValueError(str(e))
            except BridgeTimeoutError as e:
                log.warning(f"(BOQ) Z9cAtf attempt {attempt + 1} timeout: {e}")
                if attempt < 4:
                    continue
                raise ValueError(str(e))

            status = r.get("status", 0)
            err = r.get("error")
            rpc_result = r.get("rpc_result")

            # Free-tier accounts allow Nano Banana 3 at 1K but deny 2K -> auto-downgrade once.
            if err and "PUBLIC_ERROR_MODEL_ACCESS_DENIED" in str(err):
                if model_name == "BELUGA_THINKING_MED" and res_code == 2:
                    log.warning(
                        f"[{self._account_email}] Nano Banana 3 2K denied (Free tier?) — "
                        "auto-downgrading to 1K and retrying..."
                    )
                    res_code = 1
                    continue
                raise ValueError(f"Tài khoản hiện tại không có quyền dùng model {model_name} ({err})")

            if status == 400 or (err and ("PROJECT_NOT_FOUND" in str(err) or "[5," in str(err) or "[5]" in str(err) or "UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err) or "[7]" in str(err) or "PERMISSION_DENIED" in str(err))):
                log.warning(f"[{self._account_email}] Project rejected (HTTP {status}, {err}). Auto-recovering...")
                await self._handle_project_error(status, err)
                source_path = f"/project/{self.project_id}"
                if attempt < 4:
                    await asyncio.sleep(2.0)
                    continue
                raise ValueError(f"batchexecute HTTP {status}: {err}")

            if err and status == 0:
                log.warning(f"(BOQ) Z9cAtf attempt {attempt + 1} error: {err}")
                if "grecaptcha not ready" in str(err) and attempt >= 1:
                    raise ValueError(
                        "Tab flow.google.com chưa mở vào một Dự án (grecaptcha chưa tải). "
                        "Hãy bấm mở 1 dự án bất kỳ trong tab flow.google.com trên Chrome rồi thử lại."
                    )
                if attempt < 4:
                    continue
                raise ValueError(f"batchexecute error: {err}")

            if status != 200:
                err_text = r.get("body_text", err or "")
                log.warning(f"(BOQ) Z9cAtf HTTP {status}: {err_text[:200]}")
                if attempt < 4:
                    continue
                raise ValueError(f"batchexecute HTTP {status}: {err_text[:200]}")

            if err:
                log.warning(f"(BOQ) Z9cAtf attempt {attempt + 1} RPC error: {err}")
                if "QUOTA_REACHED" in str(err) or "PER_MODEL_DAILY_QUOTA" in str(err):
                    raise ValueError(f"Google RPC error: {err}")
                if attempt < 4:
                    await asyncio.sleep(1.0)
                    continue
                raise ValueError(f"Google RPC error: {err}")

            if rpc_result is None:
                log.warning(f"(BOQ) Z9cAtf attempt {attempt + 1}: no rpc_result in response")
                if attempt < 4:
                    continue
                raise ValueError("No RPC result in batchexecute response")

            active_p = r.get("active_project_id")
            if active_p and active_p != self.project_id and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS:
                BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = active_p
                self.project_id = active_p

            result = rpc_result
            break
        else:
            raise ValueError("Image gen failed after 5 attempts")

        # Z9cAtf is async (returns status [6] queued + media_id). If it already completed
        # synchronously (status [3] + URL), return directly; otherwise poll iFxMud.
        parsed = self._parse_boq_media_entry(
            result[0][0] if isinstance(result, list) and result and isinstance(result[0], list) and result[0] else None,
            seed=seed,
        )
        if parsed and parsed.get("download_url") and parsed.get("status_code") in (None, 3):
            self._record_success()
            return parsed

        media_id = (parsed or {}).get("media_id")
        if not media_id:
            raise ValueError(f"Z9cAtf không trả về media_id: {str(result)[:300]}")
        log.info(f"[{self._account_email}] (BOQ Z9cAtf) Queued media_id={media_id} — polling iFxMud...")
        return await self._poll_media_ifxmud(media_id, seed=seed, timeout_s=180.0, poll_interval_s=1.5)

    def _parse_boq_media_entry(self, entry: Any, seed: int = 0) -> Optional[dict]:
        """Parse one BOQ media entry returned by `Z9cAtf`, `LcEY2c`, `iFxMud`, or `as29s`."""
        if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
            return None
        media_id = entry[0]
        workflow_id = entry[2] if len(entry) > 2 and isinstance(entry[2], str) else None
        meta = entry[5] if len(entry) > 5 and isinstance(entry[5], list) else []
        status_code = None
        if len(meta) > 8 and isinstance(meta[8], list) and meta[8]:
            status_code = meta[8][0]
        download_url = meta[10] if len(meta) > 10 and isinstance(meta[10], str) and meta[10].startswith("http") else None

        width, height = 0, 0
        actual_seed = seed
        img_blk = entry[6] if len(entry) > 6 and isinstance(entry[6], list) else None
        if img_blk:
            gen_entry = img_blk[0] if len(img_blk) > 0 and isinstance(img_blk[0], list) else []
            if len(gen_entry) > 1 and isinstance(gen_entry[1], int):
                actual_seed = gen_entry[1]
            if not download_url and len(gen_entry) > 13 and isinstance(gen_entry[13], str) and gen_entry[13].startswith("http"):
                download_url = gen_entry[13]
            if not download_url and len(img_blk) > 5 and isinstance(img_blk[5], list) and img_blk[5]:
                cand_u = img_blk[5][0]
                if isinstance(cand_u, str) and cand_u.startswith("http"):
                    download_url = cand_u
            if len(img_blk) > 2 and isinstance(img_blk[2], list) and len(img_blk[2]) >= 2:
                width = int(img_blk[2][0] or 0)
                height = int(img_blk[2][1] or 0)

        return {
            "media_id": media_id,
            "workflow_id": workflow_id,
            "download_url": download_url,
            "seed": actual_seed,
            "width": width,
            "height": height,
            "status_code": status_code,
        }

    async def _poll_media_ifxmud(
        self,
        media_id: str,
        seed: int = 0,
        timeout_s: float = 180.0,
        poll_interval_s: float = 1.5,
    ) -> dict:
        """Poll image / upscale completion via BOQ RPC `iFxMud` until status [3] COMPLETED."""
        started = time.time()
        source_path = f"/project/{self.project_id}"
        while (time.time() - started) < timeout_s:
            await asyncio.sleep(poll_interval_s)
            try:
                r = await self._execute_batchexecute(
                    rpc_id="iFxMud",
                    inner_payload=[[media_id], None, None, [1]],
                    source_path=source_path,
                    timeout_ms=30000,
                )
            except Exception as e:
                log.warning(f"[{self._account_email}] (BOQ iFxMud) poll error for {media_id}: {e}")
                continue

            rpc_result = r.get("rpc_result")
            if not isinstance(rpc_result, list) or not rpc_result or not isinstance(rpc_result[0], list):
                continue

            for m in rpc_result[0]:
                if not isinstance(m, list) or not m or m[0] != media_id:
                    continue
                parsed = self._parse_boq_media_entry(m, seed=seed)
                if not parsed:
                    continue
                st = parsed.get("status_code")
                if st == 3:
                    if not parsed.get("download_url"):
                        parsed["download_url"] = await self.get_download_url(media_id, for_video=False)
                    if not parsed.get("download_url"):
                        raise ValueError(f"Ảnh {media_id} tạo xong nhưng không có URL tải về")
                    self._record_success()
                    log.info(
                        f"[{self._account_email}] (BOQ iFxMud) Image ready: "
                        f"{media_id}, {parsed['width']}x{parsed['height']}, seed={parsed['seed']}"
                    )
                    return parsed
                if st in (4, 5, 7, 8, 9):
                    raw_m = json.dumps(m, ensure_ascii=False)[:300]
                    raise ValueError(f"Google Flow báo lỗi tạo ảnh (status={st}): {raw_m}")
                # st in (None, 1, 2, 6) -> still queued/running

        raise ValueError(f"Quá thời gian chờ ({int(timeout_s)}s) khi tạo ảnh {media_id}")

    def _extract_boq_image_result(self, rpc_result: list, seed: int) -> dict:
        """Backward-compatible parser for BOQ image responses."""
        media_arr = rpc_result[0] if isinstance(rpc_result, list) and rpc_result else None
        if not media_arr or not isinstance(media_arr, list):
            raise ValueError(f"Empty media array in BOQ response: {str(rpc_result)[:300]}")
        parsed = self._parse_boq_media_entry(media_arr[0], seed=seed)
        if not parsed:
            raise ValueError(f"Failed to parse BOQ image response: {str(rpc_result)[:300]}")
        self._record_success()
        return parsed

    # ── Upscale Image (2K/4K Local GPU + 4K/8K Google Server LcEY2c) ────

    _GOOGLE_UPSCALE_CODES: dict[str, tuple[int, int, int]] = {
        "2k": (1, 2720, 1530),
        "4k": (2, 5440, 3060),
        "8k": (3, 10880, 6120),
    }

    async def _upscale_image_google(self, media_id: str, resolution: str = "8k") -> dict:
        """Upscale a Google Flow image natively on Google server via BOQ RPC `LcEY2c` + `iFxMud`."""
        res_low = (resolution or "8k").lower()
        code, def_w, def_h = self._GOOGLE_UPSCALE_CODES.get(res_low, (3, 10880, 6120))
        res_label = res_low.upper()
        await self.ensure_project_id()
        await self.preflight_session()
        source_path = f"/project/{self.project_id}"
        log.info(f"[{self._account_email}] (BOQ LcEY2c) Upscaling {media_id} to {res_label} (code={code}) on Google Flow...")

        upscaled_media_id: Optional[str] = None
        for attempt in range(3):
            if attempt > 0:
                await asyncio.sleep(2.0)
                await self.preflight_session()
            client_ctx = [
                None, 22, None, None, None,
                self.project_id,
                None, None, None, None,
                ["__MINT_RECAPTCHA__", 1],
            ]
            r = await self._execute_batchexecute(
                rpc_id="LcEY2c",
                inner_payload=[media_id, code, client_ctx],
                source_path=source_path,
                timeout_ms=120000,
                recaptcha_action="IMAGE_GENERATION",
            )
            status = r.get("status", 0)
            err = r.get("error")
            rpc_result = r.get("rpc_result")

            if err and "PUBLIC_ERROR_MODEL_ACCESS_DENIED" in str(err):
                raise ValueError(f"Nâng cấp {res_label} yêu cầu tài khoản Google AI Ultra (gói hiện tại chưa hỗ trợ {res_label}).")
            if status == 400 or (err and ("UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err) or "PERMISSION_DENIED" in str(err))):
                await self._handle_project_error(status, err)
                source_path = f"/project/{self.project_id}"
                if attempt < 2:
                    continue
                raise ValueError(f"Upscale {res_label} thất bại (HTTP {status}): {err}")
            if err or status != 200 or not rpc_result:
                if attempt < 2:
                    continue
                raise ValueError(f"Upscale {res_label} thất bại: {err or f'HTTP {status}'}")

            # Response shape from HAR idx=92: [["<new_media_id>", project_id, ...]]
            if isinstance(rpc_result, list) and rpc_result:
                first = rpc_result[0]
                if isinstance(first, list) and first and isinstance(first[0], str):
                    upscaled_media_id = first[0]
                elif isinstance(first, str):
                    upscaled_media_id = first
            if upscaled_media_id:
                break

        if not upscaled_media_id:
            raise ValueError(f"Google Flow LcEY2c không trả về media_id cho ảnh {res_label}")

        log.info(f"[{self._account_email}] (BOQ LcEY2c) Queued {res_label} media_id={upscaled_media_id} — polling iFxMud...")
        polled = await self._poll_media_ifxmud(upscaled_media_id, timeout_s=240.0, poll_interval_s=2.0)
        return {
            "media_id": upscaled_media_id,
            "workflow_id": polled.get("workflow_id"),
            "download_url": polled["download_url"],
            "encoded_image": None,
            "width": polled.get("width") or def_w,
            "height": polled.get("height") or def_h,
        }

    async def _upscale_image_google_8k(self, media_id: str) -> dict:
        """Upscale a Google Flow image natively to 8K (~10880x6120) via BOQ RPC `LcEY2c` + `iFxMud`."""
        return await self._upscale_image_google(media_id, "8k")

    # ── Direct AI Image Editor (CsdYNb object detection + Z9cAtf edit) ──

    async def detect_image_objects(
        self,
        media_id: str,
        workflow_id: Optional[str] = None,
    ) -> list[dict]:
        """Detect selectable objects & bounding boxes in a Flow image via BOQ RPC `CsdYNb`.

        Response shape (verified from HAR idx=22/44):
            `[[[[ymin, xmin, ymax, xmax], label, category], ...]]`
        Coordinates are 0..1000 normalized; Google encodes 0 as `null` in some entries.
        We return BOTH `box` (null -> 0 for canvas overlay) and `raw_box` (verbatim for Z9cAtf).
        """
        if not media_id:
            raise ValueError("Thiếu media_id để quét vật thể")
        await self.ensure_project_id()
        source_path = (
            f"/project/{self.project_id}/edit/{workflow_id}"
            if workflow_id
            else f"/project/{self.project_id}"
        )
        r = await self._execute_batchexecute(
            rpc_id="CsdYNb",
            inner_payload=[media_id],
            source_path=source_path,
            timeout_ms=45000,
        )
        status = r.get("status", 0)
        err = r.get("error")
        rpc_result = r.get("rpc_result")
        if err or status != 200 or not isinstance(rpc_result, list):
            raise ValueError(f"Quét vật thể thất bại: {err or f'HTTP {status}'}")

        raw_items = rpc_result[0] if rpc_result and isinstance(rpc_result[0], list) else []
        objects: list[dict] = []
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[0], list):
                continue
            raw_box = list(entry[0][:4])
            while len(raw_box) < 4:
                raw_box.append(0)
            norm_box = [int(v) if isinstance(v, (int, float)) else 0 for v in raw_box]
            label = str(entry[1] or f"Object {idx + 1}")
            category = int(entry[2]) if len(entry) > 2 and isinstance(entry[2], (int, float)) else 3
            objects.append({
                "id": f"obj_{idx}",
                "box": norm_box,
                "raw_box": raw_box,
                "label": label,
                "category": category,
            })
        log.info(f"[{self._account_email}] (BOQ CsdYNb) Detected {len(objects)} objects for {media_id}")
        return objects

    async def edit_image(
        self,
        media_id: str,
        mode: str,
        *,
        selected_objects: list[dict] | None = None,
        color_hex: Optional[str] = None,
        prompt: str = "",
        aspect_ratio: str = "16:9",
        workflow_id: Optional[str] = None,
        image_resolution: str = "2k",
    ) -> dict:
        """Apply direct in-place AI edit on a Google Flow image via BOQ `Z9cAtf` + `iFxMud`.

        Supported modes (wire layouts verified against HAR idx=34, 53, 74):
          - `isolate`: Isolate selected object(s) onto transparent PNG (`cand[15] = [[objs, None, None, None, []]]`).
          - `recolor`: Recolor selected object(s) to `#RRGGBB` (`cand[15] = [[objs, None, None, None, None, [hex]]]`).
          - `prompt`:  Edit current base image via natural-language prompt (`cand[8] = [[[prompt]]]`).
        """
        import uuid as _uuid

        mode_clean = (mode or "").strip().lower()
        if mode_clean not in ("isolate", "recolor", "prompt"):
            raise ValueError(f"Chế độ chỉnh sửa không hợp lệ: {mode}")
        if not media_id:
            raise ValueError("Thiếu media_id ảnh gốc")

        raw_objs: list[list] = []
        selected_labels: list[str] = []
        for obj in (selected_objects or []):
            if not isinstance(obj, dict):
                continue
            rb = obj.get("raw_box") or obj.get("box")
            if isinstance(rb, list) and len(rb) >= 4:
                lbl = str(obj.get("label") or "Object")
                cat = int(obj.get("category") if obj.get("category") is not None else 3)
                raw_objs.append([rb[:4], lbl, cat])
                selected_labels.append(lbl)

        clean_hex = ""
        if mode_clean == "isolate":
            if not raw_objs:
                raise ValueError("Hãy chọn ít nhất 1 vật thể để tách nền")
        elif mode_clean == "recolor":
            if not raw_objs:
                raise ValueError("Hãy chọn ít nhất 1 vật thể để đổi màu")
            m_hex = re.fullmatch(r"#?[0-9a-fA-F]{6}", (color_hex or "").strip())
            if not m_hex:
                raise ValueError("Mã màu không hợp lệ (cần dạng #RRGGBB, ví dụ #7B0628)")
            raw_h = (color_hex or "").strip().upper()
            clean_hex = raw_h if raw_h.startswith("#") else f"#{raw_h}"
        else:
            prompt_clean = (prompt or "").strip()
            if not prompt_clean:
                raise ValueError("Hãy nhập mô tả nội dung muốn chỉnh sửa")
            if selected_labels and not any(lbl.lower() in prompt_clean.lower() for lbl in selected_labels):
                prompt = f"Edit only {', '.join(selected_labels)}: {prompt_clean}"
            else:
                prompt = prompt_clean

        await self.ensure_project_id()
        await self.preflight_session()

        live_wire = await self._resolve_live_image_model("nano_banana_3")
        model_name = live_wire or self.BOQ_IMAGE_MODEL_MAP["nano_banana_3"]
        ar_code = self.BOQ_ASPECT_RATIO_MAP.get(aspect_ratio, 3)
        res_code = 2 if str(image_resolution or "2k").lower() == "2k" else 1
        seed = _rand.randint(100000, 2147483647)

        source_path = (
            f"/project/{self.project_id}/edit/{workflow_id}"
            if workflow_id
            else f"/project/{self.project_id}"
        )

        result = None
        for attempt in range(4):
            if attempt > 0:
                await asyncio.sleep(2.0)
                await self.preflight_session()

            client_ctx = [
                None, 22, None, None, workflow_id,
                self.project_id,
                None, None, None, None,
                ["__MINT_RECAPTCHA__", 1],
            ]
            op_uuid = str(_uuid.uuid4()).upper()
            batch_uuid = str(_uuid.uuid4()).upper()

            if mode_clean == "isolate":
                prompt_slot: Any = []
                thinking_slot: Any = None
                edit_slot: Any = [[raw_objs, None, None, None, []]]
            elif mode_clean == "recolor":
                prompt_slot = []
                thinking_slot = 3
                edit_slot = [[raw_objs, None, None, None, None, [clean_hex]]]
            else:
                prompt_slot = [[[prompt]]]
                thinking_slot = 3
                edit_slot = None

            candidate = [
                None, None,
                [[media_id, None, None, None, 2]],
                seed,
                ar_code,
                model_name,
                None,
                client_ctx,
                prompt_slot,
                None, None, None, None,
                op_uuid,
                thinking_slot,
                edit_slot,
                None,
                res_code,
            ]
            inner_payload = [[candidate], None, client_ctx, [batch_uuid]]

            log.info(
                f"[{self._account_email}] (BOQ Z9cAtf edit) mode={mode_clean}, "
                f"media={media_id[:12]}, objs={len(raw_objs)}, res={'2K' if res_code == 2 else '1K'}"
            )
            r = await self._execute_batchexecute(
                rpc_id="Z9cAtf",
                inner_payload=inner_payload,
                source_path=source_path,
                timeout_ms=120000,
                recaptcha_action="IMAGE_GENERATION",
            )
            status = r.get("status", 0)
            err = r.get("error")
            rpc_result = r.get("rpc_result")

            if err and "PUBLIC_ERROR_MODEL_ACCESS_DENIED" in str(err):
                if res_code == 2:
                    log.warning(f"[{self._account_email}] Edit 2K denied — auto-downgrading to 1K...")
                    res_code = 1
                    continue
                raise ValueError(f"Tài khoản hiện tại không có quyền chỉnh sửa model {model_name}")

            if status == 400 or (err and ("PROJECT_NOT_FOUND" in str(err) or "UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err) or "PERMISSION_DENIED" in str(err))):
                await self._handle_project_error(status, err)
                workflow_id = None
                source_path = f"/project/{self.project_id}"
                if attempt < 3:
                    continue
                raise ValueError(f"Chỉnh sửa ảnh thất bại (HTTP {status}): {err}")

            if err or status != 200 or not rpc_result:
                if err and ("QUOTA_REACHED" in str(err) or "PER_MODEL_DAILY_QUOTA" in str(err)):
                    raise ValueError(f"Google Flow báo hết hạn mức: {err}")
                if attempt < 3:
                    continue
                raise ValueError(f"Chỉnh sửa ảnh thất bại: {err or f'HTTP {status}'}")

            result = rpc_result
            break
        else:
            raise ValueError("Chỉnh sửa ảnh thất bại sau nhiều lần thử")

        entry = (
            result[0][0]
            if isinstance(result, list) and result and isinstance(result[0], list) and result[0]
            else None
        )
        parsed = self._parse_boq_media_entry(entry, seed=seed)
        if parsed and parsed.get("download_url") and parsed.get("status_code") in (None, 3):
            self._record_success()
            return parsed

        new_media_id = (parsed or {}).get("media_id")
        if not new_media_id:
            raise ValueError(f"Google Flow không trả về media_id sau chỉnh sửa: {str(result)[:300]}")

        log.info(f"[{self._account_email}] (BOQ Z9cAtf edit) Queued media_id={new_media_id} — polling iFxMud...")
        polled = await self._poll_media_ifxmud(new_media_id, seed=seed, timeout_s=180.0, poll_interval_s=1.5)
        if not polled.get("workflow_id") and (parsed or {}).get("workflow_id"):
            polled["workflow_id"] = parsed["workflow_id"]
        return polled

    async def upscale_image(
        self,
        media_id: str,
        resolution: str = "4k",
        input_path: str | Path | None = None,
    ) -> dict:
        """Upscale an image to 2K, 4K (local GPU Real-ESRGAN) or 8K (Google Flow LcEY2c).

        - 2K / 4K: Local GPU-accelerated Real-ESRGAN NCNN Vulkan (~1.8s on RTX 4060 Ti)
          with PIL Lanczos fallback.
        - 8K: Native Google Flow server-side `UPSAMPLER_E` via `LcEY2c` + `iFxMud`
          (10880x6120, 0 credit on Ultra tier).
        """
        res_low = (resolution or "4k").lower()
        if res_low == "8k":
            return await self._upscale_image_google_8k(media_id)

        scale = 2 if res_low == "2k" else 4
        log.info(
            f"[{self._account_email}] Upscaling image {media_id} to {resolution} (scale={scale})"
        )

        # 1. Resolve source image path
        src_path = Path(input_path).resolve() if input_path else None
        if not src_path or not src_path.exists():
            from ..database import db
            # Lookup output_path of item matching media_id
            for t in db.list_tasks(limit=50):
                for it in db.get_task_items(t["id"]):
                    ex = json.loads(it.get("extra_json") or "{}")
                    if ex.get("media_id") == media_id and it.get("output_path"):
                        p = Path(it["output_path"])
                        if p.exists():
                            src_path = p
                            break
                if src_path:
                    break

        if not src_path or not src_path.exists():
            raise FileNotFoundError(f"Cannot find source image file for media_id: {media_id}")

        # 2. Run upscale via upscaler service
        from .upscaler import upscale_image_file
        import tempfile
        tmp_out = Path(tempfile.gettempdir()) / f"redone_upscale_{media_id}_{resolution}.png"
        out_p = await upscale_image_file(src_path, tmp_out, scale=scale)

        raw_bytes = out_p.read_bytes()
        try:
            tmp_out.unlink(missing_ok=True)
        except Exception:
            pass

        from PIL import Image
        with Image.open(src_path) as im:
            orig_w, orig_h = im.size

        is_landscape = orig_w >= orig_h
        if scale == 2:
            up_w, up_h = (2560, 1440) if is_landscape else (1440, 2560)
        else:
            up_w, up_h = (3840, 2160) if is_landscape else (2160, 3840)

        return {
            "media_id": media_id,
            "download_url": None,
            "encoded_image": raw_bytes,
            "width": up_w,
            "height": up_h,
        }

    # ── Video gen (BOQ batchexecute `YhhmEf`/`eb1hJf`/`nprQif`/`MZZa6b` + `iFxMud`) ─

    BOQ_VIDEO_MODEL_MAP = {
        "veo_3_generate_video_fast": "veo_3_1_t2v_fast",
        "veo_3_generate_video_lite_lp": "veo_3_1_t2v_lite_low_priority",
        "veo_3_1_t2v_lite_low_priority": "veo_3_1_t2v_lite_low_priority",
        "veo_3_1_i2v_lite_low_priority": "veo_3_1_i2v_lite_low_priority",
        "veo_3_1_t2v_fast_ultra": "veo_3_1_t2v_fast",
        "veo_3_1_t2v_lite": "veo_3_1_t2v_lite",
        "veo_3_1_t2v_fast": "veo_3_1_t2v_fast",
        "veo_3_1_t2v_quality": "veo_3_1_t2v_quality",
        "veo_3_1_i2v_lite": "veo_3_1_i2v_lite",
        "veo_3_1_i2v_fast": "veo_3_1_i2v_fast",
        "veo_3_1_i2v_quality": "veo_3_1_i2v_quality",
        "veo_3_1_r2v_lite_low_priority": "veo_3_1_r2v_lite_low_priority",
        "veo_3_1_r2v_lite": "veo_3_1_r2v_lite",
        "veo_3_1_r2v_fast": "veo_3_1_r2v_fast",
        "veo_3_1_r2v_quality": "veo_3_1_r2v_quality",
        "veo_3_1_fast": "veo_3_1_t2v_fast",
        "veo_3_1_quality": "veo_3_1_t2v_quality",
        "omni_flash": "macaron_cookie_t2v_8s",
        "lite": "veo_3_1_t2v_lite",
        "lite_lp": "veo_3_1_t2v_lite_low_priority",
        "fast": "veo_3_1_t2v_fast",
        "quality": "veo_3_1_t2v_quality",
    }

    async def generate_video(
        self,
        prompt: str,
        reference_image: Optional[str] = None,
        end_image: Optional[str] = None,
        reference_images: Optional[List[str]] = None,
        model_key: str = "veo_3_generate_video_fast",
        aspect_ratio: str = "LANDSCAPE",
        duration: int = 8,
        ref_image_path: Optional[str] = None,
        video_mode: str = "start_image",
    ) -> Optional[str]:
        """Submit video generation request via BOQ batchexecute RPC.

        Supports:
        - Text-to-Video (T2V) -> RPC YhhmEf (veo_3_1_t2v_*)
        - Start Frame (I2V) -> RPC eb1hJf (veo_3_1_i2v_*)
        - First & Last Frame (Interpolation / Loop) -> RPC anprQif (veo_3_1_i2v_*)
        - Reference Images (Ingredients / R2V) -> RPC MZZa6b (veo_3_1_r2v_*)
        Returns the generation/media ID.
        """
        import uuid as _uuid
        await self.ensure_project_id()

        is_ingredients = str(video_mode).lower() in ("components", "ingredients", "r2v")
        is_first_last = str(video_mode).lower() in ("start_end_image", "first_last")

        ref_media_ids: List[str] = []
        if is_ingredients:
            # Gather and upload all reference / ingredient images via maseQ RPC
            target_refs = reference_images if (reference_images and len(reference_images) > 0) else (
                [ref_image_path or reference_image] if (ref_image_path or reference_image) else []
            )
            for r_item in target_refs:
                if not r_item:
                    continue
                r_str = str(r_item)
                if Path(r_str).exists():
                    try:
                        log.info(f"[{self._account_email}] Uploading ingredient reference image {r_str} via maseQ RPC...")
                        m_id = await self.upload_image(r_str)
                        if m_id:
                            ref_media_ids.append(m_id)
                    except Exception as up_err:
                        log.warning(f"[{self._account_email}] Failed to upload ingredient {r_str}: {up_err}")
                else:
                    ref_media_ids.append(r_str)

        # 1. Resolve reference image and end image to media_id via maseQ RPC
        actual_ref = (
            reference_image
            if (reference_image and not Path(str(reference_image)).exists())
            else (ref_image_path if (ref_image_path and Path(str(ref_image_path)).exists()) else reference_image)
        )
        if actual_ref and Path(str(actual_ref)).exists():
            try:
                log.info(f"[{self._account_email}] Uploading start frame image {actual_ref} via maseQ RPC...")
                actual_ref = await self.upload_image(actual_ref)
            except Exception as up_err:
                log.warning(f"[{self._account_email}] Failed to upload start frame {actual_ref}: {up_err}")

        actual_end = end_image
        if actual_end and Path(str(actual_end)).exists():
            try:
                log.info(f"[{self._account_email}] Uploading end frame image {actual_end} via maseQ RPC...")
                actual_end = await self.upload_image(actual_end)
            except Exception as up_err:
                log.warning(f"[{self._account_email}] Failed to upload end frame {actual_end}: {up_err}")

        reference_image = actual_ref

        # Map aspect ratio: 2 = 16:9 (LANDSCAPE), 1 = 9:16 (PORTRAIT)
        ar_code = 1 if ("9:16" in str(aspect_ratio) or "PORTRAIT" in str(aspect_ratio).upper()) else 2

        # Map model name and RPC ID (preserve exact wire keys like macaron_cookie_* / veo_3_1_*_6s_fl)
        mk = str(model_key or "").strip()
        is_exact_wire = mk.startswith(("macaron_cookie_", "veo_3_1_", "abra_"))

        if is_ingredients and (ref_media_ids or reference_image):
            if not ref_media_ids and reference_image:
                ref_media_ids = [reference_image]
            rpc_id = "MZZa6b"
            if mk.startswith("macaron_cookie_r2v_") or mk.startswith("veo_3_1_r2v_"):
                model_name = mk
            elif mk.startswith("macaron_cookie_"):
                model_name = f"macaron_cookie_r2v_{duration}s"
            elif mk in ("lite_lp", "veo_3_1_r2v_lite_low_priority", "veo_3_1_i2v_lite_low_priority", "veo_3_1_t2v_lite_low_priority"):
                model_name = "veo_3_1_r2v_lite_low_priority"
            elif "fast" in mk:
                model_name = "veo_3_1_r2v_fast"
            elif "quality" in mk:
                model_name = "veo_3_1_r2v_quality"
            else:
                model_name = "veo_3_1_r2v_lite"
        elif (is_first_last and reference_image) or (reference_image and actual_end):
            rpc_id = "nprQif"
            if not actual_end:
                actual_end = reference_image  # loop video: end frame = start frame
            if mk.startswith("macaron_cookie_i2v_fl_") or "interpolation" in mk or "_fl" in mk:
                model_name = mk
            elif mk.startswith("macaron_cookie_"):
                model_name = f"macaron_cookie_i2v_fl_{duration}s"
            elif mk in ("lite_lp", "veo_3_1_i2v_lite_low_priority"):
                model_name = "veo_3_1_interpolation_lite_low_priority"
            elif "fast" in mk:
                model_name = "veo_3_1_i2v_fast"
            elif "quality" in mk:
                model_name = "veo_3_1_i2v_quality"
            else:
                model_name = self.BOQ_VIDEO_MODEL_MAP.get(mk, "veo_3_1_interpolation_lite")
        elif reference_image:
            rpc_id = "eb1hJf"
            if is_exact_wire and ("_i2v_" in mk or mk.startswith("macaron_cookie_i2v_")):
                model_name = mk
            elif mk.startswith("macaron_cookie_"):
                model_name = f"macaron_cookie_i2v_{duration}s"
            elif mk in ("lite_lp", "veo_3_1_i2v_lite_low_priority"):
                model_name = "veo_3_1_i2v_lite_low_priority"
            elif "fast" in mk:
                model_name = "veo_3_1_i2v_fast"
            elif "quality" in mk:
                model_name = "veo_3_1_i2v_quality"
            else:
                model_name = self.BOQ_VIDEO_MODEL_MAP.get(mk, "veo_3_1_i2v_lite")
        else:
            rpc_id = "YhhmEf"
            if is_exact_wire and ("_t2v_" in mk or mk.startswith("macaron_cookie_t2v_")):
                model_name = mk
            elif mk.startswith("macaron_cookie_"):
                model_name = f"macaron_cookie_t2v_{duration}s"
            elif mk in ("lite_lp", "veo_3_1_t2v_lite_low_priority"):
                model_name = "veo_3_1_t2v_lite_low_priority"
            elif "fast" in mk:
                model_name = "veo_3_1_t2v_fast"
            elif "quality" in mk:
                model_name = "veo_3_1_t2v_quality"
            else:
                model_name = self.BOQ_VIDEO_MODEL_MAP.get(mk, mk or "veo_3_1_t2v_lite")

        source_path = f"/project/{self.project_id}"
        log.info(
            f"[{self._account_email}] (BOQ) Generating video ({rpc_id}): model={model_name}, "
            f"mode={video_mode}, has_ref={bool(reference_image)}, has_end={bool(actual_end)}, "
            f"ingredients_count={len(ref_media_ids)}, project={self.project_id}"
        )

        for attempt in range(3):
            if attempt > 0:
                await asyncio.sleep(2.0)

            # Preflight session to match Google Flow Angular frontend (nzlxg)
            await self.preflight_session()

            # reCAPTCHA token minted inline by extension
            client_ctx = [
                None, 22, None, None, None,
                self.project_id,
                None, None, None, None,
                ["__MINT_RECAPTCHA__", 1],
            ]

            prompt_item = [None, None, [[[prompt or "Static shot"]]]]
            uuid_a = str(_uuid.uuid4()).upper()
            uuid_b = str(_uuid.uuid4()).upper()

            if rpc_id == "MZZa6b":
                # Reference / Ingredients Mode (confirmed via flow.google.com.tham chieu.har)
                refs_item = [[None, ref_id] for ref_id in ref_media_ids]
                candidate = [
                    prompt_item,
                    refs_item,
                    model_name,
                    ar_code,
                    None,
                    [None, None, None, None, uuid_a, uuid_b],
                ]
            elif rpc_id == "nprQif":
                # First & Last Frame Interpolation (exact layout verified from HAR idx=174/202/217)
                start_cfg = [None, reference_image, None, None, None, [None, None, 1, 1]]
                end_cfg = [None, actual_end, None, None, None, [None, None, 1, 1]]
                candidate = [
                    prompt_item,
                    model_name,
                    ar_code,
                    None,
                    start_cfg,
                    end_cfg,
                    [None, None, None, None, uuid_a, uuid_b],
                ]
                if model_name.endswith("_360p"):
                    candidate.extend([None, None, [4]])
            elif rpc_id == "eb1hJf":
                # Start Frame Image-to-Video
                ref_config = [None, reference_image, None, None, None, [None, None, 1, 1]]
                candidate = [
                    prompt_item,
                    model_name,
                    ar_code,
                    None,
                    ref_config,
                    [None, None, None, None, uuid_a, uuid_b],
                ]
            else:
                # Text-to-Video: 5-item candidate directly ending with UUIDs at index 4 (confirmed via HAR idx=154)
                candidate = [
                    prompt_item,
                    model_name,
                    ar_code,
                    None,
                    [None, None, None, None, uuid_a, uuid_b],
                ]

            batch_uuid = str(_uuid.uuid4()).upper()
            inner_payload = [
                [candidate],
                client_ctx,
                [batch_uuid, 1],
            ]

            r = await self._execute_batchexecute(
                rpc_id=rpc_id,
                inner_payload=inner_payload,
                source_path=source_path,
                timeout_ms=120000,
                recaptcha_action="VIDEO_GENERATION",
            )

            status = r.get("status", 0)
            err = r.get("error")
            rpc_result = r.get("rpc_result")

            if status == 400 or (err and ("UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err))):
                await self._handle_project_error(status, err)
                if attempt < 2:
                    source_path = f"/project/{self.project_id}"
                    continue

            if err or status != 200 or not rpc_result:
                log.error(f"(BOQ) {rpc_id} failed (attempt {attempt + 1}): status={status}, err={err}")
                if attempt < 2 and (not err or "UNUSUAL_ACTIVITY" in str(err) or "[7," in str(err) or "THROTTLED" in str(err) or "[8" in str(err)):
                    await asyncio.sleep(1.0)
                    continue
                raise ValueError(f"Tạo video thất bại: {err or f'HTTP {status}'}")

            active_p = r.get("active_project_id")
            if active_p and active_p != self.project_id and active_p not in BridgeFlowClient._FAILED_PROJECT_IDS:
                BridgeFlowClient._ACTIVE_PROJECT_IDS[self._account_email] = active_p
                self.project_id = active_p

            try:
                candidates = rpc_result[3] if len(rpc_result) > 3 and isinstance(rpc_result[3], list) else rpc_result[1]
                generation_id = candidates[0][0]
                log.info(f"[{self._account_email}] (BOQ) Video generation started ({rpc_id}): {generation_id}")
                return generation_id
            except (IndexError, TypeError) as e:
                log.error(f"(BOQ) Could not extract generation_id from {rpc_id}: {e}, res={str(rpc_result)[:300]}")
                if attempt < 2:
                    continue
                raise ValueError(f"Không thể trích xuất ID video: {e}")

    async def poll_status(self, generation_id: str) -> dict:
        """Poll video generation status via BOQ batchexecute RPC `iFxMud` (new Dec 2026 Flow UI)."""
        inner_payload = [
            [generation_id],
            None,
            None,
            [1],
        ]

        try:
            r = await self._execute_batchexecute(
                rpc_id="iFxMud",
                inner_payload=inner_payload,
                source_path=f"/project/{self.project_id}",
                timeout_ms=30000,
            )
            rpc_result = r.get("rpc_result")
            if not rpc_result or not isinstance(rpc_result, list):
                return {"state": "RUNNING"}

            # iFxMud returns [[media_obj, ...], ...] (media items at index 0)
            items = rpc_result[0] if isinstance(rpc_result[0], list) else []
            if not items:
                return {"state": "RUNNING"}

            for it in items:
                if isinstance(it, list) and len(it) > 0 and it[0] == generation_id:
                    meta = it[5] if len(it) > 5 and isinstance(it[5], list) else []
                    status_code = None
                    if len(meta) > 8 and isinstance(meta[8], list) and len(meta[8]) > 0:
                        status_code = meta[8][0]

                    if status_code == 3:
                        log.info(f"[{self._account_email}] (BOQ iFxMud) Video {generation_id} COMPLETED")
                        return {
                            "state": "COMPLETED",
                            "name": generation_id,
                            "media_id": generation_id,
                            "video_id": generation_id,
                            "generation_id": generation_id,
                            "mediaMetadata": {
                                "mediaStatus": {"mediaGenerationStatus": "COMPLETED"},
                                "videoUri": f"https://flow-content.google/video/{generation_id}",
                            },
                            "media": [{"name": generation_id}],
                        }
                    if status_code in (4, 5, 7, 8, 9):
                        log.warning(f"[{self._account_email}] (BOQ iFxMud) Video {generation_id} FAILED (status={status_code})")
                        return {
                            "state": "FAILED",
                            "error": f"Google Flow video generation failed (status={status_code})",
                        }
                    if status_code in (1, 2, 6):
                        return {"state": "RUNNING"}
                    if status_code is not None:
                        log.warning(f"[{self._account_email}] (BOQ iFxMud) Video {generation_id} status code: {status_code}")

            return {"state": "RUNNING"}
        except Exception as e:
            log.warning(f"(BOQ) poll_status error for {generation_id}: {e}")
            return {"state": "RUNNING"}

    # ── Binary downloads ───────────────────────────────────────────

    async def get_download_url(self, media_id: str, for_video: bool = True) -> Optional[str]:
        """Fetch download URL for media_id via BOQ RPC `as29s` (`[media_id, null, [1]]`).

        Supports both legacy `flow-content.google` signed URLs and new FIFE
        `lh3.googleusercontent.com/asb/...` / `flow.google.com/asb/...` URLs.
        """
        if not media_id:
            return None

        attempts = 3 if for_video else 1
        for attempt in range(1, attempts + 1):
            try:
                r = await self._execute_batchexecute(
                    rpc_id="as29s",
                    inner_payload=[media_id, None, [1]],
                    source_path=f"/project/{self.project_id}",
                    timeout_ms=30000,
                )
                rpc_result = r.get("rpc_result")
                if rpc_result:
                    raw_rpc = json.dumps(rpc_result)
                    flow_cdn_urls = re.findall(r'https://flow-content\.google/[^\s",\']+', raw_rpc)
                    fife_urls = re.findall(
                        r'https://(?:flow\.google\.com/asb|lh3\.googleusercontent\.com|[^/\s",\']+\.fife\.usercontent\.google\.com)/[^\s",\']+',
                        raw_rpc,
                    )
                    if for_video:
                        video_urls = [u for u in flow_cdn_urls if "/video/" in u]
                        if video_urls:
                            url = video_urls[0]
                            log.info(f"[{self._account_email}] (BOQ) Got signed VIDEO download URL (attempt {attempt}): {url[:80]}...")
                            return url
                        if fife_urls:
                            url = fife_urls[0]
                            log.info(f"[{self._account_email}] (BOQ) Got FIFE VIDEO download URL (attempt {attempt}): {url[:80]}...")
                            return url
                        log.warning(
                            f"[{self._account_email}] (BOQ) as29s attempt {attempt}/{attempts}: "
                            f"video URL not ready yet"
                        )
                    else:
                        found = flow_cdn_urls or fife_urls
                        if found:
                            url = found[0]
                            log.info(f"[{self._account_email}] (BOQ) Got download URL: {url[:80]}...")
                            return url
                log.warning(f"[{self._account_email}] (BOQ) as29s returned no URL (attempt {attempt}): {rpc_result}")
            except Exception as e:
                log.warning(f"[{self._account_email}] (BOQ) get_download_url error (attempt {attempt}): {e}")

            if attempt < attempts:
                await asyncio.sleep(2)

        return None

    async def _fetch_mp4_via_browser(self, media_id: str) -> Optional[bytes]:
        """Fetch generated video bytes via `as29s` URL using direct FlowSession first
        (same-origin `flow.google.com/asb/...=d`), falling back to extension proxy."""
        from .flow_session import rewrite_asb_download_url

        download_url = await self.get_download_url(media_id, for_video=True)
        auth_index = "0"
        if download_url:
            # Path 1: Direct Python httpx download with Google cookies
            try:
                session = await self.get_flow_session()
                auth_index = session.auth_index or "0"
                status, body, ct = await session.download_media(download_url, timeout_s=300.0, is_video=True)
                if status in (401, 403) or (status == 200 and "text/html" in ct):
                    if await self._refresh_flow_cookies(session):
                        status, body, ct = await session.download_media(download_url, timeout_s=300.0, is_video=True)
                is_html = "text/html" in ct or body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))
                is_img = ct.startswith("image/") or body.startswith((b"\xff\xd8\xff", b"\x89PNG"))
                if status == 200 and len(body) > 10_000 and not is_html and not is_img:
                    log.info(f"(bridge) _fetch_mp4_via_browser OK (direct): {len(body)} bytes ({ct})")
                    return body
                log.warning(f"(bridge) Direct video download failed: status={status}, ct={ct}, size={len(body)}")
            except Exception as e:
                log.warning(f"(bridge) Direct video download error (falling back to extension): {e}")

            # Path 2: Fallback via Chrome extension proxy on same-origin flow.google.com/asb/...=mm,22,15
            ext_url = (
                rewrite_asb_download_url(download_url, auth_index, "=mm,22,15")
                if "/asb/" in download_url
                else download_url
            )
            try:
                status, body, _ = await bridge.proxy_fetch_binary(
                    url=ext_url,
                    method="GET",
                    timeout_ms=300000,
                    account_email=self._account_email,
                    credentials="include",
                )
                if status == 200 and body and len(body) > 10_000:
                    if body.startswith((b"\xff\xd8\xff", b"\x89PNG")):
                        log.warning("(bridge) _fetch_mp4_via_browser: Got image instead of MP4 video!")
                    else:
                        log.info(f"(bridge) _fetch_mp4_via_browser OK via ext: {len(body)} bytes (MP4)")
                        return body
                log.warning(f"(bridge) _fetch_mp4_via_browser status={status}, size={len(body) if body else 0}")
            except Exception as e:
                log.warning(f"(bridge) _fetch_mp4_via_browser error on signed URL: {e}")

        # Path 3: Legacy fallback to labs.google trpc redirect
        trpc_url = f"https://labs.google/fx/api/trpc/media.getMediaUrlRedirect?name={media_id}"
        try:
            status, body, _ = await bridge.proxy_fetch_binary(
                url=trpc_url,
                method="GET",
                timeout_ms=300000,
                account_email=self._account_email,
                credentials="include",
            )
            if status == 200 and body and len(body) > 10_000 and not body.startswith((b"\xff\xd8\xff", b"\x89PNG")):
                log.info(f"(bridge) _fetch_mp4_via_browser OK via trpc: {len(body)} bytes")
                return body
        except Exception as e:
            log.error(f"(bridge) _fetch_mp4_via_browser trpc error: {e}")

        return None

    async def download_video(self, url: str, output_path: str) -> bool:
        """Download mp4 directly via FlowSession (with Google cookies), falling back to bridge."""
        if not url:
            return False
        from .flow_session import rewrite_asb_download_url

        auth_index = "0"
        try:
            session = await self.get_flow_session()
            auth_index = session.auth_index or "0"
            status, body, ct = await session.download_media(url, timeout_s=300.0, is_video=True)
            is_html = "text/html" in ct or body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))
            is_img = ct.startswith("image/") or body.startswith((b"\xff\xd8\xff", b"\x89PNG"))
            if status == 200 and len(body) > 10_000 and not is_html and not is_img:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(body)
                log.info(f"(bridge) Downloaded video (direct): {output_path} ({len(body)} bytes)")
                return True
        except Exception as e:
            log.warning(f"(bridge) Direct download_video error: {e}")

        ext_url = (
            rewrite_asb_download_url(url, auth_index, "=mm,22,15")
            if "/asb/" in url
            else url
        )
        try:
            status, body, _ = await bridge.proxy_fetch_binary(
                url=ext_url, method="GET", timeout_ms=300000,
                account_email=self._account_email,
                credentials="include",
            )
            if status == 200 and body and len(body) > 10_000 and not body.startswith((b"\xff\xd8\xff", b"\x89PNG")):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(body)
                log.info(f"(bridge) Downloaded video (ext): {output_path} ({len(body)} bytes)")
                return True
            log.warning(f"(bridge) download_video: status={status}, size={len(body) if body else 0}")
            return False
        except Exception as e:
            log.error(f"(bridge) download_video error: {e}")
            return False

    async def download_image(self, url: str, output_path: str, raw_bytes: bytes | None = None) -> bool:
        """Download generated image directly via FlowSession (same-origin `flow.google.com/asb/...=d`
        + FIFE `=s0` fallback), falling back to the Chrome extension bridge if needed."""
        if raw_bytes and len(raw_bytes) > 100:
            try:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(raw_bytes)
                log.info(f"(bridge) Saved pre-fetched image: {output_path} ({len(raw_bytes)} bytes)")
                return True
            except Exception as e:
                log.warning(f"(bridge) Direct write failed: {e}")

        if not url:
            return False

        from .flow_session import normalize_fife_image_url, rewrite_asb_download_url

        # Path 1: Direct Python httpx download with domain-scoped Chrome cookies.
        auth_index = "0"
        try:
            session = await self.get_flow_session()
            auth_index = session.auth_index or "0"
            status, body, ct = await session.download_media(url, timeout_s=60.0)
            if status in (401, 403) or (status == 200 and "text/html" in ct):
                log.info(f"[{self._account_email}] Image download got HTTP {status} ({ct}) — refreshing cookies and retrying...")
                if await self._refresh_flow_cookies(session):
                    status, body, ct = await session.download_media(url, timeout_s=60.0)
            is_html = "text/html" in ct or body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))
            if status == 200 and len(body) > 100 and not is_html:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(body)
                log.info(f"(bridge) Downloaded image (direct): {output_path} ({len(body)} bytes)")
                return True
            log.warning(f"(bridge) Direct download_image failed: status={status}, ct={ct}, size={len(body)}")
        except Exception as e:
            log.warning(f"(bridge) Direct download_image error (falling back to extension): {e}")

        # Path 2: Fallback via Chrome extension with credentials="include" on same-origin flow.google.com/asb/...=d
        dl_url = (
            rewrite_asb_download_url(url, auth_index, "=d")
            if "/asb/" in url
            else normalize_fife_image_url(url, auth_index)
        )
        try:
            status, body, resp_headers = await bridge.proxy_fetch_binary(
                url=dl_url,
                method="GET",
                timeout_ms=60000,
                account_email=self._account_email,
                credentials="include",
            )
            ct = (resp_headers.get("content-type") or "").lower() if isinstance(resp_headers, dict) else ""
            is_html = "text/html" in ct or (body and body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")))
            if status == 200 and body and len(body) > 100 and not is_html:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(body)
                log.info(f"(bridge) Downloaded image (ext): {output_path} ({len(body)} bytes)")
                return True
            log.warning(f"(bridge) download_image: status={status}, ct={ct}, size={len(body) if body else 0}")
            return False
        except Exception as e:
            log.error(f"(bridge) download_image error: {e}")
            return False

    # ── Lifecycle ──────────────────────────────────────────────────

    async def close(self) -> None:
        """No-op — bridge is a shared module-level singleton, nothing
        to dispose per-client."""
        return
