// Project Media Picker — Google Flow-style 3-column asset picker modal.
// Loads existing images from BOTH local RedOne projects (Tạo Ảnh / Storyboard / Sửa AI)
// and live Google Flow projects (UpteDb + Zzl0ze), with search, sort, preview, and multi-select.
import { el, clear, icon, toast } from './ui.js';
import { api } from './api.js';

const CATEGORIES = [
  { id: 'all',        label: 'Tất cả',          ic: 'apps' },
  { id: 'generated',  label: 'Tạo Ảnh / SB',    ic: 'image' },
  { id: 'edited',     label: 'Ảnh đã sửa AI',   ic: 'wand' },
  { id: 'flow',       label: 'Google Flow',     ic: 'sparkles' },
  { id: 'uploaded',   label: 'Đã tải lên',      ic: 'upload' },
];

/**
 * Open the Google Flow-style Project Media Picker modal.
 *
 * @param {Object} opts
 * @param {boolean} [opts.multiple=true]           - allow selecting multiple images
 * @param {string|null} [opts.flowAccountEmail]    - active Google Flow account email
 * @param {string|null} [opts.ctaLabel]            - custom confirm button label (e.g. "Đặt làm Ảnh Cuối")
 * @param {boolean} [opts.showRoleSelect=false]    - show Subject/Scene/Style/Auto default role picker
 * @param {string} [opts.defaultRole='auto']       - initial default role when showRoleSelect is true
 * @param {Function} [opts.onPick]                 - receives (Array<{ path, url, name, prompt, role }>, selectedRole)
 * @param {Function} [opts.onUploadFiles]          - receives (files, selectedRole) when user clicks "Tải ảnh từ máy"
 */
