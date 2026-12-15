// Selection toolbar + multi-select helpers for generator galleries (content,
// image, long_video). Each page calls renderSelectionToolbar() above its
// gallery grid; cards mark themselves with .selected when checkbox is ticked.
import { el, toast, modal } from './ui.js';
import { api } from './api.js';
import { tasksStore } from './tasks_store.js';

// Selection has to survive a re-render. Every page rebuilds its whole grid
// from scratch each time a gen finishes (renderTaskGallery), and `.selected`
// lives only in the DOM — so without this the user's ticks vanished the moment
// another card completed. Keyed by server path: the same identity pathOf()
// uses, and stable across rebuilds.
const selectedPaths = new Set();

// Anchor for Shift+click ranges — the last card the user clicked plainly or with
// Ctrl. Stored as a path (not an element) so it survives the grid rebuilds.
let anchorPath = null;

/**
 * Determine whether the active (or target) Google Flow account has Google AI Ultra tier.
 * Checks authoritative DB accounts (`store.accounts`, updated by BOQ `nzlxg`) first,
 * falling back to `window.currentFlowAccount`.
 */
export function isUltraFlowAccount(accountEmail = null) {
  const accounts = (window.__app && window.__app.store && window.__app.store.accounts) || [];
  const target = (accountEmail || (window.currentFlowAccount && window.currentFlowAccount.email) || '')
    .trim().toLowerCase();
  if (target) {
    const matched = accounts.find(a => (a.email || '').trim().toLowerCase() === target);
    if (matched && matched.tier) {
      return String(matched.tier).toUpperCase().includes('ULTRA');
    }
  }
  const curTier = (window.currentFlowAccount && window.currentFlowAccount.tier) || '';
  if (String(curTier).toUpperCase().includes('ULTRA')) return true;
  if (!target) {
    return accounts.some(a => a.enabled && String(a.tier || '').toUpperCase().includes('ULTRA'));
  }
  return false;
}

/** Set/clear a card's selection in the DOM *and* in the surviving set. */
function markCard(card, on) {
  card.classList.toggle('selected', on);
  const cb = card.querySelector('.card-checkbox');
  if (cb) cb.checked = on;
  const p = card.dataset.path;
  if (!p) return;
  if (on) selectedPaths.add(p);
  else selectedPaths.delete(p);
}

/**
 * Build a toolbar element with: select-all, clear, download, clear-from-view.
 * Action buttons are hidden until at least one card is selected.
 *
 * @param {Object} opts
 * @param {() => HTMLElement[]} opts.getCards         - all card elements in DOM
 * @param {(card: HTMLElement) => string|null} opts.pathOf - server path on a card
 * @param {() => void} [opts.onChange]                - re-render hook
 * @param {(paths: string[]) => void} [opts.onClearSelected] - remove items
 *        from the in-memory gallery (NOT delete from disk). If absent, the
 *        Clear button is hidden.
 * @param {(card: HTMLElement) => {id:number, mediaId:string}|null} [opts.itemOf]
 *        - extract item_id + media_id from a card; required for upscale.
 *          When provided, "Nâng cấp 2K" / "Nâng cấp 4K" buttons appear next
 *          to download. Only items with a media_id are sent.
 * @param {(itemIds:number[], resolution:'2k'|'4k') => Promise} [opts.onUpscale]
 *        - called when user clicks 2K/4K. Receives the IDs of selected items
 *          that actually have a media_id. Responsible for showing progress.
 *          Does NOT auto-download — the upscaled file is saved server-side
 *          and offered per-card via its own "Tải <res>" button.
 * @param {(paths:string[], kind:string) => Promise} [opts.onRemoveWatermark]
 *        - called when user clicks "Xóa watermark". Receives selected card
 *          file paths and the logo the user picked ('auto'|'veo_mini'|
 *          'gemini'). Responsible for showing progress + result.
 * @returns {HTMLElement}
 */
