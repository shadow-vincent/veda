/* Fixed assets: list rendering, inline text/Office search viewer, download, and upload. */

import {
  ApiError, actions, beginWriteForm, displayError, downloadGatewayFile, encodeBase64,
  rebaseWriteForm, request, state, writeEnvelope
} from './state.js';
import {
  $, button, clear, closeModal, emptyList, formConflictNotice, formField,
  formatBytes, inputControl, node, openDrawer, openModal, optionalLabel,
  selectControl, showToast, text
} from './dom.js';

export function getAssetRefs(asset) {
  return Array.isArray(asset && asset.record_refs) ? asset.record_refs : [];
}

export function assetById(id) {
  return state.assets.find((asset) => String(asset.id) === String(id));
}

export function assetVersion(asset) {
  if (asset && asset.created_version !== undefined && asset.created_version !== null) return Number(asset.created_version) || 0;
  if (asset && asset.version !== undefined && asset.version !== null) return Number(asset.version) || 0;
  const event = state.history.find((item) => String(item.entity_id) === String(asset && asset.id) && item.type === 'asset_saved');
  return event && Number(event.version) ? Number(event.version) : 0;
}

export function sortedAssets() {
  return state.assets.map((asset, index) => ({ asset, index }))
    .sort((left, right) => assetVersion(right.asset) - assetVersion(left.asset) || right.index - left.index)
    .map((entry) => entry.asset);
}

export function assetIsCurrent(asset, assets) {
  const sameName = assets.filter((item) => String(item.name || '') === String(asset.name || ''));
  if (sameName.length <= 1) return true;
  const latest = sameName.reduce((winner, item) => {
    if (!winner) return item;
    return assetVersion(item) > assetVersion(winner) ? item : winner;
  }, null);
  return latest === asset;
}

export function assetStatusLabel(asset, assets) {
  const role = state.checkpoint?.handoff?.assets.find((item) => item.id === asset.id)?.role;
  if (role) return (role === 'continue' ? '下次续改' : '交接参考') + (asset.needs_review ? ' · 待核' : '');
  const checkpointIds = new Set((state.checkpoint && Array.isArray(state.checkpoint.asset_ids) ? state.checkpoint.asset_ids : []).map(String));
  if (checkpointIds.has(String(asset.id))) return asset.needs_review ? '上次使用 · 待核' : '上次交接使用';
  if (asset.needs_review) return '依据已改 · 待核';
  const sameName = assets.filter((item) => String(item.name || '') === String(asset.name || ''));
  if (sameName.length > 1) return assetIsCurrent(asset, assets) ? '最新登记' : '较早登记';
  return '已登记';
}

export function assetPickerLabel(asset) {
  const version = assetVersion(asset);
  return `${asset.name || asset.id} · ${version ? `登记 v${version}` : '登记版本未返回'} · ${formatBytes(asset.size)}`;
}

export function assetOptions() {
  return sortedAssets().map((a) => ({ value: a.id, label: assetPickerLabel(a) + ' · ' + a.sha256.slice(0, 10) }));
}

export function renderAssets() {
  const container = $('assetsList');
  clear(container);
  $('assetCount').textContent = `${state.assets.length} 份`;
  if (!state.assets.length) {
    container.appendChild(emptyList('还没有登记固定版本。上传后才会出现在这里。'));
    return;
  }
  const assets = sortedAssets();
  assets.forEach((asset) => {
    const row = node('button', 'asset-row');
    row.type = 'button';
    row.setAttribute('aria-label', `查看资产：${text(asset.name, '未命名资产')}`);
    const main = node('span', 'asset-main');
    main.appendChild(node('span', 'asset-title', text(asset.name, '未命名资产')));
    const version = assetVersion(asset);
    const versionText = version ? `登记 v${version}` : '登记版本未返回';
    const sub = node('span', 'asset-sub', `${versionText} · ${formatBytes(asset.size)} · ${getAssetRefs(asset).length} 条关联口径`);
    if (asset.location) sub.appendChild(node('span', 'asset-location', ` · ${asset.location}`));
    main.appendChild(sub);
    row.appendChild(main);
    const current = assetIsCurrent(asset, assets);
    const statusText = assetStatusLabel(asset, assets);
    const status = node('span', `asset-state${asset.needs_review || !current ? ' is-warn' : ''}`, statusText);
    row.appendChild(status);
    row.addEventListener('click', () => openAssetDrawer(asset.id));
    container.appendChild(row);
  });
}

