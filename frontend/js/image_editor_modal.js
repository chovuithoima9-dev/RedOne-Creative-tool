// Direct AI Image Editor — Google Flow-faithful immersive studio modal.
// Uses Google Flow CsdYNb (object detection) + Z9cAtf (in-place isolate/recolor/edit)
// + LcEY2c (4K/8K server upscale) with ambient backdrop, hover frosted object boxes,
// floating 4-pill quick action bar, 2D HSV color picker, and right vertical history rail.
import { el, clear, toast, openCompareViewer } from './ui.js';
import { api } from './api.js';
import { isUltraFlowAccount } from './gallery_actions.js';

// ── Inline crisp SVG icons matching Google Flow's minimal monochrome language ──
function flowSvg(name, size = 18) {
  const paths = {
    back: '<path d="M19 12H5M12 19l-7-7 7-7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    arrowRight: '<path d="M5 12h14M13 5l7 7-7 7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    close: '<path d="M18 6L6 18M6 6l12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    download: '<path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    upload: '<path d="M12 15V3m0 0l-4 4m4-4l4 4M4 19h16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5M12 7v5l3 2" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>',
    selectSpark: '<path d="M5 4l6 15 2.2-5.3L18.5 11.5 5 4z" fill="currentColor"/><path d="M16 4l.7 1.8L18.5 6.5l-1.8.7L16 9l-.7-1.8-1.8-.7 1.8-.7L16 4z" fill="currentColor"/>',
    refresh: '<path d="M21 12a9 9 0 1 1-2.64-6.36L21 8m0-5v5h-5" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>',
    compare: '<path d="M12 3v18M4 7h5v10H4zM15 7h5v10h-5z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
    pencil: '<path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>',
    extract: '<rect x="3" y="3" width="18" height="18" rx="3" fill="none" stroke="currentColor" stroke-width="1.7" stroke-dasharray="3 2.5"/><circle cx="12" cy="10" r="2.6" fill="currentColor"/><path d="M7.5 17.5c.8-2.3 2.5-3.5 4.5-3.5s3.7 1.2 4.5 3.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
    palette: '<path d="M12 3a9 9 0 0 0 0 18h1.5a2.2 2.2 0 0 0 1.6-3.7 2 2 0 0 1 1.5-3.3H18a3 3 0 0 0 3-3A8 8 0 0 0 12 3z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><circle cx="8.5" cy="10.5" r="1.1" fill="currentColor"/><circle cx="11.5" cy="7.5" r="1.1" fill="currentColor"/><circle cx="15.2" cy="9.5" r="1.1" fill="currentColor"/>',
    trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    eyedropper: '<path d="M19.5 4.5a2.1 2.1 0 0 0-3 0l-2.6 2.6-1.4-1.4-1.4 1.4 1.1 1.1L5 15.4V19h3.6l7.2-7.2 1.1 1.1 1.4-1.4-1.4-1.4 2.6-2.6a2.1 2.1 0 0 0 0-3z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    video: '<rect x="3" y="5" width="18" height="14" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M10 9l5 3-5 3V9z" fill="currentColor"/>',
    sliders: '<path d="M4 7h16M4 17h16M9 4v6M15 14v6" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>',
  };
  const s = document.createElement('span');
  s.style.display = 'inline-flex';
  s.innerHTML = `<svg viewBox="0 0 24 24" width="${size}" height="${size}">${paths[name] || ''}</svg>`;
  return s.firstChild;
}

// ── Color conversion helpers (HSV <-> HEX) for Flow's 2D Color Picker ──
function hsvToHex(h, s, v) {
  const c = v * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = v - c;
  let r = 0; let g = 0; let b = 0;
  if (h < 60) { r = c; g = x; }
  else if (h < 120) { r = x; g = c; }
  else if (h < 180) { g = c; b = x; }
  else if (h < 240) { g = x; b = c; }
  else if (h < 300) { r = x; b = c; }
  else { r = c; b = x; }
  const toHex = (n) => Math.round((n + m) * 255).toString(16).padStart(2, '0').toUpperCase();
  return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
}

function hexToHsv(hex) {
  const clean = (hex || '').replace('#', '').trim();
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) return { h: 160, s: 0.91, v: 0.73 };
  const r = parseInt(clean.slice(0, 2), 16) / 255;
  const g = parseInt(clean.slice(2, 4), 16) / 255;
  const b = parseInt(clean.slice(4, 6), 16) / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const d = max - min;
  let h = 0;
  if (d !== 0) {
    if (max === r) h = 60 * (((g - b) / d) % 6);
    else if (max === g) h = 60 * ((b - r) / d + 2);
    else h = 60 * ((r - g) / d + 4);
  }
  if (h < 0) h += 360;
  const s = max === 0 ? 0 : d / max;
  return { h, s, v: max };
}

function extractAmbientColor(imgEl) {
  try {
    const c = document.createElement('canvas');
    c.width = 16;
    c.height = 16;
    const ctx = c.getContext('2d');
    if (!ctx) return '#1a1c20';
    ctx.drawImage(imgEl, 0, 0, 16, 16);
    const data = ctx.getImageData(0, 0, 16, 16).data;
    let r = 0; let g = 0; let b = 0; let count = 0;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i + 3] < 120) continue;
      r += data[i]; g += data[i + 1]; b += data[i + 2];
      count += 1;
    }
    if (count < 20) return '#1b1d22';
    // Darken deeply (~34%) like Google Flow's calm ambient stage tint
    const dr = Math.round((r / count) * 0.34);
    const dg = Math.round((g / count) * 0.34);
    const db = Math.round((b / count) * 0.34);
    return `rgb(${Math.max(18, dr)}, ${Math.max(19, dg)}, ${Math.max(20, db)})`;
  } catch (_) {
    return '#1a1c20';
  }
}

