import { actions, projectPath, request, requestId, setGatewayToken, state } from './state.js';
import { button, clear, formField, inputControl, node, openDrawer, selectControl, showToast } from './dom.js';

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

function renderCapture(event, projects, refresh, status) {
  const row = node('article', 'gateway-row');
  const projectName = projects.find((project) => project.id === event.project_id)?.name;
  row.append(node('h3', null, event.excerpt || event.source));
  row.append(node('p', 'form-help', [projectName || '未分派', event.source, event.sensitivity, event.created_at].join(' · ')));
  if (event.metadata?.processing_note) row.append(node('p', null, event.metadata.processing_note));
  if (event.duplicate_source_count) {
    row.append(node('p', 'form-help', `同一原文还有 ${event.duplicate_source_count} 个采集出处`));
  }
  const controls = node('div', 'gateway-actions');
  const target = selectControl('assign-' + event.id, [
    { value: '', label: '选择项目' },
    ...projects.map((project) => ({ value: project.id, label: project.name })),
  ], event.project_id || '');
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
    const assign = button('分派', primary, () => runAction(assign, status, async () => {
      if (!target.value) throw new Error('请选择项目。');
      await post(eventPath(event.id) + '/assign', { project_id: target.value });
      await refresh();
    }));
    const archive = button('归档', secondary, () => runAction(archive, status, async () => {
      await post(eventPath(event.id) + '/archive', {});
      await refresh();
    }));
    if (!event.project_id && event.status === 'inbox') controls.append(target, assign);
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
    if (proposal.plan.records.every((entry) => entry.patch.source_asset_id && entry.patch.quote && entry.patch.source)) {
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

export function openInbox() {
  const body = node('div');
  const status = node('p', 'form-help');
  status.setAttribute('role', 'status');
  const content = node('div');
  body.append(status, content);
  async function refresh() {
    const [inbox, review, listed] = await Promise.all([
      request('/api/inbox'), request('/api/inbox/review'), request('/api/projects'),
    ]);
    clear(content);
    const captures = section('采集片段');
    for (const event of inbox.events) captures.append(renderCapture(event, listed.projects, refresh, status));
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
    content.append(captures, proposals, conflicts);
  }
  openDrawer('认知收件箱', '本机工作台', body, node('div'), 'inbox');
  refresh().catch((error) => { status.textContent = error.message; });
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