export function openAssetDrawer(id, returnToRecord, startLine) {
  const asset = assetById(id);
  if (!asset) return;
  state.conflict = null;
  const assetStatus = assetStatusLabel(asset, state.assets);
  const body = node('div', 'detail-stack');
  const meta = node('section', 'detail-block');
  meta.appendChild(node('p', 'field-label', '固定版本信息'));
  const table = node('table', 'detail-table');
  [
    ['名称', asset.name],
    ['登记版本', assetVersion(asset) ? `v${assetVersion(asset)}` : '未返回'],
    ['大小', formatBytes(asset.size)],
    ['SHA-256', asset.sha256],
    ['位置', asset.location],
    ['资产 ID', asset.id],
    ['复核状态', assetStatus]
  ].forEach(([label, value]) => {
    if (value === undefined || value === null || value === '') return;
    const tr = document.createElement('tr');
    tr.appendChild(node('td', null, label));
    tr.appendChild(node('td', null, value));
    table.appendChild(tr);
  });
  meta.appendChild(table);
  body.appendChild(meta);

  const related = node('section', 'detail-block');
  related.appendChild(node('p', 'field-label', '关联口径'));
  const refs = getAssetRefs(asset);
  if (!refs.length) {
    related.appendChild(node('p', 'detail-note', '尚未关联记录。'));
  } else {
    const wrap = node('div', 'asset-ref-list');
    refs.forEach((ref) => wrap.appendChild(actions.recordReference(ref, 'asset-ref')));
    related.appendChild(wrap);
  }
  body.appendChild(related);

  body.appendChild(button('查看此版本的复核位置', 'link-button', () => actions.openReviewBoard({ asset_id: id })));
  const textBlock = node('section', 'detail-block');
  textBlock.appendChild(node('p', 'field-label', '文本查看'));
  const textContainer = node('div', 'asset-text-viewer');
  textContainer.appendChild(node('p', 'detail-note', '只读取服务保存的固定版本，不会修改资产。支持文本、Markdown、Word、PPT 和 Excel 预览；图片、PDF 等请下载原件。'));
  const viewButton = button('读取文本片段', 'button button-small', () => loadAssetText(asset, textContainer, 1));
  textContainer.appendChild(viewButton);
  textBlock.appendChild(textContainer);
  body.appendChild(textBlock);

  const foot = node('div', 'overlay-actions');
  if (returnToRecord) foot.appendChild(button('返回积累详情', 'button', () => actions.openRecordDrawer(returnToRecord.id, returnToRecord.revision)));
  foot.appendChild(button('下载固定版本', 'button button-primary', () => downloadAsset(asset)));
  openDrawer(text(asset.name, '项目资产'), '固定版本', body, foot, { type: 'asset-detail', id: asset.id });
  if (startLine) loadAssetText(asset, textContainer, startLine);
}

export async function loadAssetText(asset, container, startLine, query = '') {
  const drawer = state.drawer;
  const projectId = state.projectId;
  const sequence = (drawer.textSequence || 0) + 1;
  drawer.textSequence = sequence;
  const isCurrent = () => state.drawer === drawer && state.projectId === projectId && drawer.textSequence === sequence;
  const oldViewer = container.querySelector('.asset-text');
  if (oldViewer) oldViewer.textContent = '正在读取…';
  const limit = 80;
  const cleanQuery = String(query || '').trim();
  try {
    const params = new URLSearchParams({ start_line: String(startLine), limit: String(limit) });
    if (cleanQuery) params.set('query', cleanQuery);
    const data = await request(`/api/projects/${encodeURIComponent(projectId)}/assets/${encodeURIComponent(asset.id)}/text?${params}`);
    if (!isCurrent()) return;
    const info = {
      startLine: data.start_line || startLine,
      limit,
      totalLines: data.total_lines || 0,
      endLine: data.end_line || startLine,
      nextLine: data.next_line || null,
      coverage: data.coverage || '',
      clippedLines: Array.isArray(data.clipped_lines) ? data.clipped_lines : [],
      query: data.query || '',
      matchCount: typeof data.match_count === 'number' ? data.match_count : null,
      matchedLines: Array.isArray(data.matched_lines) ? data.matched_lines : [],
      text: data.text || ''
    };
    renderAssetText(container, asset, info);
  } catch (error) {
    if (!isCurrent()) return;
    clear(container);
    container.appendChild(node('p', 'detail-note', error instanceof ApiError && error.status === 422 ? '该资产暂不支持文本预览，可以下载固定版本查看。' : displayError(error)));
    container.appendChild(button('再次读取文本', 'button button-small', () => loadAssetText(asset, container, startLine, cleanQuery)));
  }
}

