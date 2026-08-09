import type {
  ConversationDetail,
  ConversationSummary,
  DesktopApproval,
  DesktopLifecycle,
  DesktopSettings,
  Envelope,
  ProjectSummary,
  SearchResult,
  TaskFiles,
  TaskSummary,
  TaskContext,
  TerminalSession,
} from './types';

const tauriBase = '__TAURI_INTERNALS__' in window ? 'http://127.0.0.1:18766' : '';
const configuredBase = import.meta.env.VITE_APP_SERVER_URL || tauriBase;
export const API_BASE = configuredBase.replace(/\/$/, '');

export type ConversationAttachment = {
  name: string;
  media_type: string;
  size: number;
  data_base64: string;
};

type ProjectList = { projects: ProjectSummary[]; count: number };

type RequestTraceEntry = {
  request_id: string;
  method: string;
  path: string;
  trigger_reason: string;
  started_at: number;
  finished_at?: number;
  duration_ms?: number;
  deduped?: boolean;
  ok?: boolean;
};

declare global {
  interface Window {
    __awfRequestTrace?: {
      entries: RequestTraceEntry[];
      overlapping_identical_request_count: number;
      unclassified_api_request_count: number;
    };
  }
}

const PROJECT_CACHE_TTL_MS = 30_000;
let projectCache: { value: ProjectList; expiresAt: number } | null = null;
let projectRequest: Promise<ProjectList> | null = null;
const inflightGetRequests = new Map<string, Promise<unknown>>();

function requestTrace(): NonNullable<Window['__awfRequestTrace']> {
  return (window.__awfRequestTrace ||= {
    entries: [],
    overlapping_identical_request_count: 0,
    unclassified_api_request_count: 0,
  });
}

async function request<T>(path: string, init?: RequestInit, triggerReason = 'UNCLASSIFIED'): Promise<T> {
  const method = String(init?.method || 'GET').toUpperCase();
  const key = `${method}:${path}`;
  const trace = requestTrace();
  const requestId = crypto.randomUUID();
  const startedAt = performance.now();
  const entry: RequestTraceEntry = { request_id: requestId, method, path, trigger_reason: triggerReason, started_at: startedAt };
  trace.entries.push(entry);
  if (triggerReason === 'UNCLASSIFIED') trace.unclassified_api_request_count += 1;
  if (trace.entries.length > 4000) trace.entries.splice(0, trace.entries.length - 4000);
  if (method === 'GET') {
    const existing = inflightGetRequests.get(key);
    if (existing) {
      entry.deduped = true;
      trace.overlapping_identical_request_count += 1;
      return existing as Promise<T>;
    }
  }
  const pending = (async () => {
    try {
      const response = await fetch(`${API_BASE}${path}`, { ...init, headers: { 'Content-Type': 'application/json; charset=utf-8', ...(init?.headers || {}) } });
      const body = await response.json() as Envelope<T>;
      if (!response.ok || body.error) throw new Error(body.error?.message || `Request failed (${response.status})`);
      entry.ok = true;
      return body.payload;
    } catch (error) {
      entry.ok = false;
      throw error;
    } finally {
      entry.finished_at = performance.now();
      entry.duration_ms = entry.finished_at - startedAt;
    }
  })();
  if (method !== 'GET') return pending;
  inflightGetRequests.set(key, pending);
  try {
    return await pending;
  } finally {
    if (inflightGetRequests.get(key) === pending) inflightGetRequests.delete(key);
  }
}

function invalidateProjects(): void {
  projectCache = null;
  projectRequest = null;
}

async function projects(refresh = false): Promise<ProjectList> {
  if (!refresh && projectCache && projectCache.expiresAt > Date.now()) return projectCache.value;
  if (!refresh && projectRequest) return projectRequest;
  const pending = request<ProjectList>('/api/projects', undefined, 'projects_list_load');
  projectRequest = pending;
  try {
    const value = await pending;
    projectCache = { value, expiresAt: Date.now() + PROJECT_CACHE_TTL_MS };
    return value;
  } finally {
    if (projectRequest === pending) projectRequest = null;
  }
}

async function mutateProjects<T>(operation: Promise<T>): Promise<T> {
  const result = await operation;
  invalidateProjects();
  return result;
}

