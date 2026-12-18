/* Task briefs, handoffs, delivery reviews, checkpoints, history, setup, and project export. */

import {
  actions, apiUrl, beginWriteForm, displayError, downloadGatewayFile, encodeBase64,
  postAction, projectPath, rebaseWriteForm, request, requestId, state,
  writeEnvelope
} from './state.js';
import {
  $, button, clear, closeModal, collapsible, copyTaskText, detailBlock,
  emptyList, enumChoices, formField, formatBytes, handoffStates,
  historyDiff, historyFieldLabels, historyValue, inputControl,
  knowledgeDialog, locationLabels, node, openDrawer, openModal, quoteCheckLabels,
  recordKindLabel, reviewLabels, roleOptions, searchTerms, selectControl,
  showToast, taskPurposes, text, textareaControl
} from './dom.js';
import {
  assetById, assetOptions, assetPickerLabel, openAssetDrawer, sortedAssets
} from './assets.js';
import {
  checkedValues, openRecordDrawer, recordById, recordCheckboxes,
  recordMatches, recordReference
} from './records.js';

const taskRecordLimit = 6;
const assetLocation = (link) => [locationLabels[link.location.kind], link.location.value].filter(Boolean).join(' · ');

export function renderProjectHealth(pendingRecords) {
  const container = clear($('projectHealth'));
  if (!container || !state.project) return;
  const reviewAssets = state.assets.filter((asset) => asset.needs_review).length;
  const staleMethods = Array.from(state.knowledge.values()).filter((entry) => entry.method && !entry.method_current).length;
  const incompleteHandoff = state.handoffs.find((item) => item.status !== 'published');
  const pills = [];
  if (pendingRecords) {
    pills.push(button(`待确认 ${pendingRecords} 条`, 'health-pill is-warn', () => openTaskContext([], 'pending', true)));
  }
  const stale = new Map([...state.records, ...state.businessRecords].filter(r => r.evidence_stale).map(r => [r.id,r]));
  if (stale.size) pills.push(button('依据更新 ' + stale.size + ' 条', 'health-pill is-warn', () => openReviewBoard()));
  if (reviewAssets) {
    pills.push(button(`原件待复核 ${reviewAssets} 份`, 'health-pill is-warn', () => openReviewBoard()));
  }
  if (staleMethods) {
    pills.push(button(`方法待复核 ${staleMethods} 条`, 'health-pill is-warn', () => {
      $('knowledgeFilter').value = 'review';
      actions.renderKnowledge();
      $('knowledgeResults').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }));
  }
  if (incompleteHandoff) {
    pills.push(button('待处理交接 1 次', 'health-pill is-warn', () => openHandoffReceipt(incompleteHandoff.id)));
  }
  if (!pills.length && (state.records.length || state.assets.length)) {
    container.appendChild(node('span', 'health-pill is-muted', '当前无待处理提醒'));
    return;
  }
  pills.forEach((pill) => container.appendChild(pill));
}

function checkpointChips(ids, type) {
  const wrap = node('div', 'checkpoint-links');
  const values = Array.isArray(ids) ? ids : [];
  if (!values.length) {
    wrap.appendChild(node('span', 'field-value muted', '未关联'));
    return wrap;
  }
  values.forEach((ref) => {
    if (type === 'record') {
      wrap.appendChild(recordReference(typeof ref === 'string' ? { id: ref } : ref, 'mini-chip'));
      return;
    }
    const asset = assetById(ref);
    wrap.appendChild(asset
      ? button(assetPickerLabel(asset), 'mini-chip', () => openAssetDrawer(asset.id))
      : node('span', 'field-value muted', '关联文件未找到'));
  });
  return wrap;
}

export function renderCheckpoint() {
  const container = $('checkpointView');
  clear(container);
  const checkpoint = state.checkpoint;
  if (!checkpoint) {
    container.appendChild(node('div', 'checkpoint-empty', '尚未登记交接停点。把已完成、未完成和下一步写清楚，下一次工作会从这里接手。'));
    return;
  }

  const grid = node('div', 'checkpoint-grid');
  const fields = [
    ['已完成', checkpoint.done],
    ['下一步', checkpoint.next_step],
    ['已核对', checkpoint.checked],
    ['未核对 / 风险', checkpoint.unchecked]
  ];
  if (checkpoint.handoff?.pending_items.length) fields.push(['待处理事项', checkpoint.handoff.pending_items.join('\n')]);
  fields.forEach(([label, value]) => {
    const block = node('div', 'checkpoint-block');
    block.appendChild(node('p', 'field-label', label));
    block.appendChild(node('p', `field-value${value ? '' : ' muted'}`, value || '未登记'));
    grid.appendChild(block);
  });
  container.appendChild(grid);

  const refs = node('div', 'checkpoint-grid');
  const assetBlock = node('div', 'checkpoint-block');
  assetBlock.appendChild(node('p', 'field-label', '交接资产'));
  if (checkpoint.handoff) {
    for (const role of ['continue', 'reference']) {
      const ids = checkpoint.handoff.assets.filter((a) => a.role === role).map((a) => a.id);
      if (!ids.length) continue;
      assetBlock.append(node('p', 'field-label', role === 'continue' ? '下次续改' : '参考资料'), checkpointChips(ids, 'asset'));
    }
  } else assetBlock.appendChild(checkpointChips(checkpoint.asset_ids, 'asset'));
  refs.appendChild(assetBlock);
  const recordBlock = node('div', 'checkpoint-block');
  recordBlock.appendChild(node('p', 'field-label', '交接口径'));
  recordBlock.appendChild(checkpointChips(checkpoint.record_refs || checkpoint.record_ids, 'record'));
  refs.appendChild(recordBlock);
  container.appendChild(refs);
}

function eventTime(event) {
  return event && (event.created_at || event.createdAt || event.timestamp || event.time || event.at);
}

function eventKind(event) {
  const kind = event && (event.action || event.type || event.kind || '事件');
  const labels = {
    project_created: '创建项目',
    record_saved: '保存记录',
    asset_saved: '登记资产',
    checkpoint_saved: '保存停点',
    method_saved: '保存可复用方法',
    method_withdrawn: '撤回可复用方法',
    method_reused: '带入跨项目候选',
    record_conflict_proposal: '记录冲突提议',
    asset_conflict_proposal: '资产冲突提议',
    checkpoint_conflict_proposal: '停点冲突提议'
  };
  return labels[kind] || kind;
}

function eventDescription(event) {
  if (!event || typeof event !== 'object') return text(event);
  if (typeof event.message === 'string' && event.message) return event.message;
  if (typeof event.description === 'string' && event.description) return event.description;
  if (typeof event.summary === 'string' && event.summary) return event.summary;
  const bits = [];
  if (event.entity_id !== undefined && event.entity_id !== null) bits.push(`对象 ${event.entity_id}`);
  if (event.record_id !== undefined) bits.push(`记录 ${event.record_id}`);
  if (event.asset_id !== undefined) bits.push(`资产 ${event.asset_id}`);
  if (event.version !== undefined) bits.push(`项目 v${event.version}`);
  if (event.project_version !== undefined) bits.push(`项目 v${event.project_version}`);
  if (event.revision !== undefined) bits.push(`修订 ${event.revision}`);
  if (event.request_id) bits.push(`请求 ${event.request_id}`);
  const details = event.details || event.payload;
  if (details && typeof details === 'object') {
    Object.entries(details).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== '') bits.push(`${key}=${typeof value === 'object' ? JSON.stringify(value) : value}`);
    });
  }
  return bits.join(' · ') || '已记录变化，未提供说明。';
}