export function renderAssetText(container, asset, info) {
  clear(container);
  const searchForm = node('form', 'asset-search-bar');
  const searchInput = inputControl('search', 'assetTextQuery', info.query || '', '在当前固定版本内搜索关键词');
  const searchBtn = button('搜索', 'button button-small', null, 'submit');
  searchForm.append(searchInput, searchBtn);
  if (info.query) {
    searchForm.appendChild(button('清除', 'link-button muted', () => loadAssetText(asset, container, 1, '')));
  }
  searchForm.addEventListener('submit', (event) => {
    event.preventDefault();
    loadAssetText(asset, container, 1, searchInput.value);
  });
  container.appendChild(searchForm);

  const meta = node('div', 'asset-text-meta');
  let range;
  if (info.query) {
    range = `关键词「${info.query}」共命中 ${text(info.matchCount, 0)} 行 / 全文 ${text(info.totalLines, '—')} 行`;
  } else {
    range = info.nextLine
      ? `第 ${text(info.startLine, '—')}–${text(info.endLine, '—')} 行 / 共 ${text(info.totalLines, '—')} 行`
      : `第 ${text(info.startLine, '—')}–${text(info.endLine, '—')} 行 / 共 ${text(info.totalLines, '—')} 行（末段）`;
  }
  meta.appendChild(node('span', null, range));
  meta.appendChild(button('收起', 'link-button muted', () => {
    clear(container);
    container.appendChild(node('p', 'detail-note', '文本片段已收起。'));
    container.appendChild(button('再次读取文本', 'button button-small', () => loadAssetText(asset, container, 1)));
  }));
  container.appendChild(meta);
  if (info.coverage) container.appendChild(node('p', 'detail-note', info.coverage));
  if (info.clippedLines && info.clippedLines.length) {
    container.appendChild(node('p', 'detail-note', `以下行过长，仅显示前 3000 个字符：${info.clippedLines.join('、')}`));
  }
  const emptyText = info.query ? `未在固定版本中找到包含「${info.query}」的内容。` : '（该片段为空）';
  container.appendChild(node('pre', 'asset-text', info.text || emptyText));
  const nav = node('div', 'asset-line-nav');
  if (info.query) {
    const firstBtn = button('回到首批命中', 'button button-small', () => loadAssetText(asset, container, 1, info.query));
    firstBtn.disabled = Number(info.startLine) <= 1;
    const moreBtn = button('更多命中', 'button button-small', () => loadAssetText(asset, container, Number(info.nextLine), info.query));
    moreBtn.disabled = !info.nextLine;
    nav.append(firstBtn, moreBtn);
  } else {
    const previous = button('上一段', 'button button-small', () => loadAssetText(asset, container, Math.max(1, Number(info.startLine) - Number(info.limit))));
    previous.disabled = Number(info.startLine) <= 1;
    const next = button('下一段', 'button button-small', () => loadAssetText(asset, container, Number(info.nextLine || (Number(info.endLine) + 1))));
    next.disabled = !info.nextLine;
    nav.append(previous, next);
  }
  container.appendChild(nav);
}

export async function downloadAsset(asset) {
  try {
    await downloadGatewayFile(`/api/projects/${encodeURIComponent(state.projectId)}/assets/${encodeURIComponent(asset.id)}/download`,
      asset.name || `veda-${asset.id}`);
    showToast('固定版本已开始下载。');
  } catch (error) {
    showToast(displayError(error));
  }
}

