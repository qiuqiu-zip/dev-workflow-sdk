import { Children, FormEvent, isValidElement, KeyboardEvent, ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Activity, Archive, Ban, Bot, Check, ChevronLeft, ChevronRight, CircleAlert, Command, Copy, FileCode2, FolderGit2, Languages, Menu, MessageSquare, Moon, PanelRightClose, PanelRightOpen, Paperclip, Pause, Pin, Play, Plus, RefreshCw, RotateCcw, Search, Send, Settings2, ShieldCheck, Square, Sun, TerminalSquare, Trash2, User, Wifi, WifiOff, Wrench, X } from 'lucide-react';
import { memo } from 'react';
import { useLayoutEffect } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { useId } from 'react';
import { api, eventStream } from './api';
import type { ConversationAttachment } from './api';
import { ProductPanel } from './ProductPanels';
import type { ConversationDetail, ConversationSummary, LanguageMode, ProjectSummary, SearchResult, TaskContext, TaskSummary, ThemeMode, WorkspaceView } from './types';
import type { TranscriptMessage } from './types';

const ACTIVE_KEY = 'awf.desktop.activeConversation';
const THEME_KEY = 'awf.desktop.theme';
const LANGUAGE_KEY = 'awf.desktop.language';
const CONVERSATIONS_KEY = 'awf.desktop.conversations';
const TASKS_KEY = 'awf.desktop.tasks';
const VIEW_KEY = 'awf.desktop.workspaceView';
const isNarrowViewport = () => typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 760px)').matches;
const copyLabels = {
  zh: { code: '代码', copyCode: '复制代码', copied: '已复制', copy: '复制' },
  en: { code: 'Code', copyCode: 'Copy code', copied: 'Copied', copy: 'Copy' },
};
const actionLabels = {
  zh: { rename: '重命名', pin: '固定', unpin: '取消固定', archive: '归档', restore: '恢复', delete: '删除', pause: '暂停', resume: '恢复', stop: '停止当前 Turn', cancel: '取消任务', retry: '重试', repair: '修复', approve: '批准', reject: '拒绝' },
  en: { rename: 'Rename', pin: 'Pin', unpin: 'Unpin', archive: 'Archive', restore: 'Restore', delete: 'Delete', pause: 'Pause', resume: 'Resume', stop: 'Stop turn', cancel: 'Cancel task', retry: 'Retry', repair: 'Repair', approve: 'Approve', reject: 'Reject' },
};
const text = {
  zh: {
    collapseNavigation: '收起导航',
    expandNavigation: '展开导航',
    newConversation: '新建会话',
    search: '搜索',
    conversations: '会话',
    ready: '就绪',
    projects: '项目',
    settings: '设置',
    running: '运行中',
    completed: '已完成',
    stopped: '已停止',
    failed: '失败',
    cancelled: '已取消',
    loading: '正在加载',
    liveUpdates: '实时更新已连接',
    reconnecting: '正在重新连接',
    lightTheme: '浅色主题',
    darkTheme: '深色主题',
    systemTheme: '跟随系统',
    toggleActivityPanel: '切换任务面板',
    connectionIssue: '连接异常',
    retry: '重试',
    copyError: '复制错误',
    dismiss: '关闭',
    appServerUnavailable: 'App Server 不可用。请先确认本地服务已启动，然后重试。',
    emptyTitle: '我们要处理什么？',
    emptyBody: '描述你想要的结果。Agent Workflow 会把对话和执行上下文放在一起。',
    reviewProject: '检查项目',
    planChange: '规划变更',
    reviewProjectPrompt: '检查这个项目，找出最高风险的问题。',
    planChangePrompt: '把这个需求整理成安全的实施计划。',
    you: '你',
    working: '正在处理你的请求',
    messageLabel: '消息',
    composerPlaceholder: '给 Agent Workflow 发消息',
    sendMessage: '发送消息',
    composerHint: 'Enter 发送 | Shift+Enter 换行',
    taskActivity: '任务与活动',
    currentTask: '当前任务',
    noActiveTask: '当前会话没有活动任务。',
    latestActivity: '最新动态',
    noActivity: '当前会话暂无动态。',
    noSearchResults: '没有匹配的会话。',
    conversationRequest: '会话请求',
    backendModel: '后端 / 模型',
    stage: '阶段',
    taskId: '任务 ID',
    startingAgent: '正在启动会话代理',
    creatingTask: '正在创建任务...',
    stopUnavailable: '只读运行期间暂不支持停止',
    unknown: '未知',
    notStarted: '未开始',
    workflowUpdate: '工作流更新',
    workflowChanged: '工作流状态已更新。',
    conversationTask: '当前对话任务',
    messageUnavailable: '消息内容无法正确解码。',
    technicalDetails: '技术详情',
    languageLabel: '语言',
    switchLanguage: '切换到 English',
  },
  en: {
    collapseNavigation: 'Collapse navigation',
    expandNavigation: 'Expand navigation',
    newConversation: 'New conversation',
    search: 'Search',
    conversations: 'Conversations',
    ready: 'Ready',
    projects: 'Projects',
    settings: 'Settings',
    running: 'Running',
    completed: 'Completed',
    stopped: 'Stopped',
    failed: 'Failed',
    cancelled: 'Cancelled',
    loading: 'Loading',
    liveUpdates: 'Live updates connected',
    reconnecting: 'Reconnecting',
    lightTheme: 'Light theme',
    darkTheme: 'Dark theme',
    systemTheme: 'System',
    toggleActivityPanel: 'Toggle activity panel',
    connectionIssue: 'Connection issue',
    retry: 'Retry',
    copyError: 'Copy error',
    dismiss: 'Dismiss',
    appServerUnavailable: 'The App Server is unavailable. Check the local service, then retry.',
    emptyTitle: 'What are we working on?',
    emptyBody: 'Describe the outcome you want. Agent Workflow keeps the conversation and execution context together.',
    reviewProject: 'Review a project',
    planChange: 'Plan a change',
    reviewProjectPrompt: 'Review this project and identify the highest-risk gaps.',
    planChangePrompt: 'Turn this requirement into a safe implementation plan.',
    you: 'You',
    working: 'Working through your request',
    messageLabel: 'Message',
    composerPlaceholder: 'Message Agent Workflow',
    sendMessage: 'Send message',
    composerHint: 'Enter to send | Shift+Enter for a new line',
    taskActivity: 'Task & activity',
    currentTask: 'Current task',
    noActiveTask: 'No active task for this conversation.',
    latestActivity: 'Latest activity',
    noActivity: 'No activity for this conversation.',
    noSearchResults: 'No matching conversations.',
    conversationRequest: 'Conversation request',
    backendModel: 'Backend / model',
    stage: 'Stage',
    taskId: 'Task ID',
    startingAgent: 'Starting conversation agent',
    creatingTask: 'Creating task...',
    stopUnavailable: 'Stop is unavailable during this readonly run',
    unknown: 'Unknown',
    notStarted: 'Not started',
    workflowUpdate: 'Workflow update',
    workflowChanged: 'The workflow state changed.',
    conversationTask: 'Current conversation task',
    messageUnavailable: 'Message content could not be decoded.',
    technicalDetails: 'Technical details',
    languageLabel: 'Language',
    switchLanguage: '切换到中文',
  },
};