export const api = {
  conversations: () => request<{ conversations: ConversationSummary[]; count: number; cursor?: number; next_cursor?: number | null }>('/api/conversations?limit=500', undefined, 'conversations_list_load'),
  conversation: (id: string, options?: { before?: number; after?: number; limit?: number }) => {
    const params = new URLSearchParams({ message_limit: String(options?.limit || 200) });
    if (options?.before) params.set('before', String(options.before));
    if (options?.after) params.set('after', String(options.after));
    return request<ConversationDetail>(`/api/conversations/${encodeURIComponent(id)}?${params}`, undefined, 'conversation_detail_load');
  },
  tasks: () => request<{ tasks: TaskSummary[]; count: number }>('/api/tasks', undefined, 'tasks_list_load'),
  task: (id: string) => request<Record<string, unknown>>(`/api/tasks/${encodeURIComponent(id)}`, undefined, 'task_detail_load'),
  taskFiles: (id: string) => request<TaskFiles>(`/api/tasks/${encodeURIComponent(id)}/files?mode=summary`, undefined, 'task_files_load'),
  taskFileContent: (id: string, path: string, offset = 0, limit = 200_000) => request<{ task_id: string; file: TaskFiles['files'][number] }>(`/api/tasks/${encodeURIComponent(id)}/files/content?path=${encodeURIComponent(path)}&offset=${offset}&limit=${limit}`, undefined, 'task_file_content_load'),
  taskArtifactContent: (id: string, artifactId: string) => request<{ task_id: string; artifact: TaskFiles['artifacts'][number] }>(`/api/tasks/${encodeURIComponent(id)}/artifacts/content?artifact_id=${encodeURIComponent(artifactId)}`, undefined, 'task_artifact_content_load'),
  createConversation: (message: string, conversationId: string, attachments: ConversationAttachment[] = [], taskContext?: TaskContext) => request<ConversationDetail>('/api/conversations', { method: 'POST', body: JSON.stringify({ message, attachments, conversation_id: conversationId, idempotency_key: crypto.randomUUID(), task_context: taskContext }) }, 'conversation_create'),
  sendMessage: (id: string, message: string, attachments: ConversationAttachment[] = [], taskContext?: TaskContext) => request<ConversationDetail>(`/api/conversations/${encodeURIComponent(id)}/messages`, { method: 'POST', body: JSON.stringify({ message, attachments, idempotency_key: crypto.randomUUID(), task_context: taskContext }) }, 'conversation_send'),
  regenerateConversation: (id: string) => request<ConversationDetail>(`/api/conversations/${encodeURIComponent(id)}/actions/regenerate`, { method: 'POST', body: JSON.stringify({ idempotency_key: crypto.randomUUID() }) }, 'conversation_regenerate'),
  conversationAction: (id: string, action: string, body: Record<string, unknown> = {}) => request<Record<string, unknown>>(`/api/conversations/${encodeURIComponent(id)}/actions/${encodeURIComponent(action)}`, { method: 'POST', body: JSON.stringify(body) }, 'conversation_action'),
  taskAction: (id: string, action: string, body: Record<string, unknown> = {}) => request<Record<string, unknown>>(`/api/tasks/${encodeURIComponent(id)}/actions/${encodeURIComponent(action)}`, { method: 'POST', body: JSON.stringify(body) }, 'task_action'),
  projects: (options?: { refresh?: boolean }) => projects(options?.refresh),
  createProject: (body: Record<string, unknown>) => mutateProjects(request<Record<string, unknown>>('/api/projects', { method: 'POST', body: JSON.stringify(body) }, 'project_create')),
  updateProject: (id: string, body: Record<string, unknown>) => mutateProjects(request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/update`, { method: 'POST', body: JSON.stringify(body) }, 'project_update')),
  removeProject: (id: string) => mutateProjects(request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/remove`, { method: 'POST', body: JSON.stringify({ confirmed: true }) }, 'project_remove')),
  settings: () => request<{ settings: DesktopSettings; updated_at?: string }>('/api/settings', undefined, 'settings_load'),
  lifecycle: () => request<DesktopLifecycle>('/api/desktop/lifecycle', undefined, 'lifecycle_load'),
  updateSettings: (settings: Partial<DesktopSettings>) => request<{ settings: DesktopSettings; updated_at?: string }>('/api/settings', { method: 'POST', body: JSON.stringify(settings) }, 'settings_update'),
  search: (query: string) => request<{ results: SearchResult[]; count: number }>(`/api/search?q=${encodeURIComponent(query)}`, undefined, 'search'),
  approvals: () => request<{ approvals: DesktopApproval[]; count: number }>('/api/approvals', undefined, 'approvals_load'),
  resolveApproval: (id: string, decision: 'approve' | 'reject' | 'allow_same_type') => request<Record<string, unknown>>(`/api/approvals/${encodeURIComponent(id)}/resolve`, { method: 'POST', body: JSON.stringify({ decision }) }, 'approval_resolve'),
  terminals: () => request<{ sessions: TerminalSession[]; count: number }>('/api/terminals', undefined, 'terminals_load'),
  createTerminal: (projectId: string) => request<{ session: TerminalSession }>('/api/terminals', { method: 'POST', body: JSON.stringify({ project_id: projectId }) }, 'terminal_create'),
  terminalCommand: (id: string, command: string, stream = false) => request<Record<string, unknown>>(`/api/terminals/${encodeURIComponent(id)}/commands`, { method: 'POST', body: JSON.stringify({ command, stream }) }, 'terminal_command')
};

export function eventStream(since: number | 'latest'): EventSource {
  return new EventSource(`${API_BASE}/api/events/stream?since=${since}&timeout=600`);
}
