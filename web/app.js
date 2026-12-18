/* Veda 本机项目记忆工作台 — 人读优先视图入口（原生 ES Module）。 */

import { actions, displayError, request, state } from './modules/state.js';
import {
  $, clear, closeAnyOverlay, closeDrawer, closeModal, handleOverlayKeys,
  node, recordSummary, setAppStatus, showToast, text
} from './modules/dom.js';
import { openWorking, openFoundation, openGatewayTokens, openInbox } from './modules/gateway.js';
import { openAssetUploadModal, renderAssets } from './modules/assets.js';
import { openContextPack } from './modules/context-pack.js';
import {
  checkedValues, openRecordDrawer, openRecordEditor, recordCheckboxes,
  recordNeedsAttention, recordReference, renderKnowledge, renderRecordList
} from './modules/records.js';
import {
  openAgentSetup, openCheckpointEditor, openCoreDrawer, openNewProjectModal,
  openProjectExport, openReviewBoard, openTaskContext, renderCheckpoint,
  renderHandoffActions, renderHistory, renderProjectHealth
} from './modules/workflows.js';

let activeTab = 'overview';

function setActiveTab(tab) {
  const valid = ['overview', 'decisions', 'assets', 'audit'];
  activeTab = valid.includes(tab) ? tab : 'overview';
  document.querySelectorAll('.tab-btn[data-tab]').forEach((btn) => {
    const selected = btn.dataset.tab === activeTab;
    btn.classList.toggle('is-active', selected);
    btn.setAttribute('aria-selected', selected ? 'true' : 'false');
  });
  document.querySelectorAll('.tab-panel[data-panel]').forEach((panel) => {
    panel.hidden = panel.dataset.panel !== activeTab;
  });
}

function closeToolsMenu() {
  const menu = $('toolsMenu');
  if (menu) menu.open = false;
}

function renderSidebarProjects() {
  const list = $('projectSidebarList');
  if (!list) return;
  clear(list);
  if (!state.projects.length) {
    list.appendChild(node('p', 'sidebar-empty', '还没有项目'));
    return;
  }
  state.projects.forEach((project) => {
    const isCurrent = project.id === state.projectId;
    const item = document.createElement('button');
    item.type = 'button';
    item.className = isCurrent ? 'sidebar-project is-active' : 'sidebar-project';
    item.setAttribute('aria-current', isCurrent ? 'page' : 'false');

    const title = node('span', 'sidebar-project-name', project.name || project.id);
    const meta = node('span', 'sidebar-project-ver', `v${text(project.version, '—')}`);
    item.appendChild(title);
    item.appendChild(meta);

    item.addEventListener('click', async () => {
      if (project.id === state.projectId) return;
      closeAnyOverlay();
      closeToolsMenu();
      await loadProject(project.id);
    });
    list.appendChild(item);
  });
}

function renderProjectPicker() {
  renderSidebarProjects();
  const picker = $('projectPicker');
  if (!picker) return;
  clear(picker);
  if (!state.projects.length) {
    picker.appendChild(node('option', null, '暂无项目'));
    picker.disabled = true;
    return;
  }
  state.projects.forEach((project) => {
    const option = document.createElement('option');
    option.value = project.id;
    option.textContent = project.name || project.id;
    option.selected = project.id === state.projectId;
    picker.appendChild(option);
  });
  picker.disabled = false;
}

function showLoading(loading) {
  state.loading = loading;
  $('loadingState').hidden = !loading;
  if (loading) {
    $('loadingState').textContent = '正在读取本机项目…';
    $('emptyState').hidden = true;
    $('projectContent').hidden = true;
  }
}

function renderEmpty() {
  showLoading(false);
  $('emptyState').hidden = false;
  $('projectContent').hidden = true;
  $('projectError').hidden = true;
  renderProjectPicker();
}

