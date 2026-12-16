// Image generation page (Imagen / Nano Banana via Google Labs)
// State is persisted in tasksStore so the gallery survives page navigation.
import { el, clear, toast, setLoading, icon, makeThumbnail, ensureFlowAccountOrWarn, openMediaViewer, openCompareViewer } from '../ui.js';
import { api } from '../api.js';
import { tasksStore } from '../tasks_store.js';
import { makeSelectionToolbar, attachCardCheckbox, makeRetryFailedButton, makePromptEditButton, makeItemRetryButton } from '../gallery_actions.js';
import { openImageEditorModal, pickAndOpenLocalImageEditor } from '../image_editor_modal.js';
import { renderRefRoleStrip, refCapForModel, countMergedRefs, toApiRefItems } from '../ref_roles_ui.js';

// ── Per-form state that survives navigation (singleton, module-level) ──
const form = {
  prompts: [''],
  promptRefs: [[]],       // per-prompt refs: Array<Array<{ path, url, name, role }>>
  model: 'nano_banana_3',
  imageResolution: '2k',
  aspect: '1:1',
  countPerPrompt: 1,
  concurrent: 1,
  taskName: '',
  globalRefs: [],         // global refs: Array<{ path, url, name, role }>
};

// Last task the user was actually viewing on this page (survives SPA
// navigation since it's module-level). On re-mount we restore THIS task
// instead of jumping to the newest one — prevents the view auto-switching to
// a different task (e.g. one being upscaled/regenerated) when you leave and
// come back. Only explicit actions (new task / eye-icon) change it.
let _lastViewedTaskId = null;

function defaultTaskName() {
  const d = new Date();
  const ts = `${d.getHours().toString().padStart(2, '0')}h${d.getMinutes().toString().padStart(2, '0')}m${d.getSeconds().toString().padStart(2, '0')}`;
  return `image_${ts}`;
}

function applySavedDefaults() {
  if (form._initialized) return;
  form._initialized = true;
  const s = window.__app?.store?.settings || {};
  // Image page only uses aspect from settings (its model dropdown is independent
  // of video quality presets)
  if (s.default_aspect) form.aspect = s.default_aspect;
}

// Open the before/after comparison for a Flow-upscaled item (original gen vs
// the 2K/4K result), with a download button inside the viewer.
function openFlowUpscaleCompare(it) {
  if (!it.upscale_url || !it.output_url) return;
  const res = (it.upscale_resolution || '').toUpperCase();
  openCompareViewer({
    beforeUrl: it.output_url,
    afterUrl: it.upscale_url,
    beforeLabel: 'Gốc',
    afterLabel: res || 'Upscale',
    downloadUrl: it.upscale_url,
    title: `${res ? res + ' · ' : ''}${it.prompt || ''}`.trim(),
  });
}

// Build the upscale-state pill overlaid on a card's thumbnail. Returns an
// element for the current `upscale_status` (queued | running | done | error).
// Done opens a before/after comparison viewer; the rest are plain pills.
function _upscaleBadge(it) {
  const res = (it.upscale_resolution || '').toUpperCase();
  switch (it.upscale_status) {
    case 'queued':
      return el('div', { class: 'upscale-badge is-queued', title: 'Đang chờ tới lượt upscale' },
        `⏳ Chờ ${res}`);
    case 'running':
      return el('div', { class: 'upscale-badge is-running' },
        el('span', { class: 'upscale-badge-spin' }),
        `Đang upscale ${res}…`);
    case 'done':
      return el('a', {
        class: 'upscale-badge is-done',
        href: '#',
        title: `Ảnh ${res} — click để so sánh trước/sau`,
        onclick: (e) => { e.preventDefault(); e.stopPropagation(); openFlowUpscaleCompare(it); },
      }, `✓ ${res}`);
    case 'error':
      return el('div', { class: 'upscale-badge is-error', title: it.upscale_error || 'Lỗi upscale' },
        `⚠ Lỗi ${res}`);
    default:
      return el('span');
  }
}

// Send selected generated images to the Tạo Video tab as I2V (each image =
// a video's first frame, its gen prompt becomes the video prompt). Prefers
// the upscaled file when a 2K/4K upscale finished.
function sendImagesToI2V(taskState, idList) {
  const byId = new Map(taskState.items.map(it => [it.id, it]));
  const chosen = idList.map(id => byId.get(id)).filter(it => it && it.status === 'done' && it.output_path);
  const scenes = chosen.map(it => {
    const up = it.upscale_status === 'done' && it.upscale_path;
    return {
      prompt: it.prompt || '',
      path: up ? it.upscale_path : it.output_path,
      url: up ? it.upscale_url : it.output_url,
      name: 'image',
    };
  });
  if (!scenes.length) return toast('Chọn ảnh đã xong để gửi', 'warning');
  const upN = chosen.filter(it => it.upscale_status === 'done' && it.upscale_path).length;
  sessionStorage.setItem('inject_i2v', JSON.stringify(scenes));
  window.__app.navigate('content');
  toast(`Đã gửi ${scenes.length} ảnh sang Tạo Video (I2V)${upN ? ` (${upN} ảnh đã upscale)` : ''}`, 'success');
}

