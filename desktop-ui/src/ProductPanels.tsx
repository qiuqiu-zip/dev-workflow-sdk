import { FormEvent, memo, ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Archive,
  ArrowRight,
  Check,
  ChevronRight,
  CircleAlert,
  FileCode2,
  FolderGit2,
  LoaderCircle,
  Pencil,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  ShieldCheck,
  Sparkles,
  TerminalSquare,
  Trash2,
  X,
} from 'lucide-react';
import { api } from './api';
import type {
  DesktopApproval,
  DesktopLifecycle,
  DesktopSettings,
  LanguageMode,
  ProjectSummary,
  SearchResult,
  TaskFiles,
  TaskContext,
  TaskMode,
  TaskSummary,
  TerminalSession,
  WorkspaceView,
} from './types';

type PanelProps = {
  view: Exclude<WorkspaceView, 'conversations'>;
  visible?: boolean;
  activeTaskId: string;
  tasks: TaskSummary[];
  language: LanguageMode;
  onSelectConversation: (id: string) => void;
  onOpenResult: (result: SearchResult) => void;
  onRefresh: () => Promise<void>;
  onCreateTask?: (context?: TaskContext) => void;
  onOpenApprovals?: () => void;
  onOpenFiles?: () => void;
  onProjectsChanged?: () => void;
};

function splitUnifiedDiff(diff: string) {
  const left: string[] = [];
  const right: string[] = [];
  for (const line of diff.split('\n')) {
    if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {
      left.push(line);
      right.push(line);
    } else if (line.startsWith('-')) {
      left.push(line);
      right.push('');
    } else if (line.startsWith('+')) {
      left.push('');
      right.push(line);
    } else {
      left.push(line);
      right.push(line);
    }
  }
  return { left: left.join('\n'), right: right.join('\n') };
}

const TERMINAL_OUTPUT_LIMIT = 200_000;
const VIRTUAL_ROW_HEIGHT = 44;
const VIRTUAL_OVERSCAN = 8;

function boundedTerminalOutput(value: string) {
  if (value.length <= TERMINAL_OUTPUT_LIMIT) return value;
  return `[output truncated to the latest ${TERMINAL_OUTPUT_LIMIT.toLocaleString()} characters]\n${value.slice(-TERMINAL_OUTPUT_LIMIT)}`;
}

function estimatedPhysicalLineCount(value: string) {
  return Math.max(1, Math.ceil(value.length / 80));
}

function useDeferredPhysicalLineCount(value: string) {
  const [lineCount, setLineCount] = useState(() => estimatedPhysicalLineCount(value));
  useEffect(() => {
    let cancelled = false;
    let cursor = 0;
    let count = 0;
    setLineCount(estimatedPhysicalLineCount(value));
    const step = () => {
      if (cancelled) return;
      const budget = performance.now() + 6;
      while (cursor <= value.length && performance.now() < budget) {
        const newline = value.indexOf('\n', cursor);
        const end = newline === -1 ? value.length : newline;
        const length = end > cursor && value.charCodeAt(end - 1) === 13 ? end - cursor - 1 : end - cursor;
        count += Math.max(1, Math.ceil(length / 240));
        if (newline === -1) {
          cursor = value.length + 1;
          break;
        }
        cursor = newline + 1;
      }
      if (cursor > value.length) {
        setLineCount(Math.max(1, count));
        return;
      }
      requestAnimationFrame(step);
    };
    const frame = requestAnimationFrame(step);
    return () => {
      cancelled = true;
      cancelAnimationFrame(frame);
    };
  }, [value]);
  return lineCount;
}

function physicalLinesInRange(value: string, first: number, last: number) {
  const lines: string[] = [];
  let physicalIndex = 0;
  let cursor = 0;
  while (cursor <= value.length && physicalIndex < last) {
    const newline = value.indexOf('\n', cursor);
    const end = newline === -1 ? value.length : newline;
    const logicalEnd = end > cursor && value.charCodeAt(end - 1) === 13 ? end - 1 : end;
    const length = logicalEnd - cursor;
    const chunks = Math.max(1, Math.ceil(length / 240));
    for (let offset = 0; offset < chunks; offset += 1) {
      if (physicalIndex >= first && physicalIndex < last) lines.push(value.slice(cursor + offset * 240, Math.min(logicalEnd, cursor + (offset + 1) * 240)));
      physicalIndex += 1;
    }
    if (newline === -1) break;
    cursor = newline + 1;
  }
  return lines.length ? lines : [''];
}

