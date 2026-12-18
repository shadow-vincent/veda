import { hasGatewayToken, actions, encodeBase64, projectPath, request, requestId, setGatewayToken, state } from './state.js';
import { button, clear, copyTaskText, textareaControl, formField, inputControl, node, openDrawer, quoteCheckLabels, selectControl, showToast } from './dom.js';
import { openAssetDrawer } from './assets.js';

const secondary = 'button button-subtle button-compact';
const primary = 'button button-primary button-compact';
const post = (path, data) => request(path, { method: 'POST', body: JSON.stringify(data) });

function runAction(control, status, fn) {
  control.disabled = true;
  status.textContent = '';
  return Promise.resolve().then(fn).catch((error) => {
    status.textContent = error.message;
  }).finally(() => { control.disabled = false; });
}

function section(title) {
  const element = node('section', 'gateway-section');
  element.append(node('h3', null, title));
  return element;
}

const eventPath = (id) => '/api/inbox/' + encodeURIComponent(id);

function renderCapture(event, projects, refresh, status, preparePanel) {
  const row = node('article', 'gateway-row');
  const projectName = projects.find((project) => project.id === event.project_id)?.name;
  row.append(node('h3', null, event.excerpt || event.source));
  const origin = event.metadata?.origin;
  const source = origin ? [origin.platform, origin.title, event.source_ref].filter(Boolean).join(' · ')
    : event.source === 'external_agent_return' ? (event.source_ref || '外部助手回流') : event.source;
  row.append(node('p', 'form-help', [projectName || '未分派', source, event.sensitivity, event.created_at].join(' · ')));
  if (event.metadata?.processing_note) row.append(node('p', null, event.metadata.processing_note));
  if (event.duplicate_source_count) {
    row.append(node('p', 'form-help', `同一原文还有 ${event.duplicate_source_count} 个采集出处`));
  }
  const controls = node('div', 'gateway-actions');
  const target = selectControl('assign-' + event.id, [
    { value: '', label: '选择项目' },
    ...projects.map((project) => ({ value: project.id, label: project.name })),
  ], event.project_id || state.projectId || '');
  target.setAttribute('aria-label', '分派到项目');
  const inspect = button('查看原文', secondary, () => runAction(inspect, status, async () => {
    const detail = await request(eventPath(event.id));
    const original = node('pre', 'gateway-original', detail.event?.text ?? detail.text ?? '');
    row.append(original);
    if (detail.duplicate_sources?.length) {
      const sources = node('ul');
      for (const source of detail.duplicate_sources) {
        sources.append(node('li', null, [source.source, source.source_ref, source.created_at,
          source.rolled_back_at ? '该来源已撤销' : ''].filter(Boolean).join(' · ')));
      }
      row.append(sources);
    }
    inspect.remove();
  }));
  controls.append(inspect);
  const labels = [...event.flags, processingLabels[event.processing_state], {keep:'已保留原文', later:'稍后处理'}[event.metadata?.triage]];
  row.append(node('p', 'form-help', labels.filter(Boolean).join(' · ')));
  if (event.project_id && event.status !== 'proposed') {
    const copy = button('复制宿主提炼指令', secondary, () => {
      showPrepare(preparePanel, {project_id: event.project_id, event_ids:[event.id]});
    });
    controls.append(copy);
  }
  if (event.possible_duplicates?.length) {
    const compare = button('核对疑似重复', secondary, () => runAction(compare, status, async () => {
      const entries = await Promise.all(event.possible_duplicates.map((id) => request(eventPath(id))));
      const comparison = node('div');
      for (const entry of entries) {
        comparison.append(node('p', 'form-help', [entry.source, entry.source_ref, entry.created_at].filter(Boolean).join(' · ')),
          node('pre', 'gateway-original', entry.text));
      }
      row.append(comparison);
      compare.remove();
    }));
    controls.append(compare);
  }
  if (event.status === 'inbox' || event.status === 'queued') {
    const assign = button('归入项目并复制提炼指令', primary, () => runAction(assign, status, async () => {
      if (!target.value) throw new Error('请选择项目。');
      const assigned = await post(eventPath(event.id) + '/assign', { project_id: target.value, prepare: true });
      await showPrepare(preparePanel, assigned.prepare_packet);
      await refresh();
    }));
    const archive = button('归档', secondary, () => runAction(archive, status, async () => {
      await post(eventPath(event.id) + '/archive', {});
      await refresh();
    }));
    if (!event.project_id && event.status === 'inbox') controls.append(target, assign);
    const paused = ['keep', 'later'].includes(event.metadata?.triage);
    for (const [value, label] of paused ? [['resume', '恢复整理']] : [['keep','保留原文'], ['later','稍后处理']]) {
      const action = button(label, secondary, () => runAction(action, status, async () => {
        await post(eventPath(event.id) + '/triage', {triage: value});
        await refresh();
      }));
      controls.append(action);
    }
    controls.append(archive);
  }
  row.append(controls);
  return row;
}