export function makeSelectionToolbar({ getCards, pathOf, onChange, onClearSelected, itemOf, onUpscale, onRemoveWatermark, onSendToI2V, onRegen, onUpscaleVideo, onSelectAll }) {
  const counterEl = el('span', { class: 'text-muted text-sm' }, '0 đã chọn');
  // Live overall upscale progress ("Đang upscale 2/5"). Hidden until the
  // page calls toolbar._setUpscaleProgress() with an active batch.
  const upscaleProgressEl = el('span', {
    class: 'chip chip-blue upscale-toolbar-progress',
    style: { display: 'none' },
  });

  function selectedCards() {
    return getCards().filter(c => c.classList.contains('selected'));
  }

  // Buttons that should only appear when ≥1 card is selected
  const btnDownload = iconBtn('download', 'Tải về đã chọn', async () => {
    const paths = selectedCards().map(pathOf).filter(Boolean);
    if (!paths.length) return;
    try {
      if (paths.length === 1) {
        const url = '/files/' + paths[0].replace(/\\/g, '/').split('outputs/').pop();
        const a = document.createElement('a');
        a.href = url; a.download = '';
        document.body.appendChild(a);
        a.click(); a.remove();
        toast('Đang tải về...', 'info');
      } else {
        await api.files.downloadZip(paths);
        toast(`Đã tải zip ${paths.length} files`, 'success');
      }
    } catch (e) { toast(`Tải lỗi: ${e.message}`, 'error'); }
  });

  const btnClear = iconBtn('x', 'Bỏ khỏi danh sách', () => {
    const paths = selectedCards().map(pathOf).filter(Boolean);
    if (!paths.length) return;
    if (onClearSelected) onClearSelected(paths);
    toast(`Đã bỏ ${paths.length} mục khỏi danh sách (file vẫn còn trên ổ đĩa)`, 'info');
  }, 'btn-danger');

  // Upscale buttons — only created when an itemOf+onUpscale pair is provided
  // (image page passes them; video pages don't, since Flow upscale is image-only).
  const upscaleEnabled = !!(itemOf && onUpscale);

  function selectedUpscalable() {
    // itemOf may return a live store item (media_id) or a lightweight dataset
    // shape (mediaId) — accept either.
    return selectedCards()
      .map(itemOf)
      .filter(x => x && x.id != null && (x.media_id || x.mediaId));
  }

  async function runUpscale(res) {
    const items = selectedUpscalable();
    if (!items.length) {
      return toast(
        'Không có ảnh nào upscale được — ảnh phải được tạo từ phiên bản tool mới '
        + '(có media_id). Hãy generate lại để dùng tính năng này.',
        'warning',
      );
    }
    const skipped = selectedCards().length - items.length;
    if (skipped > 0) {
      toast(`Bỏ qua ${skipped} ảnh không có media_id`, 'info');
    }
    const ids = items.map(x => x.id);
    // Optimistically flag the queue so cards show "Chờ upscale" immediately,
    // before the backend's first WS event arrives.
    tasksStore.markUpscaleQueued(ids, res);
    try {
      await onUpscale(ids, res);
    } catch (e) {
      // Clear the optimistic queue so cards don't stay stuck on "Chờ upscale"
      // when the request failed before any WS event (e.g. instant 401).
      tasksStore.clearUpscaleQueue();
      toast(`Upscale lỗi: ${e.message}`, 'error');
    }
  }

  // Labelled "Nâng cấp" (upscale), not "Tải về": the result is saved
  // server-side and shown on each card with its own "Tải <res>" button —
  // there's no automatic download anymore.
  const btn2k = upscaleEnabled
    ? iconBtn('upscale', 'Nâng cấp 2K', () => runUpscale('2k'))
    : null;
  const btn4k = upscaleEnabled
    ? iconBtn('upscale', 'Nâng cấp 4K', () => runUpscale('4k'))
    : null;
  const btn8k = upscaleEnabled
    ? iconBtn('upscale', 'Nâng cấp 8K (Ultra)', () => runUpscale('8k'), 'btn-accent')
    : null;
  if (btn8k) btn8k.dataset.ultraOnly = '1';

  // Watermark removal. Only shown when caller wired an onRemoveWatermark
  // handler (video pages do, image pages don't). The user must say which logo
  // to erase first — each logo has its own mask, so a wrong pick leaves the
  // watermark untouched.
  const wmEnabled = !!onRemoveWatermark;
  const btnWm = wmEnabled ? iconBtn('eraser', 'Xóa watermark', async () => {
    const paths = selectedCards().map(pathOf).filter(Boolean);
    if (!paths.length) return;
    const kind = await pickWatermarkKind(paths.length);
    if (!kind) return;   // user cancelled
    try {
      await onRemoveWatermark(paths, kind);
    } catch (e) {
      toast(`Xóa watermark lỗi: ${e.message}`, 'error');
    }
  }) : null;

  // Send the SELECTED items to the Tạo Video tab as I2V (each image becomes a
  // video's first frame). Provided by the image + storyboard pages; passes the
  // selected item ids so the page resolves prompt + (upscaled) path itself.
  const i2vEnabled = !!(itemOf && onSendToI2V);
  const btnI2V = i2vEnabled ? iconBtn('play', 'Gửi sang Video (I2V)', async () => {
    const ids = selectedCards().map(itemOf).filter(x => x && x.id != null).map(x => x.id);
    if (!ids.length) return;
    try { await onSendToI2V(ids); } catch (e) { toast(`Gửi I2V lỗi: ${e.message}`, 'error'); }
  }) : null;

  // Regenerate the SELECTED items (overwrite in place, priority over normal
  // gen). Items currently upscaling are skipped — you can't regen a card that's
  // mid-upscale. Provided by every gallery page.
  const regenEnabled = !!(itemOf && onRegen);
  const btnRegen = regenEnabled ? iconBtn('refresh', 'Gen lại', async () => {
    const items = selectedCards().map(itemOf).filter(x => x && x.id != null);
    if (!items.length) return;
    const isUpscaling = (x) => x.upscale_status === 'queued' || x.upscale_status === 'running';
    const skipped = items.filter(isUpscaling).length;
    const ids = items.filter(x => !isUpscaling(x)).map(x => x.id);
    if (!ids.length) {
      return toast('Các mục đã chọn đang upscale — không thể gen lại lúc này', 'warning');
    }
    if (skipped > 0) toast(`Bỏ qua ${skipped} ảnh đang upscale`, 'info');
    try { await onRegen(ids); } catch (e) { toast(`Gen lại lỗi: ${e.message}`, 'error'); }
  }) : null;

  // Video Upscale (Real-ESRGAN AI) — only shown on video gallery pages.
  // Sends selected video paths to the backend for GPU-accelerated upscaling.
  const videoUpscaleEnabled = !!onUpscaleVideo;
  const btnUpscaleVideo = videoUpscaleEnabled ? iconBtn('upscale', 'Upscale Video (AI)', async () => {
    // Prefer watermark-removed path (wm_path) if available — so upscale runs
    // on the clean version, not the original with watermark.
    const paths = selectedCards().map(c => {
      const item = itemOf ? itemOf(c) : null;
      if (item && item.wm_status === 'done' && item.wm_path) return item.wm_path;
      return pathOf(c);
    }).filter(Boolean);
    if (!paths.length) return;
    try { await onUpscaleVideo(paths); } catch (e) { toast(`Upscale video lỗi: ${e.message}`, 'error'); }
  }, 'btn-accent') : null;

  // Selection meta-controls — quiet (ghost), sit on the left.
  // When the page supplies onSelectAll (content page with N videos/prompt), it
  // decides which cards to tick — e.g. only the ⭐ variant of each prompt-group,
  // not every duplicate. It gets (cards, mark) so it can drive selection through
  // the same surviving-set bookkeeping. No handler → tick every card (default).
  const selBtnAll = iconBtn('check', 'Chọn tất cả', () => {
    const cards = getCards();
    if (onSelectAll) onSelectAll(cards, markCard);
    else cards.forEach(c => markCard(c, true));
    refreshCounter();
  }, 'btn-ghost');
  const selBtnNone = iconBtn('x', 'Bỏ chọn', () => {
    getCards().forEach(c => markCard(c, false));
    refreshCounter();
  }, 'btn-ghost');

  function divider() {
    return el('div', { class: 'sel-divider', style: {
      width: '1px', height: '22px', flexShrink: '0', background: 'var(--border)', margin: '0 3px',
    } });
  }

  // Action buttons grouped by purpose (left→right), separated by thin dividers.
  // Empty groups (action not available on this page) collapse so there are no
  // stray dividers. Colours carry meaning: neutral = normal action, red =
  // destructive (remove from list, kept last).
  const actionGroups = [
    [btnRegen],                          // regenerate
    [btnI2V],                            // send to another tab / tool
    [btn2k, btn4k, btn8k],               // Upscale 2K / 4K (GPU) / 8K (Google Flow)
    [btnUpscaleVideo],                   // Real-ESRGAN video upscale (AI)
    [btnWm],                             // watermark removal (video pages)
    [btnDownload],                       // download
    onClearSelected ? [btnClear] : [],   // remove from list (destructive)
  ].map(g => g.filter(Boolean)).filter(g => g.length);

  const rightChildren = [];
  actionGroups.forEach((g, i) => {
    if (i > 0) rightChildren.push(divider());
    rightChildren.push(...g);
  });

  // Buttons + their dividers only appear when ≥1 card is selected.
  const selectionButtons = rightChildren.slice();
  for (const b of selectionButtons) b.style.display = 'none';

  function refreshCounter() {
    const n = selectedCards().length;
    counterEl.textContent = `${n} đã chọn`;
    const show = n > 0;
    const ultraOk = isUltraFlowAccount();
    for (const b of selectionButtons) {
      if (b.dataset && b.dataset.ultraOnly === '1') {
        b.style.display = (show && ultraOk) ? '' : 'none';
      } else {
        b.style.display = show ? '' : 'none';
      }
    }
  }

  const toolbar = el('div', {
    class: 'selection-toolbar',
    style: {
      display: 'flex', alignItems: 'center', gap: '6px',
      padding: '10px 12px', marginBottom: '12px',
      background: 'var(--bg-2)',
      border: '1px solid var(--border)',
      borderRadius: 'var(--r-md)',
      flexWrap: 'wrap',
    },
  },
    selBtnAll, selBtnNone, counterEl, upscaleProgressEl,
    el('div', { style: { flex: 1 } }),
    ...rightChildren,
  );

  function iconBtn(name, label, onclick, extraClass = '') {
    const icons = {
      check: '<path d="M5 12l5 5L20 7" stroke="currentColor" stroke-width="2" fill="none"/>',
      x: '<path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2"/>',
      download: '<path d="M5 20h14v-2H5v2z M12 4v10l4-4 1 1-5 5-5-5 1-1 4 4V4z" fill="currentColor"/>',
      plus: '<path d="M12 5v14M5 12h14" stroke="currentColor" stroke-width="2"/>',
      trash: '<path d="M6 7v13h12V7H6z M9 4h6v2H9z" fill="none" stroke="currentColor" stroke-width="2"/>',
      // 4 arrows pointing outward — universal "upscale" / "expand" glyph
      upscale: '<path d="M3 9V3h6M21 9V3h-6M3 15v6h6M21 15v6h-6" stroke="currentColor" stroke-width="2" fill="none"/>',
      play: '<path d="M8 5v14l11-7z" fill="currentColor"/>',
      // Eraser glyph for watermark removal
      eraser: '<path d="M3 17l8-8 6 6-8 8H3v-6zM14 6l4-4 6 6-4 4-6-6z" stroke="currentColor" stroke-width="1.6" fill="none"/>',
      // Circular arrows — "regenerate"
      refresh: '<path d="M4 12a8 8 0 0 1 14-5.3M20 12a8 8 0 0 1-14 5.3" stroke="currentColor" stroke-width="2" fill="none"/><path d="M18 3v4h-4M6 21v-4h4" stroke="currentColor" stroke-width="2" fill="none"/>',
    };
    const wrap = document.createElement('span');
    wrap.innerHTML = `<svg viewBox="0 0 24 24" width="14" height="14">${icons[name] || ''}</svg>`;
    return el('button', { class: `btn btn-sm ${extraClass}`, onclick },
      wrap.firstChild,
      label,
    );
  }

  toolbar._refreshCounter = refreshCounter;
  // Auto-refresh Ultra-only button visibility when account tier updates via WS nzlxg probe.
  const _onAcctTierChange = () => {
    if (!toolbar.isConnected) {
      window.removeEventListener('flow_account_changed', _onAcctTierChange);
      return;
    }
    refreshCounter();
  };
  window.addEventListener('flow_account_changed', _onAcctTierChange);
  // attachCardCheckbox needs the card list (in DOM order) to resolve a
  // Shift+click range.
  toolbar._getCards = getCards;

  // Page calls this each render with tasksStore.getUpscaleBatch(). Shows
  // "Đang upscale 2/5" while a batch runs, or "Chờ upscale N ảnh" before the
  // first image starts; hidden otherwise.
  toolbar._setUpscaleProgress = (info) => {
    if (!(info && info.active && info.total > 0)) {
      upscaleProgressEl.style.display = 'none';
      return;
    }
    const res = (info.resolution || '').toUpperCase();
    upscaleProgressEl.style.display = '';
    upscaleProgressEl.textContent = info.running > 0
      ? `Đang upscale ${info.running}/${info.total}${res ? ' → ' + res : ''}`
      : `Chờ upscale ${info.total} ảnh${res ? ' → ' + res : ''}`;
  };

  return toolbar;
}

