/* Knowledge list, record details/editor, scoped decisions, revisions, and reusable methods. */

import {
  ApiError, actions, beginWriteForm, displayError, postAction, projectPath,
  rebaseWriteForm, request, state, writeEnvelope, writeErrorMessage
} from './state.js';
import {
  $, button, clear, closeDrawer, closeModal, collapsible, compactConflictValue,
  confirmationLabel, confirmationLabels, cueClassForRecord, detailBlock,
  emptyList, enumChoices, formConflictNotice, formField, historyFieldLabels,
  historyValue, inputControl, isReuseCandidate, kindLabel, kindLabels,
  knowledgeDialog, methodFields, node, openDrawer, openModal, recordKindLabel,
  recordSubtitle, recordSummary, searchTerms, selectControl, showToast,
  sourceLabel, sourceLabels, text, textareaControl
} from './dom.js';
import {
  assetById, assetOptions, assetPickerLabel, assetVersion, getAssetRefs,
  openAssetDrawer, sortedAssets
} from './assets.js';

export function recordById(id, revision) {
  const current = state.records.find((record) => record.id === id);
  if (revision == null || current?.revision === revision) return current;
  const operative = state.businessRecords.find((record) => record.id === id && record.revision === revision);
  if (operative) return operative;
  const saved = state.history.find((event) => ['record_saved', 'method_reused'].includes(event.type) &&
    event.entity_id === id && event.after?.revision === revision);
  return saved?.after;
}

export function recordReference(ref, className) {
  const record = recordById(ref.id, ref.revision);
  if (!record) return node('span', 'detail-note', '相应修订的记录未找到');
  const label = `${record.title || '未命名记录'} · 修订 ${record.revision}`;
  return button(label, className, () => openRecordDrawer(record.id, record.revision));
}

export function relatedAssetsForRecord(record) {
  return state.assets.filter((asset) => {
    if (record.source_asset_id && String(asset.id) === String(record.source_asset_id)) return true;
    return getAssetRefs(asset).some((ref) => String(ref.id) === String(record.id) && (
      ref.revision === undefined || ref.revision === null || String(ref.revision) === String(record.revision)
    ));
  });
}

export function recordNeedsAttention(record) {
  const check = (item) => item.evidence_stale || ['open', 'trial', 'draft'].includes(item.kind)
    || (item.kind === 'adopted' && item.confirmation === 'none');
  if (check(record)) return true;
  return Object.values(record.scope_decisions || {}).some(check);
}

export function recordMatches(record, entry, terms) {
  if (!terms.length) return true;
  const fields = [record.id, record.title, record.body, record.scope, record.source, record.quote, record.reason,
    record.alternative, record.counterevidence, record.revisit, recordKindLabel(record),
    confirmationLabel(record.confirmation), sourceLabel(record.source_type)];
  if (entry?.method) fields.push(...methodFields.map(([key]) => entry.method[key]));
  for (const [key, piece] of Object.entries(record.scope_decisions || {})) {
    fields.push(key, piece.scope, piece.body, piece.source, piece.quote, piece.confirmed_by,
      piece.reason, piece.counterevidence, piece.revisit, kindLabel(piece.kind), confirmationLabel(piece.confirmation));
  }
  const assets = entry?.assets || relatedAssetsForRecord(record);
  fields.push(...assets.flatMap((asset) => [asset.name, asset.id, asset.sha256]));
  const haystack = fields.join(' ').toLocaleLowerCase('zh-CN');
  return terms.every((term) => haystack.includes(term));
}

export function recordCheckboxes(prefix) {
  const wrap = node('div', 'checkbox-list');
  if (!state.records.length) {
    wrap.appendChild(node('p', 'form-help', '当前还没有记录可关联。'));
    return wrap;
  }
  state.records.forEach((record) => {
    const label = node('label', 'check-option');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.name = `${prefix}_ids`;
    checkbox.value = record.id;
    label.appendChild(checkbox);
    label.appendChild(node('span', null, `${text(record.title, '未命名记录')} · 修订 ${text(record.revision, '—')}`));
    wrap.appendChild(label);
  });
  return wrap;
}

export function checkedValues(form, name) {
  return Array.from(form.querySelectorAll(`input[name="${name}"]:checked`)).map((input) => input.value);
}