function renderProjectHeader() {
  const project = state.project || {};
  $('projectName').textContent = text(project.name, '未命名项目');
  $('projectGoal').textContent = text(project.goal, '尚未登记项目目标。');
  $('projectVersion').textContent = `v${text(project.version, '—')}`;
  const preview = $('checkpointPreview');
  const previewText = $('checkpointPreviewText');
  const nextStep = state.checkpoint && String(state.checkpoint.next_step || '').trim();
  if (preview && previewText) {
    preview.hidden = !nextStep;
    previewText.textContent = nextStep ? recordSummary({ body: nextStep }) || nextStep : '—';
  }
}

function renderProject() {
  if (!state.project) {
    renderEmpty();
    return;
  }
  showLoading(false);
  $('emptyState').hidden = true;
  $('projectContent').hidden = false;
  $('projectError').hidden = true;
  renderProjectPicker();
  renderProjectHeader();
  renderHandoffActions();
  renderKnowledge();

  const current = state.businessRecords.filter((record) => record.time_status === 'active');
  const recent = state.businessRecords.flatMap((record) => (
    record.latest_revision ? [record, record.latest_revision] : [record]
  ));
  const open = recent.filter(recordNeedsAttention);
  const upcoming = recent.filter((record) => record.time_status === 'future');
  const other = recent.filter((record) => (
    ['recorded', 'withdrawn'].includes(record.time_status) && !recordNeedsAttention(record)
  ));
  renderProjectHealth(open.length);

  // Summary counters & tab badges
  $('statCurrent').textContent = String(current.length);
  $('statOpen').textContent = String(open.length);
  $('statAssets').textContent = String(state.assets.length);
  $('statOpenCard').classList.toggle('has-items', open.length > 0);

  $('tabBadgeCurrent').textContent = String(current.length);
  $('tabBadgeAssets').textContent = String(state.assets.length);
  const openBadge = $('tabBadgeOpen');
  openBadge.textContent = String(open.length);
  openBadge.hidden = open.length === 0;

  $('currentCount').textContent = `${current.length} 条`;
  $('openCount').textContent = `${open.length} 条`;
  $('upcomingCount').textContent = `${upcoming.length} 条`;
  $('upcomingSection').hidden = upcoming.length === 0;
  $('otherCount').textContent = `${other.length} 条`;

  renderRecordList($('currentRecords'), current, '没有当前适用的口径。');
  renderRecordList($('overviewCurrentPreview'), current.slice(0, 5), '没有当前适用的口径。');
  renderRecordList($('openRecords'), open, '当前没有待确认、试行或候选记录。');
  renderRecordList($('upcomingRecords'), upcoming, '没有未来生效的修订。');
  renderRecordList($('otherRecords'), other, '没有备注或已否决记录。');

  renderAssets();
  renderCheckpoint();
  renderHistory();
  setActiveTab(activeTab);
}

async function loadProjects(preferredId) {
  const sequence = ++state.loadSequence;
  setAppStatus('正在读取本机项目…');
  try {
    const data = await request('/api/projects');
    if (sequence !== state.loadSequence) return;
    state.projects = Array.isArray(data.projects) ? data.projects : [];
    const requested = preferredId || state.projectId || new URL(location.href).searchParams.get('project');
    const nextId = state.projects.find((project) => project.id === requested)?.id || state.projects[0]?.id;
    renderProjectPicker();
    if (!nextId) {
      state.projectId = null;
      state.project = null;
      state.records = [];
      state.assets = [];
      state.checkpoint = null;
      state.history = [];
      state.knowledge.clear();
      state.reusedRecordIds.clear();
      setAppStatus('');
      renderEmpty();
      return;
    }
    await loadProject(nextId);
    if (state.projectId === nextId) setAppStatus('');
  } catch (error) {
    if (sequence !== state.loadSequence) return;
    state.project = null;
    state.records = [];
    state.assets = [];
    state.checkpoint = null;
    state.history = [];
    state.knowledge.clear();
    state.reusedRecordIds.clear();
    state.loading = false;
    $('loadingState').textContent = displayError(error);
    $('loadingState').hidden = false;
    $('emptyState').hidden = true;
    $('projectContent').hidden = true;
    setAppStatus('');
  }
}