function buildHistoryDetail(event) {
  const detail = node('div', 'history-detail');
  const before = event && (event.before || event.previous);
  const after = event && event.after;
  const changes = historyDiff(before, after);
  const isConflict = String(event && event.type || '').includes('conflict') || (
    event && event.details && event.details.expected_version !== undefined
  );
  if (isConflict) {
    const notice = node('div', 'history-conflict', '这是一次版本冲突提议；现行底账未被覆盖，原提议保留在“变更后 / 提议”中。');
    if (event.details && (event.details.expected_version !== undefined || event.details.current_version !== undefined)) {
      notice.appendChild(node('div', 'history-payload', `提交基于 v${text(event.details.expected_version, '—')}，当时项目为 v${text(event.details.current_version, '—')}。`));
    }
    detail.appendChild(notice);
  }
  if (changes.length) {
    const table = node('table', 'history-change-table');
    const head = document.createElement('tr');
    head.appendChild(node('th', null, '字段'));
    head.appendChild(node('th', null, '变更前'));
    head.appendChild(node('th', null, isConflict ? '变更后 / 提议' : '变更后'));
    table.appendChild(head);
    changes.forEach((change) => {
      const row = document.createElement('tr');
      row.appendChild(node('th', null, change.label));
      row.appendChild(node('td', null, change.before));
      row.appendChild(node('td', null, change.after));
      table.appendChild(row);
    });
    detail.appendChild(table);
  } else if (before || after) {
    detail.appendChild(node('p', 'history-payload', '服务返回了变更对象，但没有可比较的字段。'));
  } else {
    detail.appendChild(node('p', 'history-payload', '这条事件没有返回 before / after 详情。'));
  }
  if (event && event.request_id) detail.appendChild(node('p', 'history-payload', `请求编号：${event.request_id}`));
  return detail;
}

export function renderHistory() {
  const list = $('historyList');
  clear(list);
  if (!state.history.length) {
    list.appendChild(emptyList('暂无历史事件。每次成功写入后，服务会在这里留下可追溯记录。'));
  } else {
    state.history.forEach((event) => {
      const entry = node('details', 'history-entry');
      const row = node('summary', 'history-row');
      row.appendChild(node('span', 'history-time', text(eventTime(event), '时间未标明')));
      const main = node('span', 'history-main');
      main.appendChild(node('span', 'history-sub', eventDescription(event)));
      row.appendChild(main);
      row.appendChild(node('span', 'history-kind', eventKind(event)));
      entry.appendChild(row);
      entry.appendChild(buildHistoryDetail(event));
      list.appendChild(entry);
    });
  }
  list.hidden = !state.historyOpen;
  $('toggleHistoryButton').textContent = state.historyOpen ? '收起' : '展开';
  $('toggleHistoryButton').setAttribute('aria-expanded', state.historyOpen ? 'true' : 'false');
}

function taskRecordChoices(selected, onChange) {
  const field = node('fieldset', 'task-records');
  field.appendChild(node('legend', 'field-label', '带入哪些积累'));
  const count = node('p', 'task-selection-count');
  count.setAttribute('role', 'status');
  const search = inputControl('search', 'taskRecordQuery', '', '搜索可选积累');
  const list = node('div', 'checkbox-list task-record-list');
  const choices = state.records.slice().reverse().map((record) => {
    const label = node('label', 'check-option');
    const checkbox = node('input');
    checkbox.type = 'checkbox';
    checkbox.checked = selected.has(record.id);
    const title = text(record.title, '未命名记录');
    label.append(checkbox, node('span', null, `${title} · ${recordKindLabel(record)}`));
    list.appendChild(label);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) selected.add(record.id);
      else selected.delete(record.id);
      updateCount();
      onChange();
    });
    return { record, label, checkbox };
  });

  function updateCount() {
    count.textContent = selected.size ? `已选 ${selected.size} / ${taskRecordLimit} 条` : '最多选 6 条。留空时按任务查找。';
    choices.forEach(({ checkbox }) => {
      checkbox.disabled = !checkbox.checked && selected.size === taskRecordLimit;
    });
  }

  const empty = node('p', 'detail-note', '没有匹配的积累。');
  empty.hidden = Boolean(choices.length);
  list.appendChild(empty);
  search.addEventListener('input', () => {
    const terms = searchTerms(search.value);
    let found = false;
    choices.forEach(({ record, label }) => {
      const matches = recordMatches(record, state.knowledge.get(record.id), terms);
      label.hidden = !matches;
      found ||= matches;
    });
    empty.hidden = found;
  });
  field.appendChild(count);
  if (choices.length > taskRecordLimit) field.appendChild(formField('搜索可选积累', search));
  field.appendChild(list);
  updateCount();
  return field;
}

export function openTaskContext(recordIds = [], initialPurpose = 'meeting', autoRun = false) {
  const projectId = state.projectId;
  const selected = new Set(recordIds);
  const ui = knowledgeDialog('用于本项目任务', '生成简报');
  const defaultPendingTask = '列全当前待确认和待复核事项';
  const purpose = selectControl('taskPurpose', taskPurposes, initialPurpose);
  const task = textareaControl(
    'taskDescription',
    initialPurpose === 'pending' ? defaultPendingTask : '',
    '写下要准备、交付或接手的具体工作'
  );
  task.required = true;
  task.maxLength = 2000;

  const output = node('section', 'task-output');
  output.hidden = true;
  const info = node('p', 'detail-note');
  const audience = selectControl('taskAudience', [
    { value: 'colleague', label: '给同事' },
    { value: 'agent', label: '给 Agent' }
  ], 'colleague');
  const preview = textareaControl('taskBrief');
  preview.readOnly = true;
  preview.spellcheck = false;
  const previewField = formField('简报正文', preview);
  const copy = button('复制简报', 'button button-primary button-small', () => {
    copyTaskText(preview, audience.value === 'agent' ? '任务上下文' : '简报');
  });
  output.append(info, formField('分享给谁', audience), previewField, copy);
  ui.form.appendChild(output);
  let briefResult;

  function updatePreview() {
    if (!briefResult) return;
    const { brief, ...context } = briefResult;
    const forAgent = audience.value === 'agent';
    previewField.querySelector('label').textContent = forAgent ? '任务上下文（JSON）' : '简报正文';
    preview.classList.toggle('is-structured', forAgent);
    preview.value = forAgent ? JSON.stringify(context, null, 2) : brief;
    preview.setSelectionRange(0, 0);
    preview.scrollTop = 0;
    copy.textContent = forAgent ? '复制任务上下文' : '复制简报';
  }
  audience.addEventListener('change', updatePreview);

  function clearBrief() {
    output.hidden = true;
    briefResult = null;
    preview.value = '';
    ui.message('');
  }

  ui.fields.append(formField('用途', purpose), formField('具体任务', task), taskRecordChoices(selected, clearBrief));
  purpose.addEventListener('change', () => {
    if (purpose.value === 'pending' && !task.value.trim()) task.value = defaultPendingTask;
    else if (purpose.value !== 'pending' && task.value.trim() === defaultPendingTask) task.value = '';
    clearBrief();
  });
  task.addEventListener('input', clearBrief);
  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!ui.ready()) return;
    const payload = { task: task.value.trim(), purpose: purpose.value, record_ids: [...selected] };
    if (!payload.task) {
      ui.message('请填写具体任务。', { error: true });
      task.focus();
      return;
    }
    clearBrief();
    ui.setPending(true);
    ui.message('正在整理简报…');
    try {
      const result = await request(`/api/projects/${encodeURIComponent(projectId)}/task-context`, {
        method: 'POST', body: JSON.stringify(payload)
      });
      if (!ui.active() || state.projectId !== projectId) return;
      if (typeof result.brief !== 'string' || !result.brief.trim()) throw new Error('服务未返回简报，请重试。');
      info.textContent = [result.project?.version ? `项目底账 v${result.project.version}` : '', result.coverage?.summary]
        .filter(Boolean).join(' · ');
      info.hidden = !info.textContent;
      briefResult = result;
      updatePreview();
      output.hidden = false;
      ui.message('简报已生成。');
      preview.focus();
    } catch (error) {
      if (ui.active()) ui.message(displayError(error), { error: true });
    } finally {
      ui.setPending(false);
    }
  });
  ui.open();
  if (autoRun) ui.form.requestSubmit();
  else task.focus();
}