export function renderKnowledge() {
  const terms = searchTerms($('knowledgeQuery').value);
  const filter = $('knowledgeFilter').value;
  const list = clear($('knowledgeResults'));
  const notice = $('knowledgeNotice');
  notice.textContent = state.knowledgeNotice;
  notice.hidden = !state.knowledgeNotice;
  $('knowledgeFilter').disabled = Boolean(state.knowledgeNotice);

  const records = state.records.slice().reverse().filter((record) => {
    const entry = state.knowledge.get(record.id);
    if (!state.knowledgeNotice && filter === 'reusable' && !entry?.method_current) return false;
    if (!state.knowledgeNotice && filter === 'review' && (!entry?.method || entry.method_current)) return false;
    return recordMatches(record, entry, terms);
  });
  $('knowledgeCount').textContent = state.records.length ? `${records.length} 条积累` : '';

  records.forEach((record) => {
    const entry = state.knowledge.get(record.id);
    const method = entry?.method;
    const showMethod = Boolean(method && ['reusable', 'review'].includes(filter));
    const item = node('li');
    const row = button(null, 'knowledge-row', () => openRecordDrawer(record.id, null, showMethod));
    const main = node('span', 'knowledge-main');
    const title = text(record.title, '未命名记录');
    main.appendChild(node('span', 'knowledge-row-title', showMethod ? method.title : title));
    const summary = showMethod ? recordSummary({ title: method.title, body: method.steps }) || method.applies_when : recordSummary(record);
    if (summary) main.appendChild(node('span', 'knowledge-summary', summary));
    if (method && !showMethod) main.appendChild(node('span', 'knowledge-method-name', `方法 · ${method.title}`));
    const metadata = showMethod ? [`原问题 · ${title}`] :
      [record.scope, entry?.assets?.length ? `${entry.assets.length} 份关联文件` : ''].filter(Boolean);
    if (metadata.length) main.appendChild(node('span', 'knowledge-meta', metadata.join(' · ')));
    row.appendChild(main);

    const cues = node('span', 'knowledge-cues');
    if (!showMethod) {
      cues.appendChild(node('span', `record-cue ${cueClassForRecord(record)}`, recordKindLabel(record)));
      if (record.confirmation && (record.confirmation !== 'none' || record.kind === 'adopted')) {
        const label = record.confirmation === 'none' ? '业务未确认' : confirmationLabel(record.confirmation);
        cues.appendChild(node('span', 'record-cue', label));
      }
    }
    if (method) {
      cues.appendChild(node('span', `method-cue${entry.method_current ? '' : ' is-warn'}`,
        entry.method_current ? '可复用' : '方法待复核'));
    }
    row.appendChild(cues);
    item.appendChild(row);
    list.appendChild(item);
  });

  if (!records.length) {
    const message = state.records.length ? '没有符合条件的积累，试试其他词或筛选。' : '这个项目还没有积累。';
    list.appendChild(node('li', 'knowledge-empty', message));
  }
}

export function renderRecordList(container, records, emptyMessage) {
  clear(container);
  if (!records.length) {
    container.appendChild(emptyList(emptyMessage));
    return;
  }
  records.forEach((record) => {
    const row = node('button', 'record-row');
    row.type = 'button';
    row.setAttribute('aria-label', `查看记录：${text(record.title, '未命名记录')}`);
    const main = node('span', 'record-main');
    main.appendChild(node('span', 'record-title', text(record.title, '未命名记录')));
    const summary = recordSummary(record);
    if (summary) main.appendChild(node('span', 'record-summary', summary));
    main.appendChild(node('span', 'record-sub', recordSubtitle(record)));
    row.appendChild(main);
    if (record.evidence_stale) row.append(node('span','record-cue is-warn','依据更新'));
    if (record.kind === 'adopted' && record.confirmation === 'none') {
      row.appendChild(node('span', 'record-cue is-warn', '业务未确认'));
    }
    row.appendChild(node('span', `record-cue ${cueClassForRecord(record)}`, recordKindLabel(record)));
    row.addEventListener('click', () => openRecordDrawer(record.id, record.revision));
    container.appendChild(row);
  });
}

function recordAssetButton(asset, record) {
  const ref = button(null, 'knowledge-asset', () => openAssetDrawer(asset.id, record));
  ref.appendChild(node('span', 'knowledge-asset-name', text(asset.name, '未命名文件')));
  const revision = getAssetRefs(asset).find((item) => item.id === record.id)?.revision;
  const metadata = [assetVersion(asset) ? `登记 v${assetVersion(asset)}` : '',
    revision ? `关联修订 ${revision}` : '', asset.needs_review ? '依据已改，待复核' : ''].filter(Boolean);
  if (metadata.length) ref.appendChild(node('span', 'knowledge-meta', metadata.join(' · ')));
  return ref;
}

function methodValues(method) {
  const values = node('dl', 'method-values');
  methodFields.forEach(([key, label]) => {
    const field = node('div');
    field.appendChild(node('dt', 'field-label', label));
    field.appendChild(node('dd', 'field-value', method[key]));
    values.appendChild(field);
  });
  return values;
}

function buildMethodDetail(entry) {
  const section = node('section', 'method-panel');
  const heading = node('div', 'method-heading');
  heading.appendChild(node('h3', 'detail-heading', '可复用方法'));
  section.appendChild(heading);
  const methodActions = node('div', 'method-actions');
  if (!entry.method) {
    section.appendChild(button('整理方法', 'button button-small', () => openMethodEditor(entry)));
    return section;
  }

  if (entry.method_current) {
    heading.appendChild(node('span', 'method-cue', '可复用'));
    methodActions.appendChild(button('用于其他项目', 'button button-primary button-small', () => openReuseDialog(entry)));
    methodActions.appendChild(button('编辑方法', 'button button-small', () => openMethodEditor(entry)));
  } else {
    heading.appendChild(node('span', 'method-cue is-warn', '待复核'));
    const prior = entry.method.record_revision;
    section.appendChild(node('p', 'notice notice-warn', `方法依据修订 ${prior}，当前记录为修订 ${entry.record.revision}。请核对后重新核准。`));
    methodActions.appendChild(button('复核并重新核准', 'button button-primary button-small', () => openMethodEditor(entry)));
  }
  methodActions.appendChild(button('撤回可复用方法', 'link-button muted', () => openMethodEditor(entry, true)));
  section.appendChild(methodValues(entry.method));
  section.appendChild(methodActions);
  return section;
}