function idForConversation() { return `conversation-${new Date().toISOString().replace(/\D/g, '').slice(0, 14)}`; }
function messageText(message: ConversationDetail['messages'][number]) { return message.message || message.content || ''; }
function readableMessage(message: ConversationDetail['messages'][number], language: LanguageMode) {
  const value = messageText(message);
  const questionMarks = (value.match(/\?/g) || []).length;
  return message.metadata?.encoding_recovery_required && questionMarks >= 3 ? text[language].messageUnavailable : value;
}
function cachedList<T>(key: string): T[] { try { return JSON.parse(localStorage.getItem(key) || '[]') as T[]; } catch { return []; } }
function isInternalTitle(value: string) { return /^(?:conversation|desktop-conv)[-_][A-Za-z0-9-]+$/.test(value.trim()); }
function displayTitle(title: string | undefined, fallback: string) {
  const value = String(title || '').trim();
  const questionMarks = (value.match(/\?/g) || []).length;
  return value && questionMarks < 3 && !isInternalTitle(value) ? value : fallback;
}
function localizedActivity(value: unknown, language: LanguageMode, fallback?: string) {
  const raw = String(value || '').trim();
  const prefix = /^Approved workspace changes applied:\s*(.*)$/i.exec(raw);
  if (prefix) return language === 'zh' ? `已应用工作区变更：${prefix[1]}` : `Workspace changes applied: ${prefix[1]}`;
  if (/^approved workspace change applied inside the bound workspace$/i.test(raw)) return language === 'zh' ? '已应用工作区变更。' : 'Workspace changes applied.';
  if (/^codex sdk conversation invocation completed$/i.test(raw)) return language === 'zh' ? '对话回复已生成。' : 'Conversation response generated.';
  if (/^desktop conversation task prepared$/i.test(raw)) return language === 'zh' ? '已准备本轮对话。' : 'Conversation turn prepared.';
  return displayTitle(raw, fallback || (language === 'zh' ? '工作流已更新。' : 'Workflow updated.'));
}
function conversationDisplayTitle(detail: ConversationDetail | null | undefined, language: LanguageMode) {
  const explicit = displayTitle(detail?.title, '');
  if (explicit) return explicit;
  const firstUser = detail?.messages.find(message => message.role === 'user' && messageText(message).trim());
  return displayTitle(firstUser ? readableMessage(firstUser, language).slice(0, 120) : '', text[language].newConversation);
}
function displayMessage(message: ConversationDetail['messages'][number], language: LanguageMode) {
  const value = readableMessage(message, language);
  return message.event_type === 'workspace_change_applied'
    ? localizedActivity(value, language, text[language].workflowChanged)
    : value;
}
function friendlyError(reason: unknown, language: LanguageMode) { const message = reason instanceof Error ? reason.message : String(reason); return /failed to fetch/i.test(message) ? text[language].appServerUnavailable : message; }
function statusLabel(status: string | undefined, language: LanguageMode) {
  const value = String(status || '').toLowerCase();
  if (!value) return text[language].ready;
  if (['queued', 'pending', 'running'].includes(value)) return text[language].running;
  if (value === 'completed') return text[language].completed;
  if (value === 'stopped') return text[language].stopped;
  if (value === 'failed') return text[language].failed;
  if (['cancelled', 'canceled'].includes(value)) return text[language].cancelled;
  if (value === 'ready') return text[language].ready;
  if (value === 'unknown') return text[language].unknown;
  return status || text[language].ready;
}
function naturalStage(stage: string | undefined, language: LanguageMode) {
  const value = String(stage || '').toLowerCase();
  const labels = language === 'zh'
    ? { desktop_conversation_agent: '正在分析项目', agent_loop_goal_intake: '正在建立目标', agent_loop_plan: '正在制定计划', agent_loop_act: '正在执行计划', agent_loop_validate: '正在验证结果', agent_loop_review: '正在独立审查', desktop_workspace_approval: '等待工作区审批', workspace_write: '正在应用工作区变更', local_validation: '正在执行测试', result_delivery: '正在整理结果', done: '已完成' }
    : { desktop_conversation_agent: 'Analyzing the project', agent_loop_goal_intake: 'Establishing the goal', agent_loop_plan: 'Planning the attempt', agent_loop_act: 'Executing the plan', agent_loop_validate: 'Validating the result', agent_loop_review: 'Independent review', desktop_workspace_approval: 'Waiting for workspace approval', workspace_write: 'Applying workspace changes', local_validation: 'Running validation', result_delivery: 'Preparing the result', done: 'Complete' };
  return (labels as Record<string, string>)[value] || (value ? (language === 'zh' ? '处理中' : 'In progress') : (language === 'zh' ? '准备开始' : 'Ready to start'));
}
function nodeText(node: ReactNode): string { return Children.toArray(node).map(child => typeof child === 'string' || typeof child === 'number' ? String(child) : isValidElement<{ children?: ReactNode }>(child) ? nodeText(child.props.children) : '').join(''); }
function safeHref(href: string | undefined) { try { const url = new URL(href || ''); return ['http:', 'https:'].includes(url.protocol) ? url.href : undefined; } catch { return undefined; } }
async function encodeAttachment(file: File): Promise<ConversationAttachment> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += 32768) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 32768));
  }
  return {
    name: file.name,
    media_type: file.type || 'application/octet-stream',
    size: file.size,
    data_base64: window.btoa(binary),
  };
}

function CodeBlock({ children, labels }: { children?: ReactNode; labels: typeof copyLabels.zh }) {
  const [copied, setCopied] = useState(false);
  const controlId = useId();
  const copy = async () => { await navigator.clipboard?.writeText(nodeText(children).replace(/\n$/, '')); setCopied(true); window.setTimeout(() => setCopied(false), 1200); };
  return <div className="code-block"><div className="code-toolbar"><span>{labels.code}</span><button data-control-id={`message.code.copy.${controlId}`} type="button" onClick={() => void copy()} title={labels.copyCode}>{copied ? <Check/> : <Copy/>}{copied ? labels.copied : labels.copy}</button></div><pre>{children}</pre></div>;
}

function MarkdownMessage({ children, language }: { children: string; language: LanguageMode }) {
  const labels = copyLabels[language];
  return <ReactMarkdown remarkPlugins={[remarkGfm]} components={{
    pre: ({ children: code }) => <CodeBlock labels={labels}>{code}</CodeBlock>,
    a: ({ href, children: label }) => { const safe = safeHref(href); return safe ? <a href={safe} target="_blank" rel="noopener noreferrer">{label}</a> : <span>{label}</span>; }
  }}>{children}</ReactMarkdown>;
}

const TranscriptMessages = memo(function TranscriptMessages({
  messages,
  language,
  running,
  youLabel,
  workingLabel,
}: {
  messages: TranscriptMessage[];
  language: LanguageMode;
  running: boolean;
  youLabel: string;
  workingLabel: string;
}) {
  return <>
    {messages.map((message, index) => <article className={`message ${message.role}`} key={message.turn_id || `${message.role}-${index}`}><div className="avatar">{message.role === 'user' ? <User/> : <Bot/>}</div><div className="message-body"><div className="message-meta"><strong>{message.role === 'user' ? youLabel : 'Agent Workflow'}</strong><time>{message.created_at ? new Date(message.created_at).toLocaleTimeString(language === 'zh' ? 'zh-CN' : 'en-US', {hour:'2-digit',minute:'2-digit'}) : ''}</time><button data-control-id={`message.${index}.copy`} className="message-copy" onClick={() => void navigator.clipboard?.writeText(displayMessage(message, language))} title={copyLabels[language].copy}><Copy/></button></div><div className="message-text">{message.role === 'assistant' ? <MarkdownMessage language={language}>{displayMessage(message, language)}</MarkdownMessage> : displayMessage(message, language)}</div>{!!message.metadata?.attachments?.length && <div className="message-attachments">{message.metadata.attachments.map(item => <span key={item.attachment_id}><Paperclip/>{item.name}<small>{Math.ceil(item.size / 1024)} KiB</small></span>)}</div>}</div></article>)}
    {running && <article className="message assistant"><div className="avatar"><Bot/></div><div className="message-body"><div className="message-meta"><strong>Agent Workflow</strong></div><div className="thinking"><i/><i/><i/><span>{workingLabel}</span></div></div></article>}
  </>;
});

type ChatContextCardProps = {
  task?: TaskSummary;
  running: boolean;
  language: LanguageMode;
  lastEvent: Record<string, unknown> | null;
  actions: typeof actionLabels.zh;
  onTaskAction: (action: string) => void;
  onOpenFiles: () => void;
  onOpenApprovals: () => void;
};

