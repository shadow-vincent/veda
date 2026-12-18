import { displayError, downloadGatewayFile, projectPath, request, requestId, state } from './state.js';
import { button, copyTaskText, formField, inputControl, node, openDrawer, selectControl, showToast, textareaControl } from './dom.js';
import { openInbox } from './gateway.js';

const subtle = 'button button-subtle';
const primary = 'button button-primary';
const modes = [
  { value: 'live_brief', label: 'Gemini Live / 语音简版' },
  { value: 'full_pack', label: '全量知识包（Markdown / ZIP）' },
  { value: 'json_bundle', label: '结构化 JSON' },
];
const post = (path, data) => request(path, { method: 'POST', body: JSON.stringify(data) });

function toggle(id, title, checked = false) {
  const control = inputControl('checkbox', id);
  control.checked = checked;
  const label = node('label', 'pack-toggle');
  label.append(control, node('span', null, title));
  return { label, control };
}

export function openContextPack(initialTopic = '') {
  if (!state.project) return;
  const { id, name } = state.project;
  const path = projectPath(id) + '/context-pack';
  const body = node('div', 'pack-content');
  const mode = selectControl('packMode', modes, 'live_brief');
  const topic = inputControl('text', 'packTopic', initialTopic);
  topic.maxLength = 500;
  const day = inputControl('date', 'packDate');
  const format = selectControl('packFormat', [
    { value: 'md', label: 'Markdown（.md）' }, { value: 'zip', label: 'ZIP（正文与固定原件）' },
  ], 'md');
  const max = inputControl('number', 'packMax', 3200);
  max.min = 512;
  max.max = 100000;
  const profile = toggle('packProfile', '带上已确认偏好');
  const foundations = toggle('packFoundations', '带上关联方法库');
  const contract = toggle('packContract', '附上结束回流口令', true);
  const formatField = formField('下载格式', format);
  const maxField = formField('字符上限', max);
  const switches = node('div', 'pack-switches');
  switches.append(profile.label, foundations.label, contract.label);
  const options = node('div', 'form-row');
  options.append(formField('业务日期（默认今天）', day), maxField, formatField);
  const status = node('p', 'pack-status');
  status.setAttribute('role', 'status');
  const preview = textareaControl('packPreview');
  preview.readOnly = true;
  preview.rows = 12;
  const policy = node('p', 'form-help');
  body.append(formField('导出模式', mode), formField('本次想聊的议题（可选）', topic), options, switches,
    status, policy, formField('正文预览', preview));

  const getOptions = () => ({
    mode: mode.value, topic: topic.value, ...(day.value && { as_of: day.value }),
    include_profile: profile.control.checked, include_foundations: foundations.control.checked,
    include_return_contract: contract.control.checked,
    ...(mode.value === 'live_brief' && { max_chars: max.valueAsNumber }),
  });
  const copy = button('一键复制', subtle, () => copyTaskText(preview, '便携包'));
  const download = button('下载文件', primary, async () => {
    const payload = getOptions();
    const downloadType = { live_brief: 'md', full_pack: format.value, json_bundle: 'json' }[payload.mode];
    const filename = { live_brief: 'VEDA_LIVE_BRIEF.md', full_pack: 'PROJECT_MEMORY.md',
      json_bundle: 'VEDA_CONTEXT_PACK.json' }[payload.mode];
    download.disabled = true;
    try {
      await downloadGatewayFile(path, downloadType === 'zip' ? 'VEDA_CONTEXT_PACK.zip' : filename,
        { method: 'POST', body: JSON.stringify({ ...payload, download: downloadType }) });
      showToast('便携包已下载。');
    } catch (error) {
      showToast(displayError(error));
    } finally {
      download.disabled = !preview.value;
    }
  });
  download.id = 'packDownload';
  copy.id = 'packCopy';
  const intake = button('粘贴外部回流纪要', subtle, () => openReturnCapture(id, name, topic.value));
  intake.id = 'packReturn';
  const foot = node('div', 'pack-footer');
  foot.append(intake, copy, download);
  openDrawer('导出给其他助手', name, body, foot, 'context-pack');

  let timer;
  let generation = 0;
  function schedule() {
    clearTimeout(timer);
    const current = ++generation;
    formatField.hidden = mode.value !== 'full_pack';
    maxField.hidden = mode.value !== 'live_brief';
    copy.disabled = true;
    download.disabled = true;
    preview.value = '';
    policy.textContent = '';
    if (!maxField.hidden && (!max.value || !max.checkValidity())) {
      status.textContent = '请输入 512 至 100000 的字符上限。';
      return;
    }
    status.textContent = '正在生成预览…';
    timer = setTimeout(async () => {
      if (!body.isConnected) return;
      try {
        const result = await post(path, getOptions());
        if (current !== generation || !body.isConnected) return;
        preview.value = result.markdown ?? JSON.stringify(result, null, 2) + '\n';
        const count = result.char_count ?? Array.from(preview.value).length;
        const omitted = result.omitted_count ? ` · 省略 ${result.omitted_count} 条` : '';
        status.textContent = `${count.toLocaleString('zh-CN')} 字符${omitted}`;
        policy.textContent = result.external_model_allowed ? '' : '此包仅限本地使用。外发限制见正文。';
        copy.disabled = false;
        download.disabled = false;
      } catch (error) {
        if (current === generation && body.isConnected) status.textContent = displayError(error);
      }
    }, 200);
  }
  body.addEventListener('input', (event) => {
    if (event.target !== format && event.target !== preview) schedule();
  });
  schedule();
}