function appendScopedDecisions(container, record, historical) {
  const section = node('section', 'detail-block');
  section.appendChild(node('h3', 'detail-heading', '分项范围与确认'));
  const scopes = Object.entries(record.scope_decisions || {});
  for (const [key, piece] of scopes) {
    const card = node('div', 'review-card');
    card.append(node('h3', null, piece.scope || key), node('p', null, piece.body || ''),
      node('p', 'review-meta', [kindLabel(piece.kind), confirmationLabel(piece.confirmation), piece.confirmed_by].filter(Boolean).join(' · ')));
    if (piece.source || piece.quote) card.appendChild(node('p', 'detail-source', [piece.source, piece.quote].filter(Boolean).join('\n')));
    if (piece.evidence_stale) card.append(node('p', 'form-error', '此项依据已更新，待复核'));
    if (piece.source_asset_id) card.appendChild(button('打开确认依据', 'link-button', () => openAssetDrawer(piece.source_asset_id)));
    [['验证检查', piece.verification_check], ['检查结果', piece.check_result], ['判断理由', piece.reason], ['备选做法', piece.alternative], ['反证', piece.counterevidence], ['何时重看', piece.revisit]].forEach(
      ([label, value]) => { if (value) card.appendChild(detailBlock(label, value)); });
    if (!historical) card.appendChild(button('核定此范围', 'link-button', () => openScopeEditor(record, key)));
    section.appendChild(card);
  }
  if (!historical) section.appendChild(button('添加分项范围', 'link-button', () => openScopeEditor(record)));
  if (scopes.length || !historical) container.appendChild(section);
}

function buildRecordDetail(record, historical) {
  const body = node('div', 'detail-stack');
  if (record.evidence_stale) body.append(node('p', 'form-error', '依据已更新，请核对新原件并修订引用。'));
  if (record.verification_check) body.append(detailBlock('验证检查', record.verification_check));
  if (record.check_result) body.append(detailBlock('检查结果', record.check_result));
  const candidate = isReuseCandidate(record);
  const entry = historical ? null : state.knowledge.get(record.id);
  const assets = (entry?.assets || relatedAssetsForRecord(record)).map((asset) => assetById(asset.id) || asset);
  const original = assets.find((asset) => asset.id === record.source_asset_id);
  const related = assets.filter((asset) => asset.id !== record.source_asset_id);

  const facts = node('section', 'detail-block');
  facts.appendChild(node('h3', 'detail-heading', candidate ? '带入的候选做法' : '本项目学到什么'));
  facts.appendChild(node('p', 'field-value', record.body || '正文未登记。'));
  const meta = node('div', 'record-facts');
  meta.appendChild(detailBlock(candidate ? '方法适用条件' : '在本项目的适用范围', record.scope || '未登记'));
  meta.appendChild(detailBlock('业务确认', confirmationLabel(record.confirmation)));
  if (record.effective_from) meta.appendChild(detailBlock('业务生效日', record.effective_from));
  facts.appendChild(meta);
  if (candidate && record.reason) facts.appendChild(detailBlock('带入的目标任务', record.reason));
  if (candidate && record.revisit) facts.appendChild(detailBlock('在本项目要核实什么', record.revisit));
  if (candidate) {
    const event = state.history.find((e) => e.type === 'method_reused' && e.entity_id === record.id);
    const origin = event?.details;
    if (origin?.source_record_id) facts.appendChild(detailBlock('方法出处',
      '来源记录 ' + origin.source_record_id + ' · 修订 ' + origin.source_revision + ' · 方法登记 v' + origin.method_version));
  }
  body.appendChild(facts);

  const source = node('section', 'detail-block');
  source.appendChild(node('h3', 'detail-heading', '依据与出处'));
  source.appendChild(node('p', 'detail-source', [sourceLabel(record.source_type), record.source || '出处未登记'].join(' · ')));
  if (record.quote) source.appendChild(node('p', 'quote', record.quote));
  if (record.origin) {
    const origin = record.origin;
    const row = node('div', 'detail-origin');
    row.append(node('h4', 'detail-heading', '原对话出处'));
    const description = [origin.platform, origin.title, origin.source_ref, origin.message_ref, origin.captured_at].filter(Boolean);
    if (description.length) row.append(node('p', 'detail-source', description.join(' · ')));
    if (/^https?:\/\//i.test(origin.deep_link || '')) {
      const link = node('a', 'link-button', '打开原对话');
      link.href = origin.deep_link;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.append(link);
    }
    source.append(row);
  }
  if (original) source.appendChild(recordAssetButton(original, record));
  body.appendChild(source);
  appendScopedDecisions(body, record, historical);
  if (entry) body.appendChild(buildMethodDetail(entry));

  const delivery = node('section', 'detail-block');
  delivery.appendChild(node('h3', 'detail-heading', '相关交付与固定版本'));
  if (related.length) {
    const list = node('div', 'knowledge-assets');
    related.forEach((asset) => list.appendChild(recordAssetButton(asset, record)));
    delivery.appendChild(list);
  } else {
    delivery.appendChild(node('p', 'detail-note', '尚未关联交付文件。'));
  }
  body.appendChild(delivery);
  delivery.appendChild(button('查看交付复核位置', 'link-button', () => actions.openReviewBoard({ record_id: record.id })));
  delivery.appendChild(document.createTextNode('　'));
  delivery.appendChild(button('查看判断修订记录', 'link-button', () => openRevisionHistory(record)));

  const audit = node('details', 'record-audit');
  audit.appendChild(node('summary', null, '其他判断与记录信息'));
  const auditFields = node('div', 'record-audit-fields');
  [
    ['为什么这样判断', candidate ? '' : record.reason],
    ['曾排除的方案', record.alternative],
    ['反证或新反馈', record.counterevidence],
    ['何时复看', candidate ? '' : record.revisit],
    ['记录 ID', record.id]
  ].forEach(([label, value]) => {
    if (value) auditFields.appendChild(detailBlock(label, value));
  });
  audit.appendChild(auditFields);
  body.appendChild(audit);
  return body;
}