function ChatContextCard({ task, running, language, lastEvent, actions, onTaskAction, onOpenFiles, onOpenApprovals }: ChatContextCardProps) {
  if (!task && !lastEvent) return null;
  const zh = language === 'zh';
  const status = String(task?.status || '');
  const needsApproval = status === 'needs_human';
  const settled = ['completed', 'failed', 'stopped', 'cancelled', 'canceled'].includes(status);
  return (
    <section className="chat-context-card" data-task-state={status}>
      {task && <>
        <header className="chat-context-card-header">
          <div><span className="eyebrow">{zh ? '当前执行' : 'Current run'}</span><strong>{displayTitle(task.title, text[language].conversationTask)}</strong></div>
          <span className={`inline-status ${running ? 'running' : status}`}><span className="status-dot" />{running ? (zh ? '运行中' : 'Running') : statusLabel(status, language)}</span>
        </header>
        <div className="chat-context-card-body">
          <span>{naturalStage(task.current_stage, language)}</span>
          {task.agent_loop_enabled && <small className="muted">{zh ? `Agent Loop：${task.agent_loop_status || '运行中'} · 修订 ${task.revision_round || 0}` : `Agent Loop: ${task.agent_loop_status || 'running'} · revision ${task.revision_round || 0}`}</small>}
          {task.result_summary && settled && <p>{task.result_summary}</p>}
        </div>
        {needsApproval && <div className="inline-approval-card" data-control-id={`conversation.approval.${task.task_id}`}>
          <div className="inline-approval-title"><ShieldCheck size={17} /><strong>{zh ? '需要你的审批' : 'Approval needed'}</strong></div>
          <p>{zh ? '这一步会在当前项目工作区执行修改。批准后仍会回到本对话继续。' : 'This step will modify the selected project workspace. Approving returns to this conversation.'}</p>
          <div className="inline-approval-actions">
            <button className="secondary-command" data-control-id="conversation.approval.reject" onClick={() => onTaskAction('reject')}><X />{actions.reject}</button>
            <button className="primary-command" data-control-id="conversation.approval.approve" onClick={() => onTaskAction('approve')}><Check />{actions.approve}</button>
          </div>
        </div>}
        {!running && ['paused', 'stopped'].includes(status) && <div className="inline-approval-card inline-recovery-card">
          <div className="inline-approval-title"><Play size={17} /><strong>{zh ? '可以继续这段对话' : 'This conversation can continue'}</strong></div>
          <p>{zh ? '继续会保留当前消息、项目和执行上下文。' : 'Resume keeps the messages, project, and execution context in this conversation.'}</p>
          <button className="primary-command" data-control-id="conversation.resume" onClick={() => onTaskAction('resume')}><Play />{actions.resume}</button>
        </div>}
        <footer className="chat-context-card-actions">
          {running && <><button className="secondary-command" data-control-id="conversation.pause" onClick={() => onTaskAction('pause')}><Pause />{actions.pause}</button><button className="secondary-command" data-control-id="conversation.stop" onClick={() => onTaskAction('stop')}><Square />{actions.stop}</button></>}
          {status === 'failed' && <button className="secondary-command" data-control-id="conversation.retry" onClick={() => onTaskAction('retry')}><RefreshCw />{actions.retry}</button>}
          <button className="context-link" data-control-id="conversation.files.open" onClick={onOpenFiles}><FileCode2 />{zh ? '变更与 Diff' : 'Changes & Diff'}</button>
          <button className="context-link" data-control-id="conversation.approvals.open" onClick={onOpenApprovals}><ShieldCheck />{zh ? '审批记录' : 'Approvals'}</button>
        </footer>
      </>}
      {lastEvent && <div className="inline-event"><span className="eyebrow">{zh ? '最新更新' : 'Latest update'}</span><p>{localizedActivity(lastEvent.message, language, zh ? '工作流已更新。' : 'Workflow updated.')}</p></div>}
    </section>
  );
}

function VirtualConversationList({
  conversations,
  activeId,
  language,
  onSelect,
  resetKey,
}: {
  conversations: ConversationSummary[];
  activeId: string;
  language: LanguageMode;
  onSelect: (id: string) => void;
  resetKey: string;
}) {
  const listRef = useRef<HTMLElement>(null);
  const frameRef = useRef<number | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(320);
  const rowHeight = 50;
  const overscan = 6;
  useEffect(() => {
    const node = listRef.current;
    if (!node) return;
    const updateSize = () => setViewportHeight(node.clientHeight || 320);
    updateSize();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(updateSize);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const node = listRef.current;
    if (node) node.scrollTop = 0;
    setScrollTop(0);
  }, [resetKey]);
  useEffect(() => () => {
    if (frameRef.current !== null) cancelAnimationFrame(frameRef.current);
  }, []);
  const first = Math.max(0, Math.floor(scrollTop / rowHeight) - overscan);
  const visibleCount = Math.ceil(viewportHeight / rowHeight) + overscan * 2;
  const rows = conversations.slice(first, first + visibleCount);
  return (
    <nav
      className="conversation-list virtualized"
      ref={listRef}
      onScroll={event => {
        const nextTop = event.currentTarget.scrollTop;
        if (frameRef.current !== null) return;
        frameRef.current = requestAnimationFrame(() => {
          frameRef.current = null;
          setScrollTop(nextTop);
        });
      }}
    >
      <div className="virtual-list-spacer" style={{ height: conversations.length * rowHeight }}>
        {rows.map((item, offset) => (
          <button
            data-control-id={`conversation.${item.conversation_id}.select`}
            key={item.conversation_id}
            className={`virtual-row ${item.conversation_id === activeId ? 'active' : ''}`}
            style={{ top: (first + offset) * rowHeight }}
            onClick={() => onSelect(item.conversation_id)}
          >
            {item.pinned ? <Pin size={16}/> : item.archived ? <Archive size={16}/> : <MessageSquare size={16}/>}
            <span><b>{displayTitle(item.title, item.conversation_id)}</b><small>{statusLabel(item.status, language)}</small></span>
          </button>
        ))}
      </div>
    </nav>
  );
}

