// Shared compact reference-image tile strip with Subject / Scene / Style / Auto roles.
// Reused by both Tạo Ảnh (image.js) and Tạo Storyboard (storyboard.js) for both
// global references and per-prompt / per-scene references.
import { el, icon, toast, makeThumbnail } from './ui.js';
import { api } from './api.js';
import { openProjectMediaPicker } from './project_media_picker.js';

export const REF_ROLES = [
  { id: 'auto',    label: 'Tự do' },
  { id: 'subject', label: 'Subject' },
  { id: 'scene',   label: 'Scene' },
  { id: 'style',   label: 'Style' },
];

export function refCapForModel(model) {
  return String(model || '').toLowerCase() === 'nano_banana_3' ? 14 : 10;
}

export function normalizeRole(role) {
  const r = String(role || 'auto').trim().toLowerCase();
  return REF_ROLES.some(x => x.id === r) ? r : 'auto';
}

export function countMergedRefs(globalRefs = [], rowRefs = [], maxCount = 14) {
  const seen = new Set();
  for (const r of globalRefs || []) {
    if (r && r.path) seen.add(String(r.path).trim().toLowerCase());
  }
  for (const r of rowRefs || []) {
    if (r && r.path) seen.add(String(r.path).trim().toLowerCase());
  }
  return Math.min(seen.size, maxCount);
}

export function toApiRefItems(refs = []) {
  return (refs || [])
    .filter(r => r && r.path)
    .map(r => ({ path: r.path, role: normalizeRole(r.role) }));
}

async function uploadFilesIntoRefs(files, refs, { maxCount, replaceIdx = null, role = 'auto', onChange }) {
  const list = Array.from(files || []).filter(f => f && (!f.type || f.type.startsWith('image/')));
  if (!list.length) return;

  if (replaceIdx != null) {
    const file = list[0];
    try {
      const r = await api.content.uploadImage(file);
      const url = await makeThumbnail(file);
      const keepRole = normalizeRole(refs[replaceIdx]?.role || role);
      refs[replaceIdx] = { path: r.path, url, name: file.name, role: keepRole };
      onChange();
      toast(`Đã đổi ảnh tham chiếu "${file.name}"`, 'success');
    } catch (e) {
      toast(`Upload lỗi: ${e.message}`, 'error');
    }
    return;
  }

  const room = Math.max(0, maxCount - refs.length);
  if (room === 0) {
    toast(`Đã đủ ${maxCount} ảnh tham chiếu — xóa bớt trước khi thêm`, 'warning', 5000);
    return;
  }
  const accepted = list.slice(0, room);
  const dropped = list.length - accepted.length;
  let added = 0;
  for (const file of accepted) {
    try {
      const r = await api.content.uploadImage(file);
      const url = await makeThumbnail(file);
      refs.push({ path: r.path, url, name: file.name, role: normalizeRole(role) });
      added += 1;
    } catch (e) {
      toast(`Upload "${file.name}" lỗi: ${e.message}`, 'error');
    }
  }
  if (added > 0) {
    onChange();
    toast(`Đã thêm ${added} ảnh tham chiếu`, 'success');
  }
  if (dropped > 0) {
    toast(`Chỉ nhận tối đa ${maxCount} ảnh — đã bỏ ${dropped} ảnh thừa`, 'warning', 5000);
  }
}

/**
 * Render a compact strip of 60×60px reference tiles with 1-click Subject/Scene/Style/Auto
 * role selectors + a dashed "+" add tile (Library / Google Flow / Upload / Drag-Drop).
 */