/**
 * Attach a checkbox to a card. The card element will toggle .selected.
 * Returns the card element (for chaining).
 *
 * @param {HTMLElement} card      - .scene-card element
 * @param {string} path           - server file path
 * @param {HTMLElement} toolbar   - toolbar from makeSelectionToolbar()
 */
export function attachCardCheckbox(card, path, toolbar) {
  if (!path) return card;
  card.dataset.path = path;
  // This card may be a fresh element replacing one the user had ticked (the
  // grid is rebuilt whenever another gen finishes) — restore the tick.
  const wasSelected = selectedPaths.has(path);
  if (wasSelected) card.classList.add('selected');
  const cb = el('input', {
    type: 'checkbox',
    class: 'card-checkbox',
    onclick: (e) => {
      e.stopPropagation();
      markCard(card, e.target.checked);
      if (toolbar && toolbar._refreshCounter) toolbar._refreshCounter();
    },
  });
  cb.checked = wasSelected;
  const thumb = card.querySelector('.scene-thumb');
  if (thumb) thumb.appendChild(cb);

  // Click the card BODY to tick it. Selection is ADDITIVE — clicking a second
  // card keeps the first, same as the checkboxes; clicking a ticked card unticks
  // it. Shift+click adds the whole range from the last card you clicked. The
  // preview area (.scene-thumb, which owns the lightbox click and the checkbox)
  // and every button/link/field are excluded so those keep their own behaviour.
  const isCardBody = (t) => !t.closest('.scene-thumb, button, a, input, select, textarea, label');

  // Shift+click would otherwise drag a text selection across the card (the
  // chips and prompt end up highlighted). It starts on mousedown, so blocking it
  // in the click handler is too late — kill it here, and only when Shift is
  // held, so plain text selection still works.
  card.addEventListener('mousedown', (e) => {
    if (e.shiftKey && isCardBody(e.target)) e.preventDefault();
  });

  card.addEventListener('click', (e) => {
    if (!isCardBody(e.target)) return;
    const cards = (toolbar && toolbar._getCards) ? toolbar._getCards() : [card];
    if (e.shiftKey && anchorPath && anchorPath !== path) {
      // Drop any stray highlight the browser managed to make anyway.
      const sel = window.getSelection && window.getSelection();
      if (sel) sel.removeAllRanges();
      const from = cards.findIndex(c => c.dataset.path === anchorPath);
      const to = cards.indexOf(card);
      if (from >= 0 && to >= 0) {
        for (let i = Math.min(from, to); i <= Math.max(from, to); i++) markCard(cards[i], true);
      }
    } else {
      markCard(card, !card.classList.contains('selected'));
      anchorPath = path;
    }
    if (toolbar && toolbar._refreshCounter) toolbar._refreshCounter();
  });
  // Callers append the card to the grid AFTER this returns, so the toolbar
  // can't count it yet — refresh once the current render pass is done.
  if (wasSelected && toolbar && toolbar._refreshCounter) {
    setTimeout(() => toolbar._refreshCounter(), 0);
  }
  return card;
}


