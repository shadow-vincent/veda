/* DOM helpers, overlays, dialogs, and shared domain labels. */

import { overlayFocus, state } from './state.js';

export const $ = (id) => document.getElementById(id);

export const quoteCheckLabels = {
  matched: '引文与指定位置匹配',
  elsewhere: '引文出现在其他位置',
  not_found: '未在可提取文本中找到引文',
  unverifiable: '无法自动核验引文位置',
};

export function clear(element) {
  while (element && element.firstChild) element.removeChild(element.firstChild);
  return element;
}

export function node(tag, className, textContent) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (textContent !== undefined && textContent !== null) element.textContent = String(textContent);
  return element;
}

export function text(value, fallback = '—') {
  if (value === undefined || value === null || value === '') return fallback;
  return String(value);
}

export function button(label, className, onClick, type = 'button') {
  const element = node('button', className || 'button', label);
  element.type = type;
  if (onClick) element.addEventListener('click', onClick);
  return element;
}

export function formField(labelText, control, helpText) {
  const wrap = node('div', 'form-field');
  const label = node('label', null, labelText);
  if (control.id) label.htmlFor = control.id;
  wrap.appendChild(label);
  wrap.appendChild(control);
  if (helpText) wrap.appendChild(node('p', 'form-help', helpText));
  return wrap;
}

export function optionalLabel(labelText, suffix) {
  const label = node('label');
  label.appendChild(document.createTextNode(labelText));
  label.appendChild(node('span', 'optional', suffix || '（可选）'));
  return label;
}

export function inputControl(type, id, value, placeholder) {
  const input = document.createElement('input');
  input.type = type || 'text';
  input.id = id;
  input.name = id;
  if (value !== undefined && value !== null) input.value = value;
  if (placeholder) input.placeholder = placeholder;
  return input;
}

export function textareaControl(id, value, placeholder) {
  const input = document.createElement('textarea');
  input.id = id;
  input.name = id;
  if (value !== undefined && value !== null) input.value = value;
  if (placeholder) input.placeholder = placeholder;
  return input;
}

export function selectControl(id, options, selected) {
  const select = document.createElement('select');
  select.id = id;
  select.name = id;
  options.forEach((option) => {
    const item = document.createElement('option');
    if (typeof option === 'string') {
      item.value = option;
      item.textContent = option;
    } else {
      item.value = option.value;
      item.textContent = option.label;
    }
    if (String(item.value) === String(selected ?? '')) item.selected = true;
    select.appendChild(item);
  });
  return select;
}

export const kindLabels = {
  note: '备注',
  trial: '试行',
  draft: '候选草案',
  adopted: '当前采用',
  rejected: '已排除',
  open: '待确认'
};
export const sourceLabels = {
  user_direct: '用户直接说明',
  user_reported: '用户转述',
  original: '原件',
  inferred: '助手推断'
};
export const confirmationLabels = {
  none: '未确认',
  reported: '已确认（转述）',
  original: '已确认（原件）'
};
export const methodFields = [
  ['title', '通用问题或方法名'],
  ['steps', '方法步骤'],
  ['applies_when', '适用条件'],
  ['recheck', '到新项目要核实什么']
];
export const historyFieldLabels = {
  title: '标题', body: '正文 / 判断', kind: '采用状态', scope: '适用范围',
  steps: '方法步骤', applies_when: '方法适用条件', recheck: '新项目待核事项', record_revision: '所据记录修订',
  source_type: '来源类型', source: '出处', quote: '原话', reason: '理由',
  alternative: '排除方案', counterevidence: '反证 / 反馈', revisit: '复看条件',
  confirmation: '业务确认', source_asset_id: '依据资产', effective_from: '业务生效日', revision: '修订',
  name: '资产名称', sha256: 'SHA-256', size: '大小', location: '原件位置',
  record_refs: '关联记录', asset_ids: '交接资产', record_ids: '交接口径',
  done: '已完成', next_step: '下一步', checked: '已核对', unchecked: '未核对 / 风险'
};
export const taskPurposes = [
  { value: 'meeting', label: '准备会议' },
  { value: 'delivery', label: '准备交付' },
  { value: 'handoff', label: '交接工作' },
  { value: 'pending', label: '列全待确认' }
];
export const handoffStates = { ready: '可发布', pending: '待补齐', in_progress: '保存中', conflict: '版本冲突', published: '已交接' };
export const roleOptions = [
  { value: '', label: '不带入' },
  { value: 'continue', label: '下次续改' },
  { value: 'reference', label: '作为参考' }
];
export const reviewLabels = { unchecked: '未检查', passed: '通过', needs_changes: '仍需修改' };
export const locationLabels = { page: '页码', section: '章节', scene: 'Demo 场景', file: '整份文件' };

export const enumChoices = (labels) => Object.entries(labels).map(([value, label]) => ({ value, label }));
export const kindLabel = (value) => kindLabels[value] || text(value, '未分类');
export const sourceLabel = (value) => sourceLabels[value] || text(value, '未标明');
export const confirmationLabel = (value) => confirmationLabels[value] || text(value, '未标明');