export function openRecordDrawer(id, revision, focusMethod = false) {
  const record = recordById(id, revision);
  if (!record) return;
  state.conflict = null;
  const foot = node('div', 'overlay-actions');
  const historical = recordById(id)?.revision !== record.revision;
  if (historical) {
    foot.appendChild(button('查看最新修订', 'button button-primary', () => openRecordDrawer(id)));
  } else {
    foot.appendChild(button('修订记录', 'button', () => openRecordEditor(record)));
    foot.appendChild(button('用于本项目任务', 'button button-primary', () => actions.openTaskContext([record.id])));
  }
  const label = `${historical && record.time_status !== 'active' ? '历史口径' : recordKindLabel(record)} · 修订 ${record.revision}`;
  const body = buildRecordDetail(record, historical);
  openDrawer(text(record.title, '未命名记录'), label, body, foot, { type: 'record-detail', id, revision: record.revision });
  const heading = focusMethod && body.querySelector('.method-heading h3');
  if (heading) {
    heading.tabIndex = -1;
    heading.focus();
  }
}

function recordConflictSummary(record, payload) {
  if (!record || !record.id) return '这是一次新增记录提议；当前项目已产生新版本，请核对最新停点与历史后再决定。';
  const current = recordById(record.id);
  if (!current) return '这条记录在重读后的当前底账中已不存在；本次输入仍保留，请由人决定是否重新提交。';
  const fields = [
    ['标题', 'title'], ['正文 / 判断', 'body'], ['采用状态', 'kind'], ['适用范围', 'scope'],
    ['来源', 'source'], ['原话', 'quote'], ['理由', 'reason'], ['业务确认', 'confirmation'],
    ['业务生效日', 'effective_from'], ['反证 / 反馈', 'counterevidence']
  ];
  const differences = fields.filter(([, key]) => JSON.stringify(current[key]) !== JSON.stringify(payload[key]));
  if (!differences.length) return '重读后的当前记录与本次输入没有字段差异；请确认仍要按最新项目版本提交。';
  return `重读后发现当前记录与本次输入不一致：\n${differences.map(([label, key]) => `${label}：当前「${compactConflictValue(current[key])}」；本次输入「${compactConflictValue(payload[key])}」`).join('\n')}`;
}