/**
 * Build a "Gen lại N lỗi" button for the gallery card-header. Wraps
 * api.tasks.retry() with a confirmation, loading state, and clear toast
 * feedback. Returns the button element (or null when there's nothing to
 * retry).
 *
 * Shape:
 *   <button class="btn btn-sm btn-warning">🔄 Gen lại 3 lỗi</button>
 *
 * Why a separate helper instead of inlining in each page:
 *  - 3 generator pages (content, image, long_video) need identical
 *    behavior. Without this helper they'd diverge over time.
 *  - The retry flow has subtle ordering: call backend → reset store
 *    immediately so user sees instant spinners → WS events take over.
 *
 * @param {Object} opts
 * @param {() => {taskId:number, errorCount:number, status:string}} opts.getTaskState
 *        - Pulled fresh on each click so the button reflects current state
 *          (errors may have been resolved before the click).
 * @param {(taskId:number) => void} opts.onResetUI
 *        - Page-level hook called after backend confirms; usually wraps
 *          tasksStore.resetErrorItems(taskId).
 * @returns {HTMLElement}
 */
export function makeRetryFailedButton({ getTaskState, onResetUI, retryFn }) {
  // Optional retryFn override; defaults to the Flow tasks endpoint.
  const doRetryFailed = retryFn || ((taskId) => api.tasks.retryFailed(taskId));
  const labelSpan = el('span', null, 'Gen lại lỗi');
  const btn = el('button', {
    class: 'btn btn-sm btn-warm hidden',
    title: 'Gen lại các item bị lỗi của task hiện tại (giữ nguyên item đã hoàn thành)',
    onclick: async () => {
      const s = getTaskState();
      if (!s || !s.taskId || !s.errorCount) return;
      const orig = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = 'Đang gửi…';
      try {
        // retry-failed runs in a detached coroutine on the backend, so it
        // works even while the task is still generating other items.
        await doRetryFailed(s.taskId);
        // Reset local UI immediately. Subsequent WS events will drive the
        // per-item progress (pending → generating → done/error).
        if (onResetUI) onResetUI(s.taskId);
        toast(`Đang gen lại ${s.errorCount} item lỗi…`, 'success');
      } catch (e) {
        toast(`Retry lỗi: ${e.message}`, 'error');
      } finally {
        btn.disabled = false;
        btn.innerHTML = orig;
      }
    },
  },
    // Retry/refresh icon — circular arrow
    (() => {
      const wrap = document.createElement('span');
      wrap.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14">'
        + '<path d="M4 12a8 8 0 0 1 14-5.3M20 12a8 8 0 0 1-14 5.3" stroke="currentColor" stroke-width="2" fill="none"/>'
        + '<path d="M18 3v4h-4M6 21v-4h4" stroke="currentColor" stroke-width="2" fill="none"/>'
        + '</svg>';
      return wrap.firstChild;
    })(),
    labelSpan,
  );

  /** Page calls this from renderTaskGallery() with the latest state. */
  btn.refresh = (taskState) => {
    if (!taskState || !taskState.error || taskState.error <= 0) {
      btn.classList.add('hidden');
      return;
    }
    // Visible + enabled whenever there's ≥1 error — including WHILE the task
    // is still running. The backend regenerates failed items in a detached
    // coroutine, so there's no need to wait for the task to finish.
    btn.classList.remove('hidden');
    btn.disabled = false;
    btn.title = 'Gen lại các item bị lỗi (giữ nguyên item đã hoàn thành)';
    labelSpan.textContent = `Gen lại ${taskState.error} lỗi`;
  };

  return btn;
}

