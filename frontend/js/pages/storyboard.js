// Storyboard generator — native port of the Google Flow "Storyboard Creator"
// tool. Idea + reference images → Gemini scene prompts → Nano Banana images,
// reusing the image task pipeline (batch concurrency "số luồng song song" +
// cooldown + WebSocket streaming). Output scenes can be sent in bulk to the
// "Tạo Video" tab as I2V (each scene image becomes the reference frame).
import { el, clear, toast, setLoading, icon, makeThumbnail, ensureFlowAccountOrWarn, geminiKeyNotice, openMediaViewer, openCompareViewer } from '../ui.js';
import { api } from '../api.js';
import { tasksStore } from '../tasks_store.js';
import { makeSelectionToolbar, attachCardCheckbox, makeRetryFailedButton, makePromptEditButton, makeItemRetryButton } from '../gallery_actions.js';
import { openImageEditorModal } from '../image_editor_modal.js';
import { renderRefRoleStrip, refCapForModel, countMergedRefs, toApiRefItems } from '../ref_roles_ui.js';

const IMAGE_MODELS = [
  { key: 'nano_banana_3',    label: 'Nano Banana 3 (mới)' },
  { key: 'nano_banana_2',    label: 'Nano Banana 2.1' },
  { key: 'nano_banana_lite', label: 'Nano Banana 2 Lite (nhanh)' },
  { key: 'nano_banana_pro',  label: 'Nano Banana Pro (cũ)' },
];
const ASPECTS = ['1:1', '16:9', '9:16', '4:3', '3:4'];
const DRAFT_IDEA_KEY = 'redone_storyboard_draft_idea';

// Module-level state survives SPA navigation (cleared on F5).
const form = {
  idea: '', count: 4, model: 'nano_banana_3', imageResolution: '2k', aspect: '16:9', concurrent: 4,
  refs: [],         // global refs: [{ path, url, name, role }]
  draftScenes: [],  // 2-step scenes: [{ prompt, refs: [{ path, url, name, role }] }]
};
let _taskId = null;
let _unsub = null;
let _generating = false;        // Gemini is writing scene prompts (before the task exists)
let _liveRenderSB = () => {};   // current mount's renderer (for async resolves)

function ratioToStyle(r) {
  return ({ '1:1': '1/1', '16:9': '16/9', '9:16': '9/16', '4:3': '4/3', '3:4': '3/4' })[r] || '16/9';
}

// Open the before/after comparison for a Flow-upscaled scene (original vs the
// 2K/4K result), with a download button inside the viewer.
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

// Upscale-state pill on a scene thumbnail (same look as the Tạo Ảnh gallery).
function _upscaleBadge(it) {
  const res = (it.upscale_resolution || '').toUpperCase();
  switch (it.upscale_status) {
    case 'queued':
      return el('div', { class: 'upscale-badge is-queued', title: 'Đang chờ tới lượt upscale' }, `⏳ Chờ ${res}`);
    case 'running':
      return el('div', { class: 'upscale-badge is-running' },
        el('span', { class: 'upscale-badge-spin' }), `Đang upscale ${res}…`);
    case 'done':
      return el('a', {
        class: 'upscale-badge is-done', href: '#',
        title: `Ảnh ${res} — click để so sánh trước/sau`,
        onclick: (e) => { e.preventDefault(); e.stopPropagation(); openFlowUpscaleCompare(it); },
      }, `✓ ${res}`);
    case 'error':
      return el('div', { class: 'upscale-badge is-error', title: it.upscale_error || 'Lỗi upscale' }, `⚠ Lỗi ${res}`);
    default:
      return null;
  }
}

// Upscale selected scenes via the shared image upscale-batch endpoint (the
// storyboard items ARE image-task items with a media_id, so it just works).
async function runBatchUpscale(itemIds, resolution) {
  const RES = resolution.toUpperCase();
  // Upscale is now a queued task (pausable/cancellable in "Quản lý task").
  await api.image.upscaleBatch(itemIds, resolution);
  toast(
    `Đã thêm ${itemIds.length} cảnh vào hàng đợi upscale → ${RES}. `
    + `Vào "Quản lý task" để Tạm dừng / Tiếp tục / Hủy.`,
    'success',
  );
}