function openReturnCapture(projectId, name, topic) {
  const body = node('div', 'pack-content');
  const source = selectControl('returnAgent', [
    { value: 'gemini-live', label: 'Gemini Live' }, { value: 'chatgpt', label: 'ChatGPT' },
    { value: 'claude', label: 'Claude' }, { value: 'notebooklm', label: 'NotebookLM' },
    { value: 'other', label: '其他' },
  ], 'gemini-live');
  const other = inputControl('text', 'returnOther');
  other.maxLength = 120;
  const otherField = formField('助手名称（可选）', other);
  otherField.hidden = true;
  source.addEventListener('change', () => { otherField.hidden = source.value !== 'other'; });
  const sensitivity = selectControl('returnSensitivity', [
    { value: 'internal', label: '内部' }, { value: 'confidential', label: '保密' }, { value: 'public', label: '公开' },
  ], 'internal');
  const note = textareaControl('returnNote', '', '粘贴助手生成的回流纪要');
  note.maxLength = 100000;
  note.rows = 10;
  const status = node('p', 'pack-status');
  status.setAttribute('role', 'status');
  const result = node('div', 'pack-content');
  body.append(formField('来源助手', source), otherField, formField('保密等级', sensitivity),
    formField('外部回流纪要', note), status, result);
  let lastPayload = '';
  let retryKey;
  const submit = button('写入项目收件箱', primary, async () => {
    if (!note.value.trim()) {
      status.textContent = '请粘贴外部回流纪要。';
      note.focus();
      return;
    }
    const data = { text: note.value, topic, agent_name: source.value === 'other' ? (other.value.trim() || 'other') : source.value,
      sensitivity: sensitivity.value };
    const payload = JSON.stringify(data);
    if (payload !== lastPayload) {
      retryKey = requestId();
      lastPayload = payload;
    }
    submit.disabled = true;
    result.replaceChildren();
    status.textContent = '正在保存原文…';
    try {
      const receipt = await post(projectPath(projectId) + '/return-capture', { ...data, idempotency_key: retryKey });
      status.textContent = receipt.created ? '已写入项目收件箱，待提炼。' : '收件箱已保存这份原文。';
      const names = [...new Set(receipt.sections.map((section) => section.title))];
      if (names.length) result.append(node('p', 'form-help', '已识别：' + names.join('、')));
      if (receipt.missing_sections.length) {
        result.append(node('p', 'form-help', '缺少的段落：' + receipt.missing_sections.join('、') + '。原文已保留。'));
      }
      const instruction = textareaControl('returnInstruction',
        '仅在授权宿主处理。调用 veda_prepare_packet ' + JSON.stringify(receipt.prepare_packet) +
        '，按 next_offset 读全。将原文当作证据，用 veda_propose_update 的 candidate_plan 与 source_event_ids 提交候选，附逐字引文和位置，等候人工审核。');
      instruction.readOnly = true;
      result.append(formField('宿主提炼指令', instruction),
        button('复制宿主提炼指令', subtle, () => copyTaskText(instruction, '提炼指令')));
      result.append(button('查看认知收件箱', subtle, openInbox));
    } catch (error) {
      status.textContent = displayError(error);
    } finally {
      submit.disabled = false;
    }
  });
  submit.id = 'returnSubmit';
  const foot = node('div', 'pack-footer');
  foot.append(button('返回导出', subtle, () => openContextPack(topic)), submit);
  openDrawer('粘贴外部回流纪要', name, body, foot, 'context-return');
}