export function renderRefRoleStrip({
  refs,
  maxCount = 14,
  compact = false,
  emptyLabel = null,
  ctaLabel = null,
  flowAccountEmail = null,
  onChange = () => {},
}) {
  const strip = el('div', { class: 'fc-ref-strip' });
  const acctEmail = flowAccountEmail || (window.currentFlowAccount && window.currentFlowAccount.email) || null;

  function openPickerFor({ replaceIdx = null } = {}) {
    const isReplace = replaceIdx != null;
    if (!isReplace && refs.length >= maxCount) {
      toast(`Đã đủ ${maxCount} ảnh tham chiếu — xóa bớt trước khi thêm`, 'warning', 5000);
      return;
    }
    openProjectMediaPicker({
      multiple: !isReplace,
      flowAccountEmail: acctEmail,
      showRoleSelect: !isReplace,
      defaultRole: 'auto',
      ctaLabel: isReplace ? 'Đổi ảnh này' : (ctaLabel || 'Thêm làm ảnh tham chiếu'),
      onPick: (items, pickedRole) => {
        if (!Array.isArray(items) || !items.length) return;
        const role = normalizeRole(pickedRole || 'auto');
        if (isReplace) {
          const it = items[0];
          const keepRole = normalizeRole(refs[replaceIdx]?.role || role);
          refs[replaceIdx] = {
            path: it.path,
            url: it.url,
            name: it.name || 'image',
            role: keepRole,
          };
          onChange();
          toast('Đã đổi ảnh tham chiếu', 'success');
          return;
        }
        const room = Math.max(0, maxCount - refs.length);
        const accepted = items.slice(0, room);
        const dropped = items.length - accepted.length;
        for (const it of accepted) {
          refs.push({
            path: it.path,
            url: it.url,
            name: it.name || 'image',
            role: normalizeRole(it.role || role),
          });
        }
        onChange();
        if (accepted.length > 0) toast(`Đã thêm ${accepted.length} ảnh tham chiếu`, 'success');
        if (dropped > 0) toast(`Chỉ nhận tối đa ${maxCount} ảnh — đã bỏ ${dropped} ảnh thừa`, 'warning', 5000);
      },
      onUploadFiles: (files, pickedRole) => {
        uploadFilesIntoRefs(files, refs, {
          maxCount,
          replaceIdx,
          role: normalizeRole(pickedRole || 'auto'),
          onChange,
        });
      },
    });
  }

  (refs || []).forEach((ref, idx) => {
    if (!ref) return;
    const role = normalizeRole(ref.role);
    const wrap = el('div', { class: 'fc-frame-slot-wrap' });

    const roleSelect = el('select', {
      class: `fc-ref-role-sel role-${role}`,
      title: 'Chọn vai trò: Tự do / Subject (Chủ thể) / Scene (Bối cảnh) / Style (Phong cách)',
      onclick: (e) => e.stopPropagation(),
      onchange: (e) => {
        e.stopPropagation();
        ref.role = normalizeRole(e.target.value);
        onChange();
      },
    }, ...REF_ROLES.map(ro => el('option', { value: ro.id }, ro.label)));
    roleSelect.value = role;

    const tile = el('div', { class: `fc-ref-tile role-ring-${role}` },
      el('button', {
        type: 'button',
        class: 'fc-ref-tile-imgbtn',
        title: `${ref.name || 'Ảnh tham chiếu'} — Bấm vào hình để đổi ảnh khác`,
        onclick: () => openPickerFor({ replaceIdx: idx }),
      }, el('img', { src: ref.url, alt: ref.name || 'ref' })),
      roleSelect,
    );

    const rmBtn = el('button', {
      type: 'button',
      class: 'fc-frame-clear',
      title: 'Gỡ ảnh tham chiếu này',
      onclick: (e) => {
        e.stopPropagation();
        refs.splice(idx, 1);
        onChange();
      },
    }, icon('x', 10));

    wrap.append(tile, rmBtn);
    strip.appendChild(wrap);
  });

  if (refs.length < maxCount) {
    const addWrap = el('div', { class: 'fc-frame-slot-wrap' });
    const addBtn = el('button', {
      type: 'button',
      class: 'fc-frame-slot is-empty',
      title: 'Thêm ảnh tham chiếu (Thư viện / Google Flow / Đã tải lên / Tải từ máy) hoặc kéo-thả ảnh vào đây',
      onclick: () => openPickerFor({ replaceIdx: null }),
    },
      icon('plus', 14),
      el('span', { class: 'fc-frame-empty-lbl' }, emptyLabel || (compact ? 'Ảnh' : 'Thêm')),
    );
    addWrap.addEventListener('dragover', (e) => {
      e.preventDefault();
      addWrap.classList.add('is-dragover');
    });
    addWrap.addEventListener('dragleave', () => addWrap.classList.remove('is-dragover'));
    addWrap.addEventListener('drop', (e) => {
      e.preventDefault();
      addWrap.classList.remove('is-dragover');
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        uploadFilesIntoRefs(e.dataTransfer.files, refs, { maxCount, role: 'auto', onChange });
      }
    });
    addWrap.appendChild(addBtn);
    strip.appendChild(addWrap);
  }

  return strip;
}