export function App() {
  const [conversations, setConversations] = useState<ConversationSummary[]>(() => cachedList(CONVERSATIONS_KEY));
  const [activeId, setActiveId] = useState(() => localStorage.getItem(ACTIVE_KEY) || '');
  const [newConversation, setNewConversation] = useState(false);
  const [detail, setDetail] = useState<ConversationDetail | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[]>(() => cachedList(TASKS_KEY));
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [draft, setDraft] = useState('');
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [theme, setTheme] = useState<ThemeMode>(() => (localStorage.getItem(THEME_KEY) as ThemeMode) || 'system');
  const [language, setLanguage] = useState<LanguageMode>(() => (localStorage.getItem(LANGUAGE_KEY) as LanguageMode) || 'zh');
  const [navOpen, setNavOpen] = useState(() => !isNarrowViewport());
  const [activityOpen, setActivityOpen] = useState(() => !isNarrowViewport());
  const [lastEvent, setLastEvent] = useState<Record<string, unknown> | null>(null);
  const [recentEvents, setRecentEvents] = useState<Record<string, unknown>[]>([]);
  const [streamConnected, setStreamConnected] = useState(false);
  const [pendingTurn, setPendingTurn] = useState<{ conversationId: string; assistantCount: number; message: string } | null>(null);
  // The conversation is the product surface. Migrate the old persisted cockpit
  // value so an installed upgrade opens directly into chat.
  const [workspaceView, setWorkspaceView] = useState<WorkspaceView>(() => {
    const stored = localStorage.getItem(VIEW_KEY) as WorkspaceView | null;
    return stored && stored !== 'dashboard' ? stored : 'conversations';
  });
  const [sidePanelView, setSidePanelView] = useState<'task' | 'files' | 'terminal' | 'approvals' | 'settings' | 'projects'>('task');
  const [taskContext, setTaskContext] = useState<TaskContext>({ mode: 'readonly' });
  const [visitedProductViews, setVisitedProductViews] = useState<Set<Exclude<WorkspaceView, 'conversations'>>>(() => new Set());
  const [showArchived, setShowArchived] = useState(false);
  const [focusedTaskId, setFocusedTaskId] = useState('');
  const [attachments, setAttachments] = useState<File[]>([]);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const listRequestRef = useRef(0);
  const detailRequestRef = useRef(0);
  const eventCursorRef = useRef<number | 'latest'>('latest');
  const activeIdRef = useRef(activeId);
  const languageRef = useRef(language);
  const historyLoadingRef = useRef(false);
  const historyPageCooldownRef = useRef(0);
  const initialSyncStartedRef = useRef(false);
  const initialSyncCompleteRef = useRef(false);
  const initialEventSequencesRef = useRef<Set<number>>(new Set());
  const lastTranscriptScrollTopRef = useRef(Number.POSITIVE_INFINITY);
  const t = text[language];
  const actions = actionLabels[language];

  useLayoutEffect(() => {
    const trace = (window as Window & {
      __awfPerformanceTrace?: {
        react_commit_count: number;
        react_commit_timestamps: number[];
        react_commit_durations_ms: number[];
        last_commit_at: number | null;
      };
    }).__awfPerformanceTrace;
    if (!trace) return;
    const now = performance.now();
    trace.react_commit_count += 1;
    trace.react_commit_timestamps.push(now);
    if (trace.last_commit_at !== null) trace.react_commit_durations_ms.push(now - trace.last_commit_at);
    trace.last_commit_at = now;
    performance.mark(`awf-react-commit-${trace.react_commit_count}`);
  });

  const loadList = useCallback(async (includeProjects = true) => {
    const requestId = ++listRequestRef.current;
    try {
      const [conversationData, taskData, projectData] = await Promise.all([
        api.conversations(),
        api.tasks(),
        includeProjects ? api.projects() : Promise.resolve(null),
      ]);
      if (requestId !== listRequestRef.current) return;
      setConversations(conversationData.conversations || []);
      setTasks(taskData.tasks || []);
      if (projectData) setProjects(projectData.projects || []);
      localStorage.setItem(CONVERSATIONS_KEY, JSON.stringify(conversationData.conversations || []));
      localStorage.setItem(TASKS_KEY, JSON.stringify(taskData.tasks || []));
      setError('');
      setActiveId(current => {
        if (newConversation) return '';
        const available = conversationData.conversations || [];
        return available.some(item => item.conversation_id === current)
          ? current
          : available[0]?.conversation_id || '';
      });
    } finally {
      if (requestId === listRequestRef.current) setLoading(false);
    }
  }, [newConversation]);

  const loadDetail = useCallback(async (id: string) => {
    const requestId = ++detailRequestRef.current;
    if (!id) { setDetail(null); return; }
    try {
      const nextDetail = await api.conversation(id, { limit: 40 });
      if (requestId !== detailRequestRef.current) return;
      setDetail(nextDetail);
      setPendingTurn(current => {
        if (!current || current.conversationId !== id) return current;
        const assistantCount = nextDetail.messages.filter(message => message.role === 'assistant').length;
        return assistantCount > current.assistantCount ? null : current;
      });
    }
    catch (reason) { setError(friendlyError(reason, language)); }
  }, [language]);
  const loadListRef = useRef(loadList);
  const loadDetailRef = useRef(loadDetail);
  activeIdRef.current = activeId;
  languageRef.current = language;
  loadListRef.current = loadList;
  loadDetailRef.current = loadDetail;

  useEffect(() => { if (activeId) { localStorage.setItem(ACTIVE_KEY, activeId); loadDetail(activeId); } }, [activeId, loadDetail]);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(max-width: 760px)');
    const adaptPanels = (event: MediaQueryListEvent | MediaQueryList) => {
      if (event.matches) { setNavOpen(false); setActivityOpen(false); }
    };
    adaptPanels(media);
    media.addEventListener('change', adaptPanels);
    return () => media.removeEventListener('change', adaptPanels);
  }, []);
  useEffect(() => {
    const transcript = transcriptRef.current;
    if (historyLoadingRef.current) return;
    if (transcript && typeof transcript.scrollTo === 'function') transcript.scrollTo({ top: transcript.scrollHeight, behavior: 'auto' });
  }, [detail?.messages.length]);

  const loadMessagePage = useCallback((direction: 'older' | 'newer') => {
    const transcript = transcriptRef.current;
    const window = detail?.message_window;
    const cursor = direction === 'older' ? window?.before_cursor : window?.after_cursor;
    const hasMore = direction === 'older' ? window?.has_more_before : window?.has_more_after;
    const now = performance.now();
    if (!transcript || !activeId || !hasMore || !cursor || historyLoadingRef.current || now < historyPageCooldownRef.current) return;
    historyLoadingRef.current = true;
    historyPageCooldownRef.current = now + 1_000;
    const previousHeight = transcript.scrollHeight;
    const previousTop = transcript.scrollTop;
      void api.conversation(activeId, direction === 'older' ? { before: cursor, limit: 40 } : { after: cursor, limit: 40 }).then(page => {
      setDetail(current => {
        if (!current || current.conversation_id !== page.conversation_id) return current;
        const existing = new Set(current.messages.map(message => message.turn_id || `${message.role}:${message.created_at}:${message.message || message.content || ''}`));
        const incoming = page.messages.filter(message => !existing.has(message.turn_id || `${message.role}:${message.created_at}:${message.message || message.content || ''}`));
        const merged = direction === 'older' ? [...incoming, ...current.messages] : [...current.messages, ...incoming];
        const messages = direction === 'older' ? merged.slice(0, 40) : merged.slice(-40);
        const firstSequence = messages[0]?.sequence || page.message_window?.first_sequence || 0;
        const lastSequence = messages.at(-1)?.sequence || page.message_window?.last_sequence || 0;
        const total = page.message_window?.total || current.message_window?.total || messages.length;
        return {
          ...current,
          messages,
          message_window: page.message_window ? {
            ...page.message_window,
            first_sequence: firstSequence,
            last_sequence: lastSequence,
            has_more_before: firstSequence > 1,
            before_cursor: firstSequence > 1 ? firstSequence : null,
            has_more_after: lastSequence < total,
            after_cursor: lastSequence < total ? lastSequence : null,
          } : current.message_window,
        };
      });
      requestAnimationFrame(() => {
        const currentTranscript = transcriptRef.current;
        if (currentTranscript) {
          currentTranscript.scrollTop = direction === 'older'
            ? previousTop + currentTranscript.scrollHeight - previousHeight
            : previousTop;
          lastTranscriptScrollTopRef.current = currentTranscript.scrollTop;
        }
        historyLoadingRef.current = false;
      });
    }).catch(reason => {
      historyLoadingRef.current = false;
      setError(friendlyError(reason, language));
    });
  }, [activeId, detail?.message_window, language]);

  const onTranscriptScroll = useCallback(() => {
    const transcript = transcriptRef.current;
    if (!transcript) return;
    const currentTop = transcript.scrollTop;
    const previousTop = lastTranscriptScrollTopRef.current;
    lastTranscriptScrollTopRef.current = currentTop;
    if (historyLoadingRef.current) return;
    if (currentTop < 120 && currentTop < previousTop - 1) {
      loadMessagePage('older');
      return;
    }
    const remaining = transcript.scrollHeight - transcript.clientHeight - currentTop;
    if (remaining < 120 && currentTop > previousTop + 1) loadMessagePage('newer');
  }, [loadMessagePage]);
  useEffect(() => {
    const composer = composerRef.current;
    if (!composer) return;
    composer.style.height = 'auto';
    composer.style.height = `${Math.min(composer.scrollHeight, 150)}px`;
  }, [draft]);
  useEffect(() => {
    localStorage.setItem(THEME_KEY, theme);
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  useEffect(() => { localStorage.setItem(LANGUAGE_KEY, language); }, [language]);
  useEffect(() => { localStorage.setItem(VIEW_KEY, workspaceView); }, [workspaceView]);
  useEffect(() => {
    if (workspaceView === 'conversations') return;
    setVisitedProductViews(current => current.has(workspaceView) ? current : new Set(current).add(workspaceView));
  }, [workspaceView]);
  useEffect(() => {
    let source: EventSource | null = null;
    let stopped = false;
    let activityFrame: number | undefined;
    let refreshTimer: number | undefined;
    let reconnectTimer: number | undefined;
    let reconnectAttempts = 0;
    let connectionGeneration = 0;
    let refreshInFlight = false;
    let refreshQueued = false;
    let lastRefreshAt = 0;
    let pendingActiveEvent: Record<string, unknown> | null = null;
    const sseTrace = ((window as Window & { __awfSseTrace?: Record<string, unknown> }).__awfSseTrace ||= {
      connection_generation: 0,
      event_source_instance_id: '',
      reconnect_id: 0,
      reconnect_reason: '',
      retry_timer_id: '',
      retry_timer_cancelled: false,
      active_event_source_count: 0,
      active_retry_timer_count: 0,
      active_event_source_count_max: 0,
      active_retry_timer_count_max: 0,
      max_parallel_reconnect_attempts: 0,
      last_accepted_event_seq: 0,
      first_event_seq_after_open: null,
      trace: [],
    });
    const appendTrace = (entry: Record<string, unknown>) => {
      const entries = (sseTrace.trace as Record<string, unknown>[]) || [];
      entries.push({ ...entry, at: performance.now() });
      if (entries.length > 2000) entries.splice(0, entries.length - 2000);
      sseTrace.trace = entries;
      sseTrace.active_event_source_count_max = Math.max(
        Number(sseTrace.active_event_source_count_max || 0),
        Number(sseTrace.active_event_source_count || 0),
      );
      sseTrace.active_retry_timer_count_max = Math.max(
        Number(sseTrace.active_retry_timer_count_max || 0),
        Number(sseTrace.active_retry_timer_count || 0),
      );
    };
    const clearReconnectTimer = () => {
      if (reconnectTimer === undefined) return;
      window.clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
      sseTrace.active_retry_timer_count = 0;
      sseTrace.retry_timer_cancelled = true;
      appendTrace({ type: 'retry_timer_cancelled' });
    };
    const scheduleRefresh = () => {
      if (refreshInFlight || refreshTimer !== undefined) {
        refreshQueued = true;
        return;
      }
      const elapsed = Date.now() - lastRefreshAt;
      const delay = lastRefreshAt === 0 ? 350 : Math.max(350, 2_000 - elapsed);
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined;
        refreshInFlight = true;
        refreshQueued = false;
        lastRefreshAt = Date.now();
        const currentActiveId = activeIdRef.current;
        Promise.all([
          loadListRef.current(false),
          currentActiveId ? loadDetailRef.current(currentActiveId) : Promise.resolve(),
        ]).catch(reason => setError(friendlyError(reason, languageRef.current)))
          .finally(() => {
            refreshInFlight = false;
            if (refreshQueued && !stopped) scheduleRefresh();
          });
      }, delay);
    };
    const refreshableEventTypes = new Set([
      'stage_completed', 'task_completed', 'task_failed', 'task_stopped', 'task_cancelled',
      'conversation_created', 'conversation_deleted', 'conversation_updated',
      'project_created', 'project_updated', 'project_deleted', 'approval_created', 'approval_resolved',
      'task_created', 'conversation_assistant', 'stage_needs_human', 'approval_requested',
    ]);
    const shouldRefreshFromEvent = (parsed: Record<string, unknown>) => {
      const kind = String(parsed.event_type || parsed.event || '').toLowerCase();
      const normalizedKind = kind.replaceAll('.', '_');
      return refreshableEventTypes.has(kind) || refreshableEventTypes.has(normalizedKind);
    };
    const syncInitialState = () => {
      if (initialSyncStartedRef.current) return;
      initialSyncStartedRef.current = true;
      void loadListRef.current()
        .then(() => {
          initialSyncCompleteRef.current = true;
          if (initialEventSequencesRef.current.size > 0) {
            initialEventSequencesRef.current.clear();
            scheduleRefresh();
          }
        })
        .catch(reason => {
          initialSyncCompleteRef.current = true;
          setError(friendlyError(reason, languageRef.current));
        });
    };
    const initialSyncFallbackTimer = window.setTimeout(syncInitialState, 1_000);
    const scheduleReconnect = (reason: string, delay: number) => {
      if (stopped || reconnectTimer !== undefined) return;
      const reconnectId = Number(sseTrace.reconnect_id || 0) + 1;
      const timerId = `retry-${reconnectId}`;
      sseTrace.reconnect_id = reconnectId;
      sseTrace.reconnect_reason = reason;
      sseTrace.retry_timer_id = timerId;
      sseTrace.retry_timer_cancelled = false;
      sseTrace.active_retry_timer_count = 1;
      sseTrace.active_retry_timer_count_max = Math.max(Number(sseTrace.active_retry_timer_count_max || 0), 1);
      appendTrace({ type: 'retry_scheduled', reconnect_id: reconnectId, reason, retry_delay_ms: delay, retry_timer_id: timerId });
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = undefined;
        sseTrace.active_retry_timer_count = 0;
        connect();
      }, delay);
    };
    const connect = () => {
      if (stopped || source) return;
      const generation = ++connectionGeneration;
      const instanceId = `event-source-${generation}`;
      const localSource = eventStream(eventCursorRef.current);
      source = localSource;
      sseTrace.connection_generation = generation;
      sseTrace.event_source_instance_id = instanceId;
      sseTrace.max_parallel_reconnect_attempts = Math.max(Number(sseTrace.max_parallel_reconnect_attempts || 0), 1);
      sseTrace.active_event_source_count = 1;
      sseTrace.active_event_source_count_max = Math.max(Number(sseTrace.active_event_source_count_max || 0), 1);
      sseTrace.first_event_seq_after_open = null;
      appendTrace({ type: 'event_source_created', connection_generation: generation, event_source_instance_id: instanceId });
      localSource.onopen = () => {
        if (source !== localSource) return;
        reconnectAttempts = 0;
        setStreamConnected(true);
        appendTrace({ type: 'event_source_opened', connection_generation: generation, event_source_instance_id: instanceId });
        syncInitialState();
      };
      const handleRunEvent = (rawEvent: Event) => {
        if (source !== localSource) return;
        const event = rawEvent as MessageEvent;
        const sequence = Number(event.lastEventId || 0);
        const previousSequence = typeof eventCursorRef.current === 'number' ? eventCursorRef.current : 0;
        if (sequence > 0 && sequence <= previousSequence) return;
        if (previousSequence > 0 && sequence > previousSequence + 1) {
          localSource.close();
          source = null;
          sseTrace.active_event_source_count = 0;
          setStreamConnected(false);
          scheduleReconnect('sequence_gap', 500);
          return;
        }
        eventCursorRef.current = Math.max(previousSequence, sequence);
        sseTrace.last_accepted_event_seq = eventCursorRef.current;
        if (sseTrace.first_event_seq_after_open === null && sequence > 0) sseTrace.first_event_seq_after_open = sequence;
        if (!initialSyncCompleteRef.current && sequence > 0) initialEventSequencesRef.current.add(sequence);
        const currentActiveId = activeIdRef.current;
        if (!currentActiveId && /"event_type"\s*:\s*"performance_progress"/.test(event.data)) return;
        let parsedPayload: Record<string, unknown> = {};
        try {
          parsedPayload = JSON.parse(event.data) as Record<string, unknown>;
          if (currentActiveId && JSON.stringify(parsedPayload).includes(currentActiveId)) {
            pendingActiveEvent = parsedPayload;
          }
        } catch {
          if (currentActiveId && event.data.includes(currentActiveId)) {
            pendingActiveEvent = { message: event.data };
          }
        }
        if (!currentActiveId) {
          if (initialSyncCompleteRef.current && shouldRefreshFromEvent(parsedPayload)) scheduleRefresh();
          return;
        }
        if (activityFrame === undefined) {
          activityFrame = window.requestAnimationFrame(() => {
            activityFrame = undefined;
            if (!pendingActiveEvent) return;
            const latestEvent = pendingActiveEvent;
            pendingActiveEvent = null;
            setLastEvent(latestEvent);
            setRecentEvents(current => [latestEvent, ...current].slice(0, 3));
          });
        }
        if (initialSyncCompleteRef.current && shouldRefreshFromEvent(parsedPayload)) scheduleRefresh();
      };
      localSource.addEventListener('run_event', handleRunEvent);
      localSource.onerror = () => {
        if (source !== localSource) return;
        setStreamConnected(false);
        localSource.close();
        source = null;
        sseTrace.active_event_source_count = 0;
        appendTrace({ type: 'event_source_closed', connection_generation: generation, close_reason: 'error' });
        if (!stopped) {
          const delay = Math.min(10_000, 500 * (2 ** reconnectAttempts)) + Math.random() * 250;
          reconnectAttempts = Math.min(reconnectAttempts + 1, 5);
          scheduleReconnect('error', delay);
        }
      };
    };
    connect();
    return () => {
      stopped = true;
      setStreamConnected(false);
      if (activityFrame !== undefined) window.cancelAnimationFrame(activityFrame);
      window.clearTimeout(refreshTimer);
      clearReconnectTimer();
      window.clearTimeout(initialSyncFallbackTimer);
      source?.close();
      source = null;
      sseTrace.active_event_source_count = 0;
      appendTrace({ type: 'cleanup' });
    };
  }, []);

  const filtered = useMemo(() => conversations.filter(item => `${item.title || ''} ${item.conversation_id}`.toLowerCase().includes(query.toLowerCase())), [conversations, query]);
  const visibleConversations = filtered.filter(item => !item.deleted && (showArchived ? item.archived : !item.archived));
  const currentConversation = conversations.find(item => item.conversation_id === activeId);
  const currentTask = activeId ? tasks.find(task => task.task_id === (detail?.task_id || currentConversation?.latest_task_id || currentConversation?.task_id)) : undefined;
  const running = busy || pendingTurn?.conversationId === activeId || ['queued', 'pending', 'running'].includes(String(currentTask?.status || '').toLowerCase());
  const taskTemplates = language === 'zh'
    ? [['只读排查启动失败', '请只读排查当前项目启动失败的根因，说明证据、影响和建议，不修改文件。'], ['修复 Bug 并运行回归', '请在隔离工作区修复这个 Bug，并运行相关回归测试，列出修改文件和验证结果。'], ['审查当前代码变更', '请审查当前代码变更，按风险列出问题、证据和建议，不修改代码。'], ['分析日志和异常', '请分析这些日志和异常，给出根因、证据和可执行下一步。'], ['浏览器功能测试', '请在隔离环境执行浏览器功能测试，记录失败步骤和截图。'], ['检查依赖升级风险', '请只读检查依赖升级风险，列出兼容性、供应链和回滚建议。'], ['生成变更总结', '请根据当前任务生成包含变更、测试、风险和未解决项的总结。']]
    : [['Read a startup failure', 'Read-only investigate why the project fails to start. Include evidence, impact, and next steps.'], ['Fix a bug and regress', 'Fix this bug in an isolated workspace, run regression tests, and report changed files.'], ['Review current changes', 'Review the current code changes, list risks and evidence, and do not modify code.'], ['Analyze logs', 'Analyze these logs and exceptions, then give the root cause and executable next steps.'], ['Browser feature test', 'Run an isolated browser feature test and record failed steps and screenshots.'], ['Check dependency risk', 'Read-only assess dependency upgrade risk, compatibility, supply chain, and rollback.'], ['Write a change summary', 'Summarize changes, tests, risks, and unresolved items for the current task.']];
  const activeProjectId = taskContext.project_id || detail?.project_id || currentConversation?.project_id || '';

  const recover = async () => {
    setLoading(true);
    try {
      await loadList();
      if (activeId) await loadDetail(activeId);
    } catch (reason) {
      setError(friendlyError(reason, language));
    }
  };

  const submit = async () => {
    const message = draft.trim(); if ((!message && !attachments.length) || running) return;
    setBusy(true); setError(''); setDraft('');
    try {
      const encodedAttachments = await Promise.all(attachments.map(encodeAttachment));
      const existingId = newConversation ? '' : activeId;
      const id = existingId || idForConversation();
      const assistantCount = detail?.messages.filter(item => item.role === 'assistant').length || 0;
      setPendingTurn({ conversationId: id, assistantCount, message });
      const accepted = existingId ? await api.sendMessage(id, message, encodedAttachments, taskContext) : await api.createConversation(message, id, encodedAttachments, taskContext);
      if (accepted.messages.filter(item => item.role === 'assistant').length > assistantCount) setPendingTurn(null);
      setAttachments([]); setNewConversation(false); setDetail(accepted); await loadList(); setActiveId(id);
    } catch (reason) { setPendingTurn(null); setDraft(message); setError(friendlyError(reason, language)); }
    finally { setBusy(false); }
  };
  const onSubmit = (event: FormEvent) => { event.preventDefault(); void submit(); };
  const onComposerKey = (event: KeyboardEvent<HTMLTextAreaElement>) => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); void submit(); } };
  const startNew = () => { setNewConversation(true); setActiveId(''); setDetail(null); setLastEvent(null); setRecentEvents([]); setPendingTurn(null); setDraft(''); setAttachments([]); setTaskContext({ mode: 'readonly' }); setFocusedTaskId(''); setSidePanelView('task'); setError(''); setWorkspaceView('conversations'); };
  const selectConversation = useCallback((id: string) => {
    setWorkspaceView('conversations');
    setSidePanelView('task');
    setNewConversation(false);
    setLastEvent(null);
    setRecentEvents([]);
    setPendingTurn(null);
    setActiveId(id);
  }, []);
  const conversationAction = async (action: string) => {
    if (!activeId) return;
    let body: Record<string, unknown> = {};
    if (action === 'rename') {
      const title = window.prompt(actions.rename, conversationDisplayTitle(detail, language));
      if (!title?.trim()) return;
      body = { title };
    }
    if (action === 'delete') {
      if (!window.confirm(`${actions.delete}: ${conversationDisplayTitle(detail, language)}?`)) return;
      body = { confirmed: true };
    }
    try {
      await api.conversationAction(activeId, action, body);
      if (action === 'delete') startNew();
      await loadList();
      if (action !== 'delete') await loadDetail(activeId);
    } catch (reason) {
      setError(friendlyError(reason, language));
    }
  };
  const taskAction = async (action: string) => {
    if (!currentTask?.task_id) return;
    const actionLabel = actions[action as keyof typeof actions] || action;
    if (['stop', 'cancel', 'retry'].includes(action) && !window.confirm(`${actionLabel}: ${currentTask.title || currentTask.task_id}?`)) return;
    setBusy(true);
    try {
      await api.taskAction(currentTask.task_id, action);
      await loadList();
      if (activeId) await loadDetail(activeId);
    } catch (reason) {
      setError(friendlyError(reason, language));
    } finally {
      setBusy(false);
    }
  };
  const bindConversationProject = async (projectId: string) => {
    if (!activeId || !projectId) return;
    try {
      await api.conversationAction(activeId, 'bind_project', { project_id: projectId });
      await loadList();
      await loadDetail(activeId);
    } catch (reason) {
      setError(friendlyError(reason, language));
    }
  };
  const chooseProject = (projectId: string) => {
    if (activeId && !newConversation) {
      void bindConversationProject(projectId);
      return;
    }
    setTaskContext(current => ({ ...current, project_id: projectId || undefined }));
  };
  const addAttachments = (files: FileList | null) => {
    const next = Array.from(files || []);
    if (next.some(file => file.size > 5 * 1024 * 1024)) {
      setError(language === 'zh' ? '单个附件不能超过 5 MiB。' : 'Each attachment must be 5 MiB or smaller.');
      return;
    }
    if (attachments.length + next.length > 4) {
      setError(language === 'zh' ? '每轮最多添加 4 个附件。' : 'A turn can include at most 4 attachments.');
      return;
    }
    setAttachments(current => [...current, ...next]);
    if (fileInputRef.current) fileInputRef.current.value = '';
  };
  const regenerate = async () => {
    if (!activeId || running) return;
    setBusy(true);
    try {
      const accepted = await api.regenerateConversation(activeId);
      setDetail(accepted);
      await loadList();
    } catch (reason) {
      setError(friendlyError(reason, language));
    } finally {
      setBusy(false);
    }
  };
  const openSearchResult = (result: SearchResult) => {
    if (result.kind === 'conversation') {
      selectConversation(result.id);
    } else if (result.kind === 'project') {
      chooseProject(result.id);
      setWorkspaceView('conversations');
    } else if (result.kind === 'task') {
      setFocusedTaskId(result.task_id || result.id);
      setSidePanelView('task');
      setWorkspaceView('conversations');
    } else {
      setFocusedTaskId(result.task_id || result.id);
      setSidePanelView('files');
      setWorkspaceView('conversations');
    }
  };

  return <div className="app-shell" data-running={running ? 'true' : 'false'} data-current-task-state={currentTask?.status || ''}>
    <aside className={`nav-panel ${navOpen ? '' : 'collapsed'}`}>
      <div className="brand-row"><div className="brand-mark"><Command size={18}/></div>{navOpen && <strong>Agent Workflow</strong>}<button className="icon-button end" data-control-id="navigation.collapse" onClick={() => setNavOpen(value => !value)} title={navOpen ? t.collapseNavigation : t.expandNavigation}>{navOpen ? <ChevronLeft/> : <ChevronRight/>}</button></div>
      {navOpen && <>
        <button className="new-button" data-control-id="conversation.create" onClick={startNew}><Plus size={17}/> {t.newConversation}</button>
        <label className="search"><Search size={15}/><input data-control-id="conversation.search" value={query} onChange={event => setQuery(event.target.value)} placeholder={t.search}/></label>
        <button className={`archive-toggle ${showArchived ? 'active' : ''}`} data-control-id="conversation.archive.toggle" onClick={() => setShowArchived(value => !value)}><Archive />{showArchived ? (language === 'zh' ? '返回活动会话' : 'Back to active') : (language === 'zh' ? '已归档会话' : 'Archived')}<span>{filtered.filter(item => !item.deleted && item.archived).length}</span></button>
        <div className="section-label">{showArchived ? (language === 'zh' ? '已归档' : 'Archived') : t.conversations} <span>{visibleConversations.length}</span></div>
        <VirtualConversationList conversations={visibleConversations} activeId={activeId} language={language} onSelect={selectConversation} resetKey={`${query}:${showArchived}`} />
        {!loading && query && !visibleConversations.length && <p className="list-empty">{t.noSearchResults}</p>}
        <div className="section-label project-section-label" data-control-id="navigation.projects"><span>{language === 'zh' ? '项目' : 'Projects'} <span>{projects.length}</span></span><button className="icon-button" data-control-id="navigation.projects.manage" onClick={() => { setSidePanelView('projects'); setActivityOpen(true); }} title={language === 'zh' ? '管理项目' : 'Manage projects'}><Plus size={15}/></button></div>
        <div className="project-list" data-control-id="navigation.projects.list">
          {projects.slice(0, 8).map(project => {
            const selected = (taskContext.project_id || detail?.project_id || currentConversation?.project_id) === project.project_id;
            return <button key={project.project_id} className={`project-button ${selected ? 'active' : ''}`} data-control-id={`project.select.${project.project_id}`} onClick={() => chooseProject(project.project_id)} title={project.name || project.project_id}><FolderGit2 size={15}/><span>{project.name || project.project_id}</span>{selected && <Check size={14}/>}</button>;
          })}
          {!projects.length && <p className="list-empty">{language === 'zh' ? '暂无已注册项目' : 'No registered projects'}</p>}
        </div>
      </>}
    </aside>

    <main className="app-main">
      <div className={`conversation-pane ${workspaceView === 'conversations' ? '' : 'view-hidden'}`}>
      <header className="topbar">
        <button className="icon-button mobile-only" data-control-id="navigation.mobile.open" onClick={() => setNavOpen(true)}><Menu/></button>
        <div><h1>{conversationDisplayTitle(detail, language)}</h1><p data-task-state={currentTask?.status || detail?.status || ''}><span className={`status-dot ${running ? 'running' : ''}`}/>{running ? t.running : statusLabel(currentTask?.status || detail?.status, language)}</p></div>
        <div className="top-actions">
          {activeId && !newConversation && <div className="conversation-actions">
            {!!projects.length && <select className="project-switcher" data-control-id="conversation.project.bind" value={detail?.project_id || ''} onChange={event => void bindConversationProject(event.target.value)} title={language === 'zh' ? '绑定项目' : 'Bind project'}>
              <option value="">{language === 'zh' ? '未绑定项目' : 'Unbound'}</option>
              {projects.map(project => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}
            </select>}
            <button className="icon-button" data-control-id="conversation.rename" onClick={() => void conversationAction('rename')} title={actions.rename}><Wrench/></button>
            <button className="icon-button" data-control-id={currentConversation?.pinned ? 'conversation.unpin' : 'conversation.pin'} onClick={() => void conversationAction(currentConversation?.pinned ? 'unpin' : 'pin')} title={currentConversation?.pinned ? actions.unpin : actions.pin}><Pin/></button>
            <button className="icon-button" data-control-id={currentConversation?.archived ? 'conversation.restore' : 'conversation.archive'} onClick={() => void conversationAction(currentConversation?.archived ? 'restore' : 'archive')} title={currentConversation?.archived ? actions.restore : actions.archive}><Archive/></button>
            <button className="icon-button" data-control-id="conversation.regenerate" onClick={() => void regenerate()} title={language === 'zh' ? '重新生成上一轮' : 'Regenerate last turn'}><RotateCcw/></button>
            <button className="icon-button danger" data-control-id="conversation.delete" onClick={() => void conversationAction('delete')} title={actions.delete}><Trash2/></button>
          </div>}
          <button className="language-button" data-control-id="preferences.language.toggle" onClick={() => setLanguage(value => value === 'zh' ? 'en' : 'zh')} title={t.switchLanguage}><Languages/>{language === 'zh' ? '中文' : 'EN'}</button>
          <div className="theme-switch" aria-label="Theme">
            <button data-control-id="preferences.theme.light" className={theme === 'light' ? 'active' : ''} onClick={() => setTheme('light')} title={t.lightTheme}><Sun/></button>
            <button data-control-id="preferences.theme.dark" className={theme === 'dark' ? 'active' : ''} onClick={() => setTheme('dark')} title={t.darkTheme}><Moon/></button>
            <button data-control-id="preferences.theme.system" className={theme === 'system' ? 'active text-button' : 'text-button'} onClick={() => setTheme('system')}>{t.systemTheme}</button>
          </div>
          <button className="icon-button" data-control-id="navigation.settings" onClick={() => setSidePanelView('settings')} title={t.settings}><Settings2 /></button>
          <button className="icon-button" data-control-id="activity.toggle" onClick={() => setActivityOpen(value => !value)} title={t.toggleActivityPanel}>{activityOpen ? <PanelRightClose/> : <PanelRightOpen/>}</button>
        </div>
      </header>
      {error && <div className="error-banner"><CircleAlert size={18}/><div><strong>{t.connectionIssue}</strong><span>{error}</span></div><button className="error-action" data-control-id="error.retry" onClick={() => void recover()} title={t.retry}>{t.retry}</button><button className="icon-button" data-control-id="error.copy" onClick={() => void navigator.clipboard?.writeText(error)} title={t.copyError}><Command/></button><button className="icon-button" data-control-id="error.dismiss" onClick={() => setError('')} title={t.dismiss}><X/></button></div>}
      <div className="transcript" ref={transcriptRef} onScroll={onTranscriptScroll}>
        {loading && !detail?.messages?.length ? <div className="loading-state"><i/><span>{t.loading}</span></div> : !detail?.messages?.length && <div className="empty-state"><div className="empty-icon"><Bot/></div><h2>{t.emptyTitle}</h2><p>{t.emptyBody}</p><div className="suggestions"><button data-control-id="conversation.suggestion.review" onClick={() => setDraft(t.reviewProjectPrompt)}>{t.reviewProject}</button><button data-control-id="conversation.suggestion.plan" onClick={() => setDraft(t.planChangePrompt)}>{t.planChange}</button>{taskTemplates.map(([label, prompt], index) => <button key={label} data-control-id={`conversation.template.${index}`} onClick={() => setDraft(prompt)}>{label}</button>)}</div></div>}
        <TranscriptMessages messages={detail?.messages || []} language={language} running={running} youLabel={t.you} workingLabel={t.working} />
        <ChatContextCard task={currentTask} running={running} language={language} lastEvent={lastEvent} actions={actions} onTaskAction={action => void taskAction(action)} onOpenFiles={() => setSidePanelView('files')} onOpenApprovals={() => setSidePanelView('approvals')} />
      </div>
      <form className="composer-wrap" onSubmit={onSubmit}>
        <div className="composer-options">
          <label className="composer-project"><FolderGit2 size={15}/><select data-control-id="conversation.project.select" aria-label={language === 'zh' ? '选择项目' : 'Select project'} value={activeProjectId} onChange={event => chooseProject(event.target.value)}><option value="">{language === 'zh' ? '选择项目' : 'Select project'}</option>{projects.map(project => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}</select></label>
          <div className="mode-switch" role="group" aria-label={language === 'zh' ? '执行模式' : 'Execution mode'}>
            {(['readonly', 'modify', 'review'] as const).map(mode => <button key={mode} type="button" data-control-id={`conversation.mode.${mode}`} className={taskContext.mode === mode ? 'active' : ''} onClick={() => setTaskContext(current => ({ ...current, mode }))}>{mode === 'readonly' ? (language === 'zh' ? '只读' : 'Read-only') : mode === 'modify' ? (language === 'zh' ? '允许修改' : 'Modify') : (language === 'zh' ? '审查变更' : 'Review')}</button>)}
          </div>
        </div>
        {!!attachments.length && <div className="attachment-list">{attachments.map((file, index) => <span key={`${file.name}-${index}`}><Paperclip/>{file.name}<small>{Math.ceil(file.size / 1024)} KiB</small><button type="button" data-control-id={`conversation.attachment.${index}.remove`} onClick={() => setAttachments(current => current.filter((_, itemIndex) => itemIndex !== index))} title={language === 'zh' ? '移除附件' : 'Remove attachment'}><X/></button></span>)}</div>}
        <div className="composer">
          <input ref={fileInputRef} className="hidden-file-input" data-control-id="conversation.attachment.input" type="file" multiple onChange={event => addAttachments(event.target.files)} />
          <button className="attach-button" data-control-id="conversation.attachment.open" type="button" onClick={() => fileInputRef.current?.click()} disabled={running} title={language === 'zh' ? '添加附件' : 'Add attachments'}><Paperclip/></button>
          <textarea data-control-id="conversation.composer" ref={composerRef} aria-label={t.messageLabel} value={draft} onChange={event => setDraft(event.target.value)} onKeyDown={onComposerKey} placeholder={t.composerPlaceholder} rows={1}/>
          {running ? (
            <button className="send-button stop-button" data-control-id="conversation.stop" type="button" disabled={!currentTask?.task_id} onClick={() => void taskAction('stop')} title={actions.stop}><Square/></button>
          ) : (
            <button className="send-button" data-control-id="conversation.send" type="submit" disabled={!draft.trim() && !attachments.length} title={t.sendMessage}><Send/></button>
          )}
        </div>
        <p>{t.composerHint}</p>
      </form>
      </div>
      <div className={`workspace-pane ${workspaceView === 'conversations' ? 'view-hidden' : ''}`}>
        {[...visitedProductViews].map(view => <div className={view === workspaceView ? '' : 'view-hidden'} key={view}><ProductPanel view={view} visible={view === workspaceView} activeTaskId={focusedTaskId || currentTask?.task_id || ''} tasks={tasks} language={language} onSelectConversation={selectConversation} onOpenResult={openSearchResult} onRefresh={loadList} onProjectsChanged={() => void loadList()} onCreateTask={(context = { mode: 'readonly' }) => { setTaskContext(context); setWorkspaceView('conversations'); startNew(); }} onOpenApprovals={() => setSidePanelView('approvals')} onOpenFiles={() => setSidePanelView('files')} /></div>)}
      </div>
    </main>

    {workspaceView === 'conversations' && activityOpen && <aside className="activity-panel">
      <div className="activity-title">
        <div><Activity size={18}/><strong>{t.taskActivity}</strong></div>
        <div className="context-tabs" role="tablist">
          <button className={sidePanelView === 'task' ? 'active' : ''} data-control-id="context.task" onClick={() => setSidePanelView('task')} title={language === 'zh' ? '当前对话' : 'Current chat'}><Activity size={14}/></button>
          <button className={sidePanelView === 'files' ? 'active' : ''} data-control-id="context.files" onClick={() => setSidePanelView('files')} title={language === 'zh' ? '变更与 Diff' : 'Changes and Diff'}><FileCode2 size={14}/></button>
          <button className={sidePanelView === 'terminal' ? 'active' : ''} data-control-id="context.terminal" onClick={() => setSidePanelView('terminal')} title={language === 'zh' ? '终端' : 'Terminal'}><TerminalSquare size={14}/></button>
          <button className={sidePanelView === 'approvals' ? 'active' : ''} data-control-id="context.approvals" onClick={() => setSidePanelView('approvals')} title={language === 'zh' ? '审批' : 'Approvals'}><ShieldCheck size={14}/></button>
          <button className={sidePanelView === 'projects' ? 'active' : ''} data-control-id="context.projects" onClick={() => setSidePanelView('projects')} title={language === 'zh' ? '项目' : 'Projects'}><FolderGit2 size={14}/></button>
        </div>
        <button className="icon-button" data-control-id="activity.close" onClick={() => setActivityOpen(false)} title={t.toggleActivityPanel}><X/></button>
      </div>
      {sidePanelView !== 'task' ? <ProductPanel view={sidePanelView} visible={true} activeTaskId={focusedTaskId || currentTask?.task_id || ''} tasks={tasks} language={language} onSelectConversation={selectConversation} onOpenResult={openSearchResult} onRefresh={loadList} onProjectsChanged={() => void loadList()} onOpenApprovals={() => setSidePanelView('approvals')} onOpenFiles={() => setSidePanelView('files')} /> : <>
      <div className={`stream-status ${streamConnected ? 'connected' : ''}`}>{streamConnected ? <Wifi/> : <WifiOff/>}<span>{streamConnected ? t.liveUpdates : t.reconnecting}</span></div>
      <section>
        <span className="eyebrow">{t.currentTask}</span>
        {currentTask ? <>
          <h3>{displayTitle(pendingTurn?.message || currentTask.title, t.conversationTask)}</h3>
          <div className="task-status" data-task-state={currentTask.status || ''}><span className={`status-dot ${running ? 'running' : ''}`}/>{running ? t.running : statusLabel(currentTask.status, language)}</div>
          <div className="task-actions">
            {running && <>
              <button data-control-id="task.pause" onClick={() => void taskAction('pause')} title={actions.pause}><Pause/>{actions.pause}</button>
              <button data-control-id="task.stop" onClick={() => void taskAction('stop')} title={actions.stop}><Square/>{actions.stop}</button>
              <button className="danger" data-control-id="task.cancel" onClick={() => void taskAction('cancel')} title={actions.cancel}><Ban/>{actions.cancel}</button>
            </>}
            {String(currentTask.status) === 'needs_human' && <>
              <button data-control-id="task.resume" onClick={() => void taskAction('resume')} title={actions.resume}><Play/>{actions.resume}</button>
              <button data-control-id="task.approve" onClick={() => void taskAction('approve')} title={actions.approve}><Check/>{actions.approve}</button>
              <button className="danger" data-control-id="task.reject" onClick={() => void taskAction('reject')} title={actions.reject}><X/>{actions.reject}</button>
            </>}
            {String(currentTask.status) === 'failed' && <button data-control-id="task.retry" onClick={() => void taskAction('retry')} title={actions.retry}><RefreshCw/>{actions.retry}</button>}
            {currentTask.repair_required && <button data-control-id="task.repair" onClick={() => void taskAction('repair')} title={actions.repair}><Wrench/>{actions.repair}</button>}
          </div>
          <details className="technical-details"><summary>{t.technicalDetails}</summary><dl>
            <div><dt>{t.backendModel}</dt><dd>{currentConversation?.backend_used || 'Codex SDK'}</dd></div>
            <div><dt>{t.stage}</dt><dd>{naturalStage(currentTask.current_stage, language)}</dd></div>
            <div><dt>{t.taskId}</dt><dd>{currentTask.task_id}</dd></div>
          </dl></details>
        </> : <p className="muted">{t.noActiveTask}</p>}
      </section>
      <section>
        <span className="eyebrow">{t.latestActivity}</span>
        {recentEvents.length ? <div className="event-list">{recentEvents.map((event, index) => <div className="event-summary" key={`${String(event.event_id || event.created_at || '')}-${index}`}><strong>{t.workflowUpdate}</strong><p>{localizedActivity(event.message, language, t.workflowChanged)}</p><small>{event.created_at ? new Date(String(event.created_at)).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US') : ''}</small></div>)}</div> : lastEvent ? <div className="event-summary"><strong>{t.workflowUpdate}</strong><p>{localizedActivity(lastEvent.message, language, t.workflowChanged)}</p></div> : <p className="muted">{t.noActivity}</p>}
      </section>
      </>}
    </aside>}
  </div>;
}