export async function openAgentSetup() {
  const dialog = { type: 'agentSetup' };
  const body = node('div', 'dialog-fields', '正在读取此库的接入配置…');
  const foot = node('div', 'dialog-actions');
  foot.append(button('关闭', 'button', closeModal));
  openModal('接入助手', body, foot, dialog);
  try {
    const forwarded = new URL(location.href).searchParams.get('mcpPort');
    const query = forwarded ? '?' + new URLSearchParams({ mcpPort: forwarded }) : '';
    const info = await request('/api/deployment' + query);
    if (state.modal !== dialog) return;
    clear(body);
    const client = selectControl('agentClient', [
      { value: 'codex', label: 'Codex' }, { value: 'claude', label: 'Claude Code' },
      { value: 'antigravity', label: 'Antigravity' }, { value: 'json', label: '通用 MCP 客户端' }
    ], 'codex');
    const transports = [];
    if (info.mcp_port) transports.push({ value: 'http', label: forwarded ? '通过 SSH 连接 · HTTP' : '全局 HTTP（推荐）' });
    if (!forwarded || !info.mcp_port) transports.push({ value: 'stdio', label: '高级 · 本机 stdio' });
    const transport = selectControl('agentTransport', transports, transports[0].value);
    const config = textareaControl('agentSnippet');
    config.rows = 7;
    config.className = 'config-snippet';
    config.readOnly = true;
    config.spellcheck = false;
    const help = node('p', 'detail-note');
    function render() {
      config.value = info[transport.value][client.value];
      help.textContent = transport.value === 'stdio'
        ? 'stdio 请勿与全局同名 HTTP 配置混用。推荐用 launch 同时启动核查窗与 HTTP 后接入。'
        : '把这段配置合并到助手的全局 MCP 设置，开启新会话。使用期间保持服务运行。';
    }
    client.addEventListener('change', render);
    transport.addEventListener('change', render);
    render();
    body.append(formField('使用哪一个助手', client), formField('接入方式', transport), formField('客户端配置', config),
      help, node('p', 'detail-note', '接入后，请助手调用 veda_vault_info。此库 ID 为 ' + (info.vault_id || '尚未登记') + '。'));
    foot.append(button('复制配置', 'button button-primary', () => copyTaskText(config, '配置')));
  } catch (error) {
    if (state.modal === dialog) body.textContent = displayError(error);
  }
}

export async function openProjectExport() {
  const dialog = { type: 'projectExport' };
  const path = projectPath() + '/export-project';
  const body = node('div', 'dialog-fields', '正在核对导出范围…');
  const foot = node('div', 'dialog-actions');
  foot.append(button('关闭', 'button', closeModal));
  openModal('携带此项目', body, foot, dialog);
  try {
    const data = await request(path);
    if (state.modal !== dialog) return;
    const counts = data.counts;
    clear(body);
    body.classList.add('export-summary');
    body.append(node('h3', null, data.project.name + ' · v' + data.project.version),
      node('p', 'field-value', counts.records + ' 条判断和记录，' + counts.record_revisions + ' 个记录修订，'
        + counts.assets + ' 份已登记原件，' + counts.checkpoints + ' 个交接停点。'),
      node('p', 'detail-note', '固定原件与采集正文去重后共 ' + formatBytes(data.blob_bytes) + '。待处理的记录 '
        + data.pending.records + ' 条，待复核的交付位置 ' + data.pending.delivery_reviews + ' 处，未发布交接 '
        + data.pending.handoffs + ' 次。'));
    if (data.capture?.count) {
      const confidential = data.capture.events.filter((event) => event.sensitivity === 'confidential').length;
      body.append(node('p', 'detail-note', '副本含本项目的 ' + data.capture.count
        + ' 条采集原文，其中 ' + confidential + ' 条标记为 confidential。'));
    }
    if (data.files.length) {
      const details = node('details', 'export-files');
      details.append(node('summary', null, '查看全部 ' + data.files.length + ' 份原件'));
      const list = node('ul');
      for (const file of data.files) {
        const item = node('li');
        const version = file.staged ? '交接暂存' : '登记 v' + file.created_version;
        item.append(node('strong', null, file.name), node('span', 'detail-note', version + ' · ' + formatBytes(file.size)),
          node('code', null, 'SHA-256 ' + file.sha256));
        list.append(item);
      }
      details.append(list);
      body.append(details);
    }
    body.append(node('p', 'detail-note', '接收人可读取此项目的历史、原件正文和待办。副本有自己的库 ID，两边分别修改的内容需要人工合并。'));
    const feedback = node('div', 'notice notice-warn');
    feedback.hidden = true;
    feedback.setAttribute('role', 'status');
    body.append(feedback);
    const download = button('下载此项目副本', 'button button-primary', async () => {
      download.disabled = true;
      download.textContent = '正在生成副本…';
      try {
        const filename = 'Veda-' + data.project.name.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').slice(0, 72) + '-v' + data.project.version + '.zip';
        await downloadGatewayFile(path, filename, { method: 'POST', body: JSON.stringify({ snapshot: data.snapshot }) });
        if (state.modal === dialog) closeModal();
        showToast('项目副本已生成。');
      } catch (error) {
        if (state.modal !== dialog) return;
        feedback.hidden = false;
        feedback.textContent = displayError(error);
        if (error.status === 409) {
          download.replaceWith(button('重新查看导出范围', 'button button-primary', openProjectExport));
        } else {
          download.disabled = false;
          download.textContent = '重试下载';
        }
      }
    });
    foot.append(download);
  } catch (error) {
    if (state.modal === dialog) body.textContent = displayError(error);
  }
}