async function loadProject(projectId, options = {}) {
  const sequence = ++state.loadSequence;
  if (projectId !== state.projectId) {
    $('knowledgeQuery').value = '';
    $('knowledgeFilter').value = 'all';
    state.historyOpen = false;
    activeTab = 'overview';
  }
  state.projectId = projectId;
  renderProjectPicker();
  showLoading(true);
  const isCurrent = () => sequence === state.loadSequence && state.projectId === projectId;
  const path = `/api/projects/${encodeURIComponent(projectId)}`;
  const read = () => Promise.allSettled([request(path), request(`${path}/knowledge`)]);
  try {
    let [context, knowledge] = await read();
    if (!isCurrent()) return false;
    const versionsDiffer = () => context.value?.project && knowledge.value?.project &&
      context.value.project.version !== knowledge.value.project.version;
    if (versionsDiffer()) {
      [context, knowledge] = await read();
      if (!isCurrent()) return false;
    }
    if (context.status === 'rejected') throw context.reason;
    const data = context.value;
    const items = knowledge.value?.items;
    const coherentKnowledge = !versionsDiffer() && Array.isArray(items);
    state.project = data.project || null;
    const address = new URL(location.href);
    address.searchParams.set('project', projectId);
    window.history.replaceState(null, '', address);
    state.records = Array.isArray(data.records) ? data.records : [];
    state.businessRecords = Array.isArray(data.business_records) ? data.business_records : [];
    const heads = new Map(state.businessRecords.map((record) => [record.id, record.latest_revision || record]));
    state.records = state.records.map((record) => ({
      ...record,
      time_status: heads.get(record.id)?.time_status,
    }));
    state.assets = Array.isArray(data.assets) ? data.assets : [];
    state.checkpoint = data.checkpoint || null;
    state.handoffs = data.handoffs || [];
    state.history = Array.isArray(data.history) ? data.history : [];
    state.reusedRecordIds = new Set(state.history.filter((event) => event.type === 'method_reused').map((event) => event.entity_id));
    state.knowledge = new Map(coherentKnowledge ? items.map((item) => [item.record.id, item]) : []);
    state.knowledgeNotice = coherentKnowledge ? '' : versionsDiffer()
      ? '项目正在更新。请刷新后查看最新方法。'
      : '可复用方法暂时无法读取。请刷新后重试。';
    const listedProject = state.projects.find((project) => project.id === projectId);
    if (listedProject && state.project) listedProject.version = state.project.version;
    renderProject();
    if (options.conflictNotice) {
      showToast(`已重读当前底账 v${text(state.project && state.project.version, '—')}，输入仍未提交。`);
    }
    return Boolean(state.project);
  } catch (error) {
    if (!isCurrent()) return false;
    state.project = null;
    state.records = [];
    state.assets = [];
    state.checkpoint = null;
    state.handoffs = [];
    state.history = [];
    state.knowledge.clear();
    state.reusedRecordIds.clear();
    state.loading = false;
    $('loadingState').textContent = displayError(error);
    $('loadingState').hidden = false;
    $('emptyState').hidden = true;
    $('projectContent').hidden = true;
    return false;
  }
}

Object.assign(actions, {
  loadProject,
  loadProjects,
  recordReference,
  recordCheckboxes,
  checkedValues,
  openRecordDrawer,
  openReviewBoard,
  openTaskContext,
  renderKnowledge: () => {
    if ($('knowledgeFilter').value === 'review' && activeTab !== 'decisions') {
      setActiveTab('decisions');
    }
    renderKnowledge();
  }
});