function guessAspectRatio(w, h, fallback = '16:9') {
  if (!w || !h) return fallback;
  const r = w / h;
  const opts = [
    ['16:9', 16 / 9], ['4:3', 4 / 3], ['1:1', 1], ['3:4', 3 / 4], ['9:16', 9 / 16],
  ];
  let best = fallback;
  let bestDiff = Infinity;
  for (const [label, val] of opts) {
    const d = Math.abs(val - r);
    if (d < bestDiff) { bestDiff = d; best = label; }
  }
  return best;
}

function triggerBrowserDownload(url, filename = '') {
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export function pickAndOpenLocalImageEditor({ flowAccountEmail = null } = {}) {
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = 'image/png,image/jpeg,image/webp';
  input.onchange = () => {
    const file = input.files && input.files[0];
    if (!file) return;
    openImageEditorModal({ file, flowAccountEmail });
  };
  input.click();
}

export function openImageEditorModal(opts = {}) {
  const prev = document.getElementById('image-editor-modal');
  if (prev) prev.remove();

  const initialEmail = opts.flowAccountEmail || (window.currentFlowAccount && window.currentFlowAccount.email) || null;
  const initialUltra = isUltraFlowAccount(initialEmail);

  const state = {
    steps: [],              // [{ label, mode, url, path, sourceUrl, mediaId, workflowId, width, height, aspectRatio, objects }]
    activeIdx: -1,
    selectMode: true,
    selectedObjId: null,    // single focused object like Google Flow (with inline bar)
    objectTool: 'edit',     // 'edit' | 'color'
    hoveredObjId: null,
    showHistory: true,
    showDownloadMenu: false,
    showResPopover: false,
    busyText: '',
    inlinePrompt: '',
    globalPrompt: '',
    hsv: hexToHsv('#10B981'),
    colorHex: '#10B981',
    resolution: initialUltra ? '2k' : '1k',
    itemId: opts.itemId != null ? opts.itemId : null,
    origPrompt: (opts.prompt || '').trim(),
    title: (opts.prompt || '').trim().slice(0, 48) || (opts.file ? opts.file.name : 'Chỉnh sửa ảnh'),
    accountEmail: initialEmail,
    tier: initialUltra ? 'ULTRA' : 'FREE',
    isUltra: initialUltra,
    closed: false,
  };

  if (opts.url) {
    state.steps.push({
      label: 'Ảnh gốc',
      mode: 'original',
      url: opts.url,
      path: opts.path || null,
      sourceUrl: null,
      mediaId: opts.mediaId || null,
      workflowId: opts.workflowId || null,
      width: opts.width || 0,
      height: opts.height || 0,
      aspectRatio: opts.aspectRatio || '16:9',
      objects: null,
    });
    state.activeIdx = 0;
  }

  function currentStep() {
    return state.activeIdx >= 0 ? state.steps[state.activeIdx] : null;
  }

  function activeObject() {
    const step = currentStep();
    if (!step || !Array.isArray(step.objects) || !state.selectedObjId) return null;
    return step.objects.find(o => o.id === state.selectedObjId) || null;
  }

  function updateAccountTier(res) {
    if (!res) return;
    if (res.account_email) state.accountEmail = res.account_email;
    if (res.tier) state.tier = String(res.tier).toUpperCase();
    if (typeof res.is_ultra === 'boolean') state.isUltra = res.is_ultra;
    else if (state.tier === 'ULTRA') state.isUltra = true;
    if (state.isUltra && state.resolution === '1k' && state.steps.length <= 1) {
      state.resolution = '2k';
    }
  }

  // ── Root Layout (Full-Screen Flow Canvas) ─────────────────
  const topbar = el('div', { class: 'ie-topbar' });
  const leftRail = el('div', { class: 'ie-left-rail' });
  const stageWrap = el('div', { class: 'ie-stage-wrap' });
  const bottomBarWrap = el('div', { style: { width: '100%', display: 'flex', justifyContent: 'center' } });
  const mainCol = el('div', { class: 'ie-main-col' }, leftRail, stageWrap, bottomBarWrap);
  const historyRail = el('div', { class: 'ie-history-rail' });
  const workspace = el('div', { class: 'ie-workspace' }, mainCol, historyRail);
  const busyEl = el('div', { class: 'ie-busy', style: { display: 'none' } });

  const backdrop = el('div', { id: 'image-editor-modal', class: 'ie-backdrop' }, topbar, workspace, busyEl);

  function closeModal() {
    if (state.closed) return;
    state.closed = true;
    document.removeEventListener('keydown', onKeyDown);
    document.removeEventListener('click', onGlobalClick);
    backdrop.remove();
  }

  function onGlobalClick(e) {
    if (state.showDownloadMenu && !e.target.closest('.ie-menu-anchor')) {
      state.showDownloadMenu = false;
      renderTopbar();
    }
    if (state.showResPopover && !e.target.closest('.ie-model-pill-wrap')) {
      state.showResPopover = false;
      renderBottomBar();
    }
  }

  function onKeyDown(e) {
    if (e.key !== 'Escape') return;
    if (document.getElementById('compare-viewer')) return;
    if (state.showDownloadMenu || state.showResPopover) {
      state.showDownloadMenu = false;
      state.showResPopover = false;
      renderTopbar();
      renderBottomBar();
      return;
    }
    if (state.selectedObjId) {
      state.selectedObjId = null;
      state.inlinePrompt = '';
      renderStage();
      renderLeftRail();
      renderBottomBar();
      return;
    }
    if (!state.busyText) closeModal();
  }

  document.addEventListener('keydown', onKeyDown);
  document.addEventListener('click', onGlobalClick);
  document.body.appendChild(backdrop);

  function setBusy(text) {
    state.busyText = text || '';
    if (state.busyText) {
      clear(busyEl);
      busyEl.appendChild(el('div', { class: 'spinner' }));
      busyEl.appendChild(el('div', null, state.busyText));
      busyEl.style.display = 'flex';
    } else {
      busyEl.style.display = 'none';
    }
  }

  // ── Backend API Calls ─────────────────────────────────────
  async function uploadLocalFile(file) {
    setBusy('Đang tải ảnh lên Google Flow…');
    try {
      const res = await api.imageEditor.upload(file, state.accountEmail);
      if (state.closed) return;
      updateAccountTier(res);
      state.title = file.name || 'Ảnh tải lên';
      state.steps = [{
        label: 'Ảnh gốc',
        mode: 'original',
        url: res.url,
        path: res.path,
        sourceUrl: null,
        mediaId: res.media_id,
        workflowId: res.workflow_id || null,
        width: res.width || 0,
        height: res.height || 0,
        aspectRatio: res.aspect_ratio || guessAspectRatio(res.width, res.height),
        objects: null,
      }];
      state.activeIdx = 0;
      state.itemId = null;
      state.selectedObjId = null;
      renderAll();
      await scanObjectsForActiveStep({ silent: true });
    } catch (e) {
      if (!state.closed) {
        toast(`Tải ảnh lên lỗi: ${e.message}`, 'error');
        setBusy('');
        renderAll();
      }
    }
  }

  async function scanObjectsForActiveStep({ silent = false } = {}) {
    const step = currentStep();
    if (!step) return;
    setBusy('Đang nhận diện vật thể trên ảnh…');
    try {
      const res = await api.imageEditor.detect({
        media_id: step.mediaId || null,
        item_id: state.activeIdx === 0 ? state.itemId : null,
        workflow_id: step.workflowId || null,
        flow_account_email: state.accountEmail,
      });
      if (state.closed) return;
      updateAccountTier(res);
      if (res.media_id) step.mediaId = res.media_id;
      if (res.workflow_id) step.workflowId = res.workflow_id;
      step.objects = Array.isArray(res.objects) ? res.objects : [];
      state.selectedObjId = null;
      if (!silent) {
        toast(
          step.objects.length
            ? `Đã nhận diện ${step.objects.length} vật thể — di chuột lên ảnh để chọn`
            : 'Chưa nhận diện được vật thể riêng — bạn có thể nhập mô tả chỉnh sửa bên dưới.',
          step.objects.length ? 'success' : 'info',
        );
      }
    } catch (e) {
      if (!state.closed) {
        step.objects = step.objects || [];
        toast(`Quét vật thể lỗi: ${e.message}`, 'warning');
      }
    } finally {
      if (!state.closed) {
        setBusy('');
        renderAll();
      }
    }
  }

  async function applyEdit(mode, { customPrompt = '', targetObj = null } = {}) {
    const step = currentStep();
    if (!step || !step.mediaId) {
      return toast('Ảnh chưa sẵn sàng — bấm nút quét lại ở cạnh trái trước.', 'warning');
    }
    const obj = targetObj || activeObject();
    const selList = obj ? [obj] : [];

    let apiMode = mode;
    let promptToSend = customPrompt;
    if (mode === 'remove') {
      if (!obj) return toast('Chọn 1 vật thể để xóa.', 'warning');
      apiMode = 'prompt';
      promptToSend = `Completely remove the ${obj.label} and seamlessly reconstruct the natural background behind it`;
    } else if (mode === 'isolate' || mode === 'recolor') {
      if (!obj) return toast('Hãy bấm chọn 1 vật thể trên ảnh trước.', 'warning');
    } else if (mode === 'prompt') {
      promptToSend = (customPrompt || '').trim();
      if (!promptToSend) return toast('Hãy nhập nội dung muốn chỉnh sửa.', 'warning');
    }

    const busyLabels = {
      isolate: `Đang tách nền "${obj ? obj.label : ''}" (PNG trong suốt)…`,
      recolor: `Đang đổi màu "${obj ? obj.label : ''}" sang ${state.colorHex}…`,
      remove: `Đang xóa "${obj ? obj.label : ''}" khỏi ảnh…`,
      prompt: 'Đang chỉnh sửa ảnh bằng Nano Banana 3…',
    };
    setBusy(busyLabels[mode] || 'Đang chỉnh sửa ảnh…');
    try {
      const res = await api.imageEditor.apply({
        media_id: step.mediaId,
        workflow_id: step.workflowId || null,
        mode: apiMode,
        selected_objects: selList.length ? selList : null,
        color_hex: apiMode === 'recolor' ? state.colorHex.toUpperCase() : null,
        prompt: apiMode === 'prompt' ? promptToSend : '',
        aspect_ratio: step.aspectRatio || guessAspectRatio(step.width, step.height),
        image_resolution: state.resolution || '2k',
        flow_account_email: state.accountEmail,
      });
      if (state.closed) return;
      updateAccountTier(res);

      const labelMap = {
        isolate: `Tách nền · ${obj ? obj.label : 'PNG'}`,
        recolor: `Đổi màu ${state.colorHex}`,
        remove: `Xóa · ${obj ? obj.label : ''}`,
        prompt: (customPrompt || '').trim().slice(0, 26) || 'Sửa ảnh AI',
      };

      state.steps.push({
        label: labelMap[mode] || 'Đã sửa',
        mode,
        url: `${res.url}?v=${Date.now()}`,
        path: res.path,
        sourceUrl: step.url,
        mediaId: res.media_id,
        workflowId: res.workflow_id || step.workflowId || null,
        width: res.width || step.width || 0,
        height: res.height || step.height || 0,
        aspectRatio: guessAspectRatio(res.width, res.height, step.aspectRatio),
        objects: null,
      });
      state.activeIdx = state.steps.length - 1;
      state.selectedObjId = null;
      state.inlinePrompt = '';
      if (mode === 'prompt' && !obj) state.globalPrompt = '';
      renderAll();
      await scanObjectsForActiveStep({ silent: true });
    } catch (e) {
      if (!state.closed) {
        toast(`Chỉnh sửa thất bại: ${e.message}`, 'error');
        setBusy('');
        renderAll();
      }
    }
  }

  async function runUpscaleAndDownload(resolution) {
    const step = currentStep();
    if (!step || !step.mediaId) return toast('Ảnh chưa sẵn sàng để nâng cấp.', 'warning');
    const resUpper = resolution.toUpperCase();
    state.showDownloadMenu = false;
    renderTopbar();
    setBusy(`Đang nâng cấp ảnh lên ${resUpper}…`);
    try {
      const res = await api.imageEditor.upscale({
        media_id: step.mediaId,
        resolution,
        current_path: step.path || null,
        flow_account_email: state.accountEmail,
      });
      if (state.closed) return;
      updateAccountTier(res);
      const freshUrl = `${res.url}?v=${Date.now()}`;
      state.steps.push({
        label: `Upscale ${resUpper}`,
        mode: `upscale_${resolution}`,
        url: freshUrl,
        path: res.path,
        sourceUrl: step.url,
        mediaId: res.media_id || step.mediaId,
        workflowId: res.workflow_id || step.workflowId || null,
        width: res.width || 0,
        height: res.height || 0,
        aspectRatio: guessAspectRatio(res.width, res.height, step.aspectRatio),
        objects: step.objects ? step.objects.slice() : null,
      });
      state.activeIdx = state.steps.length - 1;
      state.selectedObjId = null;
      toast(`Đã nâng cấp ${resUpper} (${res.width}×${res.height}) — đang tải về máy…`, 'success');
      triggerBrowserDownload(res.url, `redone_${resolution}.jpg`);
    } catch (e) {
      if (!state.closed) toast(`Nâng cấp ${resUpper} thất bại: ${e.message}`, 'error');
    } finally {
      if (!state.closed) {
        setBusy('');
        renderAll();
      }
    }
  }

  async function commitAndClose() {
    const step = currentStep();
    if (state.itemId == null || state.activeIdx <= 0 || !step || !step.path) {
      closeModal();
      return;
    }
    setBusy('Đang lưu phiên bản đã sửa vào thẻ ảnh gốc…');
    try {
      const res = await api.imageEditor.commit({
        item_id: state.itemId,
        edited_path: step.path,
        edited_media_id: step.mediaId || null,
        edited_workflow_id: step.workflowId || null,
      });
      if (state.closed) return;
      toast('Đã lưu ảnh đã chỉnh sửa vào thẻ gốc!', 'success');
      if (typeof opts.onCommitted === 'function') opts.onCommitted(res);
      closeModal();
    } catch (e) {
      if (!state.closed) {
        toast(`Lưu vào thẻ gốc lỗi: ${e.message}`, 'error');
        setBusy('');
        renderAll();
      }
    }
  }

  function sendCurrentToI2V() {
    const step = currentStep();
    if (!step || !step.path) return toast('Chưa có ảnh để gửi sang Tạo Video.', 'warning');
    sessionStorage.setItem('inject_i2v', JSON.stringify([{
      prompt: state.origPrompt || state.globalPrompt || '',
      path: step.path,
      url: (step.url || '').split('?')[0],
      name: 'edited_image',
    }]));
    closeModal();
    if (window.__app && window.__app.navigate) window.__app.navigate('content');
    toast('Đã gửi ảnh sang tab Tạo Video (I2V)', 'success');
  }

  // ── 2D Flow Color Picker Builder (Saturation/Brightness + Hue + Hex + EyeDropper + Done) ──
  function buildColorPickerPopover(obj) {
    const sbBox = el('div', { class: 'ie-cp-sb' });
    const sbWhite = el('div', { class: 'ie-cp-sb-white' });
    const sbBlack = el('div', { class: 'ie-cp-sb-black' });
    const sbThumb = el('div', { class: 'ie-cp-sb-thumb' });
    sbBox.append(sbWhite, sbBlack, sbThumb);

    const hueTrack = el('div', { class: 'ie-cp-hue' });
    const hueThumb = el('div', { class: 'ie-cp-hue-thumb' });
    hueTrack.appendChild(hueThumb);

    const swatchEl = el('span', { class: 'ie-cp-swatch' });
    const hexInput = el('input', {
      type: 'text',
      class: 'ie-cp-hex-input',
      maxLength: 7,
      value: state.colorHex,
    });

    function syncVisuals() {
      const pureHue = hsvToHex(state.hsv.h, 1, 1);
      state.colorHex = hsvToHex(state.hsv.h, state.hsv.s, state.hsv.v);
      sbBox.style.background = pureHue;
      sbThumb.style.left = `${state.hsv.s * 100}%`;
      sbThumb.style.top = `${(1 - state.hsv.v) * 100}%`;
      sbThumb.style.background = state.colorHex;
      hueThumb.style.left = `${(state.hsv.h / 360) * 100}%`;
      hueThumb.style.background = pureHue;
      swatchEl.style.background = state.colorHex;
      if (document.activeElement !== hexInput) hexInput.value = state.colorHex;
    }

    function updateSBFromEvent(e) {
      const r = sbBox.getBoundingClientRect();
      state.hsv.s = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
      state.hsv.v = Math.max(0, Math.min(1, 1 - (e.clientY - r.top) / r.height));
      syncVisuals();
    }

    function updateHueFromEvent(e) {
      const r = hueTrack.getBoundingClientRect();
      state.hsv.h = Math.max(0, Math.min(359.9, ((e.clientX - r.left) / r.width) * 360));
      syncVisuals();
    }

    function attachDrag(target, handler) {
      target.addEventListener('pointerdown', (e) => {
        e.preventDefault();
        e.stopPropagation();
        target.setPointerCapture(e.pointerId);
        handler(e);
        const onMove = (ev) => handler(ev);
        const onUp = () => {
          target.removeEventListener('pointermove', onMove);
          target.removeEventListener('pointerup', onUp);
          target.removeEventListener('pointercancel', onUp);
        };
        target.addEventListener('pointermove', onMove);
        target.addEventListener('pointerup', onUp);
        target.addEventListener('pointercancel', onUp);
      });
    }
    attachDrag(sbBox, updateSBFromEvent);
    attachDrag(hueTrack, updateHueFromEvent);

    hexInput.addEventListener('input', (e) => {
      const raw = e.target.value.trim().toUpperCase();
      if (/^#?[0-9A-F]{6}$/.test(raw)) {
        const full = raw.startsWith('#') ? raw : `#${raw}`;
        state.hsv = hexToHsv(full);
        state.colorHex = full;
        syncVisuals();
      }
    });
    hexInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') applyEdit('recolor', { targetObj: obj });
    });

    const eyeBtn = el('button', {
      type: 'button',
      class: 'ie-cp-eye-btn',
      title: 'Hút màu trực tiếp từ màn hình',
      onclick: async (e) => {
        e.stopPropagation();
        if (typeof window.EyeDropper === 'function') {
          try {
            const ed = new window.EyeDropper();
            const picked = await ed.open();
            if (picked && picked.sRGBHex) {
              state.hsv = hexToHsv(picked.sRGBHex);
              syncVisuals();
            }
          } catch (_) { /* cancelled */ }
        } else {
          toast('Trình duyệt không hỗ trợ ống hút màu — hãy kéo trên bảng màu hoặc nhập mã #HEX.', 'info');
        }
      },
    }, flowSvg('eyedropper', 16));

    const doneBtn = el('button', {
      type: 'button',
      class: 'ie-cp-done-btn',
      onclick: (e) => {
        e.stopPropagation();
        applyEdit('recolor', { targetObj: obj });
      },
    }, 'Xong');

    const pop = el('div', { class: 'ie-color-popover' },
      sbBox,
      hueTrack,
      el('div', { class: 'ie-cp-bottom' },
        el('div', { class: 'ie-cp-hex-box' }, swatchEl, hexInput),
        eyeBtn,
        doneBtn,
      ),
    );
    pop.addEventListener('click', (e) => e.stopPropagation());
    syncVisuals();
    return pop;
  }

  // ── Renderers ─────────────────────────────────────────────
  function renderTopbar() {
    clear(topbar);
    const step = currentStep();
    const canCompare = state.steps.length >= 2 && state.activeIdx > 0;

    const leftGroup = el('div', { class: 'ie-topbar-left' },
      el('button', {
        type: 'button',
        class: 'ie-icon-btn',
        title: 'Quay lại',
        onclick: closeModal,
      }, flowSvg('back', 19)),
      el('span', { class: 'ie-title', title: state.title }, state.title),
      step && step.width && step.height
        ? el('span', { class: 'ie-meta-pill' }, `${step.width} × ${step.height}`)
        : null,
      state.isUltra
        ? el('span', { class: 'ie-badge-ultra', title: `Google AI Ultra (${state.accountEmail || ''})` }, 'ULTRA')
        : null,
    );

    // Download & 4K/8K Upscale Popover Menu (matches Google Flow step_34)
    const dlMenuWrap = el('div', { class: 'ie-menu-anchor' },
      el('button', {
        type: 'button',
        class: 'ie-icon-btn',
        title: 'Tải ảnh / Nâng cấp 4K · 8K',
        disabled: !step || !!state.busyText,
        onclick: (e) => {
          e.stopPropagation();
          state.showDownloadMenu = !state.showDownloadMenu;
          renderTopbar();
        },
      }, flowSvg('download', 18)),
    );
    if (state.showDownloadMenu && step) {
      const curLabel = step.width >= 8000 ? '8K' : step.width >= 3600 ? '4K' : '2K';
      const menu = el('div', { class: 'ie-popover-menu' },
        el('button', {
          type: 'button',
          class: 'ie-menu-item',
          onclick: () => {
            state.showDownloadMenu = false;
            renderTopbar();
            triggerBrowserDownload(step.url, '');
            toast('Đang tải ảnh về máy…', 'info');
          },
        },
          el('span', { class: 'ie-menu-item-title' }, curLabel),
          el('span', { class: 'ie-menu-item-sub' }, `Tải ảnh hiện tại (${step.width || '?'}×${step.height || '?'})`),
        ),
        el('button', {
          type: 'button',
          class: 'ie-menu-item',
          disabled: !step.mediaId,
          onclick: () => runUpscaleAndDownload('4k'),
        },
          el('span', { class: 'ie-menu-item-title' }, '4K'),
          el('span', { class: 'ie-menu-item-sub' }, 'Nâng cấp 4K'),
        ),
        state.isUltra
          ? el('button', {
              type: 'button',
              class: 'ie-menu-item',
              disabled: !step.mediaId,
              onclick: () => runUpscaleAndDownload('8k'),
            },
              el('span', { class: 'ie-menu-item-title' }, '8K', el('span', { class: 'ie-badge-ultra', style: { height: '18px', fontSize: '9.5px' } }, 'ULTRA')),
              el('span', { class: 'ie-menu-item-sub' }, 'Nâng cấp 8K gốc (Google Flow)'),
            )
          : null,
      );
      menu.addEventListener('click', (e) => e.stopPropagation());
      dlMenuWrap.appendChild(menu);
    }

    const doneLabel = (state.itemId != null && state.activeIdx > 0) ? 'Lưu & Xong' : 'Xong';
    const rightGroup = el('div', { class: 'ie-topbar-right' },
      el('button', {
        type: 'button',
        class: 'ie-icon-btn',
        title: 'Mở ảnh khác từ máy tính',
        disabled: !!state.busyText,
        onclick: () => {
          const fi = document.createElement('input');
          fi.type = 'file';
          fi.accept = 'image/png,image/jpeg,image/webp';
          fi.onchange = () => { if (fi.files && fi.files[0]) uploadLocalFile(fi.files[0]); };
          fi.click();
        },
      }, flowSvg('upload', 18)),
      canCompare
        ? el('button', {
            type: 'button',
            class: 'ie-icon-btn',
            title: 'So sánh trước / sau',
            onclick: () => openCompareViewer({
              beforeUrl: state.steps[0].url,
              afterUrl: step.url,
              beforeLabel: 'Ảnh gốc',
              afterLabel: step.label || 'Đã sửa',
              downloadUrl: step.url,
              title: `So sánh: Ảnh gốc → ${step.label}`,
            }),
          }, flowSvg('compare', 18))
        : null,
      step && step.path
        ? el('button', {
            type: 'button',
            class: 'ie-pill-btn',
            title: 'Chuyển ảnh hiện tại sang tab Tạo Video (I2V)',
            onclick: sendCurrentToI2V,
          }, flowSvg('video', 15), 'Tạo Video')
        : null,
      dlMenuWrap,
      el('button', {
        type: 'button',
        class: 'ie-pill-btn',
        onclick: () => {
          state.showHistory = !state.showHistory;
          backdrop.classList.toggle('is-history-hidden', !state.showHistory);
          renderTopbar();
        },
      }, flowSvg('history', 16), state.showHistory ? 'Ẩn lịch sử' : `Lịch sử (${state.steps.length})`),
      el('button', {
        type: 'button',
        class: 'ie-done-btn',
        disabled: !!state.busyText,
        onclick: commitAndClose,
      }, doneLabel),
    );

    topbar.append(leftGroup, rightGroup);
  }

  function renderLeftRail() {
    clear(leftRail);
    leftRail.classList.toggle('is-dimmed', !!state.selectedObjId);
    const step = currentStep();

    leftRail.append(
      el('button', {
        type: 'button',
        class: `ie-tool-btn${state.selectMode ? ' is-active' : ''}`,
        title: state.selectMode ? 'Đang bật chế độ chọn vật thể trên ảnh' : 'Bật chọn vật thể trên ảnh',
        onclick: () => {
          state.selectMode = !state.selectMode;
          if (!state.selectMode) state.selectedObjId = null;
          renderLeftRail();
          renderStage();
        },
      }, flowSvg('selectSpark', 19)),
      el('button', {
        type: 'button',
        class: 'ie-tool-btn',
        title: 'Quét lại vật thể trên ảnh hiện tại',
        disabled: !step || !!state.busyText,
        onclick: () => scanObjectsForActiveStep({ silent: false }),
      }, flowSvg('refresh', 18)),
    );
  }

  function renderStage() {
    clear(stageWrap);
    const step = currentStep();
    if (!step) {
      stageWrap.appendChild(el('div', {
        style: { color: 'rgba(255,255,255,0.65)', fontSize: '14px' },
      }, 'Bấm biểu tượng tải lên ở góc trên để mở ảnh từ máy tính'));
      return;
    }

    const frame = el('div', {
      class: `ie-canvas-frame${step.mode === 'isolate' ? ' is-cutout' : ''}`,
    });
    const imgEl = el('img', {
      class: 'ie-canvas-img',
      src: step.url,
      alt: step.label || 'Preview',
    });
    imgEl.addEventListener('load', () => {
      if (!step.width && imgEl.naturalWidth) {
        step.width = imgEl.naturalWidth;
        step.height = imgEl.naturalHeight;
        step.aspectRatio = guessAspectRatio(step.width, step.height, step.aspectRatio);
        renderTopbar();
      }
      // Match Google Flow's calm ambient canvas color extracted from the image
      if (step.mode !== 'isolate') {
        backdrop.style.setProperty('--ie-ambient', extractAmbientColor(imgEl));
      }
    });
    imgEl.addEventListener('click', () => {
      if (state.selectedObjId) {
        state.selectedObjId = null;
        state.inlinePrompt = '';
        renderStage();
        renderLeftRail();
        renderBottomBar();
      }
    });
    frame.appendChild(imgEl);

    // Interactive frosted bounding boxes (Google Flow style)
    if (state.selectMode && Array.isArray(step.objects) && step.objects.length) {
      const layer = el('div', { class: 'ie-bbox-layer' });
      const sorted = [...step.objects].sort((a, b) => {
        const areaA = Math.max(1, (a.box[2] - a.box[0]) * (a.box[3] - a.box[1]));
        const areaB = Math.max(1, (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]));
        return areaB - areaA;
      });

      for (const obj of sorted) {
        const [ymin, xmin, ymax, xmax] = obj.box;
        const isSel = state.selectedObjId === obj.id;
        const isHov = state.hoveredObjId === obj.id && !state.selectedObjId;
        const boxEl = el('div', {
          class: `ie-bbox${isSel ? ' is-selected' : ''}${isHov ? ' is-hover' : ''}`,
          'data-obj-id': obj.id,
          style: {
            top: `${Math.max(0, Math.min(100, ymin / 10))}%`,
            left: `${Math.max(0, Math.min(100, xmin / 10))}%`,
            height: `${Math.max(2, Math.min(100, (ymax - ymin) / 10))}%`,
            width: `${Math.max(2, Math.min(100, (xmax - xmin) / 10))}%`,
            // Dim non-selected boxes while an object is selected so floating bar stays uninterrupted
            pointerEvents: state.selectedObjId && !isSel ? 'none' : 'auto',
          },
          onclick: (e) => {
            e.stopPropagation();
            if (state.selectedObjId === obj.id) return;
            state.selectedObjId = obj.id;
            state.objectTool = 'edit';
            state.inlinePrompt = '';
            renderStage();
            renderLeftRail();
            renderBottomBar();
          },
        }, el('span', { class: 'ie-bbox-pill' }, obj.label));

        if (isSel) {
          boxEl.append(
            el('span', { class: 'ie-handle ie-handle-tl' }),
            el('span', { class: 'ie-handle ie-handle-tr' }),
            el('span', { class: 'ie-handle ie-handle-bl' }),
            el('span', { class: 'ie-handle ie-handle-br' }),
          );
        }
        layer.appendChild(boxEl);
      }

      // Floating 4-pill Quick Action Bar + Inline Prompt / 2D Color Picker
      const selObj = activeObject();
      if (selObj) {
        const [ymin, xmin, , xmax] = selObj.box;
        const centerXPct = Math.max(22, Math.min(78, ((xmin + xmax) / 2) / 10));
        // Anchor just above object top; clamp near top edge so toolbar never clips off screen
        const barTopPct = Math.max(2, Math.min(62, (ymin / 10) - 8));

        const overlay = el('div', {
          class: 'ie-sel-overlay',
          style: {
            left: `${centerXPct}%`,
            top: `${barTopPct}%`,
            transform: 'translateX(-50%)',
          },
        });

        const bar = el('div', { class: 'ie-sel-bar' },
          el('button', {
            type: 'button',
            class: `ie-sel-pill${state.objectTool === 'edit' ? ' is-active' : ''}`,
            title: `Sửa "${selObj.label}" bằng mô tả`,
            onclick: (e) => {
              e.stopPropagation();
              state.objectTool = 'edit';
              renderStage();
            },
          }, flowSvg('pencil', 18)),
          el('button', {
            type: 'button',
            class: 'ie-sel-pill',
            title: `Tách nền giữ "${selObj.label}" (PNG trong suốt)`,
            disabled: !!state.busyText,
            onclick: (e) => {
              e.stopPropagation();
              applyEdit('isolate', { targetObj: selObj });
            },
          }, flowSvg('extract', 19)),
          el('button', {
            type: 'button',
            class: `ie-sel-pill${state.objectTool === 'color' ? ' is-active' : ''}`,
            title: `Đổi màu "${selObj.label}"`,
            onclick: (e) => {
              e.stopPropagation();
              state.objectTool = 'color';
              renderStage();
            },
          }, flowSvg('palette', 19)),
          el('button', {
            type: 'button',
            class: 'ie-sel-pill',
            title: `Xóa "${selObj.label}" khỏi ảnh`,
            disabled: !!state.busyText,
            onclick: (e) => {
              e.stopPropagation();
              applyEdit('remove', { targetObj: selObj });
            },
          }, flowSvg('trash', 18)),
        );
        overlay.appendChild(bar);

        if (state.objectTool === 'color') {
          overlay.appendChild(buildColorPickerPopover(selObj));
        } else {
          const ta = el('textarea', {
            class: 'ie-inline-textarea',
            rows: 2,
            placeholder: `Mô tả thay đổi cho ${selObj.label}…`,
            oninput: (e) => {
              state.inlinePrompt = e.target.value;
              sendBtn.classList.toggle('is-ready', !!state.inlinePrompt.trim());
              sendBtn.disabled = !state.inlinePrompt.trim() || !!state.busyText;
            },
          });
          ta.value = state.inlinePrompt;
          ta.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              if (state.inlinePrompt.trim()) applyEdit('prompt', { customPrompt: state.inlinePrompt, targetObj: selObj });
            }
          });
          const sendBtn = el('button', {
            type: 'button',
            class: `ie-send-circle${state.inlinePrompt.trim() ? ' is-ready' : ''}`,
            disabled: !state.inlinePrompt.trim() || !!state.busyText,
            title: 'Áp dụng chỉnh sửa',
            onclick: (e) => {
              e.stopPropagation();
              applyEdit('prompt', { customPrompt: state.inlinePrompt, targetObj: selObj });
            },
          }, flowSvg('arrowRight', 16));

          const inlineBox = el('div', { class: 'ie-inline-prompt' },
            el('div', { class: 'ie-inline-prompt-row' },
              ta,
              el('button', {
                type: 'button',
                class: 'ie-icon-btn',
                style: { width: '28px', height: '28px' },
                title: 'Bỏ chọn vật thể',
                onclick: (e) => {
                  e.stopPropagation();
                  state.selectedObjId = null;
                  state.inlinePrompt = '';
                  renderStage();
                  renderLeftRail();
                  renderBottomBar();
                },
              }, flowSvg('close', 15)),
            ),
            el('div', { class: 'ie-inline-prompt-foot' },
              el('span', { style: { fontSize: '11.5px', color: 'rgba(255,255,255,0.55)' } }, selObj.label),
              sendBtn,
            ),
          );
          inlineBox.addEventListener('click', (e) => e.stopPropagation());
          overlay.appendChild(inlineBox);
          requestAnimationFrame(() => { if (ta.isConnected) ta.focus(); });
        }

        layer.appendChild(overlay);
      }

      frame.appendChild(layer);
    }

    stageWrap.appendChild(frame);
  }

  function renderBottomBar() {
    clear(bottomBarWrap);
    const step = currentStep();
    const objs = (step && Array.isArray(step.objects)) ? step.objects : [];

    const sendBtn = el('button', {
      type: 'button',
      class: `ie-send-circle${state.globalPrompt.trim() ? ' is-ready' : ''}`,
      disabled: !state.globalPrompt.trim() || !step || !!state.busyText,
      title: 'Áp dụng chỉnh sửa toàn ảnh',
      onclick: () => applyEdit('prompt', { customPrompt: state.globalPrompt }),
    }, flowSvg('arrowRight', 16));

    const ta = el('textarea', {
      class: 'ie-bottom-textarea',
      rows: 1,
      placeholder: 'Bạn muốn chỉnh sửa gì trên ảnh này?',
      oninput: (e) => {
        state.globalPrompt = e.target.value;
        sendBtn.classList.toggle('is-ready', !!state.globalPrompt.trim());
        sendBtn.disabled = !state.globalPrompt.trim() || !step || !!state.busyText;
      },
    });
    ta.value = state.globalPrompt;
    ta.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        if (state.globalPrompt.trim()) applyEdit('prompt', { customPrompt: state.globalPrompt });
      }
    });

    // Quick-select pills for detected objects (super handy when boxes overlap)
    const objStrip = el('div', { class: 'ie-obj-strip' },
      ...objs.map(o => el('button', {
        type: 'button',
        class: `ie-obj-pill${state.selectedObjId === o.id ? ' is-selected' : ''}`,
        onmouseenter: () => {
          if (!state.selectedObjId) {
            state.hoveredObjId = o.id;
            const target = stageWrap.querySelector(`.ie-bbox[data-obj-id="${o.id}"]`);
            if (target) target.classList.add('is-hover');
          }
        },
        onmouseleave: () => {
          if (state.hoveredObjId === o.id) {
            state.hoveredObjId = null;
            const target = stageWrap.querySelector(`.ie-bbox[data-obj-id="${o.id}"]`);
            if (target) target.classList.remove('is-hover');
          }
        },
        onclick: () => {
          state.selectMode = true;
          state.selectedObjId = state.selectedObjId === o.id ? null : o.id;
          state.objectTool = 'edit';
          state.inlinePrompt = '';
          renderStage();
          renderLeftRail();
          renderBottomBar();
        },
      }, o.label)),
    );

    const modelWrap = el('div', { class: 'ie-model-pill-wrap' },
      el('button', {
        type: 'button',
        class: 'ie-model-pill',
        title: 'Chọn độ phân giải chỉnh sửa',
        onclick: (e) => {
          e.stopPropagation();
          state.showResPopover = !state.showResPopover;
          renderBottomBar();
        },
      }, flowSvg('sliders', 13), `Nano Banana 3 · ${state.resolution.toUpperCase()}`),
      sendBtn,
    );

    if (state.showResPopover) {
      const pop = el('div', { class: 'ie-res-popover' },
        el('div', { style: { fontSize: '12px', fontWeight: 700, color: 'rgba(255,255,255,0.85)' } }, 'Độ phân giải đầu ra'),
        el('div', { class: 'ie-seg-row' },
          el('button', {
            type: 'button',
            class: `ie-seg-btn${state.resolution === '1k' ? ' is-active' : ''}`,
            onclick: () => { state.resolution = '1k'; state.showResPopover = false; renderBottomBar(); },
          }, '1K'),
          el('button', {
            type: 'button',
            class: `ie-seg-btn${state.resolution === '2k' ? ' is-active' : ''}`,
            onclick: () => { state.resolution = '2k'; state.showResPopover = false; renderBottomBar(); },
          }, '2K'),
        ),
      );
      pop.addEventListener('click', (e) => e.stopPropagation());
      modelWrap.appendChild(pop);
    }

    const bar = el('div', { class: 'ie-bottom-bar' },
      el('div', { class: 'ie-bottom-top' },
        ta,
        state.globalPrompt
          ? el('button', {
              type: 'button',
              class: 'ie-icon-btn',
              style: { width: '28px', height: '28px' },
              title: 'Xóa nội dung',
              onclick: () => { state.globalPrompt = ''; renderBottomBar(); },
            }, flowSvg('close', 15))
          : null,
      ),
      el('div', { class: 'ie-bottom-foot' }, objStrip, modelWrap),
    );
    bottomBarWrap.appendChild(bar);
  }

  function renderHistoryRail() {
    clear(historyRail);
    state.steps.forEach((st, idx) => {
      const card = el('button', {
        type: 'button',
        class: `ie-hist-card${idx === state.activeIdx ? ' is-active' : ''}`,
        disabled: !!state.busyText,
        onclick: () => {
          if (idx === state.activeIdx) return;
          state.activeIdx = idx;
          state.selectedObjId = null;
          state.inlinePrompt = '';
          renderAll();
          if (st.objects === null && st.mediaId) {
            scanObjectsForActiveStep({ silent: true });
          }
        },
      }, el('img', { class: 'ie-hist-img', src: st.url, alt: st.label }));

      const meta = el('div', { class: 'ie-hist-meta' },
        st.sourceUrl
          ? el('img', { class: 'ie-hist-src-thumb', src: st.sourceUrl, alt: 'Nguồn' })
          : null,
        el('div', { style: { minWidth: '0', display: 'flex', flexDirection: 'column', gap: '1px' } },
          el('span', { class: 'ie-hist-label' }, st.label),
          el('span', { class: 'ie-hist-sub' }, st.width && st.height ? `${st.width}×${st.height}` : ''),
        ),
      );

      const item = el('div', { class: 'ie-hist-item' }, card, meta);
      historyRail.appendChild(item);
      if (idx === state.activeIdx) {
        requestAnimationFrame(() => item.scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
      }
    });
  }

  function renderAll() {
    if (state.closed) return;
    backdrop.classList.toggle('is-history-hidden', !state.showHistory);
    renderTopbar();
    renderLeftRail();
    renderStage();
    renderBottomBar();
    renderHistoryRail();
  }

  renderAll();

  if (opts.file) {
    uploadLocalFile(opts.file);
  } else if (state.steps.length > 0) {
    scanObjectsForActiveStep({ silent: true });
  }
}