function VirtualText({ text, className = '', dataDiffSide }: { text: string; className?: string; dataDiffSide?: 'before' | 'after' }) {
  const lineCount = useDeferredPhysicalLineCount(text);
  const viewportRef = useRef<HTMLDivElement>(null);
  const frameRef = useRef<number | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(320);
  const lineHeight = 16;
  useEffect(() => {
    const node = viewportRef.current;
    if (!node) return;
    const update = () => setViewportHeight(node.clientHeight || 320);
    update();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  useEffect(() => () => {
    if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
  }, []);
  const first = Math.max(0, Math.floor(scrollTop / lineHeight) - VIRTUAL_OVERSCAN * 2);
  const count = Math.ceil(viewportHeight / lineHeight) + VIRTUAL_OVERSCAN * 4;
  const visible = physicalLinesInRange(text, first, first + count);
  return (
    <div
      ref={viewportRef}
      className={`virtual-text ${className}`}
      data-diff-side={dataDiffSide}
      onScroll={event => {
        const nextTop = event.currentTarget.scrollTop;
        if (frameRef.current !== null) return;
        frameRef.current = requestAnimationFrame(() => {
          frameRef.current = null;
          setScrollTop(nextTop);
        });
      }}
    >
      <div className="virtual-text-spacer" style={{ height: lineCount * lineHeight }}>
        <pre style={{ top: first * lineHeight }}>{visible.join('\n')}</pre>
      </div>
    </div>
  );
}

type FileTreeItem = {
  key: string;
  heading?: string;
  kind?: 'file' | 'artifact';
  index?: number;
  artifactId?: string;
  icon: ReactNode;
  label: string;
  meta: string;
  active: boolean;
  onClick: () => void;
};

function FileTreeButton({ item, top }: { item: FileTreeItem; top: number }) {
  const content = <>{item.icon}<span>{item.label}<small>{item.meta}</small></span></>;
  if (item.kind === 'file') {
    return <button data-control-id={`files.file.${item.index}`} className={item.active ? 'active' : ''} style={{ top }} onClick={item.onClick}>{content}</button>;
  }
  return <button data-control-id={`files.artifact.${item.artifactId}`} className={item.active ? 'active' : ''} style={{ top }} onClick={item.onClick}>{content}</button>;
}

function VirtualFileTree({ items }: { items: FileTreeItem[] }) {
  const viewportRef = useRef<HTMLElement>(null);
  const frameRef = useRef<number | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(420);
  useEffect(() => {
    const node = viewportRef.current;
    if (!node) return;
    const update = () => setViewportHeight(node.clientHeight || 420);
    update();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  useEffect(() => () => {
    if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
  }, []);
  const first = Math.max(0, Math.floor(scrollTop / VIRTUAL_ROW_HEIGHT) - VIRTUAL_OVERSCAN);
  const count = Math.ceil(viewportHeight / VIRTUAL_ROW_HEIGHT) + VIRTUAL_OVERSCAN * 2;
  const visible = items.slice(first, first + count);
  return (
    <aside
      ref={viewportRef}
      className="virtual-file-tree"
      onScroll={event => {
        const nextTop = event.currentTarget.scrollTop;
        if (frameRef.current !== null) return;
        frameRef.current = requestAnimationFrame(() => {
          frameRef.current = null;
          setScrollTop(nextTop);
        });
      }}
    >
      <div className="virtual-file-tree-spacer" style={{ height: items.length * VIRTUAL_ROW_HEIGHT }}>
        {visible.map((item, offset) => (
          item.heading ? (
            <strong key={item.key} className="virtual-file-heading" style={{ top: (first + offset) * VIRTUAL_ROW_HEIGHT }}>{item.heading}</strong>
          ) : (
            <FileTreeButton item={item} top={(first + offset) * VIRTUAL_ROW_HEIGHT} key={item.key} />
          )
        ))}
      </div>
    </aside>
  );
}

const copy = {
  zh: {
    dashboard: '任务驾驶舱',
    dashboardIntro: '从这里处理待办、查看进度，并直接开始下一项工作。',
    quickCreate: '创建任务',
    needsAttention: '需要我处理',
    needsAttentionHint: '审批、失败和可恢复任务会出现在这里。',
    inProgress: '正在执行',
    completed: '最近完成',
    noAttention: '当前没有需要处理的事项。',
    noRunning: '当前没有执行中的任务。',
    noCompleted: '还没有已完成的任务。',
    project: '项目',
    stage: '阶段',
    updated: '更新时间',
    openTask: '查看任务',
    recover: '恢复任务',
    retryTask: '重试',
    viewResult: '查看结果',
    completedSuccess: '已完成',
    completedPartial: '部分完成',
    completedFailed: '失败',
    projects: '项目',
    globalSearch: '全局搜索',
    approvals: '审批',
    files: '文件与产物',
    terminal: '终端',
    settings: '设置',
    refresh: '刷新',
    loading: '正在加载',
    noData: '暂无数据',
    addProject: '添加项目',
    projectName: '项目名称',
    projectPath: 'Git 工作区路径',
    create: '创建',
    remove: '移除',
    open: '打开',
    searchPlaceholder: '搜索会话、任务和项目',
    approve: '批准',
    reject: '拒绝',
    allowSameType: '允许当前任务同类型',
    pending: '等待审批',
    selectTask: '选择任务',
    noTask: '先从会话或任务面板选择一个任务。',
    artifacts: '产物',
    filesLabel: '文件',
    newTerminal: '新建终端',
    selectProject: '选择项目',
    commandPlaceholder: '输入命令，提交后需要明确审批',
    run: '提交审批',
    commandHistory: '命令记录',
    save: '保存设置',
    saved: '已保存',
    model: '模型',
    reasoning: '推理等级',
    approvalPolicy: '审批策略',
    workspaceWrite: '工作区写入',
    notifications: '通知',
    startup: '开机启动',
    autoUpdate: '自动更新',
    taskMode: '任务模式',
    modeReadonly: '只读分析',
    modeModify: '修改工作区',
    modeReview: '审查变更',
    taskProject: '项目范围',
    unboundProject: '不绑定项目',
  },
  en: {
    dashboard: 'Task cockpit',
    dashboardIntro: 'Handle pending work, follow progress, and start the next task from one place.',
    quickCreate: 'Create task',
    needsAttention: 'Needs my attention',
    needsAttentionHint: 'Approvals, failures, and recoverable work appear here.',
    inProgress: 'In progress',
    completed: 'Recently completed',
    noAttention: 'Nothing needs your attention right now.',
    noRunning: 'No tasks are running right now.',
    noCompleted: 'No completed tasks yet.',
    project: 'Project',
    stage: 'Stage',
    updated: 'Updated',
    openTask: 'Open task',
    recover: 'Resume task',
    retryTask: 'Retry',
    viewResult: 'View result',
    completedSuccess: 'Completed',
    completedPartial: 'Partially complete',
    completedFailed: 'Failed',
    projects: 'Projects',
    globalSearch: 'Global search',
    approvals: 'Approvals',
    files: 'Files & artifacts',
    terminal: 'Terminal',
    settings: 'Settings',
    refresh: 'Refresh',
    loading: 'Loading',
    noData: 'No data',
    addProject: 'Add project',
    projectName: 'Project name',
    projectPath: 'Git workspace path',
    create: 'Create',
    remove: 'Remove',
    open: 'Open',
    searchPlaceholder: 'Search conversations, tasks, and projects',
    approve: 'Approve',
    reject: 'Reject',
    allowSameType: 'Allow current task type',
    pending: 'Waiting for approval',
    selectTask: 'Select task',
    noTask: 'Select a task from a conversation or the task panel first.',
    artifacts: 'Artifacts',
    filesLabel: 'Files',
    newTerminal: 'New terminal',
    selectProject: 'Select project',
    commandPlaceholder: 'Enter a command; explicit approval is required',
    run: 'Request approval',
    commandHistory: 'Command history',
    save: 'Save settings',
    saved: 'Saved',
    model: 'Model',
    reasoning: 'Reasoning effort',
    approvalPolicy: 'Approval policy',
    workspaceWrite: 'Workspace write',
    notifications: 'Notifications',
    startup: 'Start on login',
    autoUpdate: 'Automatic updates',
    taskMode: 'Task mode',
    modeReadonly: 'Read-only',
    modeModify: 'Modify workspace',
    modeReview: 'Review changes',
    taskProject: 'Project scope',
    unboundProject: 'Unbound project',
  },
};

function formatUpdated(value: string | undefined, language: LanguageMode) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function taskProject(task: TaskSummary, projects: ProjectSummary[]) {
  const projectId = String((task as TaskSummary & { project_id?: string }).project_id || '');
  return task.project_name || projects.find(project => project.project_id === projectId)?.name || projectId;
}

function taskStatusText(task: TaskSummary, language: LanguageMode) {
  const labels = copy[language];
  const status = String(task.status || task.queue_status || '').toLowerCase();
  if (status === 'needs_human' || task.approval_state === 'pending') return labels.approve;
  if (status === 'failed') return labels.completedFailed;
  if (status === 'completed' || status === 'success') return labels.completedSuccess;
  if (status === 'partial') return labels.completedPartial;
  const readable: Record<string, string> = language === 'zh'
    ? { queued: '排队中', pending: '等待开始', running: '执行中', paused: '已暂停', stopped: '已停止', cancelled: '已取消', needs_human: '等待你的处理' }
    : { queued: 'Queued', pending: 'Waiting to start', running: 'Running', paused: 'Paused', stopped: 'Stopped', cancelled: 'Cancelled', needs_human: 'Needs your attention' };
  return readable[status] || status.replaceAll('_', ' ') || labels.inProgress;
}

function readableStatus(status: string, language: LanguageMode) {
  return taskStatusText({ task_id: '', status }, language);
}

function readableStage(stage: string, language: LanguageMode) {
  const labels: Record<string, string> = language === 'zh'
    ? { desktop_conversation_agent: '正在分析项目', desktop_workspace_approval: '等待工作区审批', workspace_write: '正在应用工作区变更', local_validation: '正在执行测试', result_delivery: '正在整理结果', done: '已完成' }
    : { desktop_conversation_agent: 'Analyzing the project', desktop_workspace_approval: 'Waiting for workspace approval', workspace_write: 'Applying workspace changes', local_validation: 'Running validation', result_delivery: 'Preparing the result', done: 'Complete' };
  return labels[stage] || (stage ? (language === 'zh' ? '处理中' : 'In progress') : (language === 'zh' ? '准备开始' : 'Ready to start'));
}

function readableMode(mode: string, language: LanguageMode) {
  const labels: Record<string, string> = language === 'zh'
    ? { readonly: '只读分析', modify: '修改工作区', review: '审查变更' }
    : { readonly: 'Read-only analysis', modify: 'Modify workspace', review: 'Review changes' };
  return labels[mode] || (language === 'zh' ? '受控执行' : 'Controlled execution');
}

function displayValue(value: unknown, fallback: string) {
  if (Array.isArray(value)) return value.map(item => typeof item === 'string' ? item : JSON.stringify(item)).filter(Boolean).join('\n');
  if (value && typeof value === 'object') return JSON.stringify(value, null, 2);
  return String(value || fallback);
}

function resultContent(detail: Record<string, unknown> | null) {
  const artifacts = Array.isArray(detail?.artifacts) ? detail.artifacts as Array<Record<string, unknown>> : [];
  const artifact = artifacts.find(item => item.schema === 'desktop_conversation_result' || item.kind === 'desktop_conversation_result');
  return (artifact?.content && typeof artifact.content === 'object' ? artifact.content : {}) as Record<string, unknown>;
}

function DashboardPanel({ language, visible = true, tasks, onRefresh, onCreateTask, onOpenResult, onOpenApprovals }: Pick<PanelProps, 'language' | 'tasks' | 'onRefresh' | 'onCreateTask' | 'onOpenResult' | 'onOpenApprovals' | 'visible'> & { onOpenResult: (result: SearchResult) => void }) {
  const t = copy[language];
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [approvals, setApprovals] = useState<DesktopApproval[]>([]);
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');
  const [taskMode, setTaskMode] = useState<TaskMode>('readonly');
  const [projectId, setProjectId] = useState('');
  const load = useCallback(async () => {
    try {
      const [projectResult, approvalResult] = await Promise.all([api.projects(), api.approvals()]);
      setProjects(projectResult.projects || []);
      setApprovals(approvalResult.approvals || []);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => { if (visible) void onRefresh(); }, [onRefresh, visible]);
  const pendingApprovals = approvals.filter(item => !item.decision && String(item.state).toLowerCase() !== 'resolved');
  const needsAttention = tasks.filter(task => ['needs_human', 'failed', 'paused', 'stopped'].includes(String(task.status || '').toLowerCase()) || task.repair_required);
  const running = tasks.filter(task => ['queued', 'pending', 'running'].includes(String(task.status || task.queue_status || '').toLowerCase()));
  const completed = tasks.filter(task => ['completed', 'success', 'partial', 'failed'].includes(String(task.status || '').toLowerCase())).slice(0, 6);
  const refresh = async () => { await Promise.all([load(), onRefresh()]); };
  const action = async (task: TaskSummary, operation: 'resume' | 'retry' | 'approve') => {
    setBusyId(task.task_id);
    try { await api.taskAction(task.task_id, operation); await refresh(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusyId(''); }
  };
  const resolveDashboardApproval = async (approval: DesktopApproval) => {
    setBusyId(approval.approval_id);
    try { await api.resolveApproval(approval.approval_id, 'allow_same_type'); await refresh(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusyId(''); }
  };
  return <>
    <PanelHeader icon={<Sparkles />} title={t.dashboard} onRefresh={() => void refresh()} language={language} controlId="dashboard" />
    <div className="workspace-scroll dashboard-scroll">
      <PanelError message={error} clear={() => setError('')} />
      <section className="dashboard-hero">
        <div><span className="eyebrow">Agent Workflow</span><h2>{t.dashboard}</h2><p>{t.dashboardIntro}</p></div>
        <div className="dashboard-create-controls">
          <label><span>{t.taskMode}</span><select data-control-id="dashboard.task-mode" value={taskMode} onChange={event => setTaskMode(event.target.value as TaskMode)}><option value="readonly">{t.modeReadonly}</option><option value="modify">{t.modeModify}</option><option value="review">{t.modeReview}</option></select></label>
          <label><span>{t.taskProject}</span><select data-control-id="dashboard.task-project" value={projectId} onChange={event => setProjectId(event.target.value)}><option value="">{t.unboundProject}</option>{projects.map(project => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}</select></label>
          <button className="primary-command" data-control-id="dashboard.create-task" onClick={() => onCreateTask?.({ mode: taskMode, project_id: projectId || undefined })}><Plus />{t.quickCreate}</button>
        </div>
      </section>
      <section className="dashboard-section">
        <div className="dashboard-section-heading"><div><h2>{t.needsAttention}</h2><p>{t.needsAttentionHint}</p></div><strong>{needsAttention.length + pendingApprovals.length}</strong></div>
        {pendingApprovals.map(approval => <article className="dashboard-item attention" key={`approval-${approval.approval_id}`}>
          <div className="dashboard-item-icon"><ShieldCheck /></div><div className="dashboard-item-body"><strong>{approval.project_name || approval.project_id || t.approve}</strong><p>{approval.reason || (language === 'zh' ? '有一项操作等待你的确认。' : 'An operation is waiting for your confirmation.')}</p><small>{approval.risk || ''} {formatUpdated(approval.created_at, language)}</small></div>
          <div className="dashboard-item-actions"><button className="compact-command" data-control-id={`dashboard.approval.${approval.approval_id}.allow-same-type`} disabled={busyId === approval.approval_id} onClick={() => void resolveDashboardApproval(approval)}><Check />{t.allowSameType}</button><button className="icon-button" data-control-id={`dashboard.approval.${approval.approval_id}`} onClick={() => onOpenApprovals?.()} title={t.approve}><ArrowRight /></button></div>
        </article>)}
        {needsAttention.map(task => <article className="dashboard-item attention" key={task.task_id}>
          <div className="dashboard-item-icon"><CircleAlert /></div><div className="dashboard-item-body"><strong>{task.title || task.task_id}</strong><p>{taskProject(task, projects) || t.project} · {readableStage(String(task.current_stage || ''), language)}</p><small>{taskStatusText(task, language)} · {formatUpdated(task.updated_at, language)}</small></div>
          <div className="dashboard-item-actions">{['paused', 'stopped'].includes(String(task.status || '').toLowerCase()) && <button className="compact-command" data-control-id={`dashboard.task.${task.task_id}.resume`} disabled={busyId === task.task_id} onClick={() => void action(task, 'resume')}><Play />{t.recover}</button>}{String(task.status || '').toLowerCase() === 'failed' && <button className="compact-command" data-control-id={`dashboard.task.${task.task_id}.retry`} disabled={busyId === task.task_id} onClick={() => void action(task, 'retry')}><RefreshCw />{t.retryTask}</button>}<button className="icon-button" onClick={() => onOpenResult({ kind: 'task', id: task.task_id, task_id: task.task_id, title: task.title || task.task_id })} title={t.openTask}><ArrowRight /></button></div>
        </article>)}
        {!needsAttention.length && !pendingApprovals.length && <p className="dashboard-empty">{t.noAttention}</p>}
      </section>
      <section className="dashboard-grid">
        <div className="dashboard-section"><div className="dashboard-section-heading"><div><h2>{t.inProgress}</h2></div><strong>{running.length}</strong></div>{running.slice(0, 6).map(task => <article className="dashboard-item" key={task.task_id}><div className="dashboard-item-icon running-icon"><LoaderCircle className="spin" /></div><div className="dashboard-item-body"><strong>{task.title || task.task_id}</strong><p>{readableStage(String(task.current_stage || ''), language)}</p><small>{taskProject(task, projects) || t.project} · {formatUpdated(task.updated_at, language)}</small></div><button className="icon-button" onClick={() => onOpenResult({ kind: 'task', id: task.task_id, task_id: task.task_id, title: task.title || task.task_id })} title={t.openTask}><ArrowRight /></button></article>)}{!running.length && <p className="dashboard-empty">{t.noRunning}</p>}</div>
        <div className="dashboard-section"><div className="dashboard-section-heading"><div><h2>{t.completed}</h2></div><strong>{completed.length}</strong></div>{completed.map(task => <article className="dashboard-item" key={task.task_id}><div className="dashboard-item-icon"><Check /></div><div className="dashboard-item-body"><strong>{task.title || task.task_id}</strong><p>{taskStatusText(task, language)} · {task.artifact_count || 0} {language === 'zh' ? '个制品' : 'artifacts'}</p><small>{taskProject(task, projects) || t.project} · {formatUpdated(task.updated_at, language)}</small></div><button className="icon-button" onClick={() => onOpenResult({ kind: 'task', id: task.task_id, task_id: task.task_id, title: task.title || task.task_id, result_view: true })} title={t.viewResult}><ArrowRight /></button></article>)}{!completed.length && <p className="dashboard-empty">{t.noCompleted}</p>}</div>
      </section>
    </div>
  </>;
}

function PanelHeader({
  icon,
  title,
  onRefresh,
  language,
  controlId,
}: {
  icon: ReactNode;
  title: string;
  onRefresh: () => void;
  language: LanguageMode;
  controlId: string;
}) {
  return (
    <header className="workspace-header">
      <div>{icon}<h1>{title}</h1></div>
      <button className="icon-button" data-control-id={`${controlId}.refresh`} onClick={onRefresh} title={copy[language].refresh}>
        <RefreshCw />
      </button>
    </header>
  );
}

function PanelError({ message, clear }: { message: string; clear: () => void }) {
  if (!message) return null;
  return (
    <div className="error-banner inline-error">
      <CircleAlert size={18} />
      <span>{message}</span>
      <button className="icon-button" data-control-id="workspace.error.dismiss" onClick={clear} title="Dismiss"><X /></button>
    </div>
  );
}

function ProjectsPanel({ language, onProjectsChanged }: Pick<PanelProps, 'language' | 'onProjectsChanged'>) {
  const t = copy[language];
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [name, setName] = useState('');
  const [root, setRoot] = useState('');
  const [createQaWorktree, setCreateQaWorktree] = useState(true);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const load = useCallback(async (refresh = false) => {
    setLoading(true);
    try {
      const result = await api.projects({ refresh });
      setProjects(result.projects || []);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    try {
      await api.createProject({
        name,
        project_id: name,
        root,
        create_qa_worktree: createQaWorktree,
      });
      setName('');
      setRoot('');
      await load(true);
      onProjectsChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  const remove = async (project: ProjectSummary) => {
    if (!window.confirm(`${t.remove}: ${project.name || project.project_id}?`)) return;
    try {
      await api.removeProject(project.project_id);
      await load(true);
      onProjectsChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  const edit = async (project: ProjectSummary) => {
    const nextName = window.prompt(t.projectName, project.name || project.project_id);
    if (!nextName?.trim()) return;
    const nextRoot = window.prompt(
      t.projectPath,
      project.workspaces[0]?.root || '',
    );
    if (!nextRoot?.trim()) return;
    try {
      await api.updateProject(project.project_id, {
        name: nextName.trim(),
        root: nextRoot.trim(),
      });
      await load(true);
      onProjectsChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  return (
    <>
      <PanelHeader icon={<FolderGit2 />} title={t.projects} onRefresh={() => void load(true)} language={language} controlId="projects" />
      <div className="workspace-scroll">
        <PanelError message={error} clear={() => setError('')} />
        <form className="inline-form project-form" onSubmit={submit}>
          <label><span>{t.projectName}</span><input data-control-id="projects.create.name" value={name} onChange={event => setName(event.target.value)} required /></label>
          <label className="wide"><span>{t.projectPath}</span><input data-control-id="projects.create.root" value={root} onChange={event => setRoot(event.target.value)} required /></label>
          <label className="checkbox-field">
            <input
              data-control-id="projects.create.qa-worktree"
              type="checkbox"
              checked={createQaWorktree}
              onChange={event => setCreateQaWorktree(event.target.checked)}
            />
            <span>{language === 'zh' ? '创建隔离 QA Worktree' : 'Create isolated QA worktree'}</span>
          </label>
          <button className="primary-command" data-control-id="projects.create.submit" type="submit" disabled={!name.trim() || !root.trim()}><Plus />{t.create}</button>
        </form>
        {loading ? <div className="panel-loading"><LoaderCircle className="spin" />{t.loading}</div> : (
          <div className="data-table project-table">
            <div className="table-row table-head"><span>{t.projectName}</span><span>{t.projectPath}</span><span>Git</span><span /></div>
            {projects.map(project => {
              const workspace = project.workspaces[0];
              return (
                <div className="table-row" key={project.project_id}>
                  <span><strong>{project.name || project.project_id}</strong><small>{project.project_id}</small></span>
                  <span className="path-cell">{workspace?.root || '-'}</span>
                  <span><b className={`state-badge ${workspace?.dirty ? 'warning' : 'success'}`}>{workspace?.branch || 'unknown'}</b><small>{workspace?.changed_file_count || 0} changed</small></span>
                  <span className="row-actions">
                    <button className="icon-button" data-control-id={`projects.${project.project_id}.edit`} onClick={() => void edit(project)} title={t.open}><Pencil /></button>
                    <button className="icon-button danger" data-control-id={`projects.${project.project_id}.remove`} onClick={() => void remove(project)} title={t.remove}><Trash2 /></button>
                  </span>
                </div>
              );
            })}
            {!projects.length && <p className="panel-empty">{t.noData}</p>}
          </div>
        )}
      </div>
    </>
  );
}

function SearchPanel({
  language,
  onOpenResult,
}: Pick<PanelProps, 'language' | 'onOpenResult'>) {
  const t = copy[language];
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<SearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const search = useCallback(async () => {
    if (query.trim().length < 2) {
      setResults([]);
      return;
    }
    setLoading(true);
    try {
      const result = await api.search(query);
      setResults(result.results || []);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setLoading(false);
    }
  }, [query]);
  useEffect(() => {
    const timer = window.setTimeout(() => void search(), 250);
    return () => window.clearTimeout(timer);
  }, [search]);
  return (
    <>
      <PanelHeader icon={<Search />} title={t.globalSearch} onRefresh={() => void search()} language={language} controlId="search" />
      <div className="workspace-scroll">
        <PanelError message={error} clear={() => setError('')} />
        <label className="workspace-search"><Search /><input data-control-id="search.query" autoFocus value={query} onChange={event => setQuery(event.target.value)} placeholder={t.searchPlaceholder} /></label>
        {loading && <div className="panel-loading"><LoaderCircle className="spin" />{t.loading}</div>}
        <div className="search-results">
          {results.map(result => (
            <button data-control-id={`search.result.${result.kind}.${result.id}`} key={`${result.kind}-${result.id}`} onClick={() => onOpenResult(result)}>
              {result.kind === 'project' ? <FolderGit2 /> : result.kind === 'task' ? <ShieldCheck /> : ['artifact', 'file'].includes(result.kind) ? <FileCode2 /> : <Search />}
              <span><strong>{result.title}</strong><small>{result.kind} · {result.subtitle}</small></span>
              <ChevronRight />
            </button>
          ))}
          {!loading && query.length >= 2 && !results.length && <p className="panel-empty">{t.noData}</p>}
        </div>
      </div>
    </>
  );
}

function ApprovalsPanel({ language }: Pick<PanelProps, 'language'>) {
  const t = copy[language];
  const [approvals, setApprovals] = useState<DesktopApproval[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const load = useCallback(async () => {
    try {
      const result = await api.approvals();
      setApprovals(result.approvals || []);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const resolve = async (approval: DesktopApproval, decision: 'approve' | 'reject' | 'allow_same_type') => {
    setBusy(approval.approval_id);
    try {
      await api.resolveApproval(approval.approval_id, decision);
      await load();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy('');
    }
  };
  return (
    <>
      <PanelHeader icon={<ShieldCheck />} title={t.approvals} onRefresh={() => void load()} language={language} controlId="approvals" />
      <div className="workspace-scroll">
        <PanelError message={error} clear={() => setError('')} />
        <div className="approval-list">
          {approvals.slice().reverse().map(approval => (
            <section key={approval.approval_id} className="approval-row">
              <div><ShieldCheck /><span><strong>{approval.project_name || approval.project_id || (language === 'zh' ? '工作区操作' : 'Workspace operation')}</strong><small>{approval.task_id ? `${language === 'zh' ? '任务' : 'Task'} ${approval.task_id}` : (language === 'zh' ? '等待你的确认' : 'Waiting for your confirmation')}</small></span></div>
              <p>{approval.reason || (approval.workspace_write ? (language === 'zh' ? '将把已批准的变更写入隔离工作区。' : 'Approved changes will be written to the isolated workspace.') : (language === 'zh' ? '将按请求执行一次本地操作。' : 'A local operation will run as requested.'))}</p>
              <dl className="approval-explanation"><div><dt>{language === 'zh' ? '影响范围' : 'Affected scope'}</dt><dd>{approval.affected_paths?.length ? approval.affected_paths.join(', ') : approval.cwd || (language === 'zh' ? '当前项目工作区' : 'Selected project workspace')}</dd></div><div><dt>{language === 'zh' ? '拒绝后' : 'If rejected'}</dt><dd>{language === 'zh' ? '操作不会执行，任务会保留为未完成。' : 'The operation will not run and the task will remain incomplete.'}</dd></div></dl>
              <details className="technical-details approval-technical"><summary>{language === 'zh' ? '技术详情' : 'Technical details'}</summary><pre>{JSON.stringify({ kind: approval.kind, command: approval.command, approval_id: approval.approval_id, cwd: approval.cwd }, null, 2)}</pre></details>
              <div className="approval-footer">
                <b className={`state-badge ${approval.state === 'approved' ? 'success' : approval.state === 'rejected' ? 'danger' : 'warning'}`}>{approval.state === 'approved' ? (language === 'zh' ? '已批准' : 'Approved') : approval.state === 'rejected' ? (language === 'zh' ? '已拒绝' : 'Rejected') : t.pending}</b>
                {approval.state === 'pending' && <span className="row-actions">
                  <button className="secondary-command" data-control-id={`approvals.${approval.approval_id}.reject`} disabled={busy === approval.approval_id} onClick={() => void resolve(approval, 'reject')}><X />{t.reject}</button>
                  <button className="primary-command" data-control-id={`approvals.${approval.approval_id}.approve`} disabled={busy === approval.approval_id} onClick={() => void resolve(approval, 'approve')}><Check />{t.approve}</button><button className="secondary-command" data-control-id={`approvals.${approval.approval_id}.allow-same-type`} disabled={busy === approval.approval_id} onClick={() => void resolve(approval, 'allow_same_type')}><Check />{t.allowSameType}</button>
                </span>}
              </div>
            </section>
          ))}
          {!approvals.length && <p className="panel-empty">{t.noData}</p>}
        </div>
      </div>
    </>
  );
}

function FilesPanel({
  language,
  activeTaskId,
  tasks,
  visible = true,
}: Pick<PanelProps, 'language' | 'activeTaskId' | 'tasks' | 'visible'>) {
  const t = copy[language];
  const [taskId, setTaskId] = useState(activeTaskId);
  const [data, setData] = useState<TaskFiles | null>(null);
  const [selected, setSelected] = useState('');
  const [previewMode, setPreviewMode] = useState<'content' | 'diff'>('content');
  const [diffLayout, setDiffLayout] = useState<'unified' | 'split'>('unified');
  const [error, setError] = useState('');
  const [loadingPreview, setLoadingPreview] = useState(false);
  useEffect(() => { if (activeTaskId) setTaskId(activeTaskId); }, [activeTaskId]);
  const load = useCallback(async () => {
    if (!taskId) return;
    try {
      const result = await api.taskFiles(taskId);
      setData(result);
      setSelected(current => current || result.files[0]?.path || result.artifacts[0]?.artifact_id || '');
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, [taskId]);
  useEffect(() => { void load(); }, [load]);
  const selectedFile = data?.files.find(file => file.path === selected);
  const selectedArtifact = data?.artifacts.find(artifact => artifact.artifact_id === selected);
  const selectedDiff = selectedFile?.diff || (selectedFile?.source === 'diff' ? selectedFile.content : '');
  const splitDiff = useMemo(() => diffLayout === 'split' && selectedDiff ? splitUnifiedDiff(selectedDiff) : null, [diffLayout, selectedDiff]);
  const previewText = useMemo(() => selectedFile
    ? (previewMode === 'diff' && selectedDiff ? selectedDiff : selectedFile.content)
    : (selectedArtifact ? JSON.stringify(selectedArtifact.content, null, 2) : ''),
  [previewMode, selectedArtifact, selectedDiff, selectedFile]);
  useEffect(() => {
    if (!taskId || !selected || (!selectedFile && !selectedArtifact)) return;
    const fileNeedsLoad = Boolean(selectedFile && selectedFile.content_loaded === false);
    const artifactNeedsLoad = Boolean(selectedArtifact && selectedArtifact.content_loaded === false);
    if (!fileNeedsLoad && !artifactNeedsLoad) {
      setLoadingPreview(false);
      return;
    }
    let cancelled = false;
    setLoadingPreview(true);
    const loadPreview = async () => {
      if (selectedFile) {
        const chunks: string[] = [];
        let offset = 0;
        let file = selectedFile;
        while (!file.content_complete) {
          const result = await api.taskFileContent(taskId, selectedFile.path, offset);
          if (cancelled) return;
          file = result.file;
          chunks.push(result.file.content);
          offset += result.file.content.length;
          if (!result.file.content.length) break;
        }
        const merged = { ...file, content: chunks.join(''), content_offset: 0, content_complete: true };
        setData(current => current ? { ...current, files: current.files.map(item => item.path === merged.path ? { ...item, ...merged } : item) } : current);
        return;
      }
      const result = await api.taskArtifactContent(taskId, selectedArtifact!.artifact_id);
      if (cancelled) return;
      setData(current => current ? { ...current, artifacts: current.artifacts.map(item => item.artifact_id === result.artifact.artifact_id ? { ...item, ...result.artifact } : item) } : current);
    };
    void loadPreview().catch(reason => {
      if (!cancelled) setError(reason instanceof Error ? reason.message : String(reason));
    }).finally(() => {
      if (!cancelled) setLoadingPreview(false);
    });
    return () => { cancelled = true; };
  }, [selected, selectedArtifact, selectedArtifact?.artifact_id, selectedArtifact?.content_loaded, selectedFile, selectedFile?.content_loaded, selectedFile?.path, taskId]);
  const treeItems = useMemo<FileTreeItem[]>(() => [
    ...(data?.files.length ? [{ key: 'files-heading', heading: t.filesLabel, icon: <FileCode2 />, label: '', meta: '', active: false, onClick: () => {} }] : []),
    ...(data?.files || []).map((file, index) => ({
      key: file.path,
      kind: 'file' as const,
      index,
      icon: <FileCode2 />,
      label: file.name,
      meta: `${file.git_status || file.source} · ${file.size} B`,
      active: selected === file.path,
      onClick: () => { setSelected(file.path); setPreviewMode(file.diff || file.source === 'diff' ? 'diff' : 'content'); },
    })),
    ...(data?.artifacts.length ? [{ key: 'artifacts-heading', heading: t.artifacts, icon: <Archive />, label: '', meta: '', active: false, onClick: () => {} }] : []),
    ...(data?.artifacts || []).map(artifact => ({
      key: artifact.artifact_id,
      kind: 'artifact' as const,
      artifactId: artifact.artifact_id,
      icon: <Archive />,
      label: artifact.name,
      meta: artifact.schema || artifact.kind,
      active: selected === artifact.artifact_id,
      onClick: () => { setSelected(artifact.artifact_id); setPreviewMode('content'); },
    })),
  ], [data?.artifacts, data?.files, selected, t.artifacts, t.filesLabel]);
  if (!visible) return null;
  return (
    <>
      <PanelHeader icon={<FileCode2 />} title={t.files} onRefresh={() => void load()} language={language} controlId="files" />
      <div className="workspace-scroll files-workspace">
        <PanelError message={error} clear={() => setError('')} />
        <label className="select-field"><span>{t.selectTask}</span><select data-control-id="files.task.select" value={taskId} onChange={event => setTaskId(event.target.value)}><option value="">-</option>{tasks.map(task => <option value={task.task_id} key={task.task_id}>{task.title || task.task_id}</option>)}</select></label>
        {!taskId ? <p className="panel-empty">{t.noTask}</p> : (
          <div className="file-browser">
            <VirtualFileTree items={treeItems} />
            <section className="file-preview">
              <header>
                <strong>{selectedFile?.name || selectedArtifact?.name || t.noData}</strong>
                {!!selectedDiff && <div className="preview-switch">
                  <button data-control-id="files.preview.diff" className={previewMode === 'diff' ? 'active' : ''} onClick={() => setPreviewMode('diff')}>Diff</button>
                  <button data-control-id="files.preview.unified" className={previewMode === 'diff' && diffLayout === 'unified' ? 'active' : ''} onClick={() => { setPreviewMode('diff'); setDiffLayout('unified'); }}>Unified</button>
                  <button data-control-id="files.preview.split" className={previewMode === 'diff' && diffLayout === 'split' ? 'active' : ''} onClick={() => { setPreviewMode('diff'); setDiffLayout('split'); }}>Split</button>
                  <button data-control-id="files.preview.content" className={previewMode === 'content' ? 'active' : ''} onClick={() => setPreviewMode('content')}>{t.filesLabel}</button>
                </div>}
              </header>
              {selectedFile && previewMode === 'diff' && splitDiff && diffLayout === 'split' ? (
                <div className="split-diff">
                  <VirtualText text={splitDiff.left} className="diff-side" dataDiffSide="before" />
                  <VirtualText text={splitDiff.right} className="diff-side" dataDiffSide="after" />
                </div>
              ) : (
                <VirtualText text={loadingPreview ? t.loading : previewText || t.noData} className="file-content" />
              )}
            </section>
          </div>
        )}
      </div>
    </>
  );
}

function TerminalPanel({ language, visible = true }: Pick<PanelProps, 'language' | 'visible'>) {
  const t = copy[language];
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [sessions, setSessions] = useState<TerminalSession[]>([]);
  const [activeId, setActiveId] = useState('');
  const [projectId, setProjectId] = useState('');
  const [command, setCommand] = useState('');
  const [error, setError] = useState('');
  const refreshInFlightRef = useRef(false);
  const active = sessions.find(session => session.terminal_id === activeId);
  const load = useCallback(async (refreshProjects = false) => {
    try {
      const [projectResult, terminalResult] = await Promise.all([api.projects({ refresh: refreshProjects }), api.terminals()]);
      setProjects(projectResult.projects || []);
      setSessions(terminalResult.sessions || []);
      setProjectId(current => current || projectResult.projects?.[0]?.project_id || '');
      setActiveId(current => current || terminalResult.sessions?.[0]?.terminal_id || '');
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, []);
  useEffect(() => { void load(true); }, [load]);
  const refreshSessions = useCallback(async () => {
    if (refreshInFlightRef.current) return;
    refreshInFlightRef.current = true;
    try {
      const result = await api.terminals();
      setSessions(result.sessions || []);
      setActiveId(current => current || result.sessions?.[0]?.terminal_id || '');
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      refreshInFlightRef.current = false;
    }
  }, []);
  useEffect(() => {
    if (!visible) return;
    const timer = window.setInterval(() => { void refreshSessions(); }, 1_000);
    return () => window.clearInterval(timer);
  }, [refreshSessions, visible]);
  const create = async () => {
    if (!projectId) return;
    try {
      const result = await api.createTerminal(projectId);
      await load();
      setActiveId(result.session.terminal_id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!activeId || !command.trim()) return;
    try {
      await api.terminalCommand(activeId, command, true);
      setCommand('');
      await load();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  if (!visible) return null;
  return (
    <>
      <PanelHeader icon={<TerminalSquare />} title={t.terminal} onRefresh={() => void load(true)} language={language} controlId="terminal" />
      <div className="workspace-scroll terminal-workspace">
        <PanelError message={error} clear={() => setError('')} />
        <div className="terminal-toolbar">
          <select data-control-id="terminal.project.select" value={projectId} onChange={event => setProjectId(event.target.value)} aria-label={t.selectProject}><option value="">-</option>{projects.map(project => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}</select>
          <button className="secondary-command" data-control-id="terminal.create" onClick={() => void create()} disabled={!projectId}><Plus />{t.newTerminal}</button>
          <select data-control-id="terminal.session.select" value={activeId} onChange={event => setActiveId(event.target.value)}><option value="">-</option>{sessions.map(session => <option key={session.terminal_id} value={session.terminal_id}>{session.project_id} · {session.terminal_id.slice(-6)}</option>)}</select>
        </div>
        <div className="terminal-screen">
          <header>{active?.cwd || t.noData}</header>
          <div className="terminal-output">
            {active?.commands.map(item => <section key={item.command_id}><div><span>&gt;</span> {item.command}<b>{item.status}</b></div>{item.stdout && <VirtualText text={boundedTerminalOutput(item.stdout)} className="terminal-text" />}{item.stderr && <VirtualText text={boundedTerminalOutput(item.stderr)} className="terminal-text stderr" />}</section>)}
            {!active?.commands.length && <p>{t.commandHistory}</p>}
          </div>
          <form onSubmit={submit}><span>&gt;</span><input data-control-id="terminal.command.input" value={command} onChange={event => setCommand(event.target.value)} placeholder={t.commandPlaceholder} disabled={!active} /><button data-control-id="terminal.command.submit" type="submit" disabled={!active || !command.trim()} title={t.run}><Play /></button></form>
        </div>
      </div>
    </>
  );
}

function SettingsPanel({ language }: Pick<PanelProps, 'language'>) {
  const t = copy[language];
  const [settings, setSettings] = useState<DesktopSettings | null>(null);
  const [lifecycle, setLifecycle] = useState<DesktopLifecycle | null>(null);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    try {
      const [result, lifecycleResult] = await Promise.all([
        api.settings(),
        api.lifecycle(),
      ]);
      setSettings(result.settings);
      setLifecycle(lifecycleResult);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const update = <K extends keyof DesktopSettings>(key: K, value: DesktopSettings[K]) => setSettings(current => current ? { ...current, [key]: value } : current);
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!settings) return;
    try {
      const result = await api.updateSettings(settings);
      setSettings(result.settings);
      setSaved(true);
      window.setTimeout(() => setSaved(false), 1500);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  return (
    <>
      <PanelHeader icon={<Settings2 />} title={t.settings} onRefresh={() => void load()} language={language} controlId="settings" />
      <div className="workspace-scroll">
        <PanelError message={error} clear={() => setError('')} />
        {!settings ? <div className="panel-loading"><LoaderCircle className="spin" />{t.loading}</div> : (
          <form className="settings-form" onSubmit={save}>
            {lifecycle && <div className="lifecycle-summary">
              <strong>Agent Workflow {lifecycle.app_version}</strong>
              <span>{lifecycle.runtime} · {lifecycle.run_root}</span>
            </div>}
            <label><span>{t.model}</span><input data-control-id="settings.model" value={settings.model} onChange={event => update('model', event.target.value)} /></label>
            <label><span>{t.reasoning}</span><select data-control-id="settings.reasoning" value={settings.reasoning_effort} onChange={event => update('reasoning_effort', event.target.value)}><option>low</option><option>medium</option><option>high</option><option>xhigh</option></select></label>
            <button className="primary-command" data-control-id="settings.save" type="submit"><Check />{saved ? t.saved : t.save}</button>
          </form>
        )}
      </div>
    </>
  );
}

function TaskWorkspacePanel({ language, activeTaskId, tasks, onRefresh, onOpenFiles, onOpenApprovals, onOpenResult }: Pick<PanelProps, 'language' | 'activeTaskId' | 'tasks' | 'onRefresh' | 'onOpenFiles' | 'onOpenApprovals' | 'onOpenResult'>) {
  const zh = language === 'zh';
  const [taskId, setTaskId] = useState(activeTaskId);
  const [detail, setDetail] = useState<Record<string, unknown> | null>(null);
  const [files, setFiles] = useState<TaskFiles | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (activeTaskId) setTaskId(activeTaskId); }, [activeTaskId]);
  const load = useCallback(async () => {
    if (!taskId) return;
    try {
      const [taskResult, filesResult] = await Promise.all([api.task(taskId), api.taskFiles(taskId)]);
      setDetail(taskResult);
      setFiles(filesResult);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, [taskId]);
  useEffect(() => { void load(); }, [load]);
  const task = (detail?.task || {}) as Record<string, unknown>;
  const metadata = (task.metadata || {}) as Record<string, unknown>;
  const summary = (detail?.summary || {}) as Record<string, unknown>;
  const status = String(summary.status || task.status || 'unknown');
  const rawStage = String(task.current_stage || '');
  const stage = readableStage(rawStage, language);
  const events = Array.isArray(detail?.events) ? detail.events as Array<Record<string, unknown>> : [];
  const content = resultContent(detail);
  const runAction = async (action: string) => {
    setBusy(true);
    try { await api.taskAction(taskId, action); await load(); await onRefresh(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };
  const resultSummary = String(metadata.assistant_message || summary.result_summary || metadata.result_summary || content.summary || content.conclusion || (zh ? '暂无最终结论。' : 'No final conclusion recorded.'));
  const projectName = String(summary.project_name || metadata.project_name || (zh ? '未绑定项目' : 'Unbound project'));
  const goal = String(summary.user_goal || summary.summary || metadata.current_user_message || metadata.user_message || (zh ? '未记录用户目标。' : 'No user goal recorded.'));
  const displayTitle = String(summary.title || goal || taskId);
  const mode = String(metadata.task_mode || metadata.mode || (metadata.workspace_write_performed ? 'modify' : 'readonly'));
  const completedWork = displayValue(content.completed_work || content.completed || metadata.completed_work || resultSummary, zh ? '暂无完成内容。' : 'No completed work recorded.');
  const findings = displayValue(content.findings || content.key_findings || metadata.findings, zh ? '暂无关键发现。' : 'No key findings recorded.');
  const unresolved = displayValue(content.unresolved_issues || content.unresolved_questions || metadata.unresolved_issues, zh ? '暂无未解决事项。' : 'No unresolved issues recorded.');
  const nextStep = displayValue(content.next_step || content.next_steps || metadata.next_step, status === 'needs_human' ? (zh ? '查看并处理待审批操作。' : 'Review and resolve the pending approval.') : (zh ? '查看完整结果或继续下一步工作。' : 'Review the full result or continue with the next task.'));
  const changedFiles = files?.files.filter(file => file.source === 'diff' || file.git_status) || [];
  const technicalPayload = JSON.stringify({ task, summary, checkpoint: detail?.checkpoint, events, artifacts: detail?.artifacts, approval: detail?.approval }, null, 2);
  const eventLabel = (value: string) => readableStage(value, language) === value ? (value.replaceAll('_', ' ') || (zh ? '活动' : 'Activity')) : readableStage(value, language);
  return <>
    <PanelHeader icon={<ShieldCheck />} title={zh ? '任务工作区' : 'Task workspace'} onRefresh={() => void load()} language={language} controlId="task.workspace" />
    <div className="workspace-scroll task-workspace">
      <PanelError message={error} clear={() => setError('')} />
      <label className="select-field"><span>{zh ? '选择任务' : 'Select task'}</span><select data-control-id="task.workspace.select" value={taskId} onChange={event => setTaskId(event.target.value)}><option value="">-</option>{tasks.map(item => <option key={item.task_id} value={item.task_id}>{item.title || item.task_id}</option>)}</select></label>
      {!taskId ? <p className="panel-empty">{zh ? '从驾驶舱选择一个任务。' : 'Select a task from the cockpit.'}</p> : <>
        <section className="task-workspace-hero"><div><span className="eyebrow">{zh ? '任务目标' : 'Original goal'}</span><h2>{displayTitle}</h2><p>{goal}</p></div><div className="task-status" data-task-state={status}><span className="status-dot" />{readableStatus(status, language)} · {stage}</div></section>
        <section className="task-workspace-grid"><div className="task-workspace-card"><h3>{zh ? '项目与执行' : 'Project & execution'}</h3><dl><div><dt>{zh ? '项目' : 'Project'}</dt><dd>{projectName}</dd></div><div><dt>{zh ? '执行模式' : 'Execution mode'}</dt><dd>{readableMode(mode, language)}</dd></div><div><dt>{zh ? '更新时间' : 'Updated'}</dt><dd>{formatUpdated(String(summary.updated_at || metadata.updated_at || ''), language) || '-'}</dd></div><div><dt>{zh ? '工作区写入' : 'Workspace write'}</dt><dd>{metadata.workspace_write_performed ? (zh ? '已执行' : 'Performed') : (zh ? '未执行' : 'Not performed')}</dd></div></dl><p className="muted">{mode === 'readonly' ? (zh ? '只读模式不会修改工作区。' : 'Read-only mode does not modify the workspace.') : (zh ? '修改模式只会在审批后写入隔离工作区。' : 'Modify mode writes only to the isolated workspace after approval.')}</p><div className="row-actions">{['running', 'pending', 'queued'].includes(status) && <button className="secondary-command" disabled={busy} onClick={() => void runAction('pause')}><Pause />{zh ? '暂停' : 'Pause'}</button>}{['paused', 'stopped', 'needs_human'].includes(status) && <button className="primary-command" disabled={busy} onClick={() => void runAction('resume')}><Play />{zh ? '继续任务' : 'Resume'}</button>}{status === 'failed' && <button className="secondary-command" disabled={busy} onClick={() => void runAction('retry')}><RefreshCw />{zh ? '重试' : 'Retry'}</button>}{status === 'needs_human' && <button className="primary-command" disabled={busy} onClick={() => onOpenApprovals?.()}><ShieldCheck />{zh ? '处理审批' : 'Review approval'}</button>}</div></div><div className="task-workspace-card"><h3>{zh ? '当前结论' : 'Current conclusion'}</h3><p>{resultSummary}</p><div className="result-metrics"><span>{zh ? '变更文件' : 'Changed files'} <b>{changedFiles.length}</b></span><span>{zh ? '制品' : 'Artifacts'} <b>{files?.artifacts.length || 0}</b></span><span>{zh ? '活动' : 'Activity'} <b>{events.length}</b></span></div><div className="row-actions"><button className="primary-command" data-control-id="task.workspace.result" onClick={() => onOpenResult({ kind: 'task', id: taskId, task_id: taskId, title: String(summary.title || taskId), result_view: true })}><ArrowRight />{zh ? '查看完整结果' : 'View full result'}</button><button className="secondary-command" onClick={onOpenFiles}><FileCode2 />{zh ? '打开变更与 Diff' : 'Open changed files & diff'}</button></div></div></section>
        <section className="task-workspace-grid"><div className="task-workspace-card"><h3>{zh ? '已完成内容' : 'Completed work'}</h3><p>{completedWork}</p></div><div className="task-workspace-card"><h3>{zh ? '关键发现' : 'Key findings'}</h3><p>{findings}</p></div><div className="task-workspace-card"><h3>{zh ? '未解决事项' : 'Unresolved issues'}</h3><p>{unresolved}</p></div><div className="task-workspace-card"><h3>{zh ? '下一步' : 'Next step'}</h3><p>{nextStep}</p></div></section>
        {(String(detail?.artifact_read_error || '') || String((detail?.resume_repair as Record<string, unknown> | undefined)?.reason || '')) && <section className="error-banner inline-error"><CircleAlert size={18}/><span>{String(detail?.artifact_read_error || (detail?.resume_repair as Record<string, unknown> | undefined)?.reason)}</span><button className="secondary-command" onClick={() => void load()}><RefreshCw />{zh ? '重试读取' : 'Retry read'}</button></section>}
        <section className="task-workspace-card"><h3>{zh ? '最近活动' : 'Recent activity'}</h3>{events.length ? <div className="event-list">{events.slice(-12).reverse().map((event, index) => <div className="event-summary" key={`${String(event.event_id || event.created_at || '')}-${index}`}><strong>{eventLabel(String(event.event_type || ''))}</strong><p>{String(event.message || '')}</p><small>{formatUpdated(String(event.created_at || ''), language)}</small></div>)}</div> : <p className="muted">{zh ? '暂无活动。' : 'No activity recorded.'}</p>}</section>
        <details className="technical-details"><summary>{zh ? '技术详情' : 'Technical details'}</summary><p className="muted">{zh ? '仅在需要排查或恢复时展开。' : 'Expand only when troubleshooting or recovering.'}</p><dl><div><dt>Task ID</dt><dd>{taskId}</dd></div><div><dt>Conversation ID</dt><dd>{String(metadata.conversation_id || '-')}</dd></div><div><dt>Workspace</dt><dd>{String(metadata.workspace_root || '-')}</dd></div></dl><pre>{technicalPayload}</pre></details>
      </>}
    </div>
  </>;
}

function ResultDeliveryPanel({ language, activeTaskId, tasks, onOpenFiles, onOpenApprovals }: Pick<PanelProps, 'language' | 'activeTaskId' | 'tasks' | 'onOpenFiles' | 'onOpenApprovals'>) {
  const zh = language === 'zh';
  const [taskId, setTaskId] = useState(activeTaskId);
  const [detail, setDetail] = useState<Record<string, unknown> | null>(null);
  const [files, setFiles] = useState<TaskFiles | null>(null);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    if (!taskId) return;
    try { const [taskResult, filesResult] = await Promise.all([api.task(taskId), api.taskFiles(taskId)]); setDetail(taskResult); setFiles(filesResult); setError(''); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
  }, [taskId]);
  useEffect(() => { if (activeTaskId) setTaskId(activeTaskId); }, [activeTaskId]);
  useEffect(() => { void load(); }, [load]);
  const task = (detail?.task || {}) as Record<string, unknown>;
  const metadata = (task.metadata || {}) as Record<string, unknown>;
  const summary = (detail?.summary || {}) as Record<string, unknown>;
  const content = resultContent(detail);
  const status = String(summary.status || task.status || 'unknown');
  const goal = String(summary.user_goal || summary.summary || metadata.current_user_message || metadata.user_message || (zh ? '未记录用户目标。' : 'No user goal recorded.'));
  const displayTitle = String(summary.title || goal || taskId);
  const conclusion = String(content.conclusion || content.summary || metadata.assistant_message || summary.result_summary || (zh ? '暂无最终结论。' : 'No final conclusion recorded.'));
  const completed = displayValue(content.completed_work || content.completed || metadata.completed_work, zh ? '暂无完成内容。' : 'No completed work recorded.');
  const findings = displayValue(content.findings || content.key_findings || metadata.findings, zh ? '暂无关键发现。' : 'No key findings recorded.');
  const unresolved = displayValue(content.unresolved_issues || content.unresolved_questions || metadata.unresolved_issues, zh ? '暂无未解决事项。' : 'No unresolved issues recorded.');
  const tests = displayValue(content.tests || content.validation || content.test_results, zh ? '未记录测试结果。' : 'No test result recorded.');
  const artifacts = Array.isArray(detail?.artifacts) ? detail.artifacts as Array<Record<string, unknown>> : [];
  const events = Array.isArray(detail?.events) ? detail.events as Array<Record<string, unknown>> : [];
  const changedFiles = files?.files.filter(file => file.source === 'diff' || file.git_status) || [];
  const technicalPayload = JSON.stringify({ task, summary, checkpoint: detail?.checkpoint, events, artifacts, approval: detail?.approval }, null, 2);
  return <>
    <PanelHeader icon={<Check />} title={zh ? '结果交付' : 'Result delivery'} onRefresh={() => void load()} language={language} controlId="task.result" />
    <div className="workspace-scroll result-workspace"><PanelError message={error} clear={() => setError('')} />
      <label className="select-field"><span>{zh ? '选择任务' : 'Select task'}</span><select data-control-id="task.result.select" value={taskId} onChange={event => setTaskId(event.target.value)}><option value="">-</option>{tasks.map(item => <option key={item.task_id} value={item.task_id}>{item.title || item.task_id}</option>)}</select></label>
      {!taskId ? <p className="panel-empty">{zh ? '从驾驶舱选择一个任务。' : 'Select a task from the cockpit.'} </p> : <>
        <section className="task-workspace-hero"><div><span className="eyebrow">{zh ? '原始目标' : 'Original goal'}</span><h2>{displayTitle}</h2><p>{goal}</p></div><div className="task-status" data-task-state={status}><span className="status-dot" />{readableStatus(status, language)}</div></section>
        <section className="result-conclusion"><span className="eyebrow">{zh ? '最终结论' : 'Final conclusion'}</span><p>{conclusion}</p><strong>{zh ? (['completed', 'success'].includes(status) ? '目标已完成' : '目标尚未完全完成') : (['completed', 'success'].includes(status) ? 'Goal achieved' : 'Goal not fully achieved')}</strong></section>
        <section className="task-workspace-grid"><div className="task-workspace-card"><h3>{zh ? '完成内容' : 'Completed work'}</h3><p>{completed}</p></div><div className="task-workspace-card"><h3>{zh ? '关键发现' : 'Key findings'}</h3><p>{findings}</p></div><div className="task-workspace-card"><h3>{zh ? '验证结果' : 'Validation'}</h3><p>{tests}</p></div><div className="task-workspace-card"><h3>{zh ? '未解决事项与风险' : 'Unresolved issues & risks'}</h3><p>{unresolved}</p></div></section>
        <section className="task-workspace-card"><h3>{zh ? '变更、制品与操作' : 'Changes, artifacts & actions'}</h3><div className="result-metrics"><span>{zh ? '变更文件' : 'Changed files'} <b>{changedFiles.length}</b></span><span>{zh ? '文件' : 'Files'} <b>{files?.files.length || 0}</b></span><span>{zh ? '制品/报告' : 'Artifacts/reports'} <b>{files?.artifacts.length || 0}</b></span><span>{zh ? '活动' : 'Activity'} <b>{events.length}</b></span></div><div className="row-actions"><button className="primary-command" data-control-id="task.result.files" onClick={onOpenFiles}><FileCode2 />{zh ? '查看变更与 Diff' : 'View changes & Diff'}</button>{status === 'needs_human' && <button className="secondary-command" onClick={onOpenApprovals}><ShieldCheck />{zh ? '处理审批' : 'Review approval'}</button>}</div></section>
        <section className="task-workspace-card"><h3>{zh ? '下一步' : 'Executable next step'}</h3><p>{displayValue(content.next_step || content.next_steps || metadata.next_step, zh ? '根据未解决事项继续处理。' : 'Continue from the unresolved items.')}</p></section>
        <details className="technical-details"><summary>{zh ? '技术详情' : 'Technical details'}</summary><pre>{technicalPayload}</pre></details>
      </>}
    </div>
  </>;
}

export const ProductPanel = memo(function ProductPanel(props: PanelProps) {
  // Only the active product view stays mounted. Hidden panels must not keep polling or rerendering.
  if (props.visible === false) return null;
  const { view } = props;
  if (view === 'dashboard') return <DashboardPanel language={props.language} visible={props.visible} tasks={props.tasks} onRefresh={props.onRefresh} onCreateTask={props.onCreateTask} onOpenResult={props.onOpenResult} onOpenApprovals={props.onOpenApprovals} />;
  if (view === 'task') return <TaskWorkspacePanel language={props.language} activeTaskId={props.activeTaskId} tasks={props.tasks} onRefresh={props.onRefresh} onOpenFiles={props.onOpenFiles} onOpenApprovals={props.onOpenApprovals} onOpenResult={props.onOpenResult} />;
  if (view === 'result') return <ResultDeliveryPanel language={props.language} activeTaskId={props.activeTaskId} tasks={props.tasks} onOpenFiles={props.onOpenFiles} onOpenApprovals={props.onOpenApprovals} />;
  if (view === 'projects') return <ProjectsPanel language={props.language} onProjectsChanged={props.onProjectsChanged} />;
  if (view === 'search') return <SearchPanel language={props.language} onOpenResult={props.onOpenResult} />;
  if (view === 'approvals') return <ApprovalsPanel language={props.language} />;
  if (view === 'files') return <FilesPanel language={props.language} activeTaskId={props.activeTaskId} tasks={props.tasks} visible={props.visible} />;
  if (view === 'terminal') return <TerminalPanel language={props.language} visible={props.visible} />;
  return <SettingsPanel language={props.language} />;
});