export function renderImage(root) {
  applySavedDefaults();

  root.appendChild(el('div', { class: 'page-hero' },
    el('div', { class: 'hero-icon' }, icon('image', 22)),
    el('div', { class: 'hero-text' },
      el('h2', null, 'Tạo Ảnh AI'),
      el('p', null, 'Sinh ảnh bằng Nano Banana / Imagen qua Google Labs, hàng loạt + reference'),
    ),
    el('button', {
      type: 'button',
      class: 'btn btn-sm btn-primary',
      style: { marginLeft: 'auto', flexShrink: '0' },
      title: 'Tải ảnh bất kỳ từ máy tính lên để tách nền, đổi màu vật thể, sửa bằng prompt AI hoặc nâng cấp 8K',
      onclick: async () => {
        if (!(await ensureFlowAccountOrWarn())) return;
        pickAndOpenLocalImageEditor({
          flowAccountEmail: (window.currentFlowAccount && window.currentFlowAccount.email) || null,
        });
      },
    }, icon('wand', 15), 'Chỉnh sửa ảnh từ máy (AI)'),
  ));

  const layout = el('div', { class: 'gen-layout' });
  root.appendChild(layout);

  // ── LEFT: config ──────────────────────────────────────
  const left = el('div', { class: 'gen-config' },
    el('div', { class: 'card' },
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Tên task'),
        el('input', { class: 'input', id: 'img-taskname',
          placeholder: 'vd: chan_dung_studio' }),
        el('div', { class: 'field-help' },
          'File sẽ lưu tại outputs/image/<ngày>/<tên_task>/'),
      ),
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Model'),
        el('select', { class: 'select', id: 'img-model' },
          el('option', { value: 'nano_banana_3' }, 'Nano Banana 3 (mới)'),
          el('option', { value: 'nano_banana_2' }, 'Nano Banana 2.1'),
          el('option', { value: 'nano_banana_lite' }, 'Nano Banana 2 Lite (nhanh)'),
          el('option', { value: 'nano_banana_pro' }, 'Nano Banana Pro (cũ)'),
        ),
      ),
      el('div', { class: 'field-group', id: 'img-res-group' },
        el('label', { class: 'field-label' }, 'Độ phân giải'),
        el('select', { class: 'select', id: 'img-resolution' },
          el('option', { value: '1k' }, '1K'),
          el('option', { value: '2k' }, '2K'),
          el('option', { value: '4k' }, '4K'),
          el('option', { value: '8k' }, '8K'),
        ),
      ),
      el('div', { class: 'form-row' },
        el('div', { class: 'field-group' },
          el('label', { class: 'field-label' }, 'Tỉ lệ'),
          el('select', { class: 'select', id: 'img-aspect' },
            el('option', { value: '1:1' }, '1:1 (vuông)'),
            el('option', { value: '16:9' }, '16:9 (ngang)'),
            el('option', { value: '9:16' }, '9:16 (dọc)'),
            el('option', { value: '4:3' }, '4:3'),
            el('option', { value: '3:4' }, '3:4'),
          ),
        ),
        el('div', { class: 'field-group' },
          el('label', { class: 'field-label' }, 'Số ảnh / prompt'),
          el('input', { type: 'number', class: 'input', id: 'img-count', value: form.countPerPrompt, min: 1, max: 8 }),
        ),
      ),
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Số luồng song song'),
        el('input', { type: 'number', class: 'input', id: 'img-concurrent', value: form.concurrent, min: 1, max: 8 }),
        el('div', { class: 'field-help' },
          'Số ảnh tạo đồng thời. 2-3 là tốt nhất, cao hơn dễ bị reCAPTCHA 403.'),
      ),
      el('div', { class: 'field-group' },
        el('label', {
          class: 'field-label',
          style: { display: 'flex', alignItems: 'center', gap: '10px', cursor: 'pointer' },
        },
          el('label', { class: 'toggle' },
            el('input', { type: 'checkbox', id: 'img-wm-remove' }),
            el('span', { class: 'toggle-track' }),
          ),
          el('span', null, 'Tự xóa watermark Gemini trên ảnh'),
        ),
        el('div', { class: 'field-help' },
          'Xóa logo ✦ Gemini ở góc ảnh ngay khi tạo xong (Nano Banana). Mặc định bật.'),
      ),
      el('div', { class: 'field-group' },
        el('div', {
          style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '6px' },
        },
          el('label', { class: 'field-label', id: 'img-ref-label', style: { margin: 0 } }, 'Ảnh tham chiếu chung (0/14)'),
          el('button', {
            type: 'button',
            class: 'btn btn-sm btn-ghost hidden',
            id: 'img-ref-clear-all',
            style: { color: 'var(--red)', padding: '2px 6px' },
          }, icon('trash', 12), 'Xóa tất cả'),
        ),
        el('div', { id: 'img-global-refs-strip' }),
        el('div', { class: 'field-help', id: 'img-ref-help', style: { marginTop: '6px' } },
          'Áp dụng chung cho mọi prompt (tự gộp thêm ảnh riêng ở từng dòng). Bấm thanh màu dưới ảnh để gán vai trò.'),
        el('div', { class: 'fc-role-legend' },
          el('span', { class: 'fc-role-pill role-subject' }, 'Subject'),
          el('span', null, 'Chủ thể'),
          el('span', { class: 'fc-role-pill role-scene' }, 'Scene'),
          el('span', null, 'Bối cảnh'),
          el('span', { class: 'fc-role-pill role-style' }, 'Style'),
          el('span', null, 'Phong cách'),
        ),
      ),
      el('div', { style: { display: 'flex', gap: '8px', marginTop: '20px' } },
        el('button', { class: 'btn btn-primary', style: { flex: 1 }, id: 'img-start' },
          icon('sparkles'), el('span', null, 'Tạo ảnh'),
        ),
        el('button', { class: 'btn btn-danger hidden', id: 'img-cancel' },
          icon('stop'), el('span', null, 'Hủy'),
        ),
      ),
    ),
  );
  layout.appendChild(left);

  // Restore form select values
  const modelSel = left.querySelector('#img-model');
  const resGroup = left.querySelector('#img-res-group');
  const resSel = left.querySelector('#img-resolution');
  const refHelp = left.querySelector('#img-ref-help');
  modelSel.value = form.model;
  resSel.value = ['1k', '2k', '4k', '8k'].includes(form.imageResolution) ? form.imageResolution : '2k';
  const syncModelUI = () => {
    form.model = modelSel.value;
    const cap = refCapForModel(form.model);
    if (refHelp) {
      refHelp.textContent = `Áp dụng chung cho mọi prompt (tự gộp ảnh riêng ở từng dòng, tối đa ${cap} ảnh). Bấm thanh màu dưới ảnh để gán Subject / Scene / Style.`;
    }
    if (typeof refreshGlobalRefs === 'function') refreshGlobalRefs();
    if (typeof refreshList === 'function') refreshList();
  };
  modelSel.addEventListener('change', syncModelUI);
  resSel.addEventListener('change', () => { form.imageResolution = resSel.value; });
  left.querySelector('#img-aspect').value = form.aspect;
  left.querySelector('#img-concurrent').value = form.concurrent;
  const nameInput = left.querySelector('#img-taskname');
  nameInput.value = form.taskName || defaultTaskName();
  nameInput.addEventListener('input', (e) => { form.taskName = e.target.value; });

  // Watermark-removal toggle (default ON): reflect the saved value + persist on
  // change. Lives here (Tạo ảnh tab), not in Settings, per product decision.
  const wmCb = root.querySelector('#img-wm-remove');
  if (wmCb) {
    api.settings.get().then(r => {
      const v = r?.settings?.auto_remove_image_watermark;
      wmCb.checked = (v === undefined ? true : !!v);
    }).catch(() => { wmCb.checked = true; });
    wmCb.addEventListener('change', async () => {
      try {
        await api.settings.update({ auto_remove_image_watermark: wmCb.checked });
        toast(wmCb.checked ? 'Đã bật tự xóa watermark Gemini' : 'Đã tắt tự xóa watermark Gemini', 'success');
      } catch (err) { toast(err.message || 'Lỗi lưu cài đặt', 'error'); }
    });
  }

  // ── RIGHT: prompts + gallery ──────────────────────────
  const right = el('div', { class: 'gen-results' });
  layout.appendChild(right);

  const promptsCard = el('div', { class: 'card', style: { marginBottom: '16px' } },
    el('div', { class: 'card-header' },
      el('div', null,
        el('h3', { class: 'card-title' }, 'Prompts'),
        el('div', { class: 'card-subtitle', id: 'img-count-label' }, '1 prompt'),
      ),
      el('div', { style: { display: 'flex', gap: '8px' } },
        el('button', { class: 'btn btn-sm btn-ghost', id: 'img-import' },
          icon('upload', 14), 'Import .txt',
        ),
        el('button', { class: 'btn btn-sm btn-danger', id: 'img-clear-prompts' },
          icon('trash', 14), 'Xóa tất cả',
        ),
        el('button', { class: 'btn btn-sm btn-primary', id: 'img-add' },
          icon('plus', 14), 'Thêm prompt',
        ),
      ),
    ),
    // Bulk paste — split by blank lines into separate prompts
    el('div', { style: {
      background: 'var(--bg-2)',
      border: '1px solid var(--border)',
      borderRadius: 'var(--r-md)',
      padding: '12px',
      marginBottom: '12px',
    } },
      el('label', { class: 'field-label' },
        '⚡ Bulk prompt — paste nhanh nhiều prompts'),
      el('textarea', { class: 'textarea', id: 'img-bulk-prompt', rows: 4,
        placeholder: '• 1 đoạn → ghi đè danh sách bằng 1 prompt\n• Nhiều đoạn cách nhau bằng dòng trắng → mỗi đoạn = 1 prompt riêng\n\nVí dụ:\n\nchân dung phụ nữ, ánh sáng vàng\n\ntoàn cảnh núi, sương mù\n\ncận cảnh hoa hồng đỏ' }),
      el('div', { style: { display: 'flex', gap: '8px', marginTop: '8px', alignItems: 'center' } },
        el('button', { class: 'btn btn-sm btn-primary', id: 'img-bulk-apply' },
          icon('check', 14), 'Áp dụng'),
        el('div', { class: 'field-help', id: 'img-bulk-help', style: { margin: 0 } },
          'Nhập 1 hoặc nhiều prompts'),
      ),
    ),
    el('div', { class: 'prompt-list', id: 'img-list' }),
  );
  right.appendChild(promptsCard);

  // Helpers for bulk-paste
  function splitBulkPrompts(text) {
    return (text || '')
      .split(/\n\s*\n+/)
      .map(s => s.trim())
      .filter(Boolean);
  }
  function refreshImgBulkHelp() {
    const help = root.querySelector('#img-bulk-help');
    const ta = root.querySelector('#img-bulk-prompt');
    if (!help || !ta) return;
    const blocks = splitBulkPrompts(ta.value);
    if (blocks.length >= 2) {
      help.textContent = `→ phát hiện ${blocks.length} đoạn — sẽ thay thế danh sách bằng ${blocks.length} prompts`;
      help.style.color = 'var(--brand)';
    } else if (blocks.length === 1) {
      help.textContent = '→ ghi đè danh sách bằng 1 prompt này';
      help.style.color = 'var(--text-muted)';
    } else {
      help.textContent = 'Nhập 1 hoặc nhiều prompts';
      help.style.color = 'var(--text-muted)';
    }
  }

  const resultsCard = el('div', { class: 'card' },
    el('div', { class: 'card-header' },
      el('div', null,
        el('h3', { class: 'card-title', id: 'img-results-title' }, 'Ảnh kết quả'),
        el('div', { class: 'card-subtitle', id: 'img-status' }, 'Chưa có job'),
      ),
      el('div', { id: 'img-header-actions', style: { display: 'flex', gap: '8px' } },
        el('button', {
          class: 'btn btn-sm btn-danger hidden',
          id: 'img-clear-all',
          title: 'Xóa toàn bộ danh sách (huỷ tác vụ đang chạy, file vẫn còn trên ổ đĩa)',
          onclick: clearCurrentTask,
        }, icon('trash', 14), 'Xóa danh sách'),
      ),
    ),
    el('div', { id: 'img-results' },
      el('div', { class: 'empty' },
        el('div', { class: 'empty-icon' }, icon('image', 28)),
        el('div', null, 'Sinh ảnh để xem ở đây'),
      ),
    ),
  );
  right.appendChild(resultsCard);

  // Run upscale on selected items. Backend processes sequentially and
  // streams WS events (`upscale_started` / `_completed` / `_error`) which
  // tasks_store translates into per-item `upscale_status` flags — the
  // gallery chips re-render automatically via the normal notify path.
  // Upscale now runs as a QUEUED TASK (pausable/cancellable in "Quản lý task").
  // The call returns immediately with a task_id; per-card badges + the toolbar
  // "Đang upscale N/M" update live via WS as the task runs.
  async function runBatchUpscale(itemIds, resolution) {
    const RES = resolution.toUpperCase();
    await api.image.upscaleBatch(itemIds, resolution);
    toast(
      `Đã thêm ${itemIds.length} ảnh vào hàng đợi upscale → ${RES}. `
      + `Vào "Quản lý task" để Tạm dừng / Tiếp tục / Hủy.`,
      'success',
    );
  }

  async function clearCurrentTask() {
    const tid = currentTaskId();
    if (!tid) return;
    // Block while a 2K/4K upscale batch is running — clearing now would cancel
    // the task and tear down the gallery the upscale is still writing into.
    if (tasksStore.getUpscaleBatch().active) {
      toast('Đang upscale 2K/4K — không thể xóa danh sách. Đợi upscale xong đã.', 'warning');
      return;
    }
    // Best-effort cancel if still running
    try {
      const t = tasksStore.get(tid);
      if (t && t.status === 'running') {
        await api.image.cancel(tid).catch(() => {});
      }
    } catch (e) { /* ignore */ }
    tasksStore.remove(tid);
    _currentTaskId = null;
    renderTaskGallery(null);
    toast('Đã xóa danh sách (file vẫn còn trên ổ đĩa)', 'info');
  }

  // ── Global + per-prompt reference helpers ─────────────
  const getRefMax = () => refCapForModel(form.model);

  function ensurePromptRefsAligned() {
    if (!Array.isArray(form.promptRefs)) form.promptRefs = [];
    while (form.promptRefs.length < form.prompts.length) form.promptRefs.push([]);
    if (form.promptRefs.length > form.prompts.length) form.promptRefs.length = form.prompts.length;
    for (let i = 0; i < form.promptRefs.length; i++) {
      if (!Array.isArray(form.promptRefs[i])) form.promptRefs[i] = [];
    }
  }

  function refreshGlobalRefs() {
    const stripHost = root.querySelector('#img-global-refs-strip');
    const lbl = root.querySelector('#img-ref-label');
    const clrBtn = root.querySelector('#img-ref-clear-all');
    if (!stripHost) return;
    const cap = getRefMax();
    if (lbl) lbl.textContent = `Ảnh tham chiếu chung (${form.globalRefs.length}/${cap})`;
    if (clrBtn) clrBtn.classList.toggle('hidden', form.globalRefs.length === 0);
    clear(stripHost);
    stripHost.appendChild(renderRefRoleStrip({
      refs: form.globalRefs,
      maxCount: cap,
      emptyLabel: 'Thêm',
      ctaLabel: 'Thêm vào Ảnh tham chiếu chung',
      onChange: () => {
        refreshGlobalRefs();
        refreshList();
      },
    }));
  }

  const clearGlobalRefBtn = root.querySelector('#img-ref-clear-all');
  if (clearGlobalRefBtn) {
    clearGlobalRefBtn.addEventListener('click', async () => {
      const count = form.globalRefs.length;
      if (!count) return;
      const { confirm } = await import('../ui.js');
      if (!await confirm(
        `Xóa tất cả ${count} ảnh tham chiếu chung?\n\nPrompts và ảnh riêng từng dòng vẫn giữ nguyên.`,
        'Xác nhận xóa ảnh',
      )) return;
      form.globalRefs = [];
      refreshGlobalRefs();
      refreshList();
      toast(`Đã xóa ${count} ảnh tham chiếu chung`, 'info');
    });
  }

  // ── Prompts list rendering ────────────────────────────
  const list = root.querySelector('#img-list');
  const countLabel = root.querySelector('#img-count-label');
  function refreshList() {
    ensurePromptRefsAligned();
    const _scroller = list.closest('.gen-config, .gen-results');
    const _scrollTop = _scroller ? _scroller.scrollTop : 0;
    clear(list);
    const cap = getRefMax();
    form.prompts.forEach((p, i) => {
      const rowRefs = form.promptRefs[i];
      const mergedTotal = countMergedRefs(form.globalRefs, rowRefs, cap);

      const topRow = el('div', { style: { display: 'flex', alignItems: 'flex-start', gap: '10px', width: '100%' } },
        el('div', { class: 'row-number' }, String(i + 1)),
        el('textarea', {
          class: 'textarea',
          rows: 2,
          placeholder: 'Mô tả ảnh muốn tạo... (English works best)',
          oninput: (e) => { form.prompts[i] = e.target.value; },
          style: { flex: 1, minHeight: '44px' },
        }, p),
        el('div', { class: 'row-actions' },
          form.prompts.length > 1
            ? el('button', { class: 'btn btn-icon btn-ghost', title: 'Xóa', onclick: () => {
                form.prompts.splice(i, 1);
                form.promptRefs.splice(i, 1);
                refreshList();
              } }, icon('trash', 14))
            : null,
        ),
      );
      topRow.querySelector('textarea').value = p;

      const refsBlock = el('div', { class: 'fc-row-refs-wrap', style: { width: '100%' } },
        el('div', { class: 'fc-row-refs-meta' },
          el('span', null, `Ảnh tham chiếu riêng dòng #${i + 1} (Subject / Scene / Style)`),
          el('span', { class: 'fc-row-refs-total' },
            mergedTotal > 0
              ? `Tổng gửi AI: ${mergedTotal}/${cap} ảnh (${form.globalRefs.length} chung + ${rowRefs.length} riêng)`
              : `Chưa gắn ảnh (0/${cap})`),
        ),
        renderRefRoleStrip({
          refs: rowRefs,
          maxCount: cap,
          compact: true,
          emptyLabel: 'Ảnh',
          ctaLabel: `Thêm vào Prompt #${i + 1}`,
          onChange: () => refreshList(),
        }),
      );

      const row = el('div', {
        class: 'prompt-row',
        style: { flexDirection: 'column', gap: '4px' },
      }, topRow, refsBlock);
      list.appendChild(row);
    });
    const rowsWithRefs = form.promptRefs.filter(arr => arr && arr.length > 0).length;
    const baseTxt = `${form.prompts.length} prompt${form.prompts.length > 1 ? 's' : ''}`;
    countLabel.textContent = rowsWithRefs > 0 ? `${baseTxt} · ${rowsWithRefs} dòng có ảnh riêng` : baseTxt;
    if (_scroller) _scroller.scrollTop = _scrollTop;
  }
  syncModelUI();

  root.querySelector('#img-add').addEventListener('click', () => {
    form.prompts.push('');
    form.promptRefs.push([]);
    refreshList();
  });
  root.querySelector('#img-import').addEventListener('click', () => {
    const fi = document.createElement('input');
    fi.type = 'file'; fi.accept = '.txt';
    fi.onchange = async () => {
      if (!fi.files[0]) return;
      const text = await fi.files[0].text();
      const lines = text.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
      if (lines.length === 0) return toast('File rỗng', 'warning');
      form.prompts = lines;
      form.promptRefs = lines.map(() => []);
      refreshList();
      toast(`Đã import ${lines.length} prompts`, 'success');
    };
    fi.click();
  });

  // Bulk-paste: smart split by blank lines, replace prompts list
  root.querySelector('#img-bulk-prompt').addEventListener('input', refreshImgBulkHelp);
  root.querySelector('#img-bulk-apply').addEventListener('click', () => {
    const blocks = splitBulkPrompts(root.querySelector('#img-bulk-prompt').value);
    if (blocks.length === 0) return toast('Nhập prompt trước', 'warning');
    form.prompts = blocks.slice();
    ensurePromptRefsAligned();
    refreshList();
    toast(`Đã thay thế danh sách bằng ${blocks.length} prompt${blocks.length > 1 ? 's' : ''}`, 'success');
  });

  // Clear all prompts (keep global reference images)
  root.querySelector('#img-clear-prompts').addEventListener('click', async () => {
    const { confirm } = await import('../ui.js');
    if (!await confirm('Xóa tất cả prompts hiện có?', 'Xác nhận')) return;
    form.prompts = [''];
    form.promptRefs = [[]];
    refreshList();
    toast('Đã xóa toàn bộ prompts (ảnh tham chiếu chung vẫn còn)', 'info');
  });

  // Initial help text
  refreshImgBulkHelp();

  // ── Start / cancel ────────────────────────────────────
  const startBtn = root.querySelector('#img-start');
  const cancelBtn = root.querySelector('#img-cancel');

  startBtn.addEventListener('click', async () => {
    ensurePromptRefsAligned();
    const validRows = form.prompts
      .map((p, i) => ({ prompt: (p || '').trim(), refs: form.promptRefs[i] || [] }))
      .filter(x => x.prompt);
    if (validRows.length === 0) return toast('Cần ít nhất 1 prompt', 'warning');
    if (!(await ensureFlowAccountOrWarn())) return;
    form.model = root.querySelector('#img-model').value;
    form.imageResolution = root.querySelector('#img-resolution')?.value || '2k';
    form.aspect = root.querySelector('#img-aspect').value;
    form.countPerPrompt = parseInt(root.querySelector('#img-count').value || '1', 10);
    form.concurrent = parseInt(root.querySelector('#img-concurrent').value || '1', 10);

    const prompts = validRows.map(x => x.prompt);
    // Expand prompts × count_per_prompt (matches backend)
    const expanded = [];
    for (const p of prompts) {
      for (let k = 0; k < form.countPerPrompt; k++) expanded.push(p);
    }

    const globalRefItems = toApiRefItems(form.globalRefs);
    const perPromptRefItems = validRows.map(x => toApiRefItems(x.refs));
    const hasPerPromptRefs = perPromptRefItems.some(arr => arr.length > 0);

    let taskName = (form.taskName || '').trim();
    if (!taskName) { taskName = defaultTaskName(); nameInput.value = taskName; }
    setLoading(startBtn, true);
    try {
      const targetFlowEmail = window.currentFlowAccount?.email || null;
      const res = await api.image.start({
        prompts,
        model: form.model,
        aspect_ratio: form.aspect,
        image_resolution: form.imageResolution || '2k',
        count_per_prompt: form.countPerPrompt,
        concurrent: form.concurrent,
        reference_image_paths: globalRefItems.length ? globalRefItems.map(r => r.path) : null,
        reference_items: globalRefItems.length ? globalRefItems : null,
        per_prompt_reference_items: hasPerPromptRefs ? perPromptRefItems : null,
        task_name: taskName,
        flow_account_email: targetFlowEmail,
      });
      // Register the task in the global store so it survives navigation
      tasksStore.register(res.task_id, 'image', {
        items: expanded,
        itemIds: res.item_ids || null,
        aspect: form.aspect,
        model: form.model,
        name: taskName,
        flow_account_email: res.flow_account_email || targetFlowEmail,
      });
      attachToTask(res.task_id);
      toast(`Task #${res.task_id} (${res.items} ảnh)`, 'success');
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      setLoading(startBtn, false);
    }
  });

  cancelBtn.addEventListener('click', async () => {
    const t = currentTaskId();
    if (!t) return;
    try {
      await api.image.cancel(t);
      toast('Đã hủy', 'info');
    } catch (e) { toast(e.message, 'error'); }
  });

  // ── Gallery rendering (driven by tasksStore) ──────────
  function aspectThumbClass(aspect) {
    if (aspect === '9:16' || aspect === '3:4') return 'thumb-portrait';
    if (aspect === '1:1') return 'thumb-square';
    return '';
  }

  function renderTaskGallery(taskState) {
    // Skip if our DOM has been replaced by navigation — the WS callback may
    // fire after the user has navigated to another page.
    if (!root.isConnected) return;
    const wrap = root.querySelector('#img-results');
    if (!wrap) return;
    clear(wrap);

    // Show WHICH task these cards belong to (task name) so the user always
    // knows the current task — and notices if it ever changes.
    const titleEl = root.querySelector('#img-results-title');
    if (titleEl) {
      const acctTag = taskState?.flow_account_email ? ` [${taskState.flow_account_email.split('@')[0]}]` : '';
      titleEl.textContent = taskState
        ? `Ảnh kết quả — ${taskState.name || ('Task #' + taskState.id)}${acctTag}`
        : 'Ảnh kết quả';
    }

    const clearBtn = root.querySelector('#img-clear-all');
    if (clearBtn) {
      clearBtn.classList.toggle('hidden', !taskState);
      // Disable while an upscale batch runs — re-enabled when it finishes
      // (upscale_batch_done re-renders the gallery).
      const upscaling = tasksStore.getUpscaleBatch().active;
      clearBtn.disabled = upscaling;
      clearBtn.title = upscaling
        ? 'Đang upscale 2K/4K — không thể xóa danh sách. Đợi upscale xong.'
        : 'Xóa toàn bộ danh sách (huỷ tác vụ đang chạy, file vẫn còn trên ổ đĩa)';
    }
    retryBtn.refresh(taskState);

    if (!taskState) {
      wrap.appendChild(el('div', { class: 'empty' },
        el('div', { class: 'empty-icon' }, icon('image', 28)),
        el('div', null, 'Sinh ảnh để xem ở đây'),
      ));
      root.querySelector('#img-status').textContent = 'Chưa có job';
      cancelBtn.classList.add('hidden');
      return;
    }

    const grid = el('div', { style: {
      display: 'grid',
      gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))',
      gap: '14px',
    } });
    const aspectCls = aspectThumbClass(taskState.aspect);

    // Selection toolbar — shown once any item is done
    const hasAnyDone = taskState.items.some(it => it.status === 'done' && it.output_path);
    let toolbar = null;
    if (hasAnyDone) {
      toolbar = makeSelectionToolbar({
        getCards: () => [...grid.querySelectorAll('.scene-card[data-path]')],
        pathOf: (card) => card.dataset.path,
        // Return the LIVE store item so the toolbar sees media_id + upscale_status
        // (regen must skip cards mid-upscale). Falls back to a dataset shape.
        itemOf: (card) => {
          const id = parseInt(card.dataset.itemId || '0', 10);
          if (!id) return null;
          const t = tasksStore.get(taskState.id);
          return (t && t.items.find(x => x.id === id))
            || { id, mediaId: card.dataset.mediaId || null };
        },
        onUpscale: async (itemIds, resolution) => {
          await runBatchUpscale(itemIds, resolution);
        },
        onSendToI2V: async (ids) => sendImagesToI2V(taskState, ids),
        onRegen: async (ids) => {
          await api.tasks.retryItems(taskState.id, ids);
          ids.forEach(iid => tasksStore.retryItemUI(taskState.id, iid, 'pending'));
        },
        onChange: () => renderTaskGallery(tasksStore.get(taskState.id)),
        onClearSelected: (paths) => {
          tasksStore.removeItemsByPath(taskState.id, paths);
          renderTaskGallery(tasksStore.get(taskState.id));
        },
      });
      wrap.appendChild(toolbar);
      // Reflect any in-progress 2K/4K batch ("Đang upscale 2/5"). The toolbar
      // is rebuilt on every store notify, so reading the batch here keeps it
      // live as upscale_started/_completed events arrive.
      if (toolbar._setUpscaleProgress) {
        // Only show progress for an upscale started from THIS gallery's task —
        // otherwise a Storyboard upscale would also show here (shared global).
        const ub = tasksStore.getUpscaleBatch();
        toolbar._setUpscaleProgress(ub.active && ub.taskId === taskState.id ? ub : null);
      }
    }

    taskState.items.forEach((it, i) => {
      const card = el('div', { class: 'scene-card' });
      const thumb = el('div', { class: `scene-thumb ${aspectCls}` },
        el('div', { class: 'scene-number' }, `#${i + 1}`),
      );

      if (it.status === 'done' && it.output_url) {
        const img = el('img', { src: it.output_url, loading: 'lazy', decoding: 'async', style: { width: '100%', height: '100%', objectFit: 'cover', cursor: 'zoom-in' } });
        img.addEventListener('click', () => {
          const galleryItems = taskState.items
            .filter(x => x.status === 'done' && x.output_url)
            .map((x, j) => ({ url: x.output_url, type: 'image', label: `#${j + 1} ${x.prompt || ''}`.trim() }));
          const doneIndex = taskState.items.slice(0, i + 1).filter(x => x.status === 'done' && x.output_url).length - 1;
          openMediaViewer({ items: galleryItems, currentIndex: doneIndex });
        });
        thumb.appendChild(img);
      } else if (it.status === 'error') {
        // Full friendly message + tooltip with raw detail (see content.js).
        thumb.appendChild(el('div', {
          class: 'scene-error',
          title: it.error_detail || it.error || 'Lỗi',
          style: {
            color: 'var(--red)', fontSize: '11px', padding: '8px',
            textAlign: 'center', lineHeight: '1.35',
            overflowY: 'auto', maxHeight: '100%',
          },
        }, it.error || 'Lỗi'));
      } else {
        thumb.appendChild(el('div', { class: 'spinner' }));
      }
      // Upscale (2K/4K) state overlaid on the thumbnail so the actions row
      // stays a clean single line: queued → running → done/error.
      if (it.upscale_status) {
        thumb.appendChild(_upscaleBadge(it));
        if (it.upscale_status === 'queued') card.classList.add('is-upscale-queued');
      }
      card.appendChild(thumb);
      if (it.upscale_status === 'running') {
        card.appendChild(el('div', { class: 'upscale-progress-bar' }));
      }

      const chipClass = it.status === 'done' ? 'chip-green'
                     : it.status === 'error' ? 'chip-red'
                     : it.status === 'generating' ? 'chip-blue'
                     : 'chip-yellow';
      const chipText = it.status === 'done' ? 'Hoàn thành'
                     : it.status === 'error' ? 'Lỗi'
                     : it.status === 'generating' ? 'Đang tạo'
                     : 'Đang chờ';

      const info = el('div', { class: 'scene-info' },
        el('div', { class: 'scene-meta' },
          el('span', { class: `chip ${chipClass}` }, chipText),
        ),
        el('div', { class: 'scene-prompt' }, it.prompt),
      );

      if (it.status === 'done' && it.output_url) {
        // Downloads grouped on the left; copy-prompt as a square icon on the
        // right. The upscaled (2K/4K) download is brand-tinted to stand out.
        const actions = el('div', { class: 'scene-actions' },
          el('a', { href: it.output_url, download: '', class: 'btn btn-sm btn-ghost', title: 'Tải ảnh gốc' },
            icon('download', 14), 'Tải'),
          el('button', {
            type: 'button',
            class: 'btn btn-sm btn-ghost',
            title: 'Chỉnh sửa ảnh trực tiếp bằng AI (chọn vật thể, tách nền PNG, đổi màu, sửa prompt, Upscale 8K)',
            onclick: () => openImageEditorModal({
              url: it.output_url,
              path: it.output_path,
              mediaId: it.media_id || null,
              workflowId: it.workflow_id || null,
              itemId: it.id,
              aspectRatio: taskState.aspect || '16:9',
              prompt: it.prompt || '',
              flowAccountEmail: taskState.flow_account_email || (window.currentFlowAccount && window.currentFlowAccount.email) || null,
            }),
          }, icon('wand', 14), 'Sửa AI'),
        );
        if (it.upscale_status === 'done' && it.upscale_url) {
          actions.appendChild(el('a', {
            href: it.upscale_url, download: '', target: '_blank',
            class: 'btn btn-sm btn-ghost sa-accent',
            title: 'Tải ảnh đã upscale (bấm chip trên ảnh để so sánh)',
          }, icon('download', 14), `Tải ${(it.upscale_resolution || '').toUpperCase()}`));
        }
        actions.appendChild(el('button', {
          class: 'btn btn-sm btn-ghost btn-icon', title: 'Copy prompt',
          style: { marginLeft: 'auto' },
          onclick: () => {
            const p = (it.prompt || '').trim();
            if (!p) return toast('Không có prompt để copy', 'warning');
            navigator.clipboard.writeText(p);
            toast('Đã copy prompt', 'success');
          },
        }, icon('copy', 14)));
        if (it.id != null) {
          actions.appendChild(makePromptEditButton({ taskId: taskState.id, item: it }));
        }
        info.appendChild(actions);
      } else if (it.status === 'error' && it.id != null) {
        const errorActions = el('div', { class: 'scene-actions' },
          makeItemRetryButton(taskState.id, it.id),
          el('button', {
            class: 'btn btn-sm btn-ghost btn-icon', title: 'Copy prompt',
            style: { marginLeft: 'auto' },
            onclick: () => {
              const p = (it.prompt || '').trim();
              if (!p) return toast('Không có prompt để copy', 'warning');
              navigator.clipboard.writeText(p);
              toast('Đã copy prompt', 'success');
            },
          }, icon('copy', 14)),
          makePromptEditButton({ taskId: taskState.id, item: it }),
        );
        info.appendChild(errorActions);
      }
      card.appendChild(info);
      // Attach checkbox only if file exists server-side
      if (it.status === 'done' && it.output_path) {
        // Stamp the item_id + media_id onto the card so the toolbar's upscale
        // handler can grab them without re-querying the store.
        if (it.id != null) card.dataset.itemId = String(it.id);
        if (it.media_id) card.dataset.mediaId = it.media_id;
        attachCardCheckbox(card, it.output_path, toolbar);
      }
      grid.appendChild(card);
    });

    wrap.appendChild(grid);

    const total = taskState.total || taskState.items.length;
    const done = taskState.done;
    const err = taskState.error;
    let statusText;
    if (taskState.status === 'running') {
      if (taskState.batch_cooldown) {
        const cd = taskState.batch_cooldown;
        const elapsed = (Date.now() - cd.started_at) / 1000;
        const remaining = Math.max(0, Math.ceil((cd.seconds || 0) - elapsed));
        statusText = `Đang nghỉ ${remaining}s giữa đợt gen (${cd.batch_done}/${cd.batch_total}) • ${done}/${total} xong`;
      } else {
        statusText = `Đang tạo ${done + err}/${total} • OK: ${done}, lỗi: ${err}`;
      }
      cancelBtn.classList.remove('hidden');
    } else if (taskState.status === 'completed') {
      statusText = `Hoàn tất: ${done} OK / ${err} lỗi`;
      cancelBtn.classList.add('hidden');
    } else if (taskState.status === 'error') {
      statusText = `Lỗi: ${taskState.error_message || ''}`;
      cancelBtn.classList.add('hidden');
    } else if (taskState.status === 'cancelled') {
      statusText = 'Đã hủy';
      cancelBtn.classList.add('hidden');
    } else {
      statusText = '—';
    }
    if (taskState.flow_account_email) {
      statusText += ` • Flow: ${taskState.flow_account_email}`;
    }
    root.querySelector('#img-status').textContent = statusText;
  }

  // ── "Gen lại N lỗi" button ───────────────────────────
  // Created once; refresh() is called from renderTaskGallery() on every
  // state update. Prepended into the header actions container so it lands
  // left of "Xóa danh sách" — the most relevant action when items failed.
  const retryBtn = makeRetryFailedButton({
    getTaskState: () => {
      const id = currentTaskId();
      const t = id && tasksStore.get(id);
      return t ? { taskId: id, errorCount: t.error || 0, status: t.status } : null;
    },
    onResetUI: (id) => tasksStore.resetErrorItems(id),
  });
  root.querySelector('#img-header-actions').prepend(retryBtn);

  // ── Live subscription ────────────────────────────────
  let unsubscribe = null;
  let _currentTaskId = null;
  let _rafId = 0;           // coalesce re-renders to ~1 per frame (perf)
  function currentTaskId() { return _currentTaskId; }
  // Collapse the WS-event render storm (100+ items → hundreds of notifies)
  // into ONE rebuild per frame, reading the LATEST store state.
  function scheduleRender() {
    if (_rafId) return;
    _rafId = requestAnimationFrame(() => {
      _rafId = 0;
      if (!root.isConnected) return;
      renderTaskGallery(tasksStore.get(currentTaskId()));
    });
  }

  function attachToTask(taskId) {
    if (unsubscribe) { unsubscribe(); unsubscribe = null; }
    if (_rafId) { cancelAnimationFrame(_rafId); _rafId = 0; }
    _currentTaskId = taskId;
    _lastViewedTaskId = taskId;   // remember across re-mounts (sticky view)
    const t = tasksStore.get(taskId);
    renderTaskGallery(t);                          // immediate first paint
    unsubscribe = tasksStore.on(taskId, scheduleRender);
  }

  // Which task to show on mount, in priority order:
  //   1. eye-icon deep-link from Tasks Manager (explicit)
  //   2. the task the user was last viewing (sticky — don't auto-jump)
  //   3. the newest task of this kind (first ever open)
  const pending = window.__app && window.__app._pendingTaskId;
  if (pending != null) {
    window.__app._pendingTaskId = null;
    const existing = tasksStore.get(pending);
    if (existing) {
      attachToTask(existing.id);
    } else {
      tasksStore.getOrFetch(pending).then((t) => {
        if (!root.isConnected) return;
        if (t) {
          attachToTask(t.id);
        } else if (_lastViewedTaskId != null && tasksStore.get(_lastViewedTaskId)) {
          attachToTask(_lastViewedTaskId);
        } else {
          const latest = tasksStore.latestByKind('image');
          if (latest) attachToTask(latest.id);
        }
      });
    }
  } else if (_lastViewedTaskId != null && tasksStore.get(_lastViewedTaskId)) {
    attachToTask(_lastViewedTaskId);
  } else {
    const latest = tasksStore.latestByKind('image');
    if (latest) attachToTask(latest.id);
  }

  // Cleanup when navigated away. NOTE: `root` is the PERSISTENT #page-container
  // (navigate() only swaps its children), so `document.body.contains(root)` is
  // ALWAYS true — that guard never fired, so each visit leaked a live
  // tasksStore.on() subscription. A leaked mount's scheduleRender then kept
  // repainting #img-results with ITS task whenever that task got an item event
  // → the gallery "jumped" to another task. Detect unmount via our own marker.
  const obs = new MutationObserver(() => {
    if (!root.querySelector('#img-results')) {
      if (unsubscribe) { unsubscribe(); unsubscribe = null; }
      if (_rafId) { cancelAnimationFrame(_rafId); _rafId = 0; }
      obs.disconnect();
    }
  });
  obs.observe(document.body, { childList: true, subtree: true });

  // Inject any prompts sent from other pages
  const inject = sessionStorage.getItem('inject_prompts');
  if (inject) {
    try {
      const arr = JSON.parse(inject);
      if (Array.isArray(arr) && arr.length) {
        form.prompts = arr.filter(Boolean);
        form.promptRefs = form.prompts.map(() => []);
        refreshList();
        toast(`Đã import ${arr.length} prompt`, 'success');
      }
    } catch (e) { /* ignore */ }
    sessionStorage.removeItem('inject_prompts');
  }
}