export function isReuseCandidate(record) {
  return record.kind === 'draft' && state.reusedRecordIds.has(record.id);
}

export function recordKindLabel(record) {
  if (record.time_status === 'future') {
    if (record.kind === 'adopted') return '未来生效';
    if (record.kind === 'rejected') return '未来撤回';
    return `${kindLabel(record.kind)} · 未来日期`;
  }
  return isReuseCandidate(record) ? '跨项目候选' : kindLabel(record.kind);
}

export function cueClassForRecord(record) {
  if (record.time_status === 'future') return 'is-warn';
  if (record.kind === 'adopted') return 'is-success';
  if (record.kind === 'open' || record.kind === 'trial' || record.kind === 'draft') return 'is-warn';
  if (record.kind === 'rejected') return 'is-danger';
  return '';
}

export function recordSubtitle(record) {
  const bits = [];
  if (record.scope) bits.push(record.scope);
  if (record.effective_from) bits.push(`生效 ${record.effective_from}`);
  bits.push(sourceLabel(record.source_type));
  if (record.revision !== undefined && record.revision !== null) bits.push(`修订 ${record.revision}`);
  return bits.join(' · ');
}

export function recordSummary(record) {
  const value = String(record && record.body ? record.body : '').replace(/\s+/g, ' ').trim();
  if (!value || value === String(record && record.title ? record.title : '').trim()) return '';
  return value.length > 150 ? `${value.slice(0, 150)}…` : value;
}

export function emptyList(message) {
  return node('div', 'empty-list', message);
}

export function searchTerms(query) {
  return query.trim().toLocaleLowerCase('zh-CN').split(/\s+/).filter(Boolean);
}

export function formatBytes(value) {
  const size = Number(value);
  if (!Number.isFinite(size) || size < 0) return '大小未知';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  return `${(size / 1024 / 1024 / 1024).toFixed(1)} GB`;
}

export function historyValue(value) {
  if (value === undefined || value === null || value === '') return '—';
  if (typeof value === 'object') return JSON.stringify(value, null, 2);
  return String(value);
}

export function historyDiff(before, after) {
  const left = before && typeof before === 'object' ? before : {};
  const right = after && typeof after === 'object' ? after : {};
  const keys = Array.from(new Set([...Object.keys(left), ...Object.keys(right)]));
  return keys.filter((key) => JSON.stringify(left[key]) !== JSON.stringify(right[key]))
    .map((key) => ({
      key,
      label: historyFieldLabels[key] || key,
      before: historyValue(left[key]),
      after: historyValue(right[key])
    }));
}

export function compactConflictValue(value) {
  const result = historyValue(value).replace(/\s+/g, ' ').trim();
  return result.length > 220 ? `${result.slice(0, 220)}…` : result;
}

export function detailBlock(label, value, className) {
  if (value === undefined || value === null || value === '') return null;
  const block = node('section', 'detail-block');
  block.appendChild(node('p', 'field-label', label));
  block.appendChild(node('p', className || 'field-value', value));
  return block;
}

export function collapsible(title) {
  const section = node('details', 'review-details');
  section.appendChild(node('summary', null, title));
  return section;
}

export function setAppStatus(message) {
  const status = $('appStatus');
  clear(status);
  if (message) status.appendChild(node('div', 'status-line', message));
}

export function showToast(message) {
  const toast = $('toast');
  toast.textContent = message;
  toast.classList.add('is-visible');
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => toast.classList.remove('is-visible'), 2800);
}

export function openOverlay(element, backdrop) {
  if (element.hidden) overlayFocus.set(element, document.activeElement);
  element.hidden = false;
  backdrop.hidden = false;
  requestAnimationFrame(() => {
    if (element.hidden) return;
    element.classList.add('is-open');
    backdrop.classList.add('is-open');
  });
  document.body.classList.add('is-locked');
  document.querySelector('.workspace-shell').inert = true;
  $('drawer').inert = Boolean(state.modal);
}

export function closeOverlay(element, backdrop) {
  element.hidden = true;
  backdrop.hidden = true;
  element.setAttribute('aria-hidden', 'true');
  element.classList.remove('is-open');
  backdrop.classList.remove('is-open');
  $('drawer').inert = Boolean(state.modal);
  if (!state.drawer && !state.modal) {
    document.body.classList.remove('is-locked');
    document.querySelector('.workspace-shell').inert = false;
  }
  const previous = overlayFocus.get(element);
  overlayFocus.delete(element);
  if (previous?.isConnected) previous.focus();
  if (!previous || document.activeElement !== previous) {
    if (state.modal) $('modalCloseButton').focus();
    else if (state.drawer) $('drawerCloseButton').focus();
    else if ($('projectContent').hidden) $('app').focus();
    else $('knowledgeQuery').focus({ preventScroll: true });
  }
}