export function openProjectMediaPicker({
  multiple = true,
  flowAccountEmail = null,
  ctaLabel = null,
  showRoleSelect = false,
  defaultRole = 'auto',
  onPick = () => {},
  onUploadFiles = null,
} = {}) {
  const prev = document.getElementById('project-media-picker');
  if (prev) prev.remove();

  const acctEmail = flowAccountEmail || (window.currentFlowAccount && window.currentFlowAccount.email) || null;

  const state = {
    localProjects: [],
    localImages: [],
    flowProjects: [],
    flowImages: [],
    flowLoaded: false,
    flowLoading: false,
    flowError: '',
    activeProject: 'local:all', // 'local:all' | 'task:<id>' | 'flow:<project_id>'
    category: 'all',
    search: '',
    sort: 'newest',
    focusedId: null,
    checkedIds: new Set(),
    busy: false,
    closed: false,
    selectedRole: defaultRole || 'auto',
  };

  // ── DOM skeleton ──────────────────────────────────────────
  const projectSel = el('select', { class: 'pmp-select' });
  const searchInput = el('input', {
    type: 'text',
    class: 'pmp-search-input',
    placeholder: 'Tìm ảnh hoặc prompt trong project…',
  });
  const sortSel = el('select', { class: 'pmp-select', style: { width: '126px' } },
    el('option', { value: 'newest' }, 'Mới nhất'),
    el('option', { value: 'oldest' }, 'Cũ nhất'),
    el('option', { value: 'name' }, 'Tên A–Z'),
  );
  const closeBtn = el('button', {
    type: 'button',
    class: 'pmp-icon-btn',
    title: 'Đóng',
  }, icon('x', 16));

  const topbar = el('div', { class: 'pmp-topbar' },
    projectSel,
    el('div', { class: 'pmp-search-wrap' }, searchInput),
    sortSel,
    closeBtn,
  );

  const navList = el('div', { class: 'pmp-nav-list' });
  let roleBox = null;
  if (showRoleSelect) {
    const roleSel = el('select', {
      class: 'pmp-select pmp-role-sel',
      onchange: (e) => { state.selectedRole = e.target.value; },
    },
      el('option', { value: 'auto' }, 'Tự do (mặc định)'),
      el('option', { value: 'subject' }, 'Subject (Chủ thể)'),
      el('option', { value: 'scene' }, 'Scene (Bối cảnh)'),
      el('option', { value: 'style' }, 'Style (Phong cách)'),
    );
    roleSel.value = state.selectedRole;
    roleBox = el('div', { class: 'pmp-role-box' },
      el('label', { class: 'pmp-role-label' }, 'Vai trò khi thêm'),
      roleSel,
    );
  }
  const uploadBtn = el('button', {
    type: 'button',
    class: 'pmp-upload-btn',
  }, icon('upload', 15), 'Tải ảnh từ máy');
  const leftCol = el('div', { class: 'pmp-left' }, navList, roleBox, uploadBtn);

  const listCol = el('div', { class: 'pmp-list' });
  const previewCol = el('div', { class: 'pmp-preview' });
  const body = el('div', { class: 'pmp-body' }, leftCol, listCol, previewCol);

  const dialog = el('div', { class: 'pmp-dialog' }, topbar, body);
  dialog.addEventListener('click', (e) => e.stopPropagation());

  const backdrop = el('div', { id: 'project-media-picker', class: 'pmp-backdrop' }, dialog);

  function closeModal() {
    if (state.closed) return;
    state.closed = true;
    document.removeEventListener('keydown', onKey);
    backdrop.remove();
  }
  function onKey(e) {
    if (e.key === 'Escape' && !state.busy) closeModal();
  }
  document.addEventListener('keydown', onKey);
  closeBtn.addEventListener('click', closeModal);
  backdrop.addEventListener('click', () => { if (!state.busy) closeModal(); });
  document.body.appendChild(backdrop);

  // ── Data loaders ──────────────────────────────────────────
  async function loadLocal() {
    try {
      const res = await api.projectMedia.local(300);
      if (state.closed) return;
      state.localProjects = res.projects || [];
      state.localImages = res.images || [];
      renderProjectSelect();
      renderAll();
    } catch (e) {
      if (!state.closed) toast(`Không đọc được ảnh cục bộ: ${e.message}`, 'warning');
    }
  }

  async function loadFlow(projectId = null) {
    if (state.flowLoading) return;
    state.flowLoading = true;
    state.flowError = '';
    renderAll();
    try {
      const res = await api.projectMedia.flow(projectId, acctEmail);
      if (state.closed) return;
      state.flowProjects = res.projects || [];
      state.flowImages = res.images || [];
      state.flowLoaded = true;
      if (projectId) {
        state.activeProject = `flow:${projectId}`;
      } else if (state.category === 'flow' && res.active_project_id) {
        state.activeProject = `flow:${res.active_project_id}`;
      }
      renderProjectSelect();
    } catch (e) {
      if (!state.closed) state.flowError = e.message || 'Không tải được ảnh từ Google Flow';
    } finally {
      state.flowLoading = false;
      if (!state.closed) renderAll();
    }
  }

  function filteredItems() {
    let pool = [];
    if (state.activeProject.startsWith('flow:') || state.category === 'flow') {
      pool = state.flowImages.slice();
    } else if (state.activeProject.startsWith('task:')) {
      const tid = parseInt(state.activeProject.slice(5), 10);
      pool = state.localImages.filter(x => x.task_id === tid);
    } else {
      pool = state.localImages.concat(state.flowImages);
      if (state.category === 'generated') {
        pool = state.localImages.filter(x => x.category === 'generated' || x.category === 'storyboard');
      } else if (state.category === 'edited') {
        pool = state.localImages.filter(x => x.category === 'edited');
      } else if (state.category === 'uploaded') {
        pool = state.localImages.filter(x => x.category === 'uploaded');
      }
    }

    const q = state.search.trim().toLowerCase();
    if (q) {
      pool = pool.filter(x =>
        (x.name || '').toLowerCase().includes(q)
        || (x.prompt || '').toLowerCase().includes(q)
        || (x.task_name || '').toLowerCase().includes(q),
      );
    }

    if (state.sort === 'oldest') {
      pool.sort((a, b) => (a.mtime || 0) - (b.mtime || 0));
    } else if (state.sort === 'name') {
      pool.sort((a, b) => (a.name || '').localeCompare(b.name || ''));
    } else {
      pool.sort((a, b) => (b.mtime || 0) - (a.mtime || 0));
    }
    return pool;
  }

  function findItemById(id) {
    return state.localImages.find(x => x.id === id) || state.flowImages.find(x => x.id === id) || null;
  }

  async function confirmSelection() {
    const itemsToImport = [];
    if (state.checkedIds.size > 0) {
      for (const id of state.checkedIds) {
        const it = findItemById(id);
        if (it) itemsToImport.push(it);
      }
    } else if (state.focusedId) {
      const it = findItemById(state.focusedId);
      if (it) itemsToImport.push(it);
    }
    if (!itemsToImport.length) return;

    state.busy = true;
    renderPreview();
    try {
      const resolved = [];
      for (const it of itemsToImport) {
        if (it.source === 'flow') {
          const r = await api.projectMedia.importFlow({
            media_id: it.media_id,
            download_url: it.download_url || null,
            name: it.name,
            prompt: it.prompt || '',
            flow_account_email: acctEmail,
          });
          resolved.push({
            path: r.path,
            url: r.url,
            name: r.name || it.name,
            prompt: r.prompt || it.prompt || '',
            role: state.selectedRole,
          });
        } else {
          resolved.push({
            path: it.path,
            url: it.url,
            name: it.name,
            prompt: it.prompt || '',
            role: state.selectedRole,
          });
        }
      }
      if (!state.closed) {
        closeModal();
        onPick(resolved, state.selectedRole);
      }
    } catch (e) {
      toast(`Tải ảnh từ project lỗi: ${e.message}`, 'error');
      state.busy = false;
      if (!state.closed) renderPreview();
    }
  }

  // ── Renderers ─────────────────────────────────────────────
  function renderProjectSelect() {
    clear(projectSel);
    projectSel.appendChild(el('option', { value: 'local:all' }, 'Tất cả ảnh dự án'));
    if (state.flowProjects.length) {
      const ogFlow = el('optgroup', { label: 'Google Flow Projects' },
        ...state.flowProjects.map(p => el('option', { value: `flow:${p.id}` }, `Flow · ${p.name}`)),
      );
      projectSel.appendChild(ogFlow);
    }
    if (state.localProjects.length) {
      const ogLocal = el('optgroup', { label: 'Dự án RedOne (Tạo Ảnh / SB)' },
        ...state.localProjects.map(p => el('option', { value: p.id }, `${p.name} (${p.count})`)),
      );
      projectSel.appendChild(ogLocal);
    }
    projectSel.value = state.activeProject;
  }

  function renderNav() {
    clear(navList);
    for (const cat of CATEGORIES) {
      const active = state.category === cat.id && !state.activeProject.startsWith('task:');
      navList.appendChild(el('button', {
        type: 'button',
        class: `pmp-nav-item${active ? ' is-active' : ''}`,
        onclick: () => {
          state.category = cat.id;
          if (cat.id === 'flow') {
            if (!state.flowLoaded) loadFlow();
            else if (state.flowProjects.length && !state.activeProject.startsWith('flow:')) {
              state.activeProject = `flow:${state.flowProjects[0].id}`;
              renderProjectSelect();
            }
          } else {
            state.activeProject = 'local:all';
            renderProjectSelect();
          }
          renderAll();
        },
      }, icon(cat.ic, 15), el('span', null, cat.label)));
    }
  }

  function renderList() {
    clear(listCol);
    const items = filteredItems();

    if (state.flowLoading && (state.category === 'flow' || state.activeProject.startsWith('flow:'))) {
      listCol.appendChild(el('div', { class: 'pmp-empty' },
        el('div', { class: 'spinner' }),
        el('div', null, 'Đang tải ảnh từ Google Flow Project…'),
      ));
      return;
    }
    if (state.flowError && (state.category === 'flow' || state.activeProject.startsWith('flow:'))) {
      listCol.appendChild(el('div', { class: 'pmp-empty' },
        el('div', { style: { color: 'var(--red)', fontSize: '12.5px' } }, state.flowError),
        el('button', {
          type: 'button',
          class: 'btn btn-sm',
          onclick: () => loadFlow(),
        }, icon('refresh', 13), 'Thử lại'),
      ));
      return;
    }
    if (!items.length) {
      listCol.appendChild(el('div', { class: 'pmp-empty' },
        el('div', null, 'Chưa có ảnh nào trong mục này'),
      ));
      return;
    }

    if (!state.focusedId || !items.some(x => x.id === state.focusedId)) {
      state.focusedId = items[0].id;
    }

    for (const it of items) {
      const isFocused = state.focusedId === it.id;
      const isChecked = state.checkedIds.has(it.id);
      const subLabel = it.source === 'flow'
        ? `Google Flow${it.width ? ` · ${it.width}×${it.height}` : ''}`
        : (it.task_name || 'Ảnh cục bộ');

      const row = el('div', {
        class: `pmp-row${isFocused ? ' is-focused' : ''}${isChecked ? ' is-checked' : ''}`,
        onclick: () => {
          state.focusedId = it.id;
          renderList();
          renderPreview();
        },
        ondblclick: () => {
          state.focusedId = it.id;
          confirmSelection();
        },
      },
        el('img', { class: 'pmp-row-thumb', src: it.url, loading: 'lazy', alt: it.name }),
        el('div', { class: 'pmp-row-meta' },
          el('div', { class: 'pmp-row-title' }, it.name),
          el('div', { class: 'pmp-row-sub' }, subLabel),
        ),
        multiple
          ? el('button', {
              type: 'button',
              class: `pmp-check${isChecked ? ' is-on' : ''}`,
              title: isChecked ? 'Bỏ chọn' : 'Chọn nhiều ảnh',
              onclick: (e) => {
                e.stopPropagation();
                if (state.checkedIds.has(it.id)) state.checkedIds.delete(it.id);
                else state.checkedIds.add(it.id);
                state.focusedId = it.id;
                renderList();
                renderPreview();
              },
            }, isChecked ? icon('check', 12) : null)
          : null,
      );
      listCol.appendChild(row);
    }
  }

  function renderPreview() {
    clear(previewCol);
    const focused = state.focusedId ? findItemById(state.focusedId) : null;
    if (!focused) {
      previewCol.appendChild(el('div', { class: 'pmp-empty' }, 'Chọn một ảnh ở danh sách để xem trước'));
      return;
    }

    const selCount = state.checkedIds.size;
    const ctaText = state.busy
      ? 'Đang nạp ảnh vào Tạo Video…'
      : selCount > 1
        ? `Thêm ${selCount} ảnh vào Tạo Video`
        : (ctaLabel || 'Thêm vào Tạo Video');

    previewCol.append(
      el('div', { class: 'pmp-preview-stage' },
        el('img', { class: 'pmp-preview-img', src: focused.url, alt: focused.name }),
      ),
      focused.prompt
        ? el('div', { class: 'pmp-preview-caption', title: focused.prompt }, focused.prompt)
        : el('div', { class: 'pmp-preview-caption' }, focused.name),
      el('button', {
        type: 'button',
        class: 'pmp-cta-btn',
        disabled: state.busy,
        onclick: confirmSelection,
      }, ctaText),
    );
  }

  function renderAll() {
    if (state.closed) return;
    renderNav();
    renderList();
    renderPreview();
  }

  // ── Events ────────────────────────────────────────────────
  projectSel.addEventListener('change', () => {
    const val = projectSel.value;
    state.activeProject = val;
    if (val.startsWith('flow:')) {
      state.category = 'flow';
      loadFlow(val.slice(5));
    } else if (val.startsWith('task:')) {
      state.category = 'all';
      renderAll();
    } else {
      state.category = 'all';
      renderAll();
    }
  });
  searchInput.addEventListener('input', () => {
    state.search = searchInput.value;
    renderList();
    renderPreview();
  });
  sortSel.addEventListener('change', () => {
    state.sort = sortSel.value;
    renderList();
  });
  uploadBtn.addEventListener('click', () => {
    const fi = document.createElement('input');
    fi.type = 'file';
    fi.accept = 'image/*';
    fi.multiple = multiple;
    fi.onchange = () => {
      if (!fi.files || !fi.files.length) return;
      const files = Array.from(fi.files);
      const role = state.selectedRole;
      closeModal();
      if (typeof onUploadFiles === 'function') onUploadFiles(files, role);
    };
    fi.click();
  });

  renderProjectSelect();
  renderAll();
  // Load local images instantly + prefetch Google Flow projects in background
  loadLocal();
  loadFlow();
}