/**
 * Build a small per-card "Gen lại" button for an errored item. Optimistically
 * flips the item to 'generating' in the store, then calls the backend. WS
 * events then drive it to done/error. Works even while the parent task is
 * still generating other items.
 *
 * @param {number} taskId
 * @param {number} itemId   - DB item id (null until the first WS event claims
 *                            a slot; button is only rendered for error items,
 *                            which always have an id by then)
 * @returns {HTMLElement}
 */
/**
 * Pencil button for a finished card: opens the item's prompt in a modal so it
 * can be rewritten before regenerating.
 *
 * Saving is all it takes for the new text to be used — the retry endpoints
 * re-read the prompt from the DB right before generating, so "Lưu" and
 * "Lưu & Gen lại" are the same save followed (or not) by the normal regen.
 *
 * @param {Object} opts
 * @param {number} opts.taskId
 * @param {{id:number, prompt:string}} opts.item  - live store item
 * @param {(itemId:number) => Promise} [opts.retryFn] - defaults to the Flow
 *        retry-items endpoint.
 * @returns {HTMLElement}
 */
export function makePromptEditButton({ taskId, item, retryFn }) {
  const doRetry = retryFn || ((iid) => api.tasks.retryItems(taskId, [iid]));

  return el('button', {
    class: 'btn btn-sm btn-ghost btn-icon',
    title: 'Sửa prompt rồi gen lại',
    onclick: () => {
      const ta = el('textarea', {
        class: 'textarea', rows: 6,
        placeholder: 'Nhập prompt mới…',
      }, item.prompt || '');

      // Returns false (leaving the modal open) when the box is empty, so a
      // mistyped edit can't wipe the prompt.
      const save = async () => {
        const text = ta.value.trim();
        if (!text) { toast('Prompt không được để trống', 'warning'); return false; }
        if (text === (item.prompt || '').trim()) return true;   // nothing changed
        await api.tasks.updateItemPrompt(item.id, text);
        tasksStore.updateItemPrompt(taskId, item.id, text);
        return true;
      };

      modal({
        title: 'Sửa prompt',
        body: el('div', null,
          el('div', { class: 'field-help', style: { marginBottom: '8px' } },
            'Prompt mới được dùng cho lần gen lại tiếp theo của thẻ này.'),
          ta,
        ),
        actions: [
          { label: 'Hủy', class: 'btn-ghost' },
          { label: 'Lưu', class: 'btn-ghost', onclick: async (c) => {
            try {
              if (await save()) { toast('Đã lưu prompt', 'success'); c(); }
            } catch (e) { toast(`Lưu prompt lỗi: ${e.message}`, 'error'); }
          } },
          { label: 'Lưu & Gen lại', class: 'btn-primary', onclick: async (c) => {
            try {
              if (!await save()) return;
              await doRetry(item.id);
              tasksStore.retryItemUI(taskId, item.id, 'pending');
              toast('Đang gen lại với prompt mới…', 'success');
              c();
            } catch (e) { toast(`Gen lại lỗi: ${e.message}`, 'error'); }
          } },
        ],
      });
      // Prompts need more room than the modal's 520px default.
      const box = document.querySelector('#modal-root .modal');
      if (box) box.style.maxWidth = '640px';
      ta.focus();
    },
  }, pencilIcon());
}