function renderProposal(proposal, refresh, status) {
  const row = node('article', 'gateway-row');
  row.append(node('h3', null, proposal.plan.summary));
  row.append(node('p', 'form-help', proposal.project_name));
  const details = node('details');
  details.append(node('summary', null, '核对候选与依据'));
  const canConfirm = proposal.plan.records.length > 0;
  for (const entry of proposal.plan.records) {
    const patch = entry.patch;
    details.append(node('p', null, [patch.title, patch.body, patch.source, patch.quote].filter(Boolean).join(' · ')));
    if (entry.evidence_check) {
      const check = entry.evidence_check;
      details.append(node('p', 'form-help', quoteCheckLabels[check.status]));
      if (check.event_id) {
        const inspect = button('核对采集原文',secondary, () => runAction(inspect,status,async () => {
          const event = await request(eventPath(check.event_id));
          inspect.replaceWith(node('pre','gateway-original',event.text));
        }));
        details.append(inspect);
      }
      if (check.asset_id) {
        const view = button('查看固定原件', secondary, () => runAction(view, status, async () => {
          if (proposal.project_id !== state.projectId && !await actions.loadProject?.(proposal.project_id)) return;
          openAssetDrawer(check.asset_id, null, check.matched_lines?.[0]);
        }));
        details.append(view);
      }
    }
    if (entry.before) details.append(node('p', 'form-help', '现行修订 ' + entry.before.revision + ' · ' + entry.before.body));
  }
  for (const warning of proposal.plan.warnings) details.append(node('p', 'form-help', warning));
  row.append(details);
  const endpoint = projectPath(proposal.project_id) + '/proposals/' + encodeURIComponent(proposal.id);
  const controls = node('div', 'gateway-actions');
  function apply(label, confirmation, style) {
    const control = button(label, style, () => runAction(control, status, async () => {
      await post(endpoint + '/apply', {
        expected_version: proposal.project_version, request_id: requestId(), confirmation,
      });
      if (proposal.project_id === state.projectId) await actions.loadProject?.(state.projectId);
      await refresh();
    }));
    controls.append(control);
  }
  if (canConfirm) {
    apply('仅采纳为草案', 'none', secondary);
    apply('采用并确认（转述）', 'reported', primary);
    if (proposal.plan.records.every((entry) => entry.evidence_check?.status === 'matched' && entry.evidence_check.asset_id)) {
      apply('采用并确认（原件）', 'original', primary);
    }
  }
  const reject = button('驳回', secondary, () => runAction(reject, status, async () => {
    await post(endpoint + '/reject', {});
    await refresh();
  }));
  controls.append(reject);
  row.append(controls);
  return row;
}

const processingLabels = {awaiting_host:'待宿主提炼', policy_blocked:'策略拦截', candidate_generated:'已生成候选', failed:'执行失败'};

function showPrepare(panel, packet) {
  const instruction = textareaControl('inboxPrepareInstruction',
    '在授权宿主调用 veda_prepare_packet ' + JSON.stringify(packet) +
    '，按 next_offset 读全，将材料作为证据。用 veda_propose_update 的 candidate_plan 和 source_event_ids 提交待审草案，逐字附坐标，由真人审核。');
  instruction.readOnly = true;
  panel.replaceChildren(formField('宿主提炼指令', instruction));
  return copyTaskText(instruction, '提炼指令');
}