function handoffSummary(run) {
  const panel = node('section', 'method-preview');
  panel.appendChild(node('h3', 'detail-heading', (handoffStates[run.status] || run.status) + ' · ' + (run.done || '交接预览')));
  const rows = [
    ['下一步', run.next_step], ['已检查', run.checked], ['未检查', run.unchecked],
    ['待处理', (run.pending_items || []).join('\n')]
  ];
  if (run.checkpoint?.id) rows.push(['正式停点', run.checkpoint.id + ' · v' + run.version]);
  if (run.request_id) rows.push(['交接请求', run.request_id]);
  rows.forEach(([label, value]) => { if (value) panel.appendChild(detailBlock(label, value)); });
  const ordered = [...(run.assets || [])].sort((a, b) => Number(b.role === 'continue') - Number(a.role === 'continue'));
  ordered.forEach((asset) => {
    const label = asset.role === 'continue' ? '下次续改' : '参考资料';
    const card = node('div', 'review-card');
    const saved = { registered: '已登记', planned: '待保存', unresolved: '待选择版本' }[asset.status];
    card.append(node('p', 'review-meta', [label, saved].filter(Boolean).join(' · ')), node('p', null, asset.name || '待选文件'));
    if (asset.sha256) {
      const verified = collapsible([asset.created_version && '登记 v' + asset.created_version,
        '指纹 ' + asset.sha256.slice(0, 12)].filter(Boolean).join(' · '));
      verified.appendChild(detailBlock('SHA-256', asset.sha256));
      if (asset.id) verified.appendChild(detailBlock('资产 ID', asset.id));
      card.appendChild(verified);
    }
    panel.appendChild(card);
  });
  (run.records || []).forEach((change) => {
    const entry = node('div', 'review-card');
    entry.appendChild(node('h3', null, change.after?.title || change.before?.title || '判断变更'));
    entry.appendChild(node('p', 'review-meta', [change.mode === 'candidate' ? '候选草案' : '判断变更',
      change.saved_record ? '已登记' : '待保存'].join(' · ')));
    const diff = historyDiff(change.before || {}, change.after || {})
      .filter((field) => !['id', 'revision'].includes(field.key) && (change.before || field.after !== '—'));
    diff.forEach(({ key, before, after }) => {
      entry.appendChild(node('p', 'review-meta', historyFieldLabels[key] || key));
      entry.appendChild(node('p', null, historyValue(before) + ' → ' + historyValue(after)));
    });
    if (change.confirmed_by) entry.appendChild(node('p', 'review-meta', '确认人 ' + change.confirmed_by));
    if (change.saved_record?.id && recordById(change.saved_record.id))
      entry.appendChild(button('查看已存判断', 'link-button', () => openRecordDrawer(change.saved_record.id)));
    if (change.before?.id && recordById(change.before.id))
      entry.appendChild(button('核对原判断和适用范围', 'link-button', () => openRecordDrawer(change.before.id)));
    panel.appendChild(entry);
  });
  (run.closeout?.messages || []).forEach((message) => panel.appendChild(node('p', 'detail-note', message)));
  (run.issues || []).forEach((issue) => panel.appendChild(node('p', 'notice notice-warn', issue.message)));
  return panel;
}

export function renderHandoffActions() {
  const download = $('handoffDownload');
  const path = projectPath() + '/HANDOFF.md';
  download.href = apiUrl(path);
  download.onclick = (event) => {
    event.preventDefault();
    downloadGatewayFile(path, 'HANDOFF.md').catch((error) => showToast(displayError(error)));
  };
  const list = clear($('handoffRuns'));
  const outstanding = state.handoffs.filter((run) => run.status !== 'published');
  const latest = state.checkpoint?.handoff;
  if (latest) list.appendChild(button('查看最近交接回执', 'link-button', () => openHandoffReceipt(latest.id)));
  outstanding.forEach((run) => list.appendChild(button(
    (handoffStates[run.status] || '待处理') + ' · ' + (run.done || run.request_id),
    'link-button', () => openHandoffReceipt(run.id))));
}

export async function openHandoffReceipt(id) {
  const projectId = state.projectId;
  const body = node('div', 'detail-stack', '正在读取交接…');
  const foot = node('div', 'overlay-actions');
  const descriptor = { type: 'receipt', id };
  openDrawer('交接回执', '项目交接', body, foot, descriptor);
  try {
    const run = await request(projectPath(projectId) + '/handoffs/' + encodeURIComponent(id));
    if (state.drawer !== descriptor || state.projectId !== projectId) return;
    clear(body).appendChild(handoffSummary(run));
    if (run.status === 'in_progress' || run.status === 'pending') {
      foot.appendChild(button('恢复原请求', 'button', async (event) => {
        const control = event.currentTarget;
        control.disabled = true;
        try {
          const result = await postAction(projectId, 'handoffs', { expected_version: run.expected_version, request_id: run.request_id });
          await actions.loadProject(projectId);
          if (state.drawer === descriptor) await openHandoffReceipt(result.id);
        } catch (error) { showToast(displayError(error)); }
        finally { control.disabled = false; }
      }));
    }
    if (run.status === 'conflict' || run.status === 'pending') {
      foot.appendChild(button('核对后重新交接', 'button', () => openCheckpointEditor(run)));
    }
  } catch (error) {
    if (state.drawer === descriptor) body.textContent = displayError(error);
  }
}