/** Pencil glyph, inline so this file stays self-contained like its siblings. */
function pencilIcon(size = 14) {
  const wrap = document.createElement('span');
  wrap.innerHTML = `<svg viewBox="0 0 24 24" width="${size}" height="${size}" `
    + 'style="vertical-align:-2px">'
    + '<path d="M4 20h4l10-10-4-4L4 16v4z" stroke="currentColor" stroke-width="1.8" '
    + 'fill="none" stroke-linejoin="round"/>'
    + '<path d="M14 6l4 4" stroke="currentColor" stroke-width="1.8"/></svg>';
  return wrap.firstChild;
}


export function makeItemRetryButton(taskId, itemId, retryFn) {
  // Optional retryFn override; defaults to the Flow tasks endpoint.
  const doRetryItem = retryFn || ((iid) => api.tasks.retryItem(iid));
  const btn = el('button', {
    class: 'btn btn-sm btn-warm',
    title: 'Gen lại riêng prompt này',
    onclick: async () => {
      if (itemId == null) return;
      const orig = btn.innerHTML;
      btn.disabled = true;
      try {
        // API first (returns immediately — backend runs gen in background).
        // Only then flip the UI, so a failed call leaves the card as 'error'
        // instead of stuck on a spinner.
        await doRetryItem(itemId);
        tasksStore.retryItemUI(taskId, itemId);
      } catch (e) {
        toast(`Gen lại lỗi: ${e.message}`, 'error');
        btn.disabled = false;
        btn.innerHTML = orig;
      }
    },
  },
    (() => {
      const wrap = document.createElement('span');
      wrap.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" style="vertical-align:-2px">'
        + '<path d="M4 12a8 8 0 0 1 14-5.3M20 12a8 8 0 0 1-14 5.3" stroke="currentColor" stroke-width="2" fill="none"/>'
        + '<path d="M18 3v4h-4M6 21v-4h4" stroke="currentColor" stroke-width="2" fill="none"/>'
        + '</svg>';
      return wrap.firstChild;
    })(),
    el('span', { style: { marginLeft: '4px' } }, 'Gen lại'),
  );
  return btn;
}