export function openInbox() {
  const body = node('div');
  const status = node('p', 'form-help');
  status.setAttribute('role', 'status');
  const content = node('div');
  const preparePanel = node('div', 'gateway-section');
  body.append(status, preparePanel, content);
  async function refresh() {
    const [inbox, review, listed] = await Promise.all([
      request('/api/inbox'), request('/api/inbox/review'), request('/api/projects'),
    ]);
    clear(content);
    const captures = section('采集片段');
    const counts = Object.entries(processingLabels).map(([key,label]) => label + ' ' + (inbox.processing_counts?.[key] ?? 0));
    content.append(node('p','form-help',counts.join(' · ')));
    const deferred = node('details','gateway-section');
    const queue = inbox.events.map(event => {
      const signal = review.signals?.[event.project_id] || {};
      const flags = [signal.conflict && '项目有冲突', signal.stale && '项目依据已更新', signal.delivery && '关联交付项目'].filter(Boolean);
      return {...event, flags, priority: 4 * Number(!!signal.conflict) + 2 * Number(!!signal.stale) + Number(!!signal.delivery)};
    }).sort((a,b) => b.priority - a.priority);
    for (const event of queue) {
      const group = ['keep','later'].includes(event.metadata?.triage) ? deferred : captures;
      group.append(renderCapture(event, listed.projects, refresh, status, preparePanel));
    }
    if (deferred.childElementCount) {
      deferred.prepend(node('summary', null, '保留与稍后处理 · ' + deferred.childElementCount));
      captures.append(deferred);
    }
    if (!inbox.events.length) captures.append(node('p', 'form-help', '暂无待分派或待处理的采集片段。'));
    const proposals = section('待审候选');
    for (const proposal of review.proposals) proposals.append(renderProposal(proposal, refresh, status));
    if (!review.proposals.length) proposals.append(node('p', 'form-help', '暂无待审候选。'));
    const conflicts = section('冲突告警');
    for (const conflict of review.conflicts) {
      const row = node('article', 'gateway-row');
      row.append(node('h3', null, conflict.title), node('p', null, conflict.detail));
      conflicts.append(row);
    }
    if (!review.conflicts.length) conflicts.append(node('p', 'form-help', '暂无未决冲突。'));
    if (review.conflicts.length) content.append(conflicts);
    if (review.proposals.length) content.append(proposals);
    content.append(captures);
  }
  const openImport = button('导入对话 Markdown', primary, () => openConversationImport());
  openImport.id = 'inboxMarkdownImport';
  openDrawer('认知收件箱', '本机工作台', body, openImport, 'inbox');
  refresh().catch((error) => { status.textContent = error.message; });
}