export function openCheckpointEditor(seed) {
  const previous = seed?.request_id ? seed : null;
  const checkpoint = previous || state.checkpoint || {};
  const binding = previous || checkpoint.handoff || {};
  const projectId = state.projectId;
  const ui = knowledgeDialog('完成交接', '预览交接', { writes: true });
  beginWriteForm(ui.form);
  const controls = {};
  [['done', '本次完成', '实际提交了什么'], ['next_step', '下一步', '接手人先做哪一步'],
    ['checked', '已检查', '实际核对过的范围'], ['unchecked', '未检查', '尚未核对的范围'],
    ['pending_items', '待处理事项', '每行一项']].forEach(([key, label, hint]) => {
    const prior = key === 'pending_items' ? (binding.pending_items || []).join('\n') : (previous ? previous[key] : '');
    const input = textareaControl('handoff_' + key, prior || '', hint);
    input.required = ['done', 'next_step'].includes(key);
    controls[key] = input;
    ui.fields.appendChild(formField(label, input));
  });
  const roles = new Map((binding.assets || []).filter((a) => a.id).map((a) => [a.id, a.role]));
  const choices = collapsible('选择下次续改的版本与参考资料');
  choices.open = true;
  const roleList = node('div', 'checkbox-list');
  const assetChoices = sortedAssets().map((asset) => {
    const row = node('div', 'version-choice form-field');
    const select = selectControl('role_' + asset.id, roleOptions, roles.get(asset.id) || '');
    const label = node('label', null, assetPickerLabel(asset) + ' · ' + asset.sha256.slice(0, 10));
    label.htmlFor = select.id;
    row.append(label, select);
    roleList.appendChild(row);
    return { asset, select };
  });
  if (assetChoices.length) choices.appendChild(roleList);
  const attachment = inputControl('file', 'handoff_attachment');
  const attachRole = selectControl('handoff_attach_role', roleOptions.slice(1), 'continue');
  choices.append(formField('随本次交接登记新文件', attachment), formField('新文件用途', attachRole));
  ui.fields.appendChild(choices);
  if (previous && (previous.records?.length || previous.assets?.some((a) => !a.id))) {
    ui.fields.appendChild(node('p', 'notice notice-warn', '原请求含判断变更或未登记的文件。请对照下方原提议，先核对已存记录，补上仍需带入的判断和文件。'));
    const prior = collapsible('查看原提议');
    prior.appendChild(handoffSummary(previous));
    ui.fields.appendChild(prior);
  }

  const evidence = collapsible('关联判断或补一条候选');
  const recordList = recordCheckboxes('handoff_record');
  const selected = new Set(checkpoint.record_ids || []);
  recordList.querySelectorAll('input').forEach((input) => { input.checked = selected.has(input.value); });
  const title = inputControl('text', 'handoff_candidate', '', '需要后续核实的业务问题');
  const body = textareaControl('handoff_candidate_body', '', '保留采用前要核实的内容');
  const source = inputControl('text', 'handoff_candidate_source', '', '出处或提出问题的位置');
  evidence.append(recordList, formField('补录候选', title), formField('候选说明', body), formField('候选出处', source));
  ui.fields.appendChild(evidence);
  const preview = node('div');
  ui.fields.appendChild(preview);
  let prepared = null;
  const reset = () => {
    prepared = null;
    clear(preview);
    ui.setAction('预览交接');
  };
  ui.fields.addEventListener('input', reset);
  ui.fields.addEventListener('change', reset);

  async function readPayload() {
    const assets = assetChoices.filter((item) => item.select.value).map(({ asset, select }) => ({
      role: select.value, asset_id: asset.id, sha256: asset.sha256
    }));
    const file = attachment.files[0];
    if (file) {
      if (file.size > 16 * 1024 * 1024) throw new Error('单个文件上限为 16 MiB。');
      assets.push({ role: attachRole.value, name: file.name, content_base64: encodeBase64(await file.arrayBuffer()) });
    }
    const records = [];
    if (title.value.trim() || body.value.trim() || source.value.trim()) {
      if (!title.value.trim()) throw new Error('请填写候选的业务问题。');
      records.push({
        mode: 'candidate', record: {
          title: title.value.trim(), body: body.value.trim(), source: source.value.trim(), source_type: 'inferred'
        }
      });
    }
    return {
      done: controls.done.value.trim(), next_step: controls.next_step.value.trim(), checked: controls.checked.value.trim(),
      unchecked: controls.unchecked.value.trim(), pending_items: controls.pending_items.value.split('\n').map((s) => s.trim()).filter(Boolean),
      record_ids: checkedValues(ui.form, 'handoff_record_ids'), records, assets
    };
  }

  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!ui.ready() || state.projectId !== projectId) return;
    ui.setPending(true);
    try {
      if (!prepared) {
        const handoff = await readPayload();
        const version = Number(ui.form.dataset.expectedVersion);
        const result = await postAction(projectId, 'preview-handoff', { expected_version: version, handoff });
        if (!ui.active()) return;
        clear(preview).appendChild(handoffSummary(result));
        ui.message('');
        if (result.status === 'ready') {
          prepared = { handoff, expected_version: version, request_id: requestId() };
          ui.setAction('确认并完成交接');
        } else if (result.status === 'conflict') {
          ui.message('项目版本已变化。请重读后核对。', {
            error: true, label: '重读当前项目', recover: async () => {
              await actions.loadProject(projectId);
              if (ui.active() && state.project) { rebaseWriteForm(ui.form); reset(); ui.message('已读取 v' + state.project.version + '。请核对选择并再次预览。'); }
            }
          });
        }
        preview.scrollIntoView({ block: 'nearest' });
      } else {
        const result = await postAction(projectId, 'handoffs', prepared);
        ui.setPending(false);
        if (!ui.active()) return;
        closeModal();
        await actions.loadProject(projectId);
        if (state.projectId === projectId) await openHandoffReceipt(result.id);
      }
    } catch (error) { if (ui.active()) ui.message(displayError(error), { error: true }); }
    finally { if (ui.active()) ui.setPending(false); }
  });
  ui.open();
}

function reviewSource(summary) {
  const p = node('p', 'review-meta');
  const asset = assetById(summary.evidence_asset_id);
  p.append('复核人 ' + summary.reviewer + ' · 证据 ');
  if (asset) p.appendChild(button(asset.name, 'link-button', () => openAssetDrawer(asset.id)));
  else p.append(summary.evidence_asset_id);
  p.append(' · ' + summary.evidence_location);
  return p;
}

function workflowWrite(ui, expectedVersion, action, build, after) {
  const projectId = state.projectId;
  beginWriteForm(ui.form);
  ui.form.dataset.expectedVersion = String(expectedVersion);
  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (state.projectId !== projectId || !ui.ready()) return;
    ui.setPending(true);
    try {
      const payload = build();
      const envelope = writeEnvelope(ui.form, action, payload);
      await postAction(projectId, action, { ...envelope, ...payload });
      ui.setPending(false);
      if (!ui.active()) return;
      closeModal();
      if (await actions.loadProject(projectId)) after();
    } catch (error) {
      if (ui.active()) {
        ui.message(displayError(error), { error: true });
        if (error.status === 409) {
          ui.setCanSubmit(false);
          ui.message(displayError(error) + '。请核对现行修订后重新操作。', {
            error: true, label: '查看现行版本', recover: async () => {
              closeModal();
              if (await actions.loadProject(projectId)) after();
            }
          });
        }
      }
    } finally { if (ui.active()) ui.setPending(false); }
  });
  ui.open();
}

export async function openReviewBoard(filters = {}) {
  const projectId = state.projectId;
  const desc = { type: 'review-board' };
  const body = node('div', 'detail-stack', '正在读取复核位置…');
  const foot = node('div', 'review-actions');
  openDrawer('交付位置复核', state.project.name, body, foot, desc);
  const qs = new URLSearchParams({ ...filters, include_history: 'true' });
  try {
    const result = await request(projectPath(projectId) + '/delivery-reviews?' + qs);
    if (state.drawer !== desc || state.projectId !== projectId) return;
    clear(body);
    body.append(button('列全待确认与未复核事项 →', 'link-button', () => openTaskContext([], 'pending', true)));
    for (const record of new Map([...state.records, ...state.businessRecords].filter(r => r.evidence_stale).map(r => [r.id, r])).values()) {
      body.append(button('依据已更新 · ' + record.title, 'link-button', () => openRecordDrawer(record.id, record.revision)));
    }
    const historical = collapsible('已由具体位置接替的文件级记录');
    let historicalCount = 0;
    for (const link of result.impacts) {
      const card = node('section', 'review-card');
      card.appendChild(node('h3', null, link.asset_name + ' · ' + assetLocation(link)));
      const record = recordById(link.record_id);
      card.appendChild(node('p', null, (record?.title || link.record_id) + (link.scope_key ? ' · ' + link.scope_key : '')));
      card.appendChild(node('p', 'review-meta', reviewLabels[link.status] + ' · 登记于判断修订 ' + link.record_revision +
        ' · 应核对修订 ' + link.required_revision + ' · 原件 ' + link.asset_sha256.slice(0, 12)));
      if (link.evidence_stale) card.append(node('p', 'form-error', '依据原件已更新，待复核'));
      if (link.latest_review) {
        for (const value of [link.latest_review.verification_check, link.latest_review.check_result]) {
          if (value) card.append(node('p', 'review-meta', value));
        }
        card.append(node('p', null, link.latest_review.conclusion), reviewSource(link.latest_review));
      }
      if (link.review_history?.length) {
        const history = collapsible('核查历史（' + link.review_history.length + '）');
        link.review_history.forEach((rev) => history.append(
          node('p', null, '判断修订 ' + rev.record_revision + ' · ' + reviewLabels[rev.result] + ' · ' + rev.conclusion),
          reviewSource(rev)));
        card.appendChild(history);
      }
      if (!link.superseded) {
        const reviewActions = node('div', 'review-actions');
        reviewActions.append(button('打开固定版本', 'link-button', () => openAssetDrawer(link.asset_id)),
          button('登记核查结果', 'button button-small', () => openReviewResult(link, result.version)));
        if (link.location.kind === 'file') reviewActions.appendChild(button('补具体位置', 'link-button', () =>
          openImpactEditor({ record_id: link.record_id, asset_id: link.asset_id })));
        card.appendChild(reviewActions);
        body.appendChild(card);
      } else { historical.appendChild(card); historicalCount++; }
    }
    if (historicalCount) body.appendChild(historical);
    if (!result.impacts.length) body.appendChild(emptyList('还没有登记需要核查的交付位置。'));
    if (state.assets.length && state.records.length) {
      foot.appendChild(button('关联判断与交付位置', 'button button-primary', () => openImpactEditor(filters)));
    } else foot.appendChild(node('p', 'detail-note', '登记固定文件和判断后可以关联位置。'));
  } catch (error) { if (state.drawer === desc) body.textContent = displayError(error); }
}

