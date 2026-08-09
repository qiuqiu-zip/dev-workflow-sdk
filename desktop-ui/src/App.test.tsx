import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from './App';

class EventSourceStub {
  static instances: EventSourceStub[] = [];
  static timeline: string[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  listeners = new Map<string, EventListener>();
  constructor(public readonly url = '') {
    EventSourceStub.instances.push(this);
    EventSourceStub.timeline.push('event-source');
    queueMicrotask(() => this.onopen?.());
  }
  addEventListener(type: string, listener: EventListener) { this.listeners.set(type, listener); }
  emit(type: string, event: Event) { this.listeners.get(type)?.(event); }
  close() {}
}

const jsonResponse = (payload: unknown) => Promise.resolve({ ok: true, json: () => Promise.resolve({ payload }) } as Response);

describe('Agent Workflow desktop shell', () => {
  beforeEach(() => {
    EventSourceStub.instances = [];
    EventSourceStub.timeline = [];
    localStorage.clear();
    localStorage.setItem('awf.desktop.workspaceView', 'conversations');
    vi.stubGlobal('EventSource', EventSourceStub);
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if ((url.endsWith('/api/conversations') || url.includes('/api/conversations?')) && !init?.method) return jsonResponse({ conversations: [], count: 0 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [], count: 0 });
      if (url.endsWith('/api/projects')) return jsonResponse({ projects: [], count: 0 });
      if (url.endsWith('/api/approvals')) return jsonResponse({ approvals: [], count: 0 });
      if (url.endsWith('/api/terminals')) return jsonResponse({ sessions: [], count: 0 });
      if (url.endsWith('/api/settings')) return jsonResponse({ settings: { theme: 'system', language: 'zh', model: 'gpt-5.3-codex-spark', reasoning_effort: 'low', backend: 'codex', default_project: '', approval_policy: 'on_request', workspace_write_policy: 'approval_required', notifications: true, startup: false, auto_update: true } });
      if (url.endsWith('/api/desktop/lifecycle')) return jsonResponse({ app_version: '0.1.1', runtime: 'python', executable: 'agent-workflow', run_root: 'test', data_root: 'test/data', settings_path: 'test/settings.json', installed: false, auto_update_enabled: true });
      if (url.endsWith('/api/conversations') && init?.method === 'POST') return jsonResponse({ conversation_id: 'conversation-test', status: 'running', messages: [{ role: 'user', message: 'Ship a real shell' }] });
      return jsonResponse({ conversation_id: 'conversation-test', status: 'active', messages: [{ role: 'user', message: 'Ship a real shell' }] });
    }));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('shows the chat workspace as the first screen', async () => {
    localStorage.removeItem('awf.desktop.workspaceView');
    render(<App />);
    expect(await screen.findByRole('textbox', { name: '消息' })).toBeVisible();
    expect(screen.getByRole('button', { name: '只读' })).toBeVisible();
    expect(screen.getByRole('button', { name: '允许修改' })).toBeVisible();
    expect(screen.getByRole('button', { name: '审查变更' })).toBeVisible();
    expect(screen.getByText('任务与活动')).toBeVisible();
    expect(screen.queryByRole('heading', { name: '任务驾驶舱' })).not.toBeInTheDocument();
  });

  it('switches the shell language between Chinese and English', async () => {
    render(<App />);
    expect(await screen.findByText('我们要处理什么？')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: /中文/i }));
    expect(await screen.findByText('What are we working on?')).toBeVisible();
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeVisible();
  });

  it('sends a new conversation through the formal API', async () => {
    render(<App />);
    const composer = await screen.findByRole('textbox', { name: '消息' });
    fireEvent.change(composer, { target: { value: 'Ship a real shell' } });
    fireEvent.keyDown(composer, { key: 'Enter' });
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/conversations', expect.objectContaining({ method: 'POST' })));
    expect((await screen.findAllByText('Ship a real shell'))[0]).toBeVisible();
    expect(document.querySelector('.status-dot.running')).toBeInTheDocument();
    expect(document.querySelector('.thinking')).toBeInTheDocument();
  });

  it('falls back from a stale persisted conversation to the first available conversation', async () => {
    localStorage.setItem('awf.desktop.activeConversation', 'conversation-stale');
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-real', title: 'Real conversation' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [], count: 0 });
      if (url.endsWith('/api/projects')) return jsonResponse({ projects: [], count: 0 });
      return jsonResponse({ conversation_id: 'conversation-real', title: 'Real conversation', status: 'active', messages: [{ role: 'assistant', message: 'REAL_CODEX_DESKTOP_OK' }] });
    });
    render(<App />);
    expect(await screen.findByText('REAL_CODEX_DESKTOP_OK')).toBeVisible();
    await waitFor(() => expect(localStorage.getItem('awf.desktop.activeConversation')).toBe('conversation-real'));
  });

  it('refreshes state from the named run_event SSE contract', async () => {
    render(<App />);
    await screen.findByText('我们要处理什么？');
    const callsBefore = vi.mocked(fetch).mock.calls.length;
    const projectCallsBefore = vi.mocked(fetch).mock.calls.filter(([input]) => String(input).endsWith('/api/projects')).length;
    act(() => EventSourceStub.instances[0].emit('run_event', new MessageEvent('run_event', { data: '{"event":"stage_completed"}', lastEventId: '7' })));
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(callsBefore), { timeout: 1000 });
    expect(vi.mocked(fetch).mock.calls.filter(([input]) => String(input).endsWith('/api/projects'))).toHaveLength(projectCallsBefore);
  });

  it('opens SSE before the initial state load and refreshes buffered startup events', async () => {
    let resolveConversations!: (response: Response) => void;
    const conversationsResponse = new Promise<Response>(resolve => { resolveConversations = resolve; });
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      EventSourceStub.timeline.push(`fetch:${url}`);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return conversationsResponse;
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [], count: 0 });
      if (url.endsWith('/api/projects')) return jsonResponse({ projects: [], count: 0 });
      return jsonResponse({ conversation_id: 'conversation-race', status: 'active', messages: [] });
    });

    render(<App />);
    await waitFor(() => expect(EventSourceStub.instances).toHaveLength(1));
    expect(EventSourceStub.timeline[0]).toBe('event-source');
    act(() => EventSourceStub.instances[0].emit('run_event', new MessageEvent('run_event', {
      data: JSON.stringify({ conversation_id: 'conversation-race', event_type: 'task_progress', message: 'Buffered startup event' }),
      lastEventId: '1',
    })));
    resolveConversations(await jsonResponse({ conversations: [{ conversation_id: 'conversation-race', title: 'Race conversation' }], count: 1 }));
    expect(await screen.findByText('Race conversation')).toBeVisible();
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 450)); });
    expect(vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes('/api/conversations')).length).toBeGreaterThanOrEqual(2);
  });

  it('keeps one SSE connection across shell state changes', async () => {
    render(<App />);
    await waitFor(() => expect(EventSourceStub.instances).toHaveLength(1));
    act(() => EventSourceStub.instances[0].emit('run_event', new MessageEvent('run_event', { data: '{"event":"stage_completed"}', lastEventId: '7' })));
    const sourceCount = EventSourceStub.instances.length;
    fireEvent.click(document.querySelector('[data-control-id="preferences.language.toggle"]')!);
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); });
    expect(EventSourceStub.instances).toHaveLength(sourceCount);
  });

  it('batches a 100-event SSE burst and ignores duplicate event sequences', async () => {
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-stream', title: 'Stream conversation' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [], count: 0 });
      if (url.endsWith('/api/projects')) return jsonResponse({ projects: [], count: 0 });
      return jsonResponse({ conversation_id: 'conversation-stream', title: 'Stream conversation', messages: [] });
    });
    render(<App />);
    await screen.findByText('Stream conversation');
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(0));
    const source = EventSourceStub.instances.at(-1)!;
    const callsBefore = vi.mocked(fetch).mock.calls.length;
    act(() => {
      for (let sequence = 1; sequence <= 100; sequence += 1) {
        source.emit('run_event', new MessageEvent('run_event', {
          data: JSON.stringify({ conversation_id: 'conversation-stream', event_type: 'progress', message: `Event ${sequence}` }),
          lastEventId: String(sequence),
        }));
      }
    });
    expect((await screen.findAllByText('Event 100')).length).toBeGreaterThan(0);
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 450)); });
    expect(vi.mocked(fetch).mock.calls.length - callsBefore).toBeLessThanOrEqual(3);

    const callsAfterBurst = vi.mocked(fetch).mock.calls.length;
    act(() => source.emit('run_event', new MessageEvent('run_event', {
      data: '{"conversation_id":"conversation-stream","message":"Duplicate event"}',
      lastEventId: '100',
    })));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 400)); });
    expect(screen.queryByText('Duplicate event')).not.toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.length).toBe(callsAfterBurst);
  });

  it('reconnects from the last accepted cursor when an SSE gap is observed', async () => {
    render(<App />);
    await waitFor(() => expect(EventSourceStub.instances).toHaveLength(1));
    const source = EventSourceStub.instances[0];
    act(() => {
      source.emit('run_event', new MessageEvent('run_event', { data: '{}', lastEventId: '5' }));
      source.emit('run_event', new MessageEvent('run_event', { data: '{}', lastEventId: '7' }));
    });
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(1));
    expect(EventSourceStub.instances.at(-1)?.url).toContain('since=5');
  });

  it('keeps the shell visibly running while the real task remains pending', async () => {
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-test', title: 'Pending conversation', task_id: 'task-pending', backend_used: 'codex' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [{ task_id: 'task-pending', title: 'Pending task', status: 'pending', current_stage: 'desktop_conversation_agent' }], count: 1 });
      return jsonResponse({ conversation_id: 'conversation-test', title: 'Pending conversation', task_id: 'task-pending', status: 'active', messages: [{ role: 'user', message: 'Inspect readonly' }] });
    });
    render(<App />);
    expect(await screen.findByText('Pending conversation')).toBeVisible();
    expect(screen.getAllByText('运行中').length).toBeGreaterThan(0);
    expect(screen.getByText('task-pending')).not.toBeVisible();
    expect(screen.getByText('技术详情')).toBeVisible();
    expect(document.querySelector('details.technical-details[open]')).not.toBeInTheDocument();
    expect(screen.getByText('正在处理你的请求')).toBeVisible();
  });

  it('renders a stopped task as a settled terminal state', async () => {
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-stopped', title: 'Stopped conversation', task_id: 'task-stopped', backend_used: 'codex' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [{ task_id: 'task-stopped', title: 'Stopped task', status: 'stopped', current_stage: 'desktop_conversation_agent' }], count: 1 });
      return jsonResponse({ conversation_id: 'conversation-stopped', title: 'Stopped conversation', task_id: 'task-stopped', status: 'active', messages: [{ role: 'user', message: 'Stop this turn' }] });
    });
    render(<App />);
    expect(await screen.findByText('Stopped conversation')).toBeVisible();
    await waitFor(() => expect(document.querySelectorAll('[data-task-state="stopped"]').length).toBeGreaterThanOrEqual(2));
    expect(document.querySelector('.thinking')).not.toBeInTheDocument();
    expect(document.querySelector('[data-control-id="task.stop"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-control-id="conversation.stop"]')).not.toBeInTheDocument();
  });

  it('clears task activity when starting a new conversation', async () => {
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-test', title: 'Existing conversation', task_id: 'task-1' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [{ task_id: 'task-1', title: 'Existing task', status: 'completed' }], count: 1 });
      return jsonResponse({ conversation_id: 'conversation-test', title: 'Existing conversation', task_id: 'task-1', messages: [] });
    });
    render(<App />);
    await screen.findByText('Existing conversation');
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(0));
    act(() => EventSourceStub.instances.at(-1)?.emit('run_event', new MessageEvent('run_event', { data: '{"event_type":"task_completed","conversation_id":"conversation-test","message":"Old task completed"}', lastEventId: '8' })));
    expect((await screen.findAllByText('Old task completed')).length).toBeGreaterThan(0);
    const sourceCount = EventSourceStub.instances.length;
    fireEvent.click(screen.getByRole('button', { name: '新建会话' }));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); });
    expect(EventSourceStub.instances).toHaveLength(sourceCount);
    act(() => EventSourceStub.instances.at(-1)?.emit('run_event', new MessageEvent('run_event', { data: '{"event_type":"task_completed","conversation_id":"conversation-test","message":"Delayed old task replay"}', lastEventId: '9' })));
    expect(screen.getByText('当前会话暂无动态。')).toBeVisible();
    expect(screen.queryByText('Old task completed')).not.toBeInTheDocument();
    expect(screen.queryByText('Delayed old task replay')).not.toBeInTheDocument();
  });

  it('renders fenced code with copy and only opens safe links', async () => {
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/conversations') || url.includes('/api/conversations?')) return jsonResponse({ conversations: [{ conversation_id: 'conversation-markdown', title: '现代界面 🚀' }], count: 1 });
      if (url.endsWith('/api/tasks')) return jsonResponse({ tasks: [], count: 0 });
      return jsonResponse({ conversation_id: 'conversation-markdown', title: '现代界面 🚀', messages: [{ role: 'assistant', message: '[安全链接](https://example.com) [危险链接](javascript:alert(1))\n\n```ts\nconst ready = true;\n```' }] });
    });
    render(<App />);
    expect(await screen.findByRole('link', { name: '安全链接' })).toHaveAttribute('href', 'https://example.com/');
    expect(screen.getByTitle('复制代码')).toHaveAttribute('data-control-id');
    expect(screen.queryByRole('link', { name: '危险链接' })).not.toBeInTheDocument();
  });

  it('assigns a unique control id to every rendered interactive control', async () => {
    render(<App />);
    await screen.findByText('我们要处理什么？');
    const controls = Array.from(document.querySelectorAll('button,input,textarea,select'));
    const ids = controls.map(control => control.getAttribute('data-control-id'));
    expect(ids.every(Boolean)).toBe(true);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it('saves settings with the direct API contract used by the server', async () => {
    render(<App />);
    await screen.findByText('我们要处理什么？');
    fireEvent.click(document.querySelector('[data-control-id="navigation.settings"]')!);
    await waitFor(() => expect(document.querySelector('[data-control-id="settings.model"]')).not.toBeNull());
    const model = document.querySelector('[data-control-id="settings.model"]') as HTMLInputElement;
    fireEvent.change(model, { target: { value: 'gpt-5.3-codex-spark' } });
    fireEvent.click(document.querySelector('[data-control-id="settings.save"]')!);
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).endsWith('/api/settings') && init?.method === 'POST');
      expect(call).toBeDefined();
      expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({ model: 'gpt-5.3-codex-spark', reasoning_effort: 'low' });
      expect(JSON.parse(String(call?.[1]?.body))).not.toHaveProperty('settings');
    });
  });
});