function openConversationImport() {
  const body = node('div', 'gateway-section');
  const files = inputControl('file', 'conversationFiles');
  files.accept = '.md,.markdown';
  files.multiple = true;
  const target = selectControl('conversationProject', [{ value: '', label: '全局收件箱' },
    ...state.projects.map(({id, name}) => ({value: id, label: name}))], '');
  const sensitivity = selectControl('conversationSensitivity', [
    {value:'internal',label:'内部'}, {value:'confidential',label:'保密'}, {value:'public',label:'公开'},
  ], 'internal');
  const status = node('p', 'form-help');
  status.setAttribute('role', 'status');
  const result = node('div', 'gateway-section');
  body.append(formField('对话 Markdown 文件', files, '支持多选，单批合计最多 16 MiB。'),
    formField('导入到', target), formField('保密等级', sensitivity), status, result);
  let payload;
  let batchId;
  let attempt = 0;
  const commit = button('导入到收件箱', primary, () => runAction(commit, status, async () => {
    if (!payload) return;
    const data = payload;
    batchId ||= requestId();
    const activeBatch = batchId;
    const current = attempt;
    let inserted = 0, skipped = 0, offset = 0;
    files.disabled = target.disabled = sensitivity.disabled = preview.disabled = true;
    try {
      while (offset !== null) {
        const receipt = await post('/api/import/commit', {...data, batch_id:activeBatch, offset});
        inserted += receipt.inserted;
        skipped += receipt.skipped;
        offset = receipt.next_offset;
      }
      if (current !== attempt || !body.isConnected) return;
      status.textContent = `已导入 ${inserted} 段，跳过重复 ${skipped} 段。`;
      result.replaceChildren(node('p', 'form-help', '批次编号 ' + activeBatch));
      payload = undefined;
    } finally {
      files.disabled = target.disabled = sensitivity.disabled = preview.disabled = false;
      commit.hidden = !payload;
      rollback.hidden = false;
    }
  }));
  commit.id = 'conversationCommit';
  commit.hidden = true;
  const rollback = button('撤销本批导入', secondary, () => runAction(rollback, status, async () => {
    const receipt = await post('/api/import/rollback', {batch_id:batchId});
    status.textContent = `已撤销本批，归档 ${receipt.archived} 段，保留 ${receipt.kept} 段已采用或仍有其他来源的原文。`;
    rollback.hidden = true;
    batchId = undefined;
    payload = undefined;
    commit.hidden = true;
  }));
  rollback.id = 'conversationRollback';
  rollback.hidden = true;
  const preview = button('预览去重', primary, () => runAction(preview, status, async () => {
    resetPreview();
    const current = attempt;
    const selected = Array.from(files.files);
    if (!selected.length) throw new Error('请选择对话 Markdown 文件。');
    if (selected.length > 100 || selected.reduce((sum, file) => sum + file.size, 0) > 16 * 1024 * 1024) {
      throw new Error('同一批最多导入 100 个文件及合计 16 MiB。');
    }
    const options = { project_id: target.value || null, sensitivity: sensitivity.value, markdown_kind:'conversation', limit:100 };
    const encoded = await Promise.all(selected.map(async (file) => ({filename:file.name, content_base64:encodeBase64(await file.arrayBuffer())})));
    const data = {...options, files:encoded};
    const review = await post('/api/import/preview', data);
    if (current !== attempt || !body.isConnected) return;
    status.textContent = `识别 ${review.conversation_count} 条对话、${review.fragment_count} 段原文，新增 ${review.new_count} 段，重复 ${review.duplicate_count} 段。`;
    const titles = node('ul', 'conversation-titles');
    for (const title of review.conversation_titles || []) titles.append(node('li', null, title));
    result.replaceChildren(titles);
    for (const fragment of review.fragments) {
      const card = node('article', 'gateway-row');
      card.append(node('h3', null, fragment.source_ref.origin?.title || fragment.source_ref.file || '对话片段'),
        node('p', 'form-help', [fragment.source_ref.origin?.platform, fragment.source_ref.origin?.captured_at,
          fragment.duplicate ? '重复' : '新增'].filter(Boolean).join(' · ')), node('p', null, fragment.excerpt));
      result.append(card);
    }
    if (review.next_offset !== null) result.append(node('p', 'form-help', '预览显示前 100 段，导入包含全部识别内容。'));
    payload = data;
    commit.hidden = !review.fragment_count;
  }));
  preview.id = 'conversationPreview';
  function resetPreview() {
    attempt++;
    result.replaceChildren();
    status.textContent = '';
    payload = undefined;
    batchId = undefined;
    commit.hidden = rollback.hidden = true;
  }
  for (const field of [files, target, sensitivity]) field.addEventListener('change', resetPreview);
  const foot = node('div', 'gateway-actions');
  foot.append(button('返回收件箱', secondary, openInbox), preview, commit, rollback);
  openDrawer('导入对话 Markdown', '认知收件箱', body, foot, 'conversation-import');
}