export function renderStoryboard(root) {
  // Nhắc nhập Gemini API key nếu chưa có (tab này cần Gemini).
  const _gkn = geminiKeyNotice();
  if (_gkn) root.appendChild(_gkn);
  root.appendChild(el('div', { class: 'page-hero' },
    el('div', { class: 'hero-icon' }, icon('image', 28)),
    el('div', { class: 'hero-text' },
      el('h2', null, 'Tạo Storyboard'),
      el('p', null, 'Ý tưởng + ảnh tham chiếu → kịch bản phân cảnh (prompt + ảnh) bằng Gemini + Nano Banana'),
    ),
  ));

  const layout = el('div', { class: 'gen-layout' });
  root.appendChild(layout);

  // ── LEFT: config ──
  const refCountLabel = el('span', null, `Ảnh tham chiếu chung (${form.refs.length}/${refCapForModel(form.model)})`);
  const refClearBtn = el('button', {
    type: 'button',
    class: 'btn btn-sm btn-ghost hidden',
    style: { color: 'var(--red)', padding: '2px 6px' },
    onclick: () => {
      form.refs = [];
      renderRefs();
      renderDraftScenes();
    },
  }, icon('trash', 12), 'Xóa hết');
  const refStripHost = el('div');

  function renderRefs() {
    const cap = refCapForModel(form.model);
    clear(refStripHost);
    refCountLabel.textContent = `Ảnh tham chiếu chung (${form.refs.length}/${cap})`;
    refClearBtn.classList.toggle('hidden', form.refs.length === 0);
    refStripHost.appendChild(renderRefRoleStrip({
      refs: form.refs,
      maxCount: cap,
      emptyLabel: 'Thêm',
      ctaLabel: 'Thêm vào Ảnh tham chiếu Storyboard',
      onChange: () => {
        renderRefs();
        renderDraftScenes();
      },
    }));
  }

  const left = el('div', { class: 'gen-config' },
    el('div', { class: 'card' },
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Ý tưởng'),
        el('textarea', {
          class: 'textarea',
          id: 'sb2-idea',
          rows: 4,
          placeholder: 'Mô tả ý tưởng kịch bản của bạn...',
          oninput: (e) => {
            form.idea = e.target.value;
            try { localStorage.setItem(DRAFT_IDEA_KEY, e.target.value); } catch (_) {}
          },
        }),
      ),
      el('div', { class: 'field-group' },
        el('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '6px' } },
          el('label', { class: 'field-label', style: { margin: 0 } }, refCountLabel),
          refClearBtn,
        ),
        refStripHost,
        el('div', { class: 'fc-role-legend' },
          el('span', { class: 'fc-role-pill role-subject' }, 'Subject'),
          el('span', null, 'Chủ thể'),
          el('span', { class: 'fc-role-pill role-scene' }, 'Scene'),
          el('span', null, 'Bối cảnh'),
          el('span', { class: 'fc-role-pill role-style' }, 'Style'),
          el('span', null, 'Phong cách'),
        ),
      ),
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Model gen ảnh'),
        el('select', { class: 'select', id: 'sb2-model', onchange: (e) => {
          form.model = e.target.value;
          renderRefs();
          renderDraftScenes();
        } },
          ...IMAGE_MODELS.map(m => el('option', { value: m.key }, m.label)),
        ),
      ),
      el('div', { class: 'field-group', id: 'sb2-res-group' },
        el('label', { class: 'field-label' }, 'Độ phân giải'),
        el('select', { class: 'select', id: 'sb2-resolution', onchange: (e) => { form.imageResolution = e.target.value; } },
          el('option', { value: '1k' }, '1K'),
          el('option', { value: '2k' }, '2K'),
          el('option', { value: '4k' }, '4K'),
          el('option', { value: '8k' }, '8K'),
        ),
      ),
      el('div', { class: 'form-row' },
        el('div', { class: 'field-group' },
          el('label', { class: 'field-label' }, 'Tỉ lệ'),
          el('select', { class: 'select', id: 'sb2-aspect', onchange: (e) => { form.aspect = e.target.value; } },
            ...ASPECTS.map(a => el('option', { value: a }, a)),
          ),
        ),
        el('div', { class: 'field-group' },
          el('label', { class: 'field-label' }, 'Số cảnh'),
          el('input', { type: 'number', class: 'input', id: 'sb2-count', min: 1, value: form.count, oninput: (e) => { form.count = Math.max(1, parseInt(e.target.value, 10) || 1); } }),
        ),
      ),
      el('div', { class: 'field-group' },
        el('label', { class: 'field-label' }, 'Số luồng song song'),
        el('input', { type: 'number', class: 'input', id: 'sb2-concurrent', min: 1, max: 8, value: form.concurrent, oninput: (e) => { form.concurrent = Math.max(1, Math.min(8, parseInt(e.target.value, 10) || 1)); } }),
      ),
      el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px', marginTop: '12px' } },
        el('button', { class: 'btn btn-primary', style: { width: '100%' }, id: 'sb2-plan', onclick: planScenes },
          icon('edit', 15), 'Viết kịch bản (Bước 1)',
        ),
        el('button', { class: 'btn', style: { width: '100%' }, id: 'sb2-go', onclick: generate },
          icon('sparkles', 15), 'Tạo nhanh 1 bước',
        ),
      ),
    ),
  );
  layout.appendChild(left);
  renderRefs();

  // ── RIGHT: 2-step draft scenes + results gallery ──
  const draftCard = el('div', { class: 'card', id: 'sb2-draft-card', style: { marginBottom: '16px' } },
    el('div', { class: 'card-header', style: { marginBottom: '12px' } },
      el('div', null,
        el('h3', { class: 'card-title' }, 'Kịch bản phân cảnh (Bước 1 → Gắn ảnh từng cảnh → Bước 2)'),
        el('div', { class: 'card-subtitle', id: 'sb2-draft-sub' }, 'Bấm "Viết kịch bản (Bước 1)" hoặc tự thêm cảnh để gán ảnh Subject / Scene / Style cho từng cảnh'),
      ),
      el('div', { style: { display: 'flex', gap: '8px', flexWrap: 'wrap' } },
        el('button', {
          type: 'button',
          class: 'btn btn-sm btn-ghost',
          id: 'sb2-add-scene',
          onclick: () => {
            form.draftScenes.push({ prompt: '', refs: [] });
            renderDraftScenes();
          },
        }, icon('plus', 14), 'Thêm cảnh'),
        el('button', {
          type: 'button',
          class: 'btn btn-sm btn-danger hidden',
          id: 'sb2-clear-draft',
          onclick: () => {
            form.draftScenes = [];
            renderDraftScenes();
          },
        }, icon('trash', 14), 'Xóa nháp'),
        el('button', {
          type: 'button',
          class: 'btn btn-sm btn-primary hidden',
          id: 'sb2-gen-draft',
          onclick: generateFromDraft,
        }, icon('sparkles', 14), 'Tạo ảnh Storyboard (Bước 2)'),
      ),
    ),
    el('div', { class: 'sb-draft-list', id: 'sb2-draft-list' }),
  );

  const right = el('div', { class: 'gen-results' },
    draftCard,
    el('div', { class: 'card' },
      el('div', { class: 'card-header' },
        el('h3', { class: 'card-title', id: 'sb2-results-title' }, 'Storyboard'),
        el('div', { class: 'card-subtitle', id: 'sb2-status' }, 'Chưa tạo'),
      ),
      el('div', { id: 'sb2-actions', style: { marginBottom: '12px' } }),
      el('div', { id: 'sb2-results' },
        el('div', { class: 'empty' },
          el('div', { class: 'empty-icon' }, icon('image', 32)),
          el('div', null, 'Nhập ý tưởng + ảnh tham chiếu rồi bấm Viết kịch bản hoặc Tạo nhanh'),
        ),
      ),
    ),
  );
  layout.appendChild(right);

  function renderDraftScenes() {
    const listEl = root.querySelector('#sb2-draft-list');
    const subEl = root.querySelector('#sb2-draft-sub');
    const clrBtn = root.querySelector('#sb2-clear-draft');
    const genBtn = root.querySelector('#sb2-gen-draft');
    if (!listEl) return;
    clear(listEl);
    const hasDraft = form.draftScenes.length > 0;
    if (clrBtn) clrBtn.classList.toggle('hidden', !hasDraft);
    if (genBtn) genBtn.classList.toggle('hidden', !hasDraft);
    if (!hasDraft) {
      if (subEl) subEl.textContent = 'Bấm "Viết kịch bản (Bước 1)" hoặc "+ Thêm cảnh" để sửa prompt & gán ảnh Subject / Scene / Style cho từng cảnh';
      return;
    }
    const cap = refCapForModel(form.model);
    const withOwnRefs = form.draftScenes.filter(sc => sc.refs && sc.refs.length > 0).length;
    if (subEl) {
      subEl.textContent = `${form.draftScenes.length} cảnh · ${withOwnRefs} cảnh có ảnh riêng (tự gộp với ${form.refs.length} ảnh chung bên trái)`;
    }

    form.draftScenes.forEach((sc, idx) => {
      if (!Array.isArray(sc.refs)) sc.refs = [];
      const mergedTotal = countMergedRefs(form.refs, sc.refs, cap);
      const ta = el('textarea', {
        class: 'textarea',
        rows: 2,
        placeholder: `Mô tả hình ảnh cho Cảnh ${idx + 1}...`,
        style: { flex: 1, minHeight: '44px' },
        oninput: (e) => { sc.prompt = e.target.value; },
      }, sc.prompt || '');
      ta.value = sc.prompt || '';

      const row = el('div', { class: 'sb-draft-row' },
        el('div', { class: 'sb-draft-top' },
          el('div', { class: 'sb-draft-badge' }, `Cảnh ${idx + 1}`),
          ta,
          el('button', {
            type: 'button',
            class: 'btn btn-icon btn-ghost',
            title: 'Xóa cảnh này',
            onclick: () => {
              form.draftScenes.splice(idx, 1);
              renderDraftScenes();
            },
          }, icon('trash', 14)),
        ),
        el('div', { class: 'fc-row-refs-wrap' },
          el('div', { class: 'fc-row-refs-meta' },
            el('span', null, `Ảnh tham chiếu riêng Cảnh ${idx + 1} (Subject / Scene / Style)`),
            el('span', { class: 'fc-row-refs-total' },
              mergedTotal > 0
                ? `Tổng gửi AI: ${mergedTotal}/${cap} ảnh (${form.refs.length} chung + ${sc.refs.length} riêng)`
                : `Chưa gắn ảnh (0/${cap})`),
          ),
          renderRefRoleStrip({
            refs: sc.refs,
            maxCount: cap,
            compact: true,
            emptyLabel: 'Ảnh',
            ctaLabel: `Thêm vào Cảnh ${idx + 1}`,
            onChange: () => renderDraftScenes(),
          }),
        ),
      );
      listEl.appendChild(row);
    });
  }
  renderDraftScenes();

  // Restore draft idea from localStorage if empty
  if (!form.idea) {
    try {
      const savedDraft = localStorage.getItem(DRAFT_IDEA_KEY);
      if (savedDraft) form.idea = savedDraft;
    } catch (_) {}
  }

  // Restore field values (survive navigation)
  root.querySelector('#sb2-idea').value = form.idea;
  root.querySelector('#sb2-model').value = form.model;
  const sbResSel = root.querySelector('#sb2-resolution');
  if (sbResSel) sbResSel.value = ['1k', '2k', '4k', '8k'].includes(form.imageResolution) ? form.imageResolution : '2k';
  root.querySelector('#sb2-aspect').value = form.aspect;
  root.querySelector('#sb2-count').value = form.count;
  root.querySelector('#sb2-concurrent').value = form.concurrent;

  async function planScenes() {
    const idea = (form.idea || '').trim();
    if (!idea && form.refs.length === 0) return toast('Cần nhập ý tưởng hoặc thêm ảnh tham chiếu', 'warning');
    const planBtn = root.querySelector('#sb2-plan');
    const fd = new FormData();
    fd.append('idea', idea);
    fd.append('count', String(form.count));
    fd.append('model', form.model);
    const refItems = toApiRefItems(form.refs);
    if (refItems.length) fd.append('ref_items_json', JSON.stringify(refItems));
    setLoading(planBtn, true);
    try {
      const res = await api.storyboard.planPrompts(fd);
      form.draftScenes = (res.prompts || []).map(p => ({ prompt: p, refs: [] }));
      renderDraftScenes();
      toast(`Đã viết ${form.draftScenes.length} phân cảnh (${res.model_used}) — gắn ảnh riêng từng cảnh rồi bấm Bước 2`, 'success');
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      setLoading(planBtn, false);
    }
  }

  async function generateFromDraft() {
    const valid = form.draftScenes
      .map(sc => ({ prompt: (sc.prompt || '').trim(), refs: sc.refs || [] }))
      .filter(sc => sc.prompt);
    if (!valid.length) return toast('Cần ít nhất 1 phân cảnh có prompt', 'warning');
    if (!(await ensureFlowAccountOrWarn())) return;
    const genBtn = root.querySelector('#sb2-gen-draft');
    setLoading(genBtn, true);
    try {
      const targetFlowEmail = window.currentFlowAccount?.email || null;
      const globalRefs = toApiRefItems(form.refs);
      const perSceneRefs = valid.map(sc => toApiRefItems(sc.refs));
      const res = await api.storyboard.generate({
        idea: (form.idea || '').trim(),
        prompts: valid.map(sc => sc.prompt),
        model: form.model,
        aspect_ratio: form.aspect,
        image_resolution: form.imageResolution || '2k',
        concurrent: form.concurrent,
        flow_account_email: targetFlowEmail,
        global_refs: globalRefs.length ? globalRefs : null,
        per_scene_refs: perSceneRefs.some(arr => arr.length > 0) ? perSceneRefs : null,
      });
      tasksStore.register(res.task_id, 'storyboard', {
        items: res.prompts,
        itemIds: res.item_ids || null,
        aspect: form.aspect,
        name: res.name || '',
        idea: (form.idea || '').trim(),
        flow_account_email: res.flow_account_email || targetFlowEmail,
      });
      _taskId = res.task_id;
      _liveRenderSB();
      toast(`Đã bắt đầu tạo ${res.prompts.length} cảnh Storyboard`, 'success');
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      setLoading(genBtn, false);
    }
  }

  async function generate() {
    const idea = (form.idea || '').trim();
    if (!idea && form.refs.length === 0) return toast('Cần nhập ý tưởng hoặc thêm ảnh tham chiếu', 'warning');
    if (!(await ensureFlowAccountOrWarn())) return;
    // Build the request synchronously (capture inputs) before awaiting.
    const fd = new FormData();
    fd.append('idea', idea);
    fd.append('count', String(form.count));
    fd.append('model', form.model);
    fd.append('image_resolution', form.imageResolution || '2k');
    fd.append('aspect_ratio', form.aspect);
    fd.append('concurrent', String(form.concurrent));
    const targetFlowEmail = window.currentFlowAccount?.email || null;
    if (targetFlowEmail) {
      fd.append('flow_account_email', targetFlowEmail);
    }
    const refItems = toApiRefItems(form.refs);
    if (refItems.length) {
      fd.append('ref_items_json', JSON.stringify(refItems));
    }
    _generating = true;
    _liveRenderSB();   // show "đang viết kịch bản" spinner on the current page
    try {
      const res = await api.storyboard.start(fd);
      _generating = false;
      // Register so WS image events (carrying the prompt) drive the scene cards.
      tasksStore.register(res.task_id, 'storyboard', {
        items: res.prompts,
        itemIds: res.item_ids || null,
        aspect: form.aspect,
        name: res.name || '',
        idea: idea,
        flow_account_email: res.flow_account_email || targetFlowEmail,
      });
      _taskId = res.task_id;
      _liveRenderSB();   // attach + render on whichever page is shown now
      toast(`Đã tạo ${res.prompts.length} phân cảnh — đang gen ảnh (${res.model_used})`, 'success');
    } catch (e) {
      _generating = false;
      _liveRenderSB();
      toast(e.message, 'error');
    }
  }

  // Coalesce the WS-event render storm to ~1 rebuild per frame (perf for
  // many-scene tasks). Per-mount closure so it captures THIS mount's
  // renderGallery + root; the isConnected guard makes a post-navigation flush
  // a harmless no-op.
  let _rafId = 0;
  function scheduleRender() {
    if (_rafId) return;
    _rafId = requestAnimationFrame(() => {
      _rafId = 0;
      if (!root.isConnected) return;
      renderGallery(tasksStore.get(_taskId));
    });
  }
  function attachToTask(taskId) {
    if (_unsub) { _unsub(); _unsub = null; }
    if (_rafId) { cancelAnimationFrame(_rafId); _rafId = 0; }
    _taskId = taskId;
    renderGallery(tasksStore.get(taskId));        // immediate first paint
    _unsub = tasksStore.on(taskId, scheduleRender);
  }

  // Render the current gen state into THIS mount: the Gemini "đang viết kịch
  // bản" spinner, or the task gallery, or empty. Wired to `_liveRenderSB` so an
  // in-flight /storyboard/start resolve lands on the page now shown (fixes
  // switch-tab-mid-generation → blank).
  function liveRender() {
    if (!root.isConnected) return;
    const btn = root.querySelector('#sb2-go');
    if (_generating) {
      if (btn) btn.disabled = true;
      const wrap = root.querySelector('#sb2-results');
      const actions = root.querySelector('#sb2-actions');
      const statusEl = root.querySelector('#sb2-status');
      if (actions) clear(actions);
      clear(wrap);
      wrap.appendChild(el('div', { class: 'empty' },
        el('div', { class: 'spinner' }),
        el('div', { style: { marginTop: '10px' } }, 'Đang viết kịch bản (Gemini)…'),
      ));
      if (statusEl) statusEl.textContent = 'Đang tạo kịch bản…';
      return;
    }
    if (btn) btn.disabled = false;
    if (_taskId && tasksStore.get(_taskId)) attachToTask(_taskId);
    else renderGallery(null);
  }
  _liveRenderSB = liveRender;

  // Send the SELECTED scenes (by item id) to the Tạo Video tab as I2V.
  function sendSelectedToI2V(idList) {
    const t = _taskId ? tasksStore.get(_taskId) : null;
    if (!t) return;
    const byId = new Map(t.items.map(it => [it.id, it]));
    const chosen = idList.map(id => byId.get(id)).filter(it => it && it.status === 'done' && it.output_path);
    const scenes = chosen.map(it => {
      // Prefer the upscaled image when a 2K/4K upscale finished for this scene.
      const up = it.upscale_status === 'done' && it.upscale_path;
      return {
        prompt: it.prompt || '',
        path: up ? it.upscale_path : it.output_path,
        url: up ? it.upscale_url : it.output_url,
        name: 'scene',
      };
    });
    if (!scenes.length) return toast('Chọn cảnh đã hoàn thành để gửi', 'warning');
    const upN = chosen.filter(it => it.upscale_status === 'done' && it.upscale_path).length;
    sessionStorage.setItem('inject_i2v', JSON.stringify(scenes));
    window.__app.navigate('content');
    toast(`Đã gửi ${scenes.length} cảnh sang Tạo Video (I2V)${upN ? ` (${upN} ảnh đã upscale)` : ''}`, 'success');
  }

  function renderGallery(state) {
    if (!root.isConnected) return;
    const wrap = root.querySelector('#sb2-results');
    const actions = root.querySelector('#sb2-actions');
    const statusEl = root.querySelector('#sb2-status');
    if (!wrap) return;
    clear(wrap); clear(actions);

    // Show WHICH storyboard task these scenes belong to (task name).
    const titleEl = root.querySelector('#sb2-results-title');
    if (titleEl) {
      const acctTag = state?.flow_account_email ? ` [${state.flow_account_email.split('@')[0]}]` : '';
      titleEl.textContent = state
        ? `Storyboard — ${state.name || ('Task #' + state.id)}${acctTag}`
        : 'Storyboard';
    }

    if (!state) {
      wrap.appendChild(el('div', { class: 'empty' },
        el('div', { class: 'empty-icon' }, icon('image', 32)),
        el('div', null, 'Nhập ý tưởng + ảnh tham chiếu rồi bấm Tạo Storyboard'),
      ));
      statusEl.textContent = 'Chưa tạo';
      return;
    }

    // Hiển thị ý tưởng kịch bản gốc nếu có (để xem lại bất cứ khi nào mở task)
    const taskIdea = (state.idea || (state.items && state.items.find(x => x.extra && x.extra.idea)?.extra?.idea) || '').trim();
    if (taskIdea) {
      const ideaCard = el('div', {
        class: 'storyboard-idea-card',
        style: {
          background: 'var(--card-bg, #1a1b20)',
          border: '1px solid var(--border)',
          borderLeft: '4px solid var(--brand)',
          borderRadius: '8px',
          padding: '12px 14px',
          marginBottom: '14px',
          display: 'flex',
          flexDirection: 'column',
          gap: '8px',
        },
      },
        el('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' } },
          el('div', { style: { display: 'flex', alignItems: 'center', gap: '6px', fontWeight: 600, fontSize: '13px', color: 'var(--brand)' } },
            icon('sparkles', 14),
            'Ý tưởng kịch bản gốc',
          ),
          el('div', { style: { display: 'flex', gap: '6px' } },
            el('button', {
              class: 'btn btn-sm btn-ghost',
              title: 'Sao chép ý tưởng',
              onclick: () => {
                navigator.clipboard.writeText(taskIdea);
                toast('Đã copy ý tưởng kịch bản', 'success');
              },
            }, icon('copy', 13), ' Copy'),
            el('button', {
              class: 'btn btn-sm btn-ghost',
              title: 'Nạp ý tưởng này vào ô nhập kịch bản bên trái',
              onclick: () => {
                form.idea = taskIdea;
                try { localStorage.setItem(DRAFT_IDEA_KEY, taskIdea); } catch (_) {}
                const txt = root.querySelector('#sb2-idea');
                if (txt) { txt.value = taskIdea; txt.focus(); }
                toast('Đã nạp lại ý tưởng vào ô nhập', 'success');
              },
            }, icon('edit', 13), ' Dùng lại ý tưởng này'),
          ),
        ),
        el('div', {
          style: {
            fontSize: '13px',
            lineHeight: '1.5',
            color: 'var(--text-main, #e2e8f0)',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            background: 'rgba(0,0,0,0.18)',
            padding: '8px 10px',
            borderRadius: '6px',
            maxHeight: '160px',
            overflowY: 'auto',
          },
        }, taskIdea),
      );
      wrap.appendChild(ideaCard);
    }

    // Scene order = DB item id ascending (creation order); unclaimed slots tail.
    const items = [...state.items].sort((a, b) => {
      if (a.id == null && b.id == null) return 0;
      if (a.id == null) return 1;
      if (b.id == null) return -1;
      return a.id - b.id;
    });

    const grid = el('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))', gap: '14px' } });

    // Bulk "send to I2V" + selection toolbar (upscale 2K/4K) — once ≥1 done.
    const doneScenes = items.filter(it => it.status === 'done' && it.output_path);
    let toolbar = null;
    if (doneScenes.length) {
      toolbar = makeSelectionToolbar({
        getCards: () => [...grid.querySelectorAll('.scene-card[data-path]')],
        pathOf: (card) => card.dataset.path,
        // Live store item → toolbar sees media_id + upscale_status (regen skips
        // scenes mid-upscale). Falls back to a dataset shape.
        itemOf: (card) => {
          const id = parseInt(card.dataset.itemId || '0', 10);
          if (!id) return null;
          const t = tasksStore.get(state.id);
          return (t && t.items.find(x => x.id === id))
            || { id, mediaId: card.dataset.mediaId || null };
        },
        onUpscale: async (ids, res) => { await runBatchUpscale(ids, res); },
        onSendToI2V: async (ids) => sendSelectedToI2V(ids),
        onRegen: async (ids) => {
          await api.tasks.retryItems(state.id, ids);
          ids.forEach(iid => tasksStore.retryItemUI(state.id, iid, 'pending'));
        },
      });
      wrap.appendChild(toolbar);
    }

    // "Gen lại N lỗi" — regen ALL failed scenes at once. Error scenes have no
    // file → can't be ticked in the toolbar, so this covers them (done scenes
    // use the toolbar's "Gen lại"). Rebuilt each render alongside the toolbar.
    if (items.some(it => it.status === 'error')) {
      const retryBtn = makeRetryFailedButton({
        getTaskState: () => {
          const t = state && state.id ? tasksStore.get(state.id) : null;
          return t ? { taskId: state.id, errorCount: t.error || 0, status: t.status } : null;
        },
        onResetUI: (id) => tasksStore.resetErrorItems(id),
      });
      retryBtn.refresh(state);
      wrap.appendChild(retryBtn);
    }

    const aspectStyle = ratioToStyle(state.aspect || form.aspect);
    items.forEach((it, i) => {
      const card = el('div', { class: 'scene-card' });
      const thumb = el('div', { class: 'scene-thumb', style: { aspectRatio: aspectStyle } },
        el('div', { class: 'scene-number' }, `SCENE ${i + 1}`),
      );
      if (it.status === 'done' && it.output_url) {
        const img = el('img', { src: it.output_url, loading: 'lazy', decoding: 'async', style: { width: '100%', height: '100%', objectFit: 'cover', cursor: 'zoom-in' } });
        img.addEventListener('click', () => {
          const galleryItems = items
            .filter(x => x.status === 'done' && x.output_url)
            .map((x, j) => ({ url: x.output_url, type: 'image', label: `Scene ${j + 1} ${x.prompt || ''}`.trim() }));
          const doneIndex = items.slice(0, i + 1).filter(x => x.status === 'done' && x.output_url).length - 1;
          openMediaViewer({ items: galleryItems, currentIndex: doneIndex });
        });
        thumb.appendChild(img);
      } else if (it.status === 'error') {
        thumb.appendChild(el('div', {
          class: 'scene-error',
          title: it.error_detail || it.error || 'Lỗi',
          style: { color: 'var(--red)', fontSize: '11px', padding: '8px', textAlign: 'center', lineHeight: '1.35', overflowY: 'auto', maxHeight: '100%' },
        }, it.error || 'Lỗi'));
      } else {
        thumb.appendChild(el('div', { class: 'spinner' }));
      }
      // Upscale state overlay (queued / running / done / error)
      if (it.upscale_status) {
        const b = _upscaleBadge(it);
        if (b) thumb.appendChild(b);
        if (it.upscale_status === 'queued') card.classList.add('is-upscale-queued');
      }
      card.appendChild(thumb);
      if (it.upscale_status === 'running') card.appendChild(el('div', { class: 'upscale-progress-bar' }));

      const actionsRow = el('div', { class: 'scene-actions' });
      if (it.status === 'error' && it.id != null) {
        actionsRow.appendChild(makeItemRetryButton(state.id, it.id));
      }
      if (it.output_url) {
        actionsRow.appendChild(el('a', { href: it.output_url, download: '', class: 'btn btn-sm btn-ghost', title: 'Tải ảnh gốc' }, icon('download', 14), 'Tải'));
        actionsRow.appendChild(el('button', {
          type: 'button',
          class: 'btn btn-sm btn-ghost',
          title: 'Chỉnh sửa trực tiếp cảnh này bằng AI (chọn vật thể, tách nền PNG, đổi màu, sửa prompt, Upscale 8K)',
          onclick: () => openImageEditorModal({
            url: it.output_url,
            path: it.output_path,
            mediaId: it.media_id || null,
            workflowId: it.workflow_id || null,
            itemId: it.id,
            aspectRatio: state.aspect || form.aspect || '16:9',
            prompt: it.prompt || '',
            flowAccountEmail: state.flow_account_email || (window.currentFlowAccount && window.currentFlowAccount.email) || null,
          }),
        }, icon('wand', 14), 'Sửa AI'));
      }
      if (it.upscale_status === 'done' && it.upscale_url) {
        actionsRow.appendChild(el('a', {
          href: it.upscale_url, download: '', target: '_blank',
          class: 'btn btn-sm btn-ghost sa-accent', title: 'Tải ảnh đã upscale (bấm chip trên ảnh để so sánh)',
        }, icon('download', 14), `Tải ${(it.upscale_resolution || '').toUpperCase()}`));
      }
      actionsRow.appendChild(el('button', {
        class: 'btn btn-sm btn-ghost btn-icon', title: 'Copy prompt', style: { marginLeft: 'auto' },
        onclick: () => { navigator.clipboard.writeText(it.prompt || ''); toast('Đã copy prompt', 'success'); },
      }, icon('copy', 14)));
      if (it.id != null) {
        actionsRow.appendChild(makePromptEditButton({ taskId: state.id, item: it }));
      }
      // (Per-scene "Gen lại" removed — regen is on the selection toolbar:
      //  tick scenes → "Gen lại". Keeps the card from overflowing.)

      card.appendChild(el('div', { class: 'scene-info' },
        el('div', { class: 'scene-prompt', style: { WebkitLineClamp: 4 } }, it.prompt || 'Đang viết kịch bản...'),
        actionsRow,
      ));

      // Make done scenes selectable (checkbox) so they can be upscaled.
      if (it.status === 'done' && it.output_path) {
        if (it.id != null) card.dataset.itemId = String(it.id);
        if (it.media_id) card.dataset.mediaId = it.media_id;
        attachCardCheckbox(card, it.output_path, toolbar);
      }
      grid.appendChild(card);
    });
    wrap.appendChild(grid);
    if (toolbar && toolbar._setUpscaleProgress) {
      // Scope progress to THIS task so it doesn't bleed into the Tạo Ảnh tab.
      const ub = tasksStore.getUpscaleBatch();
      toolbar._setUpscaleProgress(ub.active && ub.taskId === state.id ? ub : null);
    }

    const total = state.total || items.length;
    let stText = state.status === 'completed'
      ? `Xong ${state.done || 0}/${total}${state.error ? ` • lỗi ${state.error}` : ''}`
      : `Đang gen ${(state.done || 0) + (state.error || 0)}/${total}`;
    if (state.flow_account_email) {
      stText += ` • Flow: ${state.flow_account_email}`;
    }
    statusEl.textContent = stText;
  }

  // On mount: Tasks Manager eye deep-link takes priority; otherwise liveRender
  // shows the in-flight Gemini spinner (if a generation is still running) or
  // re-attaches to the last task.
  const pending = window.__app && window.__app._pendingTaskId;
  if (pending != null) {
    window.__app._pendingTaskId = null;
    const existing = tasksStore.get(pending);
    if (existing) {
      attachToTask(existing.id);
      if (existing.idea && !form.idea) {
        form.idea = existing.idea;
        const txt = root.querySelector('#sb2-idea');
        if (txt) txt.value = existing.idea;
      }
    } else {
      tasksStore.getOrFetch(pending).then((t) => {
        if (!root.isConnected) return;
        if (t) {
          attachToTask(t.id);
          if (t.idea && !form.idea) {
            form.idea = t.idea;
            const txt = root.querySelector('#sb2-idea');
            if (txt) txt.value = t.idea;
          }
        } else if (_taskId && tasksStore.get(_taskId)) {
          attachToTask(_taskId);
        } else {
          const latest = tasksStore.latestByKind('storyboard');
          if (latest) attachToTask(latest.id);
          else liveRender();
        }
      }).catch(() => liveRender());
    }
  } else if (_taskId && tasksStore.get(_taskId)) {
    attachToTask(_taskId);
  } else {
    const latest = tasksStore.latestByKind('storyboard');
    if (latest) attachToTask(latest.id);
    else liveRender();
  }

  // Cleanup when navigated away. `root` is the PERSISTENT #page-container
  // (navigate() only swaps its children), so we detect unmount via our own
  // marker (#sb2-results). Without this the tasksStore.on() subscription leaks
  // and keeps repainting the gallery with its task on item events (the gallery
  // "jumps to another task" bug). `_taskId` stays module-level for sticky view.
  const _sbObs = new MutationObserver(() => {
    if (!root.querySelector('#sb2-results')) {
      if (_unsub) { _unsub(); _unsub = null; }
      if (_rafId) { cancelAnimationFrame(_rafId); _rafId = 0; }
      _sbObs.disconnect();
    }
  });
  _sbObs.observe(document.body, { childList: true, subtree: true });
}