function wireEvents() {
  $('inboxButton').addEventListener('click', () => openInbox());
  $('tokensButton').addEventListener('click', () => openGatewayTokens(loadProjects));
  $('newProjectButton').addEventListener('click', openNewProjectModal);
  const mobileNew = $('mobileNewProjectButton');
  if (mobileNew) mobileNew.addEventListener('click', openNewProjectModal);
  $('emptyNewProjectButton').addEventListener('click', openNewProjectModal);

  $('agentSetupButton').addEventListener('click', () => { closeToolsMenu(); openAgentSetup(); });
  $('exportProjectButton').addEventListener('click', () => { closeToolsMenu(); openProjectExport(); });
  $('newRecordButton').addEventListener('click', () => { closeToolsMenu(); openRecordEditor(null); });
  $('taskContextButton').addEventListener('click', () => { closeToolsMenu(); openTaskContext(); });
  $('contextPackButton').addEventListener('click', () => { closeToolsMenu(); openContextPack(); });
  $('corePanelButton').addEventListener('click', () => { closeToolsMenu(); openCoreDrawer(); });
  $('attentionButton').addEventListener('click', () => { closeToolsMenu(); openReviewBoard(); });
  $('workingButton').addEventListener('click', () => { closeToolsMenu(); openWorking(); });
  $('foundationButton').addEventListener('click', () => { closeToolsMenu(); openFoundation(); });
  $('reviewBoardButton').addEventListener('click', () => { closeToolsMenu(); openReviewBoard(); });
  $('checkpointButton').addEventListener('click', () => { closeToolsMenu(); openCheckpointEditor(); });
  $('handoffDownload').addEventListener('click', closeToolsMenu);

  $('knowledgeQuery').addEventListener('input', renderKnowledge);
  $('knowledgeFilter').addEventListener('change', renderKnowledge);
  $('newAssetButton').addEventListener('click', openAssetUploadModal);
  $('editCheckpointButton').addEventListener('click', openCheckpointEditor);

  $('checkpointPreviewButton').addEventListener('click', () => {
    setActiveTab('audit');
    $('checkpointView').scrollIntoView({ behavior: 'smooth', block: 'center' });
  });

  document.querySelectorAll('.tab-btn[data-tab]').forEach((btn) => {
    btn.addEventListener('click', () => setActiveTab(btn.dataset.tab));
  });

  document.querySelectorAll('[data-jump-tab]').forEach((el) => {
    el.addEventListener('click', () => {
      const target = el.dataset.jumpTab;
      if (target === 'overview') {
        setActiveTab('overview');
        $('openTitle').scrollIntoView({ behavior: 'smooth', block: 'start' });
      } else {
        setActiveTab(target);
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
  });

  // Close tools dropdown when clicking outside
  document.addEventListener('click', (event) => {
    const menu = $('toolsMenu');
    if (menu && menu.open && !menu.contains(event.target)) {
      menu.open = false;
    }
  });

  $('refreshButton').addEventListener('click', async () => {
    if (state.projectId) {
      const loaded = await loadProject(state.projectId);
      if (loaded) showToast('当前项目已刷新。');
    } else {
      await loadProjects();
    }
  });

  $('projectPicker').addEventListener('change', async (event) => {
    const nextId = event.target.value;
    if (!nextId || nextId === state.projectId) return;
    closeAnyOverlay();
    await loadProject(nextId);
  });

  $('drawerCloseButton').addEventListener('click', closeDrawer);
  $('drawerBackdrop').addEventListener('click', closeDrawer);
  $('modalCloseButton').addEventListener('click', closeModal);
  $('modalBackdrop').addEventListener('click', closeModal);
  $('toggleHistoryButton').addEventListener('click', () => {
    state.historyOpen = !state.historyOpen;
    renderHistory();
  });
  document.addEventListener('keydown', handleOverlayKeys);
}

wireEvents();
loadProjects(new URLSearchParams(window.location.search).get('project')).then(() => {
  const url = new URL(location.href);
  if (url.searchParams.has('working_model')) openWorking();
  if (url.searchParams.has('foundation') && state.project) openFoundation();
  url.searchParams.delete('working_model');
  url.searchParams.delete('foundation');
  history.replaceState(null,'',url);
});
