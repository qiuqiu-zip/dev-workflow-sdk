import { beforeEach, describe, expect, it, vi } from 'vitest';

const jsonResponse = (payload: unknown) => Promise.resolve({
  ok: true,
  json: () => Promise.resolve({ payload }),
} as Response);

describe('API read caching', () => {
  beforeEach(() => {
    vi.resetModules();
    delete window.__awfRequestTrace;
    vi.stubGlobal('fetch', vi.fn(() => jsonResponse({ projects: [], count: 0 })));
  });

  it('deduplicates concurrent and repeated project reads', async () => {
    const { api } = await import('./api');

    await Promise.all([api.projects(), api.projects(), api.projects()]);
    await api.projects();

    expect(fetch).toHaveBeenCalledTimes(1);
    expect(window.__awfRequestTrace?.entries).toHaveLength(1);
    expect(window.__awfRequestTrace?.entries[0]?.trigger_reason).toBe('projects_list_load');
    expect(window.__awfRequestTrace?.unclassified_api_request_count).toBe(0);
  });

  it('refreshes explicitly and invalidates after project mutations', async () => {
    const { api } = await import('./api');

    await api.projects();
    await api.projects({ refresh: true });
    await api.createProject({ project_id: 'sample', root: 'C:\\sample' });
    await api.projects();

    expect(fetch).toHaveBeenCalledTimes(4);
    expect(fetch).toHaveBeenNthCalledWith(3, '/api/projects', expect.objectContaining({ method: 'POST' }));
  });

  it('sends the selected task mode and project context to the conversation backend', async () => {
    const { api } = await import('./api');
    vi.mocked(fetch).mockReturnValueOnce(jsonResponse({ conversation_id: 'conv-1' }));

    await api.createConversation('Review the workspace', 'conv-1', [], { mode: 'review', project_id: 'common-park' });

    expect(fetch).toHaveBeenCalledWith('/api/conversations', expect.objectContaining({
      method: 'POST',
      body: expect.stringContaining('"task_context":{"mode":"review","project_id":"common-park"}'),
      headers: expect.objectContaining({ 'Content-Type': 'application/json; charset=utf-8' }),
    }));
  });
});