function makeRecordForm(record) {
  const form = document.createElement('form');
  form.className = 'form-stack';
  form.noValidate = true;
  beginWriteForm(form);
  const title = inputControl('text', 'recordTitle', record ? record.title : '', '例如：退款由谁复核');
  title.required = true;
  form.appendChild(formField('业务问题', title));
  form.appendChild(formField('本项目学到什么', textareaControl('recordBody', record ? record.body : '', '写下本项目的做法、发现或判断')));

  const row1 = node('div', 'form-row');
  row1.appendChild(formField('状态', selectControl('recordKind', enumChoices(kindLabels), record ? record.kind : 'note')));
  row1.appendChild(formField('适用范围', inputControl('text', 'recordScope', record ? record.scope : '', '例如：一期退款流程')));
  form.appendChild(row1);

  const row2 = node('div', 'form-row');
  row2.appendChild(formField('来源类型', selectControl('recordSourceType', enumChoices(sourceLabels), record ? record.source_type : 'user_direct')));
  row2.appendChild(formField('业务确认', selectControl('recordConfirmation', enumChoices(confirmationLabels), record ? record.confirmation : 'none')));
  form.appendChild(row2);

  form.appendChild(formField('原文出处', inputControl('text', 'recordSource', record ? record.source : '', '文件名、对话、页码或可核对位置')));
  form.appendChild(formField('原话 / 摘录', textareaControl('recordQuote', record ? record.quote : '', '保留可回看的一句话；没有原话可留空。')));
  form.appendChild(formField('为什么这样判断', textareaControl('recordReason', record ? record.reason : '', '解决什么问题，为什么暂取这个做法？')));
  form.appendChild(formField('曾排除的方案', textareaControl('recordAlternative', record ? record.alternative : '', '曾考虑但没有采用的方案；没有可留空。')));
  form.appendChild(formField('反证或新反馈', textareaControl('recordCounterevidence', record ? record.counterevidence : '', '什么情况会削弱或推翻这条判断？')));
  form.append(formField('验证检查', inputControl('text', 'recordCheck', record?.verification_check, '用哪个反例检验判断？')),
    formField('检查结果', inputControl('text', 'recordResult', record?.check_result, '实际观察到了什么？')));
  form.appendChild(formField('何时复看', textareaControl('recordRevisit', record ? record.revisit : '', '约定的复看条件、日期或责任人。')));
  form.appendChild(formField('业务生效日（可选）', inputControl('text', 'recordEffectiveFrom', record && record.effective_from ? record.effective_from : '', 'YYYY-MM-DD，例如 2026-07-01；留空表示立即可用')));

  const opts = [{ value: '', label: '— 未关联固定版本 —' }].concat(sortedAssets().map((asset) => ({ value: asset.id, label: assetPickerLabel(asset) })));
  form.appendChild(formField('关联固定版本', selectControl('recordAssetId', opts, record ? record.source_asset_id : '')));
  const help = node('p', 'form-help', record ? `提交后会在项目 v${text(state.project && state.project.version, '—')} 上创建下一次修订，旧版本仍可从历史追溯。` : '提交后记录归属于当前项目，并提升项目版本。');
  form.appendChild(help);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submitRecordForm(form, record);
  });
  return form;
}

function recordPayloadFromForm(form) {
  const value = (id) => form.elements[id] ? form.elements[id].value.trim() : '';
  return {
    title: value('recordTitle'),
    body: value('recordBody'),
    kind: value('recordKind'),
    scope: value('recordScope'),
    source_type: value('recordSourceType'),
    source: value('recordSource'),
    quote: value('recordQuote'),
    reason: value('recordReason'),
    alternative: value('recordAlternative'),
    counterevidence: value('recordCounterevidence'),
    verification_check: value('recordCheck'), check_result: value('recordResult'),
    revisit: value('recordRevisit'),
    confirmation: value('recordConfirmation'),
    effective_from: value('recordEffectiveFrom'),
    source_asset_id: value('recordAssetId') || null
  };
}

async function submitRecordForm(form, record) {
  const errorNode = form.querySelector('.form-error');
  if (errorNode) errorNode.remove();
  const payload = recordPayloadFromForm(form);
  if (!payload.title) {
    form.insertBefore(node('p', 'form-error', '请先填写业务问题。'), form.firstChild);
    form.elements.recordTitle.focus();
    return;
  }
  const projectId = form.dataset.projectId || state.projectId;
  if (!projectId || state.projectId !== projectId) return;
  const drawer = state.drawer;
  const submitButton = $('drawerFoot').querySelector('button.button-primary');
  if (submitButton?.disabled) return;
  const recordPayload = record ? { ...payload, id: record.id } : payload;
  const body = { ...writeEnvelope(form, 'record', recordPayload), record: recordPayload };
  if (submitButton) submitButton.disabled = true;
  try {
    const result = await request(`/api/projects/${encodeURIComponent(projectId)}/records`, {
      method: 'POST',
      body: JSON.stringify(body)
    });
    const loaded = state.projectId === projectId && await actions.loadProject(projectId);
    if (state.drawer === drawer) {
      const id = result.id || record?.id;
      if (loaded && recordById(id)) openRecordDrawer(id);
      else closeDrawer();
    }
    showToast(record ? '记录已修订。' : '积累已登记。');
  } catch (error) {
    if (submitButton) submitButton.disabled = false;
    if (state.drawer !== drawer) return;
    if (error instanceof ApiError && error.status === 409) {
      state.conflict = { type: 'record', payload: body };
      if (submitButton) submitButton.disabled = true;
      formConflictNotice(
        form,
        `${error.message} 已保留当前输入；请先重读项目，再由人决定是否按新版本提交。`,
        async () => {
          if (state.projectId !== projectId) return;
          const loaded = await actions.loadProject(projectId, { conflictNotice: true });
          if (!loaded || state.drawer !== drawer) return;
          rebaseWriteForm(form);
          if (submitButton) submitButton.disabled = false;
          formConflictNotice(
            form,
            `已重读当前底账 v${text(state.project && state.project.version, '—')}。当前输入仍未提交。\n${recordConflictSummary(record, payload)}`,
            null,
            closeDrawer
          );
        },
        closeDrawer
      );
    } else {
      form.insertBefore(node('p', 'form-error', displayError(error)), form.firstChild);
    }
  }
}