/**
 * Ask which watermark to erase. Each logo ships its own mask, so picking the
 * wrong one silently leaves the watermark in place — hence a required choice
 * rather than a silent default. There is no auto-detect option: template
 * matching scored the Gemini logo the same on videos with and without it.
 *
 * @param {number} count - how many videos are queued, for the prompt text
 * @returns {Promise<'veo_mini'|'gemini'|null>} null = cancelled
 */
export function pickWatermarkKind(count = 1) {
  return new Promise(resolve => {
    let picked = null;
    let close = () => {};

    // Descriptions are the point of this dialog: picking the wrong logo means
    // the watermark survives, so tell the user how to recognise each one
    // (position + appearance) instead of just naming them.
    const OPTIONS = [
      { kind: 'veo_mini', label: 'Veo 3 Mini',
        desc: 'Chữ “Veo” nhỏ, nằm sát góc dưới bên phải.',
        svg: '<path d="M4 7h16M9 7v10M4 17h10" stroke="currentColor" stroke-width="1.8" '
           + 'fill="none" stroke-linecap="round"/>' },
      { kind: 'gemini', label: 'Gemini',
        desc: 'Ngôi sao lấp lánh, góc dưới phải nhưng to và cao hơn logo Veo.',
        svg: '<path d="M12 3c.6 4.5 2.9 6.8 7.4 7.4-4.5.6-6.8 2.9-7.4 7.4-.6-4.5-2.9-6.8-7.4-7.4'
           + 'C9.1 9.8 11.4 7.5 12 3z" stroke="currentColor" stroke-width="1.6" fill="none" '
           + 'stroke-linejoin="round"/>' },
    ];

    const glyph = (inner) => {
      const s = document.createElement('span');
      s.innerHTML = `<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">${inner}</svg>`;
      return s.firstChild;
    };
    const chevron = () => glyph(
      '<path d="M9 5l7 7-7 7" stroke="currentColor" stroke-width="2" fill="none" '
      + 'stroke-linecap="round" stroke-linejoin="round"/>');

    const rows = el('div', { class: 'choice-list' },
      ...OPTIONS.map(o => el('button', {
        class: 'choice-row', type: 'button',
        'aria-label': `Xóa logo ${o.label}. ${o.desc}`,
        onclick: () => { picked = o.kind; close(); },
      },
        el('span', { class: 'choice-row-icon' }, glyph(o.svg)),
        el('span', { class: 'choice-row-text' },
          el('div', { class: 'choice-row-label' }, o.label),
          el('div', { class: 'choice-row-desc' }, o.desc),
        ),
        el('span', { class: 'choice-row-chev' }, chevron()),
      )),
    );

    close = modal({
      title: 'Xóa logo nào?',
      body: el('div', null,
        el('p', { style: { marginBottom: '14px' } },
          count > 1
            ? `Áp cho ${count} video đã chọn. Chọn sai logo thì watermark sẽ không được xóa.`
            : 'Chọn sai logo thì watermark sẽ không được xóa.'),
        rows,
      ),
      actions: [
        { label: 'Hủy', class: 'btn-ghost', onclick: (c) => c() },
      ],
    }).close;
    // modal() closes on backdrop click without touching our actions, so resolve
    // from the DOM going away rather than from the buttons.
    const root = document.querySelector('#modal-root');
    const obs = new MutationObserver(() => {
      if (!root.querySelector('.modal')) { obs.disconnect(); resolve(picked); }
    });
    obs.observe(root, { childList: true, subtree: true });
  });
}
