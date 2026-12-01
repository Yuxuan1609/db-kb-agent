import { useCallback, useEffect, useRef, useState } from 'react';
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  Activity,
  ArrowUpRight,
  ChevronDown,
  ChevronsDownUp,
  ChevronsUpDown,
  FilePlus2,
  Layers,
  Paperclip,
  Pause,
  Send,
  Settings,
  Square,
  Trash2,
  Undo2,
} from 'lucide-react';
import { KB, json, request } from '../api/http';
import type { AssetRef } from '../model';
import {
  TERMINAL,
  answerRefs,
  hostDate,
  mergeStreamMessage,
  parseExtra,
  statusLabel,
  type StreamTurn,
} from './hostModel';
import QaDialog from './QaDialog';
import SettingsDialog from './SettingsDialog';
import WorkPanel, { type WorkTab } from './WorkPanel';
import './host.css';
import '../workspace.css';

type Row = Record<string, any>;

export type ChatProps = {
  sessionId: string;
  onSession: (id: string) => void;
  onNavigateAsset: (ref: AssetRef) => void;
  catalogId: string;
  catalogFingerprint: string;
  catalogRoot: string;
  assetIndex: Record<string, AssetRef>;
  draft?: string;
  onDraftSent?: () => void;
  catalogListing?: Row[];
  onRequestCatalogSwitch?: (catalogRoot: string) => void;
  atlasHref?: string;
  pendingQaCount?: number;
  publicationApproval?: string;
  onRefreshInbox?: () => void;
  theme?: string;
  onToggleTheme?: () => void;
  initialWorkTab?: WorkTab | null;
  onInitialWorkTabConsumed?: () => void;
};

const TOOL_NAMES: Record<string, string> = {
  terminal: '终端命令',
  read_file: '读取文件',
  write_file: '写入文件',
  grep: '文本搜索',
  edit: '编辑文件',
  custom_subagent: '委派子代理',
  check_task: '检查后台任务',
  collect_tasks: '领取后台结果',
  ask_user: '向用户提问',
  catalog_builder: '准备目录材料',
  catalog_finalize: '执行目录后处理',
  db_kb_sync: '同步/切换知识目录',
  db_kb_get_catalog: '读取知识目录',
  db_kb_get_domain: '读取业务域',
  db_kb_get_node: '读取数据对象',
  db_kb_get_edge: '读取关系边',
  db_kb_get_text: '读取文本与脚本',
  db_kb_search: '检索知识资产',
  db_kb_get_lineage_context: '查询血缘上下文',
  db_kb_inspect_script: '精读登记脚本',
  db_kb_mutate_catalog: '维护目录约定',
  db_kb_mutate_domain: '维护业务域索引',
  db_kb_mutate_node: '修订数据对象',
  db_kb_mutate_edge: '修订关系边',
  db_kb_mutate_text: '修订文本资产',
  db_kb_waterfall_check: '下游瀑布核验',
  db_kb_probe_source: '探测原始材料',
  db_kb_sql_outline: '提取 SQL 骨架',
  db_kb_read_doc: '读取源文档',
};

function CatalogNotice({ id }: { id: string }) {
  const [notice, setNotice] = useState<Row | null>(null);
  useEffect(() => {
    let active = true;
    setNotice(null);
    void request(`/api/tool-calls/${encodeURIComponent(id)}?field=result&offset=0&limit=12000`)
      .then(reply => {
        const data = JSON.parse(reply.text);
        if (active && data && (data.material_warning || data.todo_path)) setNotice(data);
      }).catch(() => { /* Older hosts may only have the ordinary call trace. */ });
    return () => { active = false; };
  }, [id]);
  if (!notice) return null;
  return <div className="ws-notice">
    {notice.material_warning && <p role="alert">{notice.material_warning}</p>}
    {notice.todo_path && <>
      <strong>分片 TODO · {notice.todo_done} / {notice.todo_total} 已完成</strong>
      <ul>{(notice.next_todos || []).map((line: string) => <li key={line}>{line}</li>)}</ul>
      <small>完整清单　{notice.todo_path}</small>
    </>}
  </div>;
}