export function openRecordEditor(record) {
  state.conflict = null;
  const body = makeRecordForm(record);
  const foot = node('div', 'overlay-actions');
  foot.appendChild(button('取消', 'button', record ? () => openRecordDrawer(record.id) : closeDrawer));
  const submit = button(record ? '提交修订' : '保存积累', 'button button-primary', () => body.requestSubmit());
  foot.appendChild(submit);
  openDrawer(record ? '修订记录' : '记一条积累', record ? `当前第 ${text(record.revision, '—')} 版` : '新记录', body, foot, { type: 'record-form', id: record && record.id });
  body.elements.recordTitle.focus();
}

function showMethodReference(container, entry, compare) {
  clear(container);
  const details = node('details', 'method-reference');
  details.open = compare || Boolean(entry.method && !entry.method_current);
  details.appendChild(node('summary', null, `对照本项目记录 · 修订 ${entry.record.revision}`));
  details.appendChild(node('p', 'field-value', entry.record.title));
  if (entry.record.body) details.appendChild(node('p', 'field-value', entry.record.body));
  if (entry.record.scope) details.appendChild(detailBlock('适用范围', entry.record.scope));
  container.appendChild(details);
  if (compare && entry.method) {
    const currentMethod = node('details', 'method-reference');
    currentMethod.appendChild(node('summary', null, '查看当前已保存的方法'));
    currentMethod.appendChild(methodValues(entry.method));
    container.appendChild(currentMethod);
  }
}

export function openMethodEditor(entry, withdraw = false) {
  const projectId = state.projectId;
  const action = withdraw ? '撤回可复用方法' : entry.method && !entry.method_current ? '重新核准方法' : '保存方法';
  const ui = knowledgeDialog(withdraw ? '撤回可复用方法' : '整理可复用方法', action, { writes: true, dangerous: withdraw });
  beginWriteForm(ui.form);
  const reference = node('div', 'method-reference-stack');
  showMethodReference(reference, entry, false);
  if (withdraw) {
    ui.fields.append(node('p', 'dialog-note', '撤回后，这条方法将从可复用列表移除。已带入的候选可在各自项目查看。'),
      node('div', 'method-preview'), reference);
    ui.fields.querySelector('.method-preview').appendChild(methodValues(entry.method));
  } else {
    ui.fields.append(node('p', 'dialog-note', '这四项会带入目标项目。请使用通用表述，去除客户名称、数据和文件线索。'), reference);
  }
  const inputs = {};
  if (!withdraw) methodFields.forEach(([key, label]) => {
    const control = key === 'title'
      ? inputControl('text', `method-${key}`, entry.method?.[key])
      : textareaControl(`method-${key}`, entry.method?.[key]);
    if (key === 'title') control.maxLength = 512;
    control.required = true;
    inputs[key] = control;
    ui.fields.appendChild(formField(label, control));
  });

  async function reload() {
    ui.setPending(true, false);
    ui.message('正在读取最新积累…');
    await actions.loadProject(projectId);
    ui.setPending(false);
    if (!ui.active()) return;
    const latest = state.knowledge.get(entry.record.id);
    if (!latest) {
      ui.message('未能读取这条积累。', { label: '重读当前积累', recover: reload, error: true });
      return;
    }
    entry = latest;
    rebaseWriteForm(ui.form);
    showMethodReference(reference, entry, true);
    if (withdraw) {
      const preview = clear(ui.fields.querySelector('.method-preview'));
      if (entry.method) preview.appendChild(methodValues(entry.method));
    }
    ui.setCanSubmit(!withdraw || Boolean(entry.method));
    ui.message(withdraw
      ? entry.method ? '请核对当前方法，再确认撤回。' : '这条方法已撤回。'
      : '已读取最新记录，当前输入仍在。请对照后再提交。');
    reference.querySelector('summary').focus();
  }

  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!ui.ready() || state.projectId !== projectId) return;
    const method = withdraw ? null : Object.fromEntries(methodFields.map(([key]) => [key, inputs[key].value.trim()]));
    const empty = method && methodFields.find(([key]) => !method[key]);
    if (empty) {
      ui.message(`请填写${empty[1]}。`, { error: true });
      inputs[empty[0]].focus();
      return;
    }
    const payload = { record_id: entry.record.id, record_revision: entry.record.revision, method };
    const body = { ...writeEnvelope(ui.form, 'method', payload), ...payload };
    ui.setPending(true);
    ui.message(withdraw ? '正在撤回…' : '正在保存…');
    try {
      const result = await request(`/api/projects/${encodeURIComponent(projectId)}/methods`, {
        method: 'POST', body: JSON.stringify(body)
      });
      if (!result.id || !result.version) throw new ApiError(0, '未收到方法保存回执。');
    } catch (error) {
      ui.setPending(false);
      if (error instanceof ApiError && [404, 409].includes(error.status)) {
        ui.setCanSubmit(false);
        ui.message(displayError(error), { label: '重读当前积累', recover: reload, error: true });
      } else ui.message(writeErrorMessage(error), { error: true });
      return;
    }
    const loaded = await actions.loadProject(projectId);
    ui.setPending(false);
    closeModal();
    if (loaded && recordById(entry.record.id)) openRecordDrawer(entry.record.id);
    else closeDrawer();
    showToast(withdraw ? '可复用方法已撤回。' : '可复用方法已保存。');
  });
  ui.open();
  if (!withdraw) {
    if (entry.method && !entry.method_current) reference.querySelector('summary').focus();
    else inputs.title.focus();
  }
}