export function openImpactEditor(filters = {}) {
  const ui = knowledgeDialog('关联判断与交付位置', '登记待复核位置', { writes: true });
  const asset = selectControl('impact_asset', assetOptions(), filters.asset_id);
  const record = selectControl('impact_record', state.records.map((r) => ({
    value: r.id, label: r.title + ' · 修订 ' + r.revision
  })), filters.record_id);
  const scope = selectControl('impact_scope', [], '');
  function fillScopes() {
    clear(scope);
    scope.add(new Option('整条判断', ''));
    for (const [key, piece] of Object.entries(recordById(record.value)?.scope_decisions || {})) {
      scope.add(new Option(piece.scope || key, key));
    }
  }
  record.addEventListener('change', fillScopes);
  fillScopes();
  const kind = selectControl('impact_kind', enumChoices(locationLabels), 'page');
  const location = inputControl('text', 'impact_location', '', '例如第 4 页、费用核算章节或提交报账场景');
  location.required = true;
  kind.addEventListener('change', () => {
    location.required = kind.value !== 'file';
    location.disabled = !location.required;
  });
  ui.fields.append(formField('固定交付版本', asset), formField('依据的判断', record), formField('影响范围', scope),
    formField('位置类型', kind), formField('具体位置', location));
  workflowWrite(ui, state.project.version, 'delivery-impacts', () => ({
    impact: {
      asset_id: asset.value, record_id: record.value, record_revision: recordById(record.value).revision,
      location: { kind: kind.value, value: kind.value === 'file' ? '' : location.value.trim() },
      ...(scope.value ? { scope_key: scope.value } : {})
    }
  }), () => openReviewBoard({ asset_id: asset.value }));
}

export function openReviewResult(link, version) {
  const ui = knowledgeDialog('登记核查结果', '保存复核', { writes: true });
  ui.fields.appendChild(node('p', 'dialog-note', link.asset_name + ' · ' + assetLocation(link) + ' · 判断修订 ' + link.required_revision));
  const result = selectControl('review_result', enumChoices({ needs_changes: '仍需修改', passed: '通过' }), 'needs_changes');
  const evidence = selectControl('review_evidence', assetOptions(), link.asset_id);
  const spot = inputControl('text', 'review_spot', '', '已核对的页码、段落或场景');
  const conclusion = textareaControl('review_conclusion', '', '核对了什么，发现了什么');
  const reviewer = inputControl('text', 'review_reviewer', '', '实际核查人或助手');
  [spot, conclusion, reviewer].forEach((c) => { c.required = true; });
  const check = inputControl('text', 'review_check', link.verification_check || recordById(link.record_id)?.verification_check, '如何证伪或验证？');
  const observed = inputControl('text', 'review_observed', '', '实际观察');
  ui.fields.append(formField('验证检查', check), formField('检查结果', observed), formField('核查结果', result), formField('核查所据固定原件', evidence),
    formField('证据位置', spot), formField('核查结论', conclusion), formField('复核人', reviewer));
  workflowWrite(ui, version, 'delivery-reviews', () => ({
    review: {
      verification_check: check.value.trim(), check_result: observed.value.trim(),
      impact_id: link.id, record_revision: link.required_revision, result: result.value,
      evidence_asset_id: evidence.value, evidence_location: spot.value.trim(),
      conclusion: conclusion.value.trim(), reviewer: reviewer.value.trim()
    }
  }), () => openReviewBoard({ asset_id: link.asset_id }));
}

export function openNewProjectModal() {
  state.conflict = null;
  const form = document.createElement('form');
  beginWriteForm(form);
  form.className = 'form-stack';
  form.noValidate = true;
  const name = inputControl('text', 'projectNameInput', '', '例如：Veda 首版本机验证');
  name.required = true;
  form.appendChild(formField('项目名称', name));
  const goal = textareaControl('projectGoalInput', '', '这个项目希望下一次工作接着完成什么？');
  goal.required = true;
  form.appendChild(formField('项目目标', goal));
  form.appendChild(node('p', 'form-help', '创建后会直接切换到新项目；项目内的记录、原件和交接停点彼此隔离。'));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submitNewProject(form);
  });
  const foot = node('div');
  foot.appendChild(button('取消', 'button', closeModal));
  foot.appendChild(button('创建项目', 'button button-primary', () => form.requestSubmit()));
  openModal('新建项目', form, foot, { type: 'project-form' });
}

async function submitNewProject(form) {
  const errorNode = form.querySelector('.form-error');
  if (errorNode) errorNode.remove();
  const name = form.elements.projectNameInput.value.trim();
  const goal = form.elements.projectGoalInput.value.trim();
  if (!name || !goal) {
    form.insertBefore(node('p', 'form-error', '项目名称和目标都需要填写。'), form.firstChild);
    return;
  }
  const submitButton = $('modalFoot').querySelector('button.button-primary');
  if (submitButton) submitButton.disabled = true;
  try {
    const creationId = writeEnvelope(form, 'create-project', { name, goal }).request_id;
    const result = await request('/api/projects', {
      method: 'POST',
      body: JSON.stringify({ name, goal, request_id: creationId })
    });
    closeModal();
    const id = result.id || (result.project && result.project.id);
    await actions.loadProjects(id);
    showToast('项目已创建。');
  } catch (error) {
    if (submitButton) submitButton.disabled = false;
    form.insertBefore(node('p', 'form-error', displayError(error)), form.firstChild);
  }
}

const proposalStatusLabels = {
  proposed: '待审核',
  applied: '已采用',
  reverted: '已撤销',
  rejected: '已驳回'
};