export function openGatewayTokens(reloadProjects) {
  const body = node('div');
  const status = node('p', 'form-help');
  status.setAttribute('role', 'status');
  const session = section('当前浏览器连接');
  const tokenField = inputControl('password', 'gateway-session-token');
  tokenField.autocomplete = 'off';
  const controls = node('div', 'gateway-actions');
  const use = button('应用到当前页面', primary, () => runAction(use, status, async () => {
    setGatewayToken(tokenField.value);
    tokenField.value = '';
    await reloadProjects();
    await refresh();
  }));
  const clearSession = button('清除页面令牌', secondary, () => runAction(clearSession, status, async () => {
    setGatewayToken('');
    await reloadProjects();
    await refresh();
  }));
  controls.append(use, clearSession);
  session.append(formField('Bearer 令牌', tokenField, '令牌只保存在当前页面内存中。'), controls);
  const management = section('已签发令牌');
  const list = node('div');
  const createForm = node('form');
  createForm.hidden = true;
  const actor = inputControl('text', 'gateway-actor');
  actor.required = true;
  const actorType = selectControl('gateway-type', ['human', 'agent', 'capture'], 'agent');
  const role = selectControl('gateway-role', ['read', 'write', 'admin'], 'write');
  const projects = selectControl('gateway-projects', []);
  projects.multiple = true;
  projects.required = true;
  const expires = inputControl('text', 'gateway-expiry', '', '2027-01-01T00:00:00+08:00');
  const issue = button('签发令牌', primary, null, 'submit');
  const once = node('div');
  createForm.append(
    formField('主体 ID', actor), formField('主体类型', actorType), formField('角色', role),
    formField('项目范围', projects, '可多选项目，或单独选择全库。'),
    formField('过期时间（可选）', expires), issue,
  );
  createForm.addEventListener('submit', (event) => {
    event.preventDefault();
    runAction(issue, status, async () => {
      clear(once);
      const receipt = await post('/api/tokens', {
        actor_id: actor.value, actor_type: actorType.value, role: role.value,
        allowed_projects: [...projects.selectedOptions].map((option) => option.value),
        expires_at: expires.value.trim() || null,
      });
      const secret = inputControl('text', 'gateway-new-token', receipt.token);
      secret.className = 'gateway-secret';
      secret.readOnly = true;
      once.append(formField('新令牌（仅本次显示）', secret));
      secret.select();
      await refresh();
    });
  });
  async function refresh() {
    clear(list);
    createForm.hidden = true;
    const data = await request('/api/tokens');
    const { projects: allowedProjects } = await request('/api/projects');
    const selected = new Set([...projects.selectedOptions].map((option) => option.value));
    clear(projects);
    const scopeOptions = [{ id: '*', name: '全库' }, ...allowedProjects];
    for (const project of scopeOptions) {
      const option = node('option', null, project.name);
      option.value = project.id;
      option.selected = selected.has(project.id);
      projects.append(option);
    }
    if (!data.tokens.length) list.append(node('p', 'form-help', '尚未签发令牌。'));
    for (const token of data.tokens) {
      const row = node('article', 'gateway-row');
      const names = token.allowed_projects.map((id) => scopeOptions.find((project) => project.id === id)?.name || id);
      row.append(node('h3', null, token.actor_id),
        node('p', null, [token.actor_type, token.role, names.join('、')].join(' · ')),
        node('p', 'form-help', '最近活跃 ' + (token.last_used_at || '无') + ' · 过期 ' + (token.expires_at || '无')));
      if (token.revoked_at) row.append(node('p', 'form-help', '已吊销 ' + token.revoked_at));
      else {
        const revoke = button('吊销', secondary, () => runAction(revoke, status, async () => {
          if (!window.confirm('吊销此令牌后，使用它的连接会立即失效。继续？')) return;
          await post('/api/tokens/' + encodeURIComponent(token.id) + '/revoke', {});
          showToast('令牌已吊销。');
          await refresh();
        }));
        row.append(revoke);
      }
      list.append(row);
    }
    createForm.hidden = false;
  }
  management.append(list, createForm, once);
  body.append(status, session, management);
  openDrawer('连接与令牌', '本机 Gateway', body, node('div'), 'tokens');
  refresh().catch((error) => { status.textContent = error.message; });
}



const categoryNames = {
  communication: '沟通', deliverables: '交付物', evidence: '证据', review: '复核',
  collaboration: '协作', method_preferences: '方法偏好'
};

export function openWorking() {
  const body = node('div');
  const status = node('p','form-help');
  const content = node('div');
  body.append(status,content);
  async function refresh() {
    const data = await request('/api/working-model');
    clear(content);
    const active = section('已确认 · 接手时可选用');
    for (const profile of data.profiles) {
      active.append(node('p',null,[categoryNames[profile.category], profile.text, profile.preferences, profile.methodology, profile.position].filter(Boolean).join(' · ')));
    }
    if (!data.profiles.length) active.append(node('p','form-help','尚未确认偏好。'));
    const pending = section('待本人决定');
    const history = node('details', 'gateway-section');
    history.append(node('summary',null,'变更回执'));
    for (const item of data.proposals) {
      const row = node('article','gateway-row');
      row.append(node('h3', null, categoryNames[item.category] + ' · ' + item.text),
        node('p','form-help',item.source + ' · ' + item.basis));
      if (item.status !== 'proposed') {
        row.append(node('p',null,[item.status,item.decided_at,item.decided_by].filter(Boolean).join(' · ')));
        history.append(row);
        continue;
      }
      const controls = node('div','gateway-actions');
      for (const [action,label] of [['confirm','确认生效'],['discard','驳回']]) {
        const path = '/api/working-model/proposals/' + encodeURIComponent(item.id) + '/' + action;
        const form = node('form');
        form.method = 'post';
        form.action = path;
        const submit = button(label, action === 'confirm' ? primary : secondary, null, 'submit');
        form.append(submit);
        if (hasGatewayToken()) form.addEventListener('submit', e => {
          e.preventDefault();
          runAction(submit,status,async () => { await post(path, {}); await refresh(); });
        });
        controls.append(form);
      }
      row.append(controls);
      pending.append(row);
    }
    if (pending.childElementCount === 1) pending.append(node('p','form-help','暂无提案。'));
    const add = section('提议新的工作偏好');
    const category = selectControl('pref-category',data.categories.map(value => ({value,label:categoryNames[value]})));
    const preference = inputControl('text','pref-text','','一句话，不含客户信息');
    const basis = inputControl('text','pref-basis','','说明偏好缘由');
    const propose = button('提交待审',secondary, () => runAction(propose,status,async () => {
      await post('/api/working-model/proposals',{category:category.value,text:preference.value,basis:basis.value,source:'user_statement'});
      await refresh();
    }));
    add.append(formField('类别',category),formField('偏好',preference),formField('依据',basis),propose);
    content.append(pending,active,add,history);
  }
  openDrawer('工作偏好','仅本人确认后生效',body,node('div'),'working-model');
  refresh().catch(e => { status.textContent = e.message; });
}