export function ToolCall({ call, collapseSeq = 0 }: { call: Row; collapseSeq?: number }) {
  const [open, setOpen] = useState(false);
  const [field, setField] = useState<'arguments' | 'result'>('result');
  const [page, setPage] = useState<Row>({ text: '' });
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const ticket = useRef(0);

  useEffect(() => {
    setOpen(false);
  }, [collapseSeq]);

  async function load(nextField: 'arguments' | 'result' = field, offset = 0) {
    const current = ++ticket.current;
    setBusy(true);
    setError('');
    try {
      const p = await request(
        `/api/tool-calls/${encodeURIComponent(call.id)}?field=${nextField}&offset=${offset}&limit=12000`,
      );
      if (current === ticket.current) {
        setPage((old: Row) => ({ ...p, text: offset ? old.text + p.text : p.text }));
      }
    } catch (e) {
      if (current === ticket.current) setError(String(e));
    } finally {
      if (current === ticket.current) setBusy(false);
    }
  }

  return (
    <div className="chat-tool">
      <button
        className="chat-tool-heading"
        aria-expanded={open}
        onClick={() => {
          const next = !open;
          setOpen(next);
          if (next) void load();
        }}
      >
        <ChevronDown size={14} />
        <span>{TOOL_NAMES[call.name] || call.name}</span>
        <small>{statusLabel(call.status)}</small>
        {call.duration_ms != null && <small>{(call.duration_ms / 1000).toFixed(1)}s</small>}
      </button>
      {call.status === 'done' && ['catalog_builder', 'catalog_finalize'].includes(call.name) &&
        <CatalogNotice id={call.id} />}
      {open && (
        <div className="chat-tool-payload">
          <div className="host-actions">
            <button
              className={field === 'arguments' ? 'active' : ''}
              onClick={() => {
                setField('arguments');
                void load('arguments');
              }}
            >
              参数
            </button>
            <button
              className={field === 'result' ? 'active' : ''}
              onClick={() => {
                setField('result');
                void load('result');
              }}
            >
              结果
            </button>
          </div>
          {error && <p role="alert">{error}</p>}
          <pre>{page.text || (busy ? '加载中…' : '暂无内容')}</pre>
          {page.next_offset != null && (
            <button disabled={busy} onClick={() => void load(field, page.next_offset)}>
              继续读取（{page.text.length}/{page.total_chars} 字符）
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function ChatToolCalls({ rows, collapseSeq }: { rows: Row[]; collapseSeq: number }) {
  const parents = new Set(rows.filter(call => call.name === 'custom_subagent' && !call.parent_record_id).map(call => call.id));
  const children = new Map<string, Row[]>();
  for (const call of rows) {
    if (call.parent_record_id && parents.has(call.parent_record_id)) {
      const siblings = children.get(call.parent_record_id) || [];
      siblings.push(call);
      children.set(call.parent_record_id, siblings);
    }
  }
  return rows.filter(call => !children.has(call.parent_record_id)).map(call => (
    <div key={call.id}>
      <ToolCall call={call} collapseSeq={collapseSeq} />
      {children.has(call.id) && (
        <details className="chat-unbound-tools" key={collapseSeq}>
          <summary>子代理工具活动（{children.get(call.id)!.length}）</summary>
          {children.get(call.id)!.map(child => <ToolCall key={child.id} call={child} collapseSeq={collapseSeq} />)}
        </details>
      )}
    </div>
  ));
}

function ReasoningBlock({ text, collapseSeq }: { text: string; collapseSeq: number }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    setOpen(false);
  }, [collapseSeq]);
  return (
    <details
      className="chat-reasoning"
      open={open}
      onToggle={e => setOpen((e.currentTarget as HTMLDetailsElement).open)}
    >
      <summary>思考过程</summary>
      <div className="chat-reasoning-body">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown>
      </div>
    </details>
  );
}

function ProcessFold({
  hasReasoning,
  toolCount,
  collapseSeq,
  children,
}: {
  hasReasoning: boolean;
  toolCount: number;
  collapseSeq: number;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    setOpen(false);
  }, [collapseSeq]);
  const summaryParts = [
    hasReasoning ? '思考过程' : '',
    toolCount > 0 ? `${toolCount} 次工具调用` : '',
  ].filter(Boolean);
  return (
    <details
      className="chat-process-fold"
      open={open}
      onToggle={e => setOpen((e.currentTarget as HTMLDetailsElement).open)}
    >
      <summary>已收起：{summaryParts.join(' · ')}</summary>
      <div className="chat-process-fold-body">{children}</div>
    </details>
  );
}

function formatTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '0';
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, '')}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1).replace(/\.0$/, '')}k`;
  return String(Math.round(n));
}

function clamp(v: number, min: number, max: number) {
  return Math.max(min, Math.min(max, v));
}

const HIDDEN_USER_COMMANDS = new Set(['cut', 'head']);

export default function Chat(props: ChatProps) {
  const {
    sessionId,
    onSession,
    catalogId,
    catalogFingerprint,
    catalogRoot,
    assetIndex,
    onNavigateAsset,
    catalogListing = [],
    onRequestCatalogSwitch,
    atlasHref = '#/atlas',
    pendingQaCount = 0,
    publicationApproval,
    onRefreshInbox,
    theme = 'light',
    onToggleTheme,
    initialWorkTab,
    onInitialWorkTabConsumed,
  } = props;

  const catalogSnapshot = JSON.stringify([catalogId, catalogRoot, catalogFingerprint]);

  // Layout & panel states (matching cognitive-agent 3-pane IDE shell)
  const [sessionsWidth, setSessionsWidth] = useState(() =>
    clamp(Number(localStorage.getItem('workbench.sessionsWidth') || 232), 190, 420),
  );
  const [workWidth, setWorkWidth] = useState(() =>
    clamp(Number(localStorage.getItem('workbench.workWidth') || 400), 300, 680),
  );
  const [composerHeight, setComposerHeight] = useState<number | null>(null);
  const [navOpen, setNavOpen] = useState(false);
  const [workOpen, setWorkOpen] = useState(false);
  const [workTab, setWorkTab] = useState<WorkTab>('tasks');
  const [inspectedAsset, setInspectedAsset] = useState<AssetRef | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [qaOpen, setQaOpen] = useState(false);
  useEffect(() => {
    if (publicationApproval) setQaOpen(true);
  }, [publicationApproval]);

  // Session & conversation states
  const [sessions, setSessions] = useState<Row[]>([]);
  const [activeId, setActiveId] = useState('');
  const [session, setSession] = useState<Row>({});
  const [newSessionName, setNewSessionName] = useState('');
  const [checkedSessions, setCheckedSessions] = useState<Set<string>>(new Set());

  const [messages, setMessages] = useState<Row[]>([]);
  const [messageLimit, setMessageLimit] = useState(50);
  const [hasMore, setHasMore] = useState(false);
  const [tasks, setTasks] = useState<Row[]>([]);
  const [queue, setQueue] = useState<Row[]>([]);
  const [editingQueueId, setEditingQueueId] = useState('');
  const [editingQueueText, setEditingQueueText] = useState('');
  const [calls, setCalls] = useState<Row[]>([]);
  const [callLimit, setCallLimit] = useState(100);
  const [callTotal, setCallTotal] = useState(0);

  // Process folding & live token usage state
  const [processCollapsed, setProcessCollapsed] = useState(
    () => localStorage.getItem('workbench.processCollapsed') === '1',
  );
  const [collapseSeq, setCollapseSeq] = useState(0);
  const [unboundOpen, setUnboundOpen] = useState(false);
  const [liveUsage, setLiveUsage] = useState<Row | null>(null);
  const [tokenPopoverOpen, setTokenPopoverOpen] = useState(false);

  // Composer & slash-command completion state
  const [input, setInput] = useState('');
  const [attachments, setAttachments] = useState<Row[]>([]);
  const [pathOpen, setPathOpen] = useState(false);
  const [path, setPath] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [turns, setTurns] = useState<StreamTurn[]>([]);
  const [follow, setFollow] = useState(true);

  const [commands, setCommands] = useState<Row[] | null>(null);
  const [cmdIndex, setCmdIndex] = useState(0);
  const loadingCommands = useRef(false);

  const [resolvedCache, setResolvedCache] = useState<{ snapshot: string; refs: Record<string, AssetRef> }>({
    snapshot: catalogSnapshot,
    refs: {},
  });
  const resolvedRefs = resolvedCache.snapshot === catalogSnapshot ? resolvedCache.refs : {};

  const scrollRef = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const live = useRef(new Map<string, { source: EventSource; seq: number; turns: Map<string, StreamTurn> }>());
  const replayUnavailable = useRef(new Set<string>());
  const sidRef = useRef(sessionId);
  sidRef.current = sessionId;
  const limitRef = useRef(messageLimit);
  limitRef.current = messageLimit;
  const callsLimitRef = useRef(callLimit);
  callsLimitRef.current = callLimit;
  const refreshRef = useRef<() => Promise<void>>(async () => {});

  useEffect(() => {
    setUnboundOpen(false);
  }, [collapseSeq, processCollapsed]);

  useEffect(() => {
    setInspectedAsset(null);
  }, [catalogSnapshot]);

  // Handle deep-linked work tab (e.g. #/ops)
  useEffect(() => {
    if (initialWorkTab) {
      setWorkTab(initialWorkTab);
      setWorkOpen(true);
      onInitialWorkTabConsumed?.();
    }
  }, [initialWorkTab, onInitialWorkTabConsumed]);

  async function act(fn: () => Promise<unknown>) {
    setError('');
    try {
      await fn();
      await refreshRef.current();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const refreshSessions = useCallback(async () => {
    const data = await request('/api/sessions');
    setSessions(data.sessions || []);
    setActiveId(data.active_id || '');
  }, []);

  async function refresh() {
    const sid = sessionId;
    if (!sid) {
      await refreshSessions();
      return;
    }
    const query = new URLSearchParams({ limit: String(limitRef.current) });
    const readCalls = async () => {
      const result: Row = { calls: [], total: 0 };
      for (let offset = 0; offset < callsLimitRef.current; offset += 200) {
        const page = await request(
          `/api/tool-calls?session_id=${sid}&offset=${offset}&limit=${Math.min(200, callsLimitRef.current - offset)}`,
        );
        result.calls.push(...page.calls);
        result.total = page.total;
        if (result.calls.length >= page.total) break;
      }
      return result;
    };
    const [s, m, t, q, c] = await Promise.all([
      request(`/api/sessions/${sid}`),
      request(`/api/sessions/${sid}/messages?${query}`),
      request(`/api/sessions/${sid}/tasks`),
      request(`/api/sessions/${sid}/queue`),
      readCalls(),
    ]);
    if (sidRef.current !== sid) return;
    setSession(s);
    setMessages(m.messages || []);
    setHasMore(!!m.has_more);
    setTasks(t.tasks || []);
    setQueue(q.items || []);
    setCalls(c.calls || []);
    setCallTotal(c.total || 0);
    const activeTop = (t.tasks || []).filter((x: Row) => x.type === 'top' && x.status === 'running');
    if (activeTop.length === 0) setLiveUsage(null);
    for (const task of [...activeTop, ...(q.items || [])]) {
      openStream(task.id || task.task_id, sid);
    }
  }
  refreshRef.current = refresh;

  function publishTurns() {
    setTurns([...live.current.values()].flatMap(s => [...s.turns.values()]));
  }

  function openStream(taskId: string, sid: string) {
    if (!taskId || live.current.has(taskId) || replayUnavailable.current.has(taskId)) return;
    const source = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/events`);
    const stream = { source, seq: 0, turns: new Map<string, StreamTurn>() };
    live.current.set(taskId, stream);
    const accept = (ev: MessageEvent) => {
      if (sidRef.current !== sid) return false;
      const seq = Number(ev.lastEventId || 0);
      if (seq && seq <= stream.seq) return false;
      if (seq) stream.seq = seq;
      return true;
    };
    for (const kind of ['token', 'reasoning']) {
      source.addEventListener(kind, event => {
        const ev = event as MessageEvent;
        if (!accept(ev)) return;
        try {
          const d = JSON.parse(ev.data);
          if (d.layer !== 'l0_5_1' || typeof d.delta !== 'string') return;
          const key = d.turn_id || 'legacy';
          const turn = stream.turns.get(key) || {
            taskId,
            turnId: key,
            messageId: d.message_id,
            text: '',
            reasoning: '',
          };
          if (d.message_id) turn.messageId = d.message_id;
          if (kind === 'token') turn.text += d.delta;
          else turn.reasoning += d.delta;
          stream.turns.set(key, turn);
          publishTurns();
        } catch {
          /* Ignore malformed diagnostics. */
        }
      });
    }
    const close = () => {
      source.close();
      live.current.delete(taskId);
      publishTurns();
      void refreshRef.current().catch(e => setError(String(e)));
    };
    source.addEventListener('status', event => {
      const ev = event as MessageEvent;
      if (!accept(ev)) return;
      try {
        const d = JSON.parse(ev.data);
        if (TERMINAL.has(d.status) || d.rolled_back) close();
        else void refreshRef.current().catch(() => {});
      } catch {}
    });
    source.addEventListener('sub_progress', event => {
      if (accept(event as MessageEvent)) void refreshRef.current().catch(() => {});
    });
    source.addEventListener('usage', event => {
      const ev = event as MessageEvent;
      if (!accept(ev)) return;
      try {
        setLiveUsage(JSON.parse(ev.data));
        void request(`/api/sessions/${sid}`)
          .then(s => {
            if (sidRef.current === sid) setSession(s);
          })
          .catch(() => {});
      } catch {}
    });
    source.addEventListener('replay_unavailable', () => {
      replayUnavailable.current.add(taskId);
      setNotice('实时事件已过期，已恢复持久化对话。');
      close();
    });
    source.onerror = () => {
      if (source.readyState === EventSource.CLOSED) {
        replayUnavailable.current.add(taskId);
        close();
      }
    };
  }

  useEffect(() => {
    void refreshSessions().catch(e => setError(String(e)));
  }, [refreshSessions]);

  useEffect(() => {
    live.current.forEach(s => s.source.close());
    live.current.clear();
    replayUnavailable.current.clear();
    setSession({});
    setLiveUsage(null);
    setTokenPopoverOpen(false);
    setTurns([]);
    setMessages([]);
    setTasks([]);
    setQueue([]);
    setCalls([]);
    setMessageLimit(50);
    limitRef.current = 50;
    setAttachments([]);
    setError('');
    setFollow(true);
    void refresh().catch(e => setError(String(e)));
    const timer = setInterval(() => {
      void refreshRef.current().catch(e => setError(String(e)));
      void refreshSessions().catch(() => {});
    }, 3500);
    return () => {
      clearInterval(timer);
      live.current.forEach(s => s.source.close());
      live.current.clear();
    };
  }, [sessionId]);

  useEffect(() => {
    if (props.draft !== undefined) {
      setInput(props.draft);
      inputRef.current?.focus();
    }
  }, [props.draft]);

  // Lazy load slash commands only when user types `/`
  useEffect(() => {
    if (!input.startsWith('/') || commands !== null || loadingCommands.current) return;
    loadingCommands.current = true;
    void request('/api/commands')
      .then(list => setCommands(Array.isArray(list) ? list : []))
      .catch(() => setCommands([]))
      .finally(() => {
        loadingCommands.current = false;
      });
  }, [input, commands]);

  const slashPrefix = /^\/([^\s]*)$/.exec(input)?.[1]?.toLowerCase();
  const matchingCommands =
    slashPrefix !== undefined && commands
      ? commands.filter(
          c =>
            !HIDDEN_USER_COMMANDS.has(String(c.name || '').toLowerCase()) &&
            String(c.name || '').toLowerCase().startsWith(slashPrefix),
        )
      : [];

  useEffect(() => {
    setCmdIndex(0);
  }, [slashPrefix]);

  // Resolve [[asset_id]] mentions against active Catalog snapshot
  const mentionedIds = [
    ...new Set(
      messages.flatMap(m =>
        Array.from(
          String(m.content || '').matchAll(/\[\[((?:node|edge|text|script|dom)_[^\]\n#]+)(?:#[^\]\n]*)?\]\]/g),
          match => match[1],
        ),
      ),
    ),
  ]
    .sort()
    .join('|');

  useEffect(() => {
    let cancelled = false;
    const abort = new AbortController();
    setResolvedCache(old => (old.snapshot === catalogSnapshot ? old : { snapshot: catalogSnapshot, refs: {} }));
    void (async () => {
      if (!catalogId || !catalogFingerprint || !mentionedIds) return;
      const status = await request(`${KB}/status`, { signal: abort.signal });
      if (
        cancelled ||
        status.catalog_id !== catalogId ||
        status.catalog_root !== catalogRoot ||
        status.catalog_fingerprint !== catalogFingerprint
      ) {
        return;
      }
      for (const id of mentionedIds.split('|')) {
        if (cancelled) return;
        if (assetIndex[id] || resolvedRefs[id]) continue;
        const kind: AssetRef['kind'] = id.startsWith('node_')
          ? 'node'
          : id.startsWith('edge_')
            ? 'edge'
            : id.startsWith('dom_')
              ? 'domain'
              : 'text';
        try {
          const value = await request(
            `${KB}/view/${kind}/${encodeURIComponent(id)}?expected_catalog_fingerprint=${encodeURIComponent(
              catalogFingerprint,
            )}`,
            { signal: abort.signal },
          );
          if (cancelled || value.catalog_id !== catalogId || value.catalog_fingerprint !== status.catalog_fingerprint) {
            continue;
          }
          const ref: AssetRef = {
            catalog_id: catalogId,
            kind,
            id,
            title: value.title || value.identity?.title || value.identity?.name || id,
          };
          setResolvedCache(old => ({
            snapshot: catalogSnapshot,
            refs: { ...(old.snapshot === catalogSnapshot ? old.refs : {}), [id]: ref },
          }));
        } catch {
          /* Unresolved IDs remain plain text, never fabricated links. */
        }
      }
    })().catch(() => {});
    return () => {
      cancelled = true;
      abort.abort();
    };
  }, [catalogSnapshot, mentionedIds]);

  useEffect(() => {
    if (follow && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, turns, follow]);

  // Alt+End shortcut to jump to latest message
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if (ev.altKey && ev.key === 'End') {
        setFollow(true);
        scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  async function createSessionInline() {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const s = await request('/api/sessions', json({ name: newSessionName.trim() }));
      setNewSessionName('');
      await refreshSessions();
      onSession(s.id);
      setNavOpen(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function deleteSelectedSessions() {
    const targets = checkedSessions.size > 0 ? [...checkedSessions] : sessionId ? [sessionId] : [];
    if (!targets.length) return;
    const msg =
      checkedSessions.size > 0
        ? `确定删除已勾选的 ${targets.length} 个会话及其对话记录？`
        : `确定删除当前查看的会话「${session.name || sessionId}」？`;
    if (!window.confirm(msg)) return;
    await act(async () => {
      for (const id of targets) {
        await request(`/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' });
      }
      setCheckedSessions(new Set());
      if (targets.includes(sessionId)) {
        onSession('');
        setSession({});
      }
      await refreshSessions();
    });
  }

  async function submit() {
    if (busy || (!input.trim() && !attachments.length)) return;
    setBusy(true);
    setError('');
    try {
      const result = await request(
        '/api/messages',
        json({
          session_id: sessionId || undefined,
          content: input,
          attachments: attachments.map(a => a.path),
        }),
      );
      setInput('');
      setAttachments([]);
      setFollow(true);
      props.onDraftSent?.();
      if (result.session_id && result.session_id !== sessionId) onSession(result.session_id);
      if (result.command) setNotice(result.command.message);
      else if (result.task_id) openStream(result.task_id, result.session_id);
      await refreshSessions();
      await refreshRef.current();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function upload(files: FileList | null) {
    if (!files?.length) return;
    setBusy(true);
    try {
      let sid = sessionId;
      if (!sid) {
        const s = await request('/api/sessions', json({ name: '附件问答' }));
        sid = s.id;
        onSession(sid);
        await refreshSessions();
      }
      const rows: Row[] = [];
      for (const file of Array.from(files)) {
        rows.push(
          await request(`/api/sessions/${sid}/uploads?filename=${encodeURIComponent(file.name)}`, {
            method: 'POST',
            body: file,
            headers: { 'Content-Type': 'application/octet-stream' },
          }),
        );
      }
      setAttachments(old => [...old, ...rows]);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  }

  function applyCommandOption(cmd: Row) {
    const hasArg = String(cmd.usage || '').includes(' ');
    setInput(`/${cmd.name}${hasArg ? ' ' : ''}`);
    inputRef.current?.focus();
  }

  function handleInputKeyDown(e: ReactKeyboardEvent<HTMLTextAreaElement>) {
    if (matchingCommands.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        setCmdIndex(i => (i + 1) % matchingCommands.length);
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        setCmdIndex(i => (i - 1 + matchingCommands.length) % matchingCommands.length);
        return;
      }
      if (e.key === 'Tab') {
        e.preventDefault();
        applyCommandOption(matchingCommands[cmdIndex] || matchingCommands[0]);
        return;
      }
      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
        const exact = matchingCommands.find(c => `/${c.name}` === input.trim().toLowerCase());
        if (!exact) {
          e.preventDefault();
          applyCommandOption(matchingCommands[cmdIndex] || matchingCommands[0]);
          return;
        }
      }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void submit();
    }
  }

  // Draggable splitter helpers
  function startSessionsResize(ev: ReactPointerEvent<HTMLDivElement>) {
    ev.preventDefault();
    const startX = ev.clientX;
    const startW = sessionsWidth;
    const move = (m: PointerEvent) => {
      const next = clamp(startW + (m.clientX - startX), 190, 420);
      setSessionsWidth(next);
      localStorage.setItem('workbench.sessionsWidth', String(next));
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  }

  function startWorkResize(ev: ReactPointerEvent<HTMLDivElement>) {
    ev.preventDefault();
    const startX = ev.clientX;
    const startW = workWidth;
    const move = (m: PointerEvent) => {
      const next = clamp(startW - (m.clientX - startX), 300, 680);
      setWorkWidth(next);
      localStorage.setItem('workbench.workWidth', String(next));
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  }

  function startComposerResize(ev: ReactPointerEvent<HTMLDivElement>) {
    ev.preventDefault();
    const footer = document.getElementById('composer');
    const startY = ev.clientY;
    const startH = composerHeight ?? footer?.getBoundingClientRect().height ?? 196;
    const move = (m: PointerEvent) => {
      setComposerHeight(clamp(startH - (m.clientY - startY), 180, 500));
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  }

  function handleAssetClick(ref: AssetRef) {
    setInspectedAsset(ref);
    setWorkTab('assets');
    setWorkOpen(true);
  }

  function toggleProcessCollapsed() {
    setProcessCollapsed(prev => {
      const next = !prev;
      localStorage.setItem('workbench.processCollapsed', next ? '1' : '0');
      return next;
    });
    setCollapseSeq(s => s + 1);
  }

  const running = tasks.find(t => t.type === 'top' && t.status === 'running');
  const latestTask = [...messages].reverse().find(m => m.role === 'user' && m.task_id)?.task_id;
  const shownMessages = messages.filter(m => m.role !== 'tool').map(m => mergeStreamMessage(m, turns));
  const unpersisted = turns.filter(
    t =>
      !messages.some(
        m => m.id === t.messageId || (m.task_id === t.taskId && parseExtra(m.extra).stream_turn_id === t.turnId),
      ),
  );

  // Prominent Token Usage Counter calculation
  const baseUsage: Row = session.token_usage || {};
  const contextLimit = Number(baseUsage.context_limit || 1_000_000);
  const compactRatio = Number(baseUsage.compact_trigger_ratio || 0.7);
  const contextTokens =
    liveUsage && (liveUsage.layer === 'l1' || liveUsage.layer === 'l0_5_1') && Number(liveUsage.prompt_tokens) > 0
      ? Number(liveUsage.prompt_tokens) + Number(liveUsage.completion_tokens || 0)
      : Number(baseUsage.context_tokens || 0);
  const totalTokens = Math.max(
    Number(baseUsage.total_tokens || 0),
    liveUsage ? Number(liveUsage.total_prompt_tokens || 0) + Number(liveUsage.total_completion_tokens || 0) : 0,
  );
  const lastPromptTokens =
    liveUsage && Number(liveUsage.prompt_tokens) > 0
      ? Number(liveUsage.prompt_tokens)
      : Number(baseUsage.last_prompt_tokens || 0);
  const lastCompletionTokens =
    liveUsage && Number(liveUsage.prompt_tokens) > 0
      ? Number(liveUsage.completion_tokens || 0)
      : Number(baseUsage.last_completion_tokens || 0);
  const totalPromptTokens = Math.max(
    Number(baseUsage.total_prompt_tokens || 0),
    liveUsage ? Number(liveUsage.total_prompt_tokens || 0) : 0,
  );
  const totalCompletionTokens = Math.max(
    Number(baseUsage.total_completion_tokens || 0),
    liveUsage ? Number(liveUsage.total_completion_tokens || 0) : 0,
  );
  const callCount = Math.max(Number(baseUsage.call_count || 0), liveUsage ? Number(liveUsage.calls || 0) : 0);
  const contextPct = contextLimit > 0 ? Math.min(100, (contextTokens / contextLimit) * 100) : 0;
  const meterLevel =
    contextPct >= compactRatio * 100 ? 'warn' : contextPct >= compactRatio * 75 ? 'elevated' : 'normal';

  const visibleMessageIds = new Set(shownMessages.map(message => message.id));
  const unboundCalls = calls.filter(call => !visibleMessageIds.has(call.message_id));
  const messageBody = (m: Row) => {
    const refs = answerRefs(String(m.content || ''), catalogId, { ...assetIndex, ...resolvedRefs });
    const msgCalls = calls.filter(c => c.message_id === m.id);
    const hasProcess = Boolean(m.reasoning) || msgCalls.length > 0;
    return (
      <>
        {processCollapsed && hasProcess ? (
          <ProcessFold hasReasoning={Boolean(m.reasoning)} toolCount={msgCalls.length} collapseSeq={collapseSeq}>
            {m.reasoning && <ReasoningBlock text={String(m.reasoning)} collapseSeq={collapseSeq} />}
            <ChatToolCalls rows={msgCalls} collapseSeq={collapseSeq} />
          </ProcessFold>
        ) : (
          m.reasoning && <ReasoningBlock text={String(m.reasoning)} collapseSeq={collapseSeq} />
        )}
        <div className="chat-markdown">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            components={{
              a: ({ href, children }) => (
                <a href={href} target="_blank" rel="noopener noreferrer">
                  {children}
                </a>
              ),
            }}
          >
            {String(m.content || '')}
          </ReactMarkdown>
        </div>
        {refs.length > 0 && (
          <div className="chat-asset-links">
            {refs.map(ref => (
              <button
                key={ref.id + (ref.sub || '')}
                title="在右侧知识资产面板速览（面板内可一键定位独立大屏）"
                onClick={() => handleAssetClick(ref)}
              >
                {ref.title || ref.id}
                {ref.sub || ''} ↗
              </button>
            ))}
          </div>
        )}
        {!processCollapsed && <ChatToolCalls rows={msgCalls} collapseSeq={collapseSeq} />}
      </>
    );
  };

  return (
    <>
      <div
        id="workspace"
        className={`ws-shell ${workOpen ? 'work-open' : ''}`}
        style={
          {
            '--sessions-width': `${sessionsWidth}px`,
            '--work-width': `${workWidth}px`,
            ...(composerHeight ? { '--composer-height': `${composerHeight}px` } : {}),
          } as React.CSSProperties
        }
      >
        {/* Left Pane: Sessions Navigation */}
        <aside
          id="sessions-panel"
          className={navOpen ? 'navigation-open' : ''}
          aria-label="会话导航"
        >
          <div className="ws-brand">
            <span className="ws-brand-mark" aria-hidden="true">
              <Layers size={17} />
            </span>
            <div>
              <strong>知脉 · DB-KB</strong>
              <small>对话工作台</small>
            </div>
            <button
              id="sessions-close"
              className="ws-mobile-only"
              aria-label="关闭会话导航"
              onClick={() => setNavOpen(false)}
            >
              ×
            </button>
          </div>

          <div className="ws-sidebar-heading">
            <h2>会话</h2>
            <span className="ws-hint">● 当前激活</span>
          </div>

          <form
            className="ws-row ws-new-session"
            onSubmit={e => {
              e.preventDefault();
              void createSessionInline();
            }}
          >
            <input
              id="new-session-name"
              aria-label="新会话名称"
              placeholder="新会话名称…"
              value={newSessionName}
              onChange={e => setNewSessionName(e.target.value)}
            />
            <button id="create-session-btn" type="submit" disabled={busy} title="新建会话">
              新建
            </button>
          </form>

          <ul id="session-list" aria-label="会话列表">
            {sessions.map(s => {
              const isViewing = s.id === sessionId;
              const isActive = s.id === activeId;
              return (
                <li
                  key={s.id}
                  className={`${isViewing ? 'viewing' : ''} ${isActive ? 'active' : ''}`}
                  onClick={() => {
                    onSession(s.id);
                    setNavOpen(false);
                  }}
                >
                  <input
                    type="checkbox"
                    aria-label={`选择会话 ${s.name}`}
                    checked={checkedSessions.has(s.id)}
                    onClick={e => e.stopPropagation()}
                    onChange={e =>
                      setCheckedSessions(old => {
                        const next = new Set(old);
                        if (e.target.checked) next.add(s.id);
                        else next.delete(s.id);
                        return next;
                      })
                    }
                  />
                  <div className="ws-session-info">
                    <span>
                      {isActive && <b className="ws-active-dot" aria-hidden="true">● </b>}
                      {s.name}
                    </span>
                    <small className="ws-session-activity">{hostDate(s.last_active_at)}</small>
                  </div>
                  {isViewing && !isActive && (
                    <button
                      className="ws-activate-btn"
                      onClick={e => {
                        e.stopPropagation();
                        if (
                          window.confirm('切换激活会话可能暂停其他会话运行中的任务并清理排队输入。继续？')
                        ) {
                          void act(async () => {
                            await request(`/api/sessions/${s.id}/activate`, { method: 'POST' });
                            await refreshSessions();
                          });
                        }
                      }}
                    >
                      激活
                    </button>
                  )}
                </li>
              );
            })}
            {sessions.length === 0 && <li className="ws-session-empty">暂无会话，直接输入问题或点新建开始</li>}
          </ul>

          <div className="ws-sidebar-footer">
            <button
              id="delete-session-btn"
              className="danger"
              disabled={checkedSessions.size === 0 && !sessionId}
              onClick={() => void deleteSelectedSessions()}
            >
              <Trash2 size={14} />{' '}
              {checkedSessions.size > 0 ? `删除所选会话 (${checkedSessions.size})` : '删除当前会话'}
            </button>
            <button id="settings-btn" aria-haspopup="dialog" onClick={() => setSettingsOpen(true)}>
              <Settings size={14} /> 设置与资源
            </button>
          </div>
        </aside>

        {/* Left Splitter */}
        <div
          id="sessions-splitter"
          className="ws-splitter"
          role="separator"
          aria-label="调整会话栏宽度"
          aria-orientation="vertical"
          tabIndex={0}
          title="拖动调整会话栏宽度；双击恢复默认"
          onPointerDown={startSessionsResize}
          onDoubleClick={() => {
            setSessionsWidth(232);
            localStorage.setItem('workbench.sessionsWidth', '232');
          }}
        />

        {/* Center Pane: Conversation + Resizable Composer */}
        <section id="center-panel" aria-label="对话工作区">
          <header className="conversation-bar">
            <button
              id="sessions-toggle"
              className="ws-mobile-only"
              aria-controls="sessions-panel"
              aria-expanded={navOpen}
              onClick={() => setNavOpen(!navOpen)}
            >
              会话
            </button>
            <div className="conversation-title">
              <h1 id="session-title">{session.name || '开始一段对话'}</h1>
              <div className="conversation-meta">
                <span id="session-status">
                  {sessionId
                    ? sessionId === activeId
                      ? '● 当前执行会话'
                      : '浏览此会话（发送消息自动切换）'
                    : '新建或选择一个会话'}
                </span>
              </div>
            </div>

            <div className="header-actions">
              {sessionId && (
                <div className="ws-token-wrap">
                  <button
                    id="token-meter"
                    className={`ws-token-meter level-${meterLevel}`}
                    aria-expanded={tokenPopoverOpen}
                    title="点击查看当前会话上下文窗口与累计 Token 消耗明细"
                    onClick={() => setTokenPopoverOpen(v => !v)}
                  >
                    <Activity size={14} />
                    <span className="ws-token-texts">
                      <strong>
                        Token · 上下文 {formatTokens(contextTokens)} / {formatTokens(contextLimit)}
                      </strong>
                      <small>累计消耗 {formatTokens(totalTokens)}</small>
                    </span>
                    <span className="ws-token-bar" aria-hidden="true">
                      <i style={{ width: `${Math.max(contextTokens > 0 ? 3 : 0, contextPct)}%` }} />
                    </span>
                  </button>
                  {tokenPopoverOpen && (
                    <div id="token-popover" className="ws-token-popover" role="region" aria-label="Token 用量明细">
                      <div className="ws-row ws-between">
                        <strong>Token 用量明细</strong>
                        <small className="ws-hint">{contextPct.toFixed(1)}% 窗口占用</small>
                      </div>
                      <div className="ws-token-grid">
                        <div>
                          <span>当前上下文窗口</span>
                          <strong>
                            {contextTokens.toLocaleString()} / {contextLimit.toLocaleString()}
                          </strong>
                          <small>
                            约 {Math.round(compactRatio * 100)}% 时自动压缩摘要（也可输入 <code>/compact</code> 手动压缩）
                          </small>
                        </div>
                        <div>
                          <span>最近一次调用</span>
                          <strong>
                            输入 {lastPromptTokens.toLocaleString()} · 输出 {lastCompletionTokens.toLocaleString()}
                          </strong>
                        </div>
                        <div>
                          <span>本会话累计消耗</span>
                          <strong>{totalTokens.toLocaleString()} tokens</strong>
                          <small>
                            输入 {totalPromptTokens.toLocaleString()} + 输出 {totalCompletionTokens.toLocaleString()}（共 {callCount} 次模型调用）
                          </small>
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              )}

              {catalogListing.length > 0 && onRequestCatalogSwitch && (
                <div className="ws-catalog-pill" title={`知识指纹：${catalogFingerprint || '未加载'}`}>
                  <select
                    aria-label="当前知识目录"
                    value={catalogRoot || ''}
                    onChange={e => {
                      if (e.target.value !== catalogRoot) onRequestCatalogSwitch(e.target.value);
                    }}
                  >
                    <option value="" disabled>选择知识目录</option>
                    {catalogListing.map((c: Row) => (
                      <option key={c.catalog_root} value={c.catalog_root}>
                        {c.title || c.catalog_id}
                      </option>
                    ))}
                  </select>
                </div>
              )}

              <button
                id="fold-process-btn"
                className={processCollapsed ? 'active' : ''}
                title="一键折叠或展开所有思考过程与工具调用记录"
                onClick={toggleProcessCollapsed}
              >
                {processCollapsed ? <ChevronsUpDown size={14} /> : <ChevronsDownUp size={14} />}
                {processCollapsed ? '展开思考与工具' : '折叠思考与工具'}
              </button>

              <a className="ws-header-link" href={atlasHref} title="切换到独立知识拓扑大屏">
                独立大屏 <ArrowUpRight size={14} />
              </a>

              <button
                id="workspace-toggle"
                aria-controls="work-panel"
                aria-expanded={workOpen}
                className={workOpen ? 'active' : ''}
                onClick={() => setWorkOpen(!workOpen)}
              >
                工作面板
              </button>
            </div>
          </header>

          {error && (
            <div className="host-error" role="alert">
              <span>{error}</span>
              <button onClick={() => setError('')}>关闭</button>
            </div>
          )}
          {notice && (
            <div className="host-notice" role="status">
              <span>{notice}</span>
              <button onClick={() => setNotice('')}>知道了</button>
            </div>
          )}

          <div
            id="chat"
            ref={scrollRef}
            onScroll={() => {
              const el = scrollRef.current;
              if (el) setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 90);
            }}
            role="log"
            tabIndex={0}
            aria-label="对话消息"
          >
            {hasMore && (
              <button
                className="ws-history-more"
                onClick={() => {
                  limitRef.current += 50;
                  setMessageLimit(limitRef.current);
                  void act(() => refreshRef.current());
                }}
              >
                加载更早的消息
              </button>
            )}

            {shownMessages.length === 0 && unpersisted.length === 0 && (
              <div className="ws-chat-empty">
                <h2>准备好开始了</h2>
                <p>从左侧选择会话，或直接在下方输入需要查询、核实或修订的数据库知识问题。</p>
              </div>
            )}

            {shownMessages.map(m => {
              const isSummary = m.id === 'summary' || (m.role === 'system' && String(m.content || '').startsWith('[此前对话摘要]'));
              if (isSummary) {
                return (
                  <div key={m.id} className="ws-msg ws-summary-bar">
                    {m.content}
                  </div>
                );
              }
              return (
                <article
                  className={`ws-msg ws-msg-${m.role} ${m.partial ? 'streaming' : ''}`}
                  key={m.id}
                >
                  <header className="ws-msg-header">
                    <strong>{m.role === 'user' ? '你' : m.role === 'assistant' ? 'DB-KB Agent' : '系统'}</strong>
                    {m.created_at && <time>{hostDate(m.created_at)}</time>}
                    {m.partial ? <small>生成中</small> : null}
                  </header>
                  {messageBody(m)}
                </article>
              );
            })}

            {unpersisted.map(t => (
              <article className="ws-msg ws-msg-assistant streaming" key={`${t.taskId}/${t.turnId}`}>
                <header className="ws-msg-header">
                  <strong>DB-KB Agent</strong>
                  <small>生成中</small>
                </header>
                {messageBody({ content: t.text, reasoning: t.reasoning })}
              </article>
            ))}

            {(unboundCalls.length > 0 || callTotal > calls.length) && (
              <details
                className="chat-unbound-tools"
                open={unboundOpen}
                onToggle={e => setUnboundOpen((e.currentTarget as HTMLDetailsElement).open)}
              >
                <summary>更多工具活动（{unboundCalls.length}{callTotal > calls.length ? '+' : ''}）</summary>
                <ChatToolCalls rows={unboundCalls} collapseSeq={collapseSeq} />
                {callTotal > calls.length && (
                  <button
                    onClick={() =>
                      void act(async () => {
                        callsLimitRef.current += 100;
                        setCallLimit(callsLimitRef.current);
                        await refreshRef.current();
                      })
                    }
                  >
                    更多调用
                  </button>
                )}
              </details>
            )}
          </div>

          {/* Horizontal Splitter above Composer */}
          <div
            id="composer-splitter"
            className="ws-splitter horizontal"
            role="separator"
            aria-label="调整输入区高度"
            aria-orientation="horizontal"
            tabIndex={0}
            title="拖动调整输入区高度；双击恢复自动高度"
            onPointerDown={startComposerResize}
            onDoubleClick={() => setComposerHeight(null)}
          />

          {/* Composer Footer */}
          <footer id="composer" className={composerHeight ? 'is-resized' : ''}>
            <div id="composer-controls">
              <div className="composer-toolbar">
                <button
                  id="qa-toggle"
                  className={pendingQaCount > 0 ? 'has-pending' : ''}
                  aria-haspopup="dialog"
                  onClick={() => setQaOpen(true)}
                >
                  独立问答 <span id="qa-count">{pendingQaCount} 个待答</span>
                </button>

                <div className="context-actions">
                  {!follow && (
                    <button
                      id="chat-latest-btn"
                      title="跳到对话底部并跟随新输出（Alt+End）"
                      onClick={() => {
                        setFollow(true);
                        scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
                      }}
                    >
                      ↓ 最新结果
                    </button>
                  )}
                  <button
                    id="rollback-btn"
                    disabled={!sessionId || !latestTask || busy}
                    onClick={() => {
                      if (window.confirm('回滚上一轮提问及其回答？')) {
                        void act(() =>
                          request(
                            `/api/sessions/${sessionId}/rollback`,
                            json({ head_id: session.current_head_id || '', task_id: latestTask }),
                          ),
                        );
                      }
                    }}
                  >
                    <Undo2 size={13} /> 回滚上一轮
                  </button>
                </div>
              </div>

              <div className="attachment-toolbar">
                <input
                  id="attachment-files"
                  type="file"
                  multiple
                  hidden
                  ref={fileRef}
                  onChange={e => void upload(e.target.files)}
                />
                <button id="attach-upload" disabled={busy} onClick={() => fileRef.current?.click()}>
                  <Paperclip size={13} /> 上传文件 / 图片
                </button>
                <button
                  id="attach-path-toggle"
                  aria-controls="attachment-path-row"
                  aria-expanded={pathOpen}
                  onClick={() => setPathOpen(!pathOpen)}
                >
                  <FilePlus2 size={13} /> 引用本机路径
                </button>
              </div>

              <div id="attachment-path-row" className="ws-row" hidden={!pathOpen}>
                <input
                  id="attachment-path"
                  aria-label="本机路径"
                  value={path}
                  onChange={e => setPath(e.target.value)}
                  placeholder="粘贴本机文件路径（相对路径按会话工作目录解析）"
                />
                <button
                  id="attach-path-add"
                  disabled={!path.trim()}
                  onClick={() => {
                    setAttachments(old => [...old, { path: path.trim(), name: path.trim().split(/[\\/]/).pop() }]);
                    setPath('');
                  }}
                >
                  添加引用
                </button>
              </div>

              {attachments.length > 0 && (
                <ul id="attachment-list" aria-label="待发送附件">
                  {attachments.map((a, i) => (
                    <li className="attachment-chip" key={`${a.path}-${i}`}>
                      <span className="attachment-name">{a.name || a.path}</span>
                      <button
                        aria-label={`移除附件 ${a.name || a.path}`}
                        onClick={() => setAttachments(old => old.filter((_, j) => j !== i))}
                      >
                        ×
                      </button>
                    </li>
                  ))}
                </ul>
              )}

              {queue.length > 0 && (
                <div id="queue-panel">
                  <div className="queue-head">排队消息（将在下次模型请求前自动并入） · {queue.length} 条</div>
                  <ul id="queue-list">
                    {queue.map(q => (
                      <li key={q.task_id}>
                        {editingQueueId === q.task_id ? (
                          <div className="ws-row" style={{ flex: 1 }}>
                            <input
                              value={editingQueueText}
                              onChange={e => setEditingQueueText(e.target.value)}
                            />
                            <button
                              onClick={() =>
                                void act(async () => {
                                  await request(`/api/tasks/${q.task_id}`, json({ content: editingQueueText }, 'PATCH'));
                                  setEditingQueueId('');
                                })
                              }
                            >
                              保存
                            </button>
                            <button onClick={() => setEditingQueueId('')}>取消</button>
                          </div>
                        ) : (
                          <>
                            <span className="q-content">{q.content}</span>
                            <div className="q-actions">
                              <button
                                onClick={() => {
                                  setEditingQueueId(q.task_id);
                                  setEditingQueueText(q.content);
                                }}
                              >
                                编辑
                              </button>
                              <button
                                onClick={() =>
                                  void act(() => request(`/api/tasks/${q.task_id}/revoke`, { method: 'POST' }))
                                }
                              >
                                撤销
                              </button>
                            </div>
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>

            {matchingCommands.length > 0 && (
              <div id="command-completion">
                <div id="command-menu" role="listbox" aria-label="系统命令">
                  {matchingCommands.map((cmd, i) => (
                    <div
                      key={cmd.name}
                      role="option"
                      aria-selected={i === cmdIndex}
                      className={`command-option ${i === cmdIndex ? 'selected' : ''}`}
                      onMouseDown={e => {
                        e.preventDefault();
                        applyCommandOption(cmd);
                      }}
                      onClick={() => applyCommandOption(cmd)}
                    >
                      <strong>{cmd.usage || `/${cmd.name}`}</strong>
                      <small className="ws-hint">{cmd.description}</small>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <div className="ws-row" id="input-row">
              <textarea
                id="msg-input"
                aria-label="消息"
                ref={inputRef}
                value={input}
                onChange={e => setInput(e.target.value)}
                placeholder="输入问题…（Enter 发送，Shift+Enter 换行，输入 / 查看命令）"
                rows={3}
                onKeyDown={handleInputKeyDown}
              />
              <div className="send-actions">
                <button
                  id="pause-btn"
                  disabled={!running}
                  title="在下一个安全边界暂停，可继续执行"
                  onClick={() =>
                    running && void act(() => request(`/api/tasks/${running.id}/pause`, { method: 'POST' }))
                  }
                >
                  <Pause size={14} /> 暂停
                </button>
                <button
                  id="abort-btn"
                  disabled={!running}
                  title="立即中止当前会话任务链，并取消排队消息"
                  onClick={() =>
                    running && void act(() => request(`/api/tasks/${running.id}/abort`, { method: 'POST' }))
                  }
                >
                  <Square size={14} /> Abort
                </button>
                <button
                  id="send-btn"
                  className="primary"
                  disabled={busy || (!input.trim() && !attachments.length)}
                  onClick={() => void submit()}
                >
                  <Send size={15} /> {busy ? '发送中' : '发送'}
                </button>
              </div>
            </div>
            <p className="composer-hint">
              Enter 发送 · Shift + Enter 换行 · / 查看快捷命令（如 /compact 压缩上下文） · 点击回答中的 [[资产ID]] 在右侧速览
            </p>
          </footer>
        </section>

        {/* Right Splitter + WorkPanel */}
        {workOpen && (
          <>
            <div
              id="work-splitter"
              className="ws-splitter"
              role="separator"
              aria-label="调整工作面板宽度"
              aria-orientation="vertical"
              tabIndex={0}
              title="拖动调整工作面板宽度；双击恢复默认"
              onPointerDown={startWorkResize}
              onDoubleClick={() => {
                setWorkWidth(400);
                localStorage.setItem('workbench.workWidth', '400');
              }}
            />
            <WorkPanel
              activeTab={workTab}
              onTabChange={setWorkTab}
              onClose={() => setWorkOpen(false)}
              sessionId={sessionId}
              catalogId={catalogId}
              catalogRoot={catalogRoot}
              catalogFingerprint={catalogFingerprint}
              inspectedAsset={inspectedAsset}
              onInspectAsset={setInspectedAsset}
              onOpenAtlasAsset={onNavigateAsset}
            />
          </>
        )}
      </div>

      {navOpen && (
        <button
          id="navigation-backdrop"
          aria-label="关闭会话导航"
          onClick={() => setNavOpen(false)}
        />
      )}

      {/* Settings & Resources Modal */}
      <SettingsDialog
        open={settingsOpen}
        sessionId={sessionId}
        sessionName={session.name}
        theme={theme}
        onToggleTheme={onToggleTheme || (() => {})}
        onClose={() => setSettingsOpen(false)}
      />

      {/* Independent QA Modal */}
      <QaDialog
        open={qaOpen}
        sessionId={sessionId}
        sessionName={session.name}
        onClose={() => setQaOpen(false)}
        onAnswered={onRefreshInbox}
      />
    </>
  );
}