export function openReuseDialog(entry) {
  const sourceProjectId = state.projectId;
  const sourceRecordId = entry.record.id;
  const ui = knowledgeDialog('用于其他项目', '保存为目标项目候选', { writes: true });
  beginWriteForm(ui.form);
  const preview = node('section', 'method-preview');
  const target = selectControl('reuseTarget', [{ value: '', label: '选择目标项目' }], '');
  target.required = true;
  const task = textareaControl('reuseTask', '', '说明要在目标项目解决的具体问题');
  task.required = true;
  ui.fields.append(preview, formField('目标项目', target), formField('目标任务', task));

  let projects = [];
  let sourceAvailable = true;
  function showPreview() {
    const heading = node('h3', 'detail-heading', '带入目标项目的内容');
    heading.tabIndex = -1;
    clear(preview).appendChild(heading);
    if (entry?.method) {
      preview.appendChild(node('p', 'review-meta', `来自「${state.project?.name}」 · 判断修订 ${entry.method.record_revision} · 方法登记 v${entry.method.version}`));
      preview.appendChild(methodValues(entry.method));
    }
    if (sourceAvailable) {
      preview.appendChild(node('p', 'dialog-note', '这四项文字会进入目标项目的候选做法。请核对其中的客户名称、适用条件和需重查的前提。'));
    }
  }

  async function readProjects(recheckSource = false) {
    ui.setCanSubmit(false);
    ui.setPending(true, false);
    ui.message('正在读取项目…');
    const reads = [request('/api/projects')];
    if (recheckSource) reads.push(actions.loadProject(sourceProjectId));
    const [targets, source] = await Promise.allSettled(reads);
    ui.setPending(false);
    if (!ui.active()) return;

    if (recheckSource) {
      if (!source?.value || state.knowledgeNotice) {
        ui.message('未能核对当前方法。', { label: '重读项目与方法', recover: () => readProjects(true), error: true });
        return;
      }
      entry = state.knowledge.get(sourceRecordId);
      sourceAvailable = Boolean(entry?.method_current);
      showPreview();
      if (!sourceAvailable) {
        ui.message(entry?.method ? '来源记录已有新修订。请先复核方法。' : '来源方法已撤回。', {
          label: '返回积累详情', recover: () => {
            closeModal();
            if (entry?.record) openRecordDrawer(entry.record.id);
            else closeDrawer();
          }
        });
        return;
      }
    }
    if (targets.status === 'rejected') {
      ui.message(displayError(targets.reason), { label: '重读其他项目', recover: () => readProjects(recheckSource), error: true });
      return;
    }

    const previouslySelected = target.value;
    projects = (targets.value.projects || []).filter((project) => project.id !== sourceProjectId);
    clear(target);
    for (const project of [{ id: '', name: '选择目标项目' }, ...projects]) {
      const option = node('option', null, project.name);
      option.value = project.id;
      target.appendChild(option);
    }
    if (projects.some((project) => project.id === previouslySelected)) target.value = previouslySelected;
    target.disabled = !projects.length;
    task.disabled = !projects.length;
    if (recheckSource) rebaseWriteForm(ui.form);
    ui.setCanSubmit(Boolean(projects.length));
    ui.message(projects.length
      ? recheckSource ? '已读到当前版本。请核对方法与目标项目后再保存。' : ''
      : '暂无其他项目。创建目标项目后可保存候选。');
    if (projects.length) {
      $('modalBody').scrollTop = 0;
      preview.firstElementChild.focus({ preventScroll: true });
    } else $('modalCloseButton').focus();
  }

  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!ui.ready() || !sourceAvailable || state.projectId !== sourceProjectId) return;
    const project = projects.find((item) => item.id === target.value);
    if (!project) return;
    const payload = {
      source_project_id: sourceProjectId, source_record_id: entry.record.id,
      source_revision: entry.record.revision, method_version: entry.method.version, task: task.value.trim()
    };
    if (!payload.task) {
      ui.message('请填写目标任务。', { error: true });
      task.focus();
      return;
    }
    ui.form.dataset.expectedVersion = String(project.version);
    const body = { ...writeEnvelope(ui.form, `reuse:${project.id}`, payload), ...payload };
    ui.setPending(true);
    ui.message('正在保存候选…');
    let result;
    try {
      result = await request(`/api/projects/${encodeURIComponent(project.id)}/reuse`, {
        method: 'POST', body: JSON.stringify(body)
      });
      if (!result.id || !result.version) throw new ApiError(0, '未收到候选保存回执。');
    } catch (error) {
      ui.setPending(false);
      if (error instanceof ApiError && [404, 409].includes(error.status)) {
        ui.setCanSubmit(false);
        ui.message(displayError(error), { label: '重读项目与方法', recover: () => readProjects(true), error: true });
      } else ui.message(writeErrorMessage(error), { error: true });
      return;
    }

    ui.setPending(false);
    const foot = node('div', 'overlay-actions');
    foot.append(button('关闭', 'button', closeModal), button('在目标项目查看', 'button button-primary', async () => {
      closeModal();
      closeDrawer();
      await actions.loadProjects(project.id);
      if (state.projectId === project.id && recordById(result.id)) openRecordDrawer(result.id);
    }));
    const receipt = node('p', 'field-value', `候选已保存到「${project.name}」v${result.version}，等待项目内复核。`);
    openModal('候选已保存', receipt, foot, { type: 'reuse-receipt' });
  });

  showPreview();
  ui.open();
  readProjects();
}

