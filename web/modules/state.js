/* Shared client state, API helpers, and write-envelope utilities. */

const API_BASE = (window.VEDA_API_BASE || '').replace(/\/$/, '');
let gatewayToken = '';

export function setGatewayToken(value) {
  gatewayToken = value.trim();
}

export const overlayFocus = new WeakMap();

export const state = {
  projects: [],
  projectId: null,
  project: null,
  records: [],
  businessRecords: [],
  assets: [],
  checkpoint: null,
  handoffs: [],
  history: [],
  knowledge: new Map(),
  knowledgeNotice: '',
  reusedRecordIds: new Set(),
  historyOpen: false,
  loading: false,
  drawer: null,
  modal: null,
  conflict: null,
  toastTimer: null,
  loadSequence: 0
};

// Cross-module entrypoints wired by app.js to keep module dependencies acyclic.
export const actions = {};

export class ApiError extends Error {
  constructor(status, message, data) {
    super(message || `请求失败（${status}）`);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

export function apiUrl(path) {
  return `${API_BASE}${path}`;
}

export function projectPath(projectId = state.projectId) {
  return '/api/projects/' + encodeURIComponent(projectId);
}

export function requestId() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') {
    return window.crypto.randomUUID();
  }
  return `veda-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function fetchGateway(path, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set('Accept', 'application/json');
  const url = apiUrl(path);
  if (gatewayToken && new URL(url, location.href).origin === location.origin) {
    headers.set('Authorization', 'Bearer ' + gatewayToken);
  }
  if (options.body !== undefined && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json;charset=UTF-8');
  }
  try {
    return await fetch(url, { ...options, headers, cache: 'no-store' });
  } catch (error) {
    throw new ApiError(0, '无法连接本机服务，请确认 Veda 服务已启动。', error);
  }
}

export async function request(path, options = {}) {
  const response = await fetchGateway(path, { signal: AbortSignal.timeout?.(20000), ...options });
  let raw;
  try {
    raw = await response.text();
  } catch (error) {
    throw new ApiError(0, '读取本机服务的响应时连接中断。', error);
  }
  let data = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch (_error) {
      data = raw;
    }
  }
  if (!response.ok) {
    const message = data && typeof data === 'object' && typeof data.error === 'string'
      ? data.error
      : `请求失败（${response.status}）`;
    throw new ApiError(response.status, message, data);
  }
  return data || {};
}

export async function downloadGatewayFile(path, filename, options = {}) {
  const response = await fetchGateway(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new ApiError(response.status, data?.error);
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

export function postAction(projectId, action, payload) {
  return request(projectPath(projectId) + '/' + action, { method: 'POST', body: JSON.stringify(payload) });
}

export function displayError(error) {
  if (error instanceof ApiError) return error.message;
  if (error && typeof error.message === 'string') return error.message;
  return '操作失败，请稍后重试。';
}

export function writeErrorMessage(error) {
  if (error instanceof ApiError && (error.status === 0 || error.status >= 500)) {
    return `${displayError(error)} 可用相同内容重试本次保存。`;
  }
  return displayError(error);
}

export function beginWriteForm(form) {
  form.dataset.projectId = String(state.projectId || '');
  form.dataset.expectedVersion = String(state.project && state.project.version ? state.project.version : '');
  form.dataset.requestId = '';
  form.dataset.requestFingerprint = '';
}

export function rebaseWriteForm(form) {
  if (!form) return;
  form.dataset.projectId = String(state.projectId || form.dataset.projectId || '');
  form.dataset.expectedVersion = String(state.project && state.project.version ? state.project.version : form.dataset.expectedVersion || '');
  form.dataset.requestId = '';
  form.dataset.requestFingerprint = '';
}

export function writeEnvelope(form, operation, payload, signature) {
  const expectedVersion = Number(form.dataset.expectedVersion || (state.project && state.project.version));
  const fingerprint = `${operation}|${expectedVersion}|${signature || JSON.stringify(payload)}`;
  if (!form.dataset.requestId || form.dataset.requestFingerprint !== fingerprint) {
    form.dataset.requestId = requestId();
    form.dataset.requestFingerprint = fingerprint;
  }
  return { expected_version: expectedVersion, request_id: form.dataset.requestId };
}

export function encodeBase64(arrayBuffer) {
  const bytes = new Uint8Array(arrayBuffer);
  const chunkSize = 0x8000;
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    const chunk = bytes.subarray(offset, Math.min(offset + chunkSize, bytes.length));
    binary += String.fromCharCode(...chunk);
  }
  return btoa(binary);
}

export const hasGatewayToken = () => Boolean(gatewayToken);
