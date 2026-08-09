import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ProductPanel } from './ProductPanels';

const response = (payload: unknown) => Promise.resolve({ ok: true, json: () => Promise.resolve({ payload }) } as Response);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('large data workspace rendering', () => {
  it('windows large artifact lists and diff text instead of mounting every row', async () => {
    const diff = Array.from({ length: 50_000 }, (_, index) => `+A03 diff line ${index}`).join('\n');
    const artifacts = Array.from({ length: 1_000 }, (_, index) => ({
      artifact_id: `artifact-${index}`,
      name: `Artifact ${String(index).padStart(4, '0')}`,
      kind: 'fixture',
      schema: 'a03_fixture',
      content: { index },
    }));
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/tasks/task-a/files')) return response({ task_id: 'task-a', files: [{ name: 'large.diff', path: 'large.diff', source: 'diff', size: diff.length, encoding: 'utf-8', content: diff, truncated: false, diff }], artifacts });
      return response({ projects: [], count: 0 });
    }));

    render(<ProductPanel view="files" activeTaskId="task-a" tasks={[{ task_id: 'task-a', title: 'A03 fixture' }]} language="en" onSelectConversation={() => {}} onOpenResult={() => {}} onRefresh={async () => {}} />);
    expect((await screen.findAllByText('large.diff')).length).toBeGreaterThan(0);
    expect(screen.getByText('Artifact 0000')).toBeVisible();
    expect(screen.queryByText('Artifact 0999')).not.toBeInTheDocument();
    const virtualText = document.querySelector('.virtual-text pre');
    expect(virtualText).toBeInTheDocument();
    expect(virtualText?.textContent).toContain('+A03 diff line 0');
    expect(virtualText?.textContent).not.toContain('+A03 diff line 49999');
    await waitFor(() => expect(document.querySelectorAll('.virtual-file-tree button').length).toBeLessThan(100));
  });

  it('keeps internal task fields collapsed and exposes a human result view', async () => {
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/tasks/task-human')) return response({
        task: {
          task_id: 'task-human',
          current_stage: 'result_delivery',
          status: 'completed',
          metadata: {
            title: 'Review the project',
            user_message: 'Review the project and report the main finding.',
            conversation_id: 'conversation-internal-123',
            workspace_root: 'C:\\private\\workspace',
            assistant_message: 'The review is complete.',
            workspace_write_performed: false,
          },
        },
        summary: { task_id: 'task-human', title: 'Review the project', status: 'completed', project_name: 'common-park', summary: 'Review the project and report the main finding.', result_summary: 'The review is complete.' },
        events: [{ event_type: 'task_completed', message: 'The task completed.' }],
        artifacts: [{ artifact_id: 'artifact-result', kind: 'desktop_conversation_result', schema: 'desktop_conversation_result', content: { conclusion: 'One maintainability risk was found.', findings: ['One maintainability risk was found.'], completed_work: 'Inspected the requested files.', next_step: 'Address the risk in a follow-up task.' } }],
      });
      if (url.includes('/api/tasks/task-human/files')) return response({ task_id: 'task-human', files: [], artifacts: [] });
      return response({ projects: [], count: 0 });
    }));

    render(<ProductPanel view="task" activeTaskId="task-human" tasks={[{ task_id: 'task-human', title: 'Review the project' }]} language="en" onSelectConversation={() => {}} onOpenResult={() => {}} onRefresh={async () => {}} onOpenFiles={() => {}} onOpenApprovals={() => {}} />);
    expect(await screen.findByText('Original goal')).toBeVisible();
    expect(screen.getByText('common-park')).toBeVisible();
    expect(document.querySelector('.task-status')).toHaveTextContent('Completed');
    expect(screen.getByText('conversation-internal-123')).not.toBeVisible();
    const details = screen.getByText('Technical details').closest('details');
    expect(details).not.toHaveAttribute('open');

    const openResult = vi.fn();
    cleanup();
    render(<ProductPanel view="result" activeTaskId="task-human" tasks={[{ task_id: 'task-human', title: 'Review the project' }]} language="en" onSelectConversation={() => {}} onOpenResult={openResult} onRefresh={async () => {}} onOpenFiles={() => {}} onOpenApprovals={() => {}} />);
    expect(await screen.findByText('Final conclusion')).toBeVisible();
    expect(screen.getAllByText('One maintainability risk was found.').some(node => !node.closest('details'))).toBe(true);
    expect(document.querySelector('.technical-details pre')).not.toBeVisible();
  });
});