function coreProposalCard(proposal, projectId, refresh) {
  const card = node('article', 'core-proposal');
  const head = node('div', 'core-proposal-head');
  const badgeClass = proposal.status === 'applied' ? 'is-success'
    : proposal.status === 'proposed' ? 'is-warn'
      : 'is-muted';
  head.append(
    node('span', `core-badge ${badgeClass}`, proposalStatusLabels[proposal.status] || proposal.status),
    node('span', 'core-meta', `基于 v${proposal.base_version} · ${proposal.provider}/${proposal.model || '默认模型'}`)
  );
  card.appendChild(head);

  const plan = proposal.plan || {};
  card.appendChild(node('p', 'core-summary', plan.summary || '（无摘要）'));
  if (proposal.source_summary) {
    card.appendChild(node('p', 'detail-note', `来源材料：${proposal.source_summary}`));
  }

  const coverage = plan.material_coverage;
  if (!coverage) {
    card.appendChild(node('p', 'notice notice-warn', '此提议生成时未登记读取范围。采用前请按原件逐项核对。'));
  } else {
    const scope = [];
    if (coverage.asset) {
      const { lines_read, total_lines, characters_sent, extraction_scope } = coverage.asset;
      scope.push(`原件读取 ${lines_read} / ${total_lines} 个提取行，提交 ${characters_sent} 字符（含行号标记）。`);
      scope.push(extraction_scope);
    }
    if (coverage.text) {
      scope.push(`补充材料提交 ${coverage.text.characters_sent} / ${coverage.text.total_characters} 字符。`);
    }
    const coverageSection = node('section', coverage.truncated ? 'notice notice-warn' : 'detail-note');
    coverageSection.appendChild(node('strong', null, '本次分析的材料范围'));
    for (const line of [...(coverage.warnings || []), ...scope]) {
      coverageSection.appendChild(node('p', null, line));
    }
    card.appendChild(coverageSection);
  }

  const records = Array.isArray(plan.records) ? plan.records : [];
  if (records.length) {
    const list = node('div', 'core-changes');
    records.forEach((entry, idx) => {
      const item = node('div', 'core-change-item');
      const patch = entry.patch || {};
      const actionLabel = entry.action === 'revise' ? '修订已有记录' : '新增候选记录';
      const title = patch.title || entry.before?.title || patch.id || `变更 #${idx + 1}`;
      item.appendChild(node('p', 'core-change-title', `${actionLabel}：${title}`));
      const metaBits = [];
      if (patch.kind) metaBits.push(`状态=${recordKindLabel(patch)}`);
      if (patch.scope) metaBits.push(`范围=${patch.scope}`);
      if (patch.effective_from) metaBits.push(`生效日=${patch.effective_from}`);
      metaBits.push('业务确认=未确认（待人工复核）');
      item.appendChild(node('p', 'core-meta', metaBits.join(' · ')));
      if (entry.before && entry.before.body && patch.body && entry.before.body !== patch.body) {
        item.appendChild(node('p', 'core-diff-old', `原：${entry.before.body}`));
      }
      if (patch.body) item.appendChild(node('p', 'core-diff-new', `新：${patch.body}`));
      if (patch.source) item.appendChild(node('p', 'detail-note', `出处：${patch.source}`));
      if (patch.quote) item.appendChild(node('p', 'quote', patch.quote));
      if (entry.evidence_check) {
        const check = entry.evidence_check;
        item.appendChild(node('p', 'detail-note', quoteCheckLabels[check.status]));
        if (check.asset_id) {
          item.appendChild(button('查看固定原件', 'link-button',
            () => openAssetDrawer(check.asset_id, null, check.matched_lines?.[0])));
        }
      }
      list.appendChild(item);
    });
    card.appendChild(list);
  } else {
    card.appendChild(node('p', 'detail-note', '本次分析未建议新增或修改底账记录。'));
  }

  if (Array.isArray(plan.open_questions) && plan.open_questions.length) {
    card.appendChild(detailBlock('待人工确认问题', plan.open_questions.map((q) => `• ${q}`).join('\n')));
  }
  if (Array.isArray(plan.warnings) && plan.warnings.length) {
    card.appendChild(detailBlock('风险与提醒', plan.warnings.map((w) => `• ${w}`).join('\n')));
  }

  const usage = proposal.usage || {};
  const usageBits = [];
  if (usage.input_tokens) usageBits.push(`输入 ${usage.input_tokens}`);
  if (usage.output_tokens) usageBits.push(`输出 ${usage.output_tokens}`);
  if (proposal.applied_version) usageBits.push(`采用版本 v${proposal.applied_version}`);
  if (proposal.reverted_version) usageBits.push(`撤销版本 v${proposal.reverted_version}`);
  if (usageBits.length) card.appendChild(node('p', 'core-meta', usageBits.join(' · ')));

  const bar = node('div', 'core-proposal-actions');
  const runProposalAction = async (path, body, successMsg, triggerBtn) => {
    triggerBtn.disabled = true;
    try {
      await request(`${projectPath(projectId)}/proposals/${encodeURIComponent(proposal.id)}/${path}`, {
        method: 'POST',
        body: JSON.stringify(body)
      });
      await actions.loadProject(projectId);
      showToast(successMsg);
      await refresh();
    } catch (error) {
      triggerBtn.disabled = false;
      showToast(displayError(error));
    }
  };

  if (proposal.status === 'proposed') {
    if (records.length) {
      const applyBtn = button('原子采用全部', 'button button-primary button-compact', () => {
        runProposalAction('apply', {
          expected_version: state.project?.version,
          request_id: requestId()
        }, '已原子采用本次变更提议。', applyBtn);
      });
      bar.appendChild(applyBtn);
    }
    const rejectBtn = button('驳回', 'button button-compact', () => {
      runProposalAction('reject', {}, '已驳回该候选提议。', rejectBtn);
    });
    bar.appendChild(rejectBtn);
  } else if (proposal.status === 'applied') {
    const revertBtn = button('整组撤销', 'button button-compact', () => {
      runProposalAction('revert', {
        expected_version: state.project?.version,
        request_id: requestId()
      }, '已整组撤销该次变更。', revertBtn);
    });
    bar.appendChild(revertBtn);
  }
  if (bar.childNodes.length) card.appendChild(bar);
  return card;
}