export function openScopeEditor(record, key = '') {
  const previous = record.scope_decisions?.[key] || {};
  const ui = knowledgeDialog(key ? '核定此范围' : '添加分项范围', '保存分项判断', { writes: true });
  const name = inputControl('text', 'scope_key', key, '例如网络费用；后续核定沿用此标识');
  name.disabled = Boolean(key);
  name.required = true;
  ui.fields.appendChild(formField('分项标识', name));
  const controls = {};
  const labels = {
    scope: '适用范围', body: '该项判断', kind: '采用状态', confirmation: '业务确认', source_type: '来源类型',
    confirmed_by: '谁确认', source: '材料提供者或出处', source_asset_id: '固定证据', quote: '确认原话或定位',
    verification_check: '验证检查', check_result: '检查结果',
    reason: '判断理由', alternative: '其他解释或备选', counterevidence: '反证或反馈', revisit: '何时重看'
  };
  const options = {
    kind: enumChoices(kindLabels), confirmation: enumChoices(confirmationLabels),
    source_type: enumChoices(sourceLabels), source_asset_id: [{ value: '', label: '未选定原件' }, ...assetOptions()]
  };
  const initial = { kind: 'draft', confirmation: 'none', source_type: 'inferred' };
  for (const [field, label] of Object.entries(labels)) {
    const value = previous[field] ?? initial[field] ?? '';
    const id = 'scope_' + field;
    const control = options[field] ? selectControl(id, options[field], value) : inputControl('text', id, value);
    control.required = ['scope', 'body'].includes(field);
    controls[field] = control;
    ui.fields.appendChild(formField(label, control));
  }
  const projectId = state.projectId;
  beginWriteForm(ui.form);
  ui.form.dataset.expectedVersion = String(state.project.version);
  ui.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (state.projectId !== projectId || !ui.ready()) return;
    ui.setPending(true);
    try {
      const piece = Object.fromEntries(Object.entries(controls).map(([field, c]) => [field, c.value.trim()]));
      if (!piece.source_asset_id) piece.source_asset_id = null;
      const payload = { record: { id: record.id, scope_decisions: { [name.value.trim()]: piece } } };
      const envelope = writeEnvelope(ui.form, 'records', payload);
      await postAction(projectId, 'records', { ...envelope, ...payload });
      ui.setPending(false);
      if (!ui.active()) return;
      closeModal();
      if (await actions.loadProject(projectId)) openRecordDrawer(record.id);
    } catch (error) {
      if (ui.active()) {
        ui.message(displayError(error), { error: true });
        if (error.status === 409) {
          ui.setCanSubmit(false);
          ui.message(displayError(error) + '。请核对现行修订后重新操作。', {
            error: true, label: '查看现行版本', recover: async () => {
              closeModal();
              if (await actions.loadProject(projectId)) openRecordDrawer(record.id);
            }
          });
        }
      }
    } finally { if (ui.active()) ui.setPending(false); }
  });
  ui.open();
}

export async function openRevisionHistory(record) {
  const projectId = state.projectId;
  const descriptor = { type: 'record-revisions', id: record.id };
  const body = node('div', 'detail-stack', '正在读取历次修订…');
  const foot = node('div', 'overlay-actions');
  foot.appendChild(button('返回判断', 'button', () => openRecordDrawer(record.id)));
  openDrawer('判断修订记录', record.title, body, foot, descriptor);
  try {
    const data = await request(projectPath(projectId) + '/records/' + encodeURIComponent(record.id) + '/revisions');
    if (state.drawer !== descriptor) return;
    clear(body);
    for (const revision of data.revisions.slice().reverse()) {
      const card = collapsible('修订 ' + revision.record.revision + ' · ' + revision.record.title);
      const addDiff = (fields, prefix = '') => Object.entries(fields || {}).forEach(([key, delta]) => {
        card.appendChild(detailBlock(prefix + (historyFieldLabels[key] || key),
          historyValue(delta.before) + ' → ' + historyValue(delta.after)));
      });
      addDiff(revision.changes);
      Object.entries(revision.scope_changes || {}).forEach(([key, changes]) => addDiff(changes, key + ' · '));
      body.appendChild(card);
    }
  } catch (error) { if (state.drawer === descriptor) body.textContent = displayError(error); }
}