export function closeDrawer() {
  if (!state.drawer) return;
  state.drawer = null;
  state.conflict = null;
  closeOverlay($('drawer'), $('drawerBackdrop'));
}

export function closeModal() {
  if (!state.modal || state.modal.busy) return;
  state.modal = null;
  state.conflict = null;
  closeOverlay($('modal'), $('modalBackdrop'));
}

export function openDrawer(title, eyebrow, body, foot, drawerType) {
  const drawer = $('drawer');
  $('drawerTitle').textContent = title;
  $('drawerEyebrow').textContent = eyebrow || '详情';
  clear($('drawerBody')).appendChild(body);
  $('drawerBody').scrollTop = 0;
  clear($('drawerFoot')).appendChild(foot);
  state.drawer = drawerType || null;
  drawer.setAttribute('aria-hidden', 'false');
  openOverlay(drawer, $('drawerBackdrop'));
  $('drawerCloseButton').focus();
}

export function openModal(title, body, foot, modalType) {
  const modal = $('modal');
  $('modalTitle').textContent = title;
  clear($('modalBody')).appendChild(body);
  $('modalBody').scrollTop = 0;
  clear($('modalFoot')).appendChild(foot);
  state.modal = modalType || null;
  $('modalCloseButton').disabled = false;
  modal.setAttribute('aria-hidden', 'false');
  openOverlay(modal, $('modalBackdrop'));
  $('modalCloseButton').focus();
}

export function closeAnyOverlay() {
  if (state.modal) closeModal();
  else if (state.drawer) closeDrawer();
}

export function handleOverlayKeys(event) {
  const overlay = state.modal ? $('modal') : state.drawer ? $('drawer') : null;
  if (!overlay) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeAnyOverlay();
    return;
  }
  if (event.key !== 'Tab') return;
  const focusable = Array.from(overlay.querySelectorAll('button, input, select, textarea, summary, a[href], [tabindex="0"]'))
    .filter((element) => !element.matches(':disabled') && element.getClientRects().length);
  const first = focusable[0];
  const last = focusable.at(-1);
  if (!first) {
    event.preventDefault();
    return;
  }
  if (!overlay.contains(document.activeElement) || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }
}

export function knowledgeDialog(title, action, { writes = false, dangerous = false } = {}) {
  const form = node('form', 'form-stack');
  const feedback = node('div', 'dialog-feedback');
  const status = node('p', 'dialog-status');
  status.setAttribute('role', 'status');
  const fields = node('fieldset', 'dialog-fields');
  form.append(feedback, status, fields);
  const foot = node('div', 'overlay-actions');
  const cancel = button('关闭', 'button', closeModal);
  const submit = button(action, `button ${dangerous ? 'button-danger' : 'button-primary'}`, () => form.requestSubmit());
  foot.append(cancel, submit);

  const dialog = { type: 'knowledge-dialog', busy: false };
  let pending = false;
  let canSubmit = true;
  const active = () => state.modal === dialog;
  const ready = () => active() && canSubmit && !pending;
  function setCanSubmit(allowed) {
    canSubmit = allowed;
    submit.disabled = pending || !canSubmit;
  }
  function setPending(isPending, lockClose = writes) {
    pending = isPending;
    dialog.busy = lockClose && isPending;
    submit.disabled = pending || !canSubmit;
    fields.disabled = pending;
    cancel.disabled = dialog.busy;
    if (active()) $('modalCloseButton').disabled = dialog.busy;
  }
  function message(value, options = {}) {
    clear(feedback);
    status.textContent = value;
    status.classList.toggle('is-error', Boolean(options.error));
    if (options.recover) {
      const retry = button(options.label, 'link-button', options.recover);
      feedback.appendChild(retry);
      retry.focus();
    }
  }
  return {
    form, fields, active, ready, setCanSubmit, setPending, message,
    setAction: (label) => { submit.textContent = label; },
    open: () => openModal(title, form, foot, dialog)
  };
}

export function formConflictNotice(container, message, onReload, onDiscard) {
  let notice = container.querySelector('.drawer-conflict');
  if (!notice) {
    notice = node('div', 'drawer-conflict');
    container.insertBefore(notice, container.firstChild);
  }
  clear(notice);
  notice.appendChild(node('div', 'history-payload', message));
  const actionsWrap = node('div', 'drawer-conflict-actions');
  if (onReload) actionsWrap.appendChild(button('重读当前底账', 'link-button', onReload));
  if (onDiscard) actionsWrap.appendChild(button('放弃这次输入', 'link-button muted', onDiscard));
  if (actionsWrap.childNodes.length) notice.appendChild(actionsWrap);
  return notice;
}

export async function copyTaskText(preview, label) {
  try {
    await navigator.clipboard.writeText(preview.value);
    showToast(`${label}已复制。`);
  } catch (_error) {
    preview.focus();
    preview.select();
    showToast('已选中正文，可用系统快捷键复制。');
  }
}