export function openAssetUploadModal() {
  state.conflict = null;
  const body = document.createElement('form');
  body.className = 'form-stack';
  body.noValidate = true;
  beginWriteForm(body);
  const file = inputControl('file', 'assetFile');
  file.required = true;
  body.appendChild(formField('文件', file, '服务会保存本次上传的固定版本并计算 SHA-256。'));
  const location = inputControl('text', 'assetLocation', '', '例如：原件 / 客户邮件 / 第 3 页');
  body.appendChild(formField('原件位置', location, '填写能帮助下一次工作回到原件的位置。'));
  body.appendChild(formField('替代哪份旧原件', selectControl('replaceAsset',
    [{value: '', label: '独立登记，保留其他版本'}, ...assetOptions()], ''),
    '选择后，使用旧依据的判断和方法将提示复核。'));
  const recordField = node('div', 'form-field');
  recordField.appendChild(optionalLabel('关联口径', '（可多选）'));
  recordField.appendChild(actions.recordCheckboxes('asset_record'));
  body.appendChild(recordField);
  const selectedFile = node('p', 'file-name', '尚未选择文件。');
  file.addEventListener('change', () => { selectedFile.textContent = file.files && file.files[0] ? file.files[0].name : '尚未选择文件。'; });
  body.appendChild(selectedFile);
  body.addEventListener('submit', (event) => {
    event.preventDefault();
    submitAssetForm(body);
  });
  const foot = node('div');
  foot.appendChild(button('取消', 'button', closeModal));
  foot.appendChild(button('上传固定版本', 'button button-primary', () => body.requestSubmit()));
  openModal('上传固定版本', body, foot, { type: 'asset-form' });
}

async function submitAssetForm(form) {
  const errorNode = form.querySelector('.form-error');
  if (errorNode) errorNode.remove();
  const fileInput = form.elements.assetFile;
  const file = fileInput && fileInput.files && fileInput.files[0];
  if (!file) {
    form.insertBefore(node('p', 'form-error', '请选择要登记的文件。'), form.firstChild);
    return;
  }
  const submitButton = $('modalFoot').querySelector('button.button-primary');
  if (submitButton) submitButton.disabled = true;
  const projectId = form.dataset.projectId || state.projectId;
  if (!projectId || state.projectId !== projectId) return;
  try {
    const contentBase64 = encodeBase64(await file.arrayBuffer());
    const recordIds = actions.checkedValues(form, 'asset_record_ids');
    const location = form.elements.assetLocation.value.trim();
    const replaces = form.elements.replaceAsset.value;
    const signature = JSON.stringify({ replaces, name: file.name, size: file.size, lastModified: file.lastModified, location, recordIds });
    const body = {
      ...writeEnvelope(form, 'asset', null, signature),
      name: file.name,
      content_base64: contentBase64,
      record_ids: recordIds,
      ...(replaces ? {replaces_asset_id: replaces} : {}),
      location
    };
    await request(`/api/projects/${encodeURIComponent(projectId)}/assets`, {
      method: 'POST',
      body: JSON.stringify(body)
    });
    if (state.projectId === projectId && state.modal) closeModal();
    if (state.projectId === projectId) await actions.loadProject(projectId);
    showToast('固定版本已登记，并保留了关联口径。');
  } catch (error) {
    if (submitButton) submitButton.disabled = false;
    if (error instanceof ApiError && error.status === 409) {
      state.conflict = { type: 'asset' };
      if (submitButton) submitButton.disabled = true;
      formConflictNotice(
        form,
        `${error.message} 已保留文件选择与关联输入；请先重读项目，再由人决定是否重试上传。`,
        async () => {
          if (state.projectId !== projectId) return;
          await actions.loadProject(projectId, { conflictNotice: true });
          rebaseWriteForm(form);
          if (submitButton) submitButton.disabled = false;
          formConflictNotice(
            form,
            `已重读当前底账 v${text(state.project && state.project.version, '—')}。文件和关联输入仍在窗口中，尚未重新提交。`,
            null,
            closeModal
          );
        },
        closeModal
      );
    } else {
      form.insertBefore(node('p', 'form-error', displayError(error)), form.firstChild);
    }
  }
}