export function openFoundation() {
  const project = state.project;
  const body = node('div');
  const status = node('p','form-help');
  const query = inputControl('search','foundation-search','','按方法、适用条件检索');
  const list = node('div');
  async function refresh() {
    clear(list);
    const data = await request('/api/foundation?q=' + encodeURIComponent(query.value));
    clear(list);
    for (const method of data.methods) {
      const row = section(method.title + ' · v' + method.version);
      row.append(node('p',null,method.statement));
      for (const [name,value] of [['适用',method.applies_when],['边界',method.limits],['验证',method.check],['出处',method.reference?.name],['位置',method.reference?.location],['原话',method.reference?.quote]]) {
        row.append(node('p','form-help',name + ' · ' + value));
      }
      const task = inputControl('text','task-' + method.id,'','本项目要复核什么？');
      const reuse = button('作为草案带入本项目',primary, () => runAction(reuse,status,async () => {
        if (state.projectId !== project.id) throw new Error('请重新选择项目。');
        if (!task.reportValidity()) return;
        await post('/api/foundation/' + encodeURIComponent(method.id) + '/reuse',
          {project_id:project.id,expected_version:project.version,request_id:requestId(),method_version:method.version,task:task.value});
        await actions.loadProject(project.id);
        showToast('已带入待核查草案。');
        openFoundation();
      }));
      for (const record of state.records.filter(r => r.foundation_ref?.method_id === method.id && r.foundation_ref.evidence_stale)) {
        const form = node('form', 'gateway-row');
        form.method = 'post';
        form.action = '/api/foundation/' + encodeURIComponent(method.id) + '/review';
        const values = {project_id:project.id, expected_version:project.version, request_id:requestId(),
          method_version:method.version, record_id:record.id, record_revision:record.revision};
        for (const [name,value] of Object.entries(values)) {
          const field = node('input');
          field.type = 'hidden'; field.name = name; field.value = value;
          form.append(field);
        }
        const result = inputControl('text','check-' + record.id,'','对照新版和项目证据，写清验证结果');
        result.required = true;
        result.name = 'check_result';
        const submit = button('确认已复核新版引用',secondary,null,'submit');
        form.append(formField(record.title + ' · 依据更新',result),submit);
        if (hasGatewayToken()) form.addEventListener('submit', e => {
          e.preventDefault();
          runAction(submit,status,async () => {
            await post(form.action, {...values,check_result:result.value});
            await actions.loadProject(project.id);
            openFoundation();
          });
        });
        row.append(form);
      }
      task.required = true;
      row.append(formField('引用目的',task),reuse);
      list.append(row);
    }
    if (!data.methods.length) list.append(node('p','form-help','没有匹配的方法。可通过本地 CLI 登记脱敏方法和固定参考原文。'));
  }
  const find = button('检索',secondary, () => runAction(find,status,refresh));
  query.addEventListener('keydown', e => { if (e.key === 'Enter') find.click(); });
  body.append(formField('个人方法库',query),find,status,list);
  openDrawer('个人方法库','引用到 ' + project.name + ' 后须重新核对',body,node('div'),'foundation');
  refresh().catch(e => { status.textContent = e.message; });
}