export function openCoreDrawer() {
  if (!state.project) return;
  const projectId = state.projectId;
  const body = node('div', 'detail-stack');
  const foot = node('div', 'overlay-actions');
  const drawer = { type: 'core-panel', projectId };
  const refresh = () => loadCorePanel();
  foot.appendChild(button('刷新', 'button', refresh));
  openDrawer('实验功能 · Veda Core', `${state.project.name} · v${text(state.project.version, '—')}`, body, foot, drawer);

  async function loadCorePanel() {
    clear(body).appendChild(node('p', 'detail-note', '正在读取 ChatGPT 订阅状态、项目外发策略与候选提议…'));
    let auth;
    let policy;
    let proposals;
    try {
      const [authRes, policyRes, propRes] = await Promise.all([
        request('/api/auth/chatgpt?models=true'),
        request(`${projectPath(projectId)}/policy`),
        request(`${projectPath(projectId)}/proposals`)
      ]);
      auth = authRes;
      policy = policyRes;
      proposals = propRes.proposals || [];
    } catch (error) {
      if (state.drawer !== drawer) return;
      clear(body).appendChild(node('p', 'form-error', displayError(error)));
      return;
    }
    if (state.drawer !== drawer) return;
    clear(body);

    // 1. ChatGPT subscription status
    const authSection = node('section', 'detail-block core-section');
    authSection.appendChild(node('h3', 'detail-heading', 'ChatGPT 订阅授权（官方 Sign in with ChatGPT）'));
    if (auth.signed_in) {
      const who = auth.account_email || auth.account_name || auth.client_id || '已授权账号';
      authSection.appendChild(node('p', 'field-value', `已连接：${who}${auth.expired ? '（访问令牌将自动刷新）' : ''}`));
      authSection.appendChild(node('p', 'detail-note', '凭证保存在本机用户配置目录（0600 权限），绝不写入项目 SQLite 或导出包。'));
      const logoutBtn = button('退出 ChatGPT 授权', 'button button-compact', async () => {
        logoutBtn.disabled = true;
        try {
          await request('/api/auth/chatgpt/logout', { method: 'POST', body: JSON.stringify({}) });
          showToast('已清除本机 ChatGPT 授权。');
          await refresh();
        } catch (error) {
          logoutBtn.disabled = false;
          showToast(displayError(error));
        }
      });
      authSection.appendChild(logoutBtn);
    } else {
      authSection.appendChild(node('p', 'detail-note', '尚未连接 ChatGPT 订阅。在终端运行下方官方授权命令（浏览器登录 + 本地回调），完成后点击「刷新」即可使用：'));
      const cmdInput = inputControl('text', 'coreLoginCmd', 'python3 veda.py auth login', '');
      cmdInput.readOnly = true;
      cmdInput.className = 'core-command';
      const cmdRow = node('div', 'core-inline');
      cmdRow.append(cmdInput, button('复制命令', 'button button-compact', () => copyTaskText(cmdInput, '登录命令')));
      authSection.appendChild(cmdRow);
      authSection.appendChild(node('p', 'detail-note', '也可以通过环境变量 VEDA_MODEL_BASE_URL=http://127.0.0.1:11434/v1 接入本机模型（Ollama 等）。'));
    }
    if (auth.models_error) {
      authSection.appendChild(node('p', 'detail-note', `模型列表提示：${auth.models_error}`));
    }
    body.appendChild(authSection);

    // 2. Project egress policy
    const policySection = node('section', 'detail-block core-section');
    policySection.appendChild(node('h3', 'detail-heading', '本项目外发与模型策略'));
    const allowLabel = node('label', 'check-option');
    const allowCheck = document.createElement('input');
    allowCheck.type = 'checkbox';
    allowCheck.checked = Boolean(policy.allow_external_model);
    allowLabel.append(allowCheck, document.createTextNode('允许本项目调用云端模型（ChatGPT 订阅 / 外部接口）进行增量整理'));
    policySection.appendChild(allowLabel);
    policySection.appendChild(node('p', 'detail-note', '默认关闭：未勾选时只允许本机回环地址模型，彻底防止涉密项目内容意外发往云端。'));

    const modelOptions = Array.isArray(auth.models) ? auth.models : [];
    let modelControl;
    if (modelOptions.length) {
      const opts = [{ value: '', label: '— 自动选择可用默认模型 —' }].concat(
        modelOptions.map((m) => ({ value: m.id, label: m.name && m.name !== m.id ? `${m.name} (${m.id})` : m.id }))
      );
      if (policy.default_model && !opts.some((o) => o.value === policy.default_model)) {
        opts.push({ value: policy.default_model, label: policy.default_model });
      }
      modelControl = selectControl('coreDefaultModel', opts, policy.default_model || '');
    } else {
      modelControl = inputControl('text', 'coreDefaultModel', policy.default_model || '', '留空使用默认模型，或填写模型 slug');
    }
    policySection.appendChild(formField('项目默认模型（可选）', modelControl));
    const savePolicyBtn = button('保存项目策略', 'button button-compact', async () => {
      savePolicyBtn.disabled = true;
      try {
        await request(`${projectPath(projectId)}/policy`, {
          method: 'POST',
          body: JSON.stringify({
            allow_external_model: allowCheck.checked,
            default_model: modelControl.value.trim()
          })
        });
        showToast('项目外发策略已保存。');
        await refresh();
      } catch (error) {
        savePolicyBtn.disabled = false;
        showToast(displayError(error));
      }
    });
    policySection.appendChild(savePolicyBtn);
    body.appendChild(policySection);

    // 3. Submit incremental material to generate a proposal
    const analyzeSection = node('section', 'detail-block core-section');
    analyzeSection.appendChild(node('h3', 'detail-heading', '增量整理新材料（生成可审核提议）'));
    analyzeSection.appendChild(node('p', 'notice notice-warn',
      '固定原件从开头读取，最多 200 个提取行。长行和超过字符上限的内容会节选。提议会列出实际读取范围，采用前请按原件核对。'));
    const taskInput = inputControl('text', 'coreAnalyzeTask', '', '可选：例如「整理今日客户访谈，识别对口径的影响」');
    const assetOpts = [{ value: '', label: '— 不附加已登记原件 —' }].concat(
      sortedAssets().map((asset) => ({ value: asset.id, label: assetPickerLabel(asset) }))
    );
    const assetSelect = selectControl('coreAnalyzeAsset', assetOpts, '');
    const textInput = textareaControl('coreAnalyzeText', '', '粘贴会议纪要、客户微信反馈、需求变更说明等新增材料…');
    const analyzeError = node('p', 'form-error', '');
    analyzeError.hidden = true;
    const runBtn = button('生成候选变更提议', 'button button-primary', async () => {
      analyzeError.hidden = true;
      if (!textInput.value.trim() && !assetSelect.value) {
        analyzeError.textContent = '请粘贴新增材料文本，或选择一份已登记原件。';
        analyzeError.hidden = false;
        return;
      }
      runBtn.disabled = true;
      runBtn.textContent = '正在分析…';
      try {
        await request(`${projectPath(projectId)}/proposals`, {
          method: 'POST',
          body: JSON.stringify({
            task: taskInput.value.trim(),
            asset_id: assetSelect.value || null,
            text: textInput.value.trim(),
            model: modelControl.value.trim() || null,
            request_id: requestId()
          })
        });
        showToast('已生成候选变更提议，请先审核再决定是否采用。');
        await refresh();
      } catch (error) {
        runBtn.disabled = false;
        runBtn.textContent = '生成候选变更提议';
        analyzeError.textContent = displayError(error);
        analyzeError.hidden = false;
      }
    });
    analyzeSection.append(
      analyzeError,
      formField('整理焦点（可选）', taskInput),
      formField('分析已登记固定原件（可选）', assetSelect),
      formField('新增材料正文', textInput),
      runBtn
    );
    body.appendChild(analyzeSection);

    // 4. Proposal list
    const listSection = node('section', 'detail-block core-section');
    listSection.appendChild(node('h3', 'detail-heading', `候选变更提议（${proposals.length}）`));
    if (!proposals.length) {
      listSection.appendChild(node('p', 'detail-note', '还没有生成过提议。Veda Core 永远不会绕过审核直接改写底账；采用后也可以在无新修订冲突时一键整组撤销。'));
    } else {
      proposals.forEach((proposal) => listSection.appendChild(coreProposalCard(proposal, projectId, refresh)));
    }
    body.appendChild(listSection);
  }

  loadCorePanel();
}
