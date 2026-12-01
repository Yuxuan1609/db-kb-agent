import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import {
  ArrowLeft,
  ArrowUpRight,
  ChevronRight,
  Inbox,
  Layers,
  Moon,
  Network,
  Send,
  Sun,
  X,
} from 'lucide-react';
import { KB, json, request } from './api/http';
import { type AssetRef, buildPrompt, refKey, templates } from './model';
import type { WorkTab } from './spaces/WorkPanel';
import './workspace.css';

const Atlas = lazy(() => import('./spaces/Atlas'));
const Chat = lazy(() => import('./spaces/Chat'));

function route() {
  return location.hash.replace(/^#\/?/, '').split('/');
}

export default function App() {
  const [atlasHref, setAtlasHref] = useState(sessionStorage.getItem('workbench.atlas.route') || '#/atlas');
  const [path, setPath] = useState(route);
  const [catalog, setCatalog] = useState<any>(null);
  const [listing, setListing] = useState<any[]>([]);
  const [status, setStatus] = useState<any>(null);
  const [sessionId, setSessionId] = useState(sessionStorage.getItem('workbench.session') || '');
  const [selection, setSelection] = useState<AssetRef[]>([]);
  const [index, setIndex] = useState<Record<string, AssetRef>>({});
  const [focus, setFocus] = useState<AssetRef>();
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [inbox, setInbox] = useState(0);
  const [pendingQa, setPendingQa] = useState(0);
  const [publicationApproval, setPublicationApproval] = useState("");
  const [switchTo, setSwitchTo] = useState('');
  const [switching, setSwitching] = useState(false);
  const [busyTask, setBusyTask] = useState(false);
  const [askRefs, setAskRefs] = useState<AssetRef[] | null>(null);
  const [template, setTemplate] = useState('explain_node');
  const [question, setQuestion] = useState('');
  const [sending, setSending] = useState(false);
  const [theme, setTheme] = useState(localStorage.getItem('workbench.theme') || 'light');
  const [requestedWorkTab, setRequestedWorkTab] = useState<WorkTab | null>(null);

  const last = useRef<any>(null);
  const generation = useRef(0);
  const inflight = useRef(new Map<string, { taskId: string; sessionId: string }>());
  const channel = useRef<BroadcastChannel | null>(null);

  // Default `/` and `#/chat/*` open the traditional conversational workspace;
  // `#/atlas*` opens the standalone Topology Studio.
  const isAtlas = path[0] === 'atlas';
  const [atlasVisited, setAtlasVisited] = useState(() => isAtlas);
  const [chatVisited, setChatVisited] = useState(() => !isAtlas);
  const chatHref = sessionId ? `#/chat/${encodeURIComponent(sessionId)}` : '#/';

  useEffect(() => {
    if (isAtlas) setAtlasVisited(true);
    else setChatVisited(true);
  }, [isAtlas]);

  const rememberAtlas = useCallback(() => {
    if (location.hash.startsWith('#/atlas')) {
      sessionStorage.setItem('workbench.atlas.route', location.hash);
      setAtlasHref(location.hash);
    }
  }, []);

  const navigate = useCallback(
    (next: string) => {
      rememberAtlas();
      location.hash = next;
    },
    [rememberAtlas],
  );

  const loadCatalog = useCallback(async () => {
    const g = ++generation.current;
    try {
      const [s, l] = await Promise.all([request(`${KB}/status`), request(`${KB}/view/catalogs`)]);
      if (g !== generation.current) return;
      setListing(l.catalogs || []);
      setStatus(s);
      if (!s.catalog_id) {
        setCatalog(null);
        setAtlasHref('#/atlas');
        sessionStorage.removeItem('workbench.atlas.route');
        setSelection([]);
        setIndex({});
        setFocus(undefined);
        setAskRefs(null);
        setQuestion('');
        last.current = s;
        return;
      }
      const c = await request(`${KB}/view/catalog?expected_catalog_fingerprint=${s.catalog_fingerprint}`);
      if (g !== generation.current) return;
      if (
        last.current &&
        (last.current.catalog_root !== s.catalog_root ||
          last.current.catalog_id !== s.catalog_id ||
          last.current.catalog_fingerprint !== s.catalog_fingerprint)
      ) {
        if (last.current.catalog_root !== s.catalog_root || last.current.catalog_id !== s.catalog_id) {
          setAtlasHref('#/atlas');
          sessionStorage.removeItem('workbench.atlas.route');
        }
        setNotice('知识目录已更新，已刷新当前内容与引用。');
        setSelection([]);
        setIndex({});
        setFocus(undefined);
        setAskRefs(null);
        setQuestion('');
      }
      last.current = s;
      setCatalog(c);
      setError('');
    } catch (e) {
      if (g === generation.current) setError(String(e));
    }
  }, []);

  useEffect(() => {
    const f = () => {
      const p = route();
      setPath(p);
      if (p[0] === 'atlas') rememberAtlas();
      if (p[0] === 'chat' && p[1]) {
        const sid = decodeURIComponent(p[1]);
        setSessionId(sid);
        sessionStorage.setItem('workbench.session', sid);
      }
      if (p[0] === 'ops') setRequestedWorkTab('tasks');
    };
    window.addEventListener('hashchange', f);
    f();
    void loadCatalog();
    return () => window.removeEventListener('hashchange', f);
  }, [loadCatalog, rememberAtlas]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem('workbench.theme', theme);
  }, [theme]);

  useEffect(() => {
    if (!askRefs && !switchTo) return;
    const previous = document.activeElement as HTMLElement;
    const dialog = document.querySelector<HTMLElement>('.modal[role="dialog"]');
    const controls = () =>
      Array.from(dialog?.querySelectorAll<HTMLElement>('button:not(:disabled),select,textarea,input,a[href]') || []);
    controls()[0]?.focus();
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !sending && !switching) {
        setAskRefs(null);
        setSwitchTo('');
      }
      if (e.key === 'Tab') {
        const items = controls();
        const first = items[0];
        const lastEl = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          lastEl?.focus();
        } else if (!e.shiftKey && document.activeElement === lastEl) {
          e.preventDefault();
          first?.focus();
        }
      }
    };
    document.addEventListener('keydown', key);
    return () => {
      document.removeEventListener('keydown', key);
      previous?.focus();
    };
  }, [askRefs, switchTo, sending, switching]);

  useEffect(() => {
    if (!catalog) return;
    const controller = new AbortController();
    const cid = catalog.catalog_id;
    void request(`${KB}/view/graph?expected_catalog_fingerprint=${catalog.catalog_fingerprint}`, {
      signal: controller.signal,
    })
      .then(graph => {
        if (controller.signal.aborted) return;
        const items: Record<string, AssetRef> = {};
        for (const n of graph.nodes) {
          items[n.node_id] = {
            catalog_id: cid,
            kind: 'node',
            id: n.node_id,
            title: n.title || n.name,
            object_type: n.object_type,
          };
        }
        for (const e of graph.edges) {
          items[e.edge_id] = { catalog_id: cid, kind: 'edge', id: e.edge_id, title: e.title || '加工关系' };
        }
        for (const d of catalog.domains || []) {
          items[d.domain_id] = { catalog_id: cid, kind: 'domain', id: d.domain_id, title: d.title };
        }
        for (const t of catalog.global_texts || []) {
          items[t.text_id] = { catalog_id: cid, kind: 'text', id: t.text_id, title: t.title };
        }
        setIndex(old => ({ ...old, ...items }));
      })
      .catch(e => {
        if (!controller.signal.aborted) setNotice(String(e));
      });
    return () => controller.abort();
  }, [catalog?.catalog_id, catalog?.catalog_fingerprint]);

  useEffect(() => {
    const update = () => void loadCatalog();
    window.addEventListener('catalog-stale', update);
    const timer = setInterval(async () => {
      try {
        const s = await request(`${KB}/status`);
        if (
          s.catalog_root !== last.current?.catalog_root ||
          s.catalog_id !== last.current?.catalog_id ||
          s.catalog_fingerprint !== last.current?.catalog_fingerprint
        ) {
          await loadCatalog();
        }
      } catch {
        /* Initial/manual refresh reports connection failures. */
      }
    }, 10000);
    return () => {
      clearInterval(timer);
      window.removeEventListener('catalog-stale', update);
    };
  }, [loadCatalog]);

  const refreshInbox = useCallback(async () => {
    try {
      const [locks, qa, tasks] = await Promise.all([
        request(`${KB}/locks/proposals`),
        sessionId ? request(`/api/sessions/${sessionId}/qa/questions`) : Promise.resolve({ questions: [] }),
        sessionId ? request(`/api/sessions/${sessionId}/tasks`) : Promise.resolve({ tasks: [] }),
      ]);
      const pLocks = (locks.proposals || []).filter((x: any) => x.status === 'pending').length;
      const pQa = (qa.questions || []).filter(
        (x: any) => x.status === 'pending' && (!x.expires_at || x.expires_at > Date.now() / 1000),
      ).length;
      setPendingQa(pQa);
      setPublicationApproval((qa.questions || []).find((q: any) =>
        q.kind === 'publication_approval' && q.status === 'pending' && q.expires_at > Date.now() / 1000)?.id || '');
      setInbox(pLocks + pQa);
      setBusyTask((tasks.tasks || []).some((x: any) => ['running', 'queued'].includes(x.status)));
      for (const [key, v] of inflight.current) {
        if (v.sessionId !== sessionId) continue;
        const task = (tasks.tasks || []).find((x: any) => x.id === v.taskId);
        if (task && !['running', 'queued', 'created'].includes(task.status)) inflight.current.delete(key);
      }
    } catch {
      /* Other spaces keep working if session was removed. */
    }
  }, [sessionId, catalog?.catalog_id]);

  useEffect(() => {
    let alive = true;
    const run = async () => {
      if (alive) await refreshInbox();
    };
    void run();
    const timer = setInterval(run, 5000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [refreshInbox]);

  useEffect(() => {
    const bc = new BroadcastChannel('db-kb-workbench');
    channel.current = bc;
    bc.onmessage = event => {
      if (event.data.type === 'catalog') void loadCatalog();
      if (
        event.data.type === 'selection' &&
        event.data.catalog_id === catalog?.catalog_id &&
        event.data.catalog_root === status?.catalog_root &&
        event.data.catalog_fingerprint === catalog?.catalog_fingerprint &&
        Array.isArray(event.data.refs)
      ) {
        setSelection(event.data.refs.filter((r: AssetRef) => r.catalog_id === catalog?.catalog_id));
      }
    };
    return () => bc.close();
  }, [catalog?.catalog_id, catalog?.catalog_fingerprint, status?.catalog_root, loadCatalog]);

  const consumeFocus = useCallback(() => setFocus(undefined), []);
  const consumeWorkTab = useCallback(() => setRequestedWorkTab(null), []);
  const onIndex = useCallback((items: Record<string, AssetRef>) => setIndex(old => ({ ...old, ...items })), []);
  const toggleTheme = useCallback(() => setTheme(t => (t === 'light' ? 'dark' : 'light')), []);

  const onSession = useCallback(
    (id: string) => {
      setSessionId(id);
      if (id) {
        sessionStorage.setItem('workbench.session', id);
        navigate(`#/chat/${encodeURIComponent(id)}`);
      } else {
        sessionStorage.removeItem('workbench.session');
        navigate('#/');
      }
    },
    [navigate],
  );

  const select = useCallback(
    (ref: AssetRef) => {
      if (ref.catalog_id !== catalog?.catalog_id) {
        setNotice('该引用属于其他知识目录，请先切换目录。');
        return;
      }
      setSelection(old => {
        const next = old.some(r => refKey(r) === refKey(ref))
          ? old.filter(r => refKey(r) !== refKey(ref))
          : [...old, ref];
        channel.current?.postMessage({
          type: 'selection',
          catalog_id: ref.catalog_id,
          catalog_root: status?.catalog_root,
          catalog_fingerprint: catalog?.catalog_fingerprint,
          refs: next,
        });
        return next;
      });
    },
    [catalog?.catalog_id, catalog?.catalog_fingerprint, status?.catalog_root],
  );

  const navigateAsset = useCallback(
    (ref: AssetRef) => {
      if (ref.catalog_id !== catalog?.catalog_id) {
        setNotice('该引用属于其他知识目录，请先切换目录。');
        return;
      }
      setFocus(ref);
      navigate(
        `#/atlas/${encodeURIComponent(ref.catalog_id)}${
          ref.kind === 'domain'
            ? `/d/${encodeURIComponent(ref.id)}`
            : `?focus=${encodeURIComponent(ref.id)}`
        }`,
      );
    },
    [catalog?.catalog_id, navigate],
  );

  const ask = useCallback(
    (refs: AssetRef[]) => {
      if (!refs.length) return;
      const t = templates.find(item => item.enabled(refs))!;
      setTemplate(t.id);
      setQuestion(buildPrompt(t.id, refs, catalog?.catalog_fingerprint || ''));
      setAskRefs(refs);
    },
    [catalog?.catalog_fingerprint],
  );

  async function sendQuestion() {
    if (sending || !askRefs) return;
    const key =
      template +
      '|' +
      status?.catalog_root +
      '|' +
      catalog?.catalog_fingerprint +
      '|' +
      askRefs.map(refKey).sort().join(',');
    const existing = inflight.current.get(key);
    if (existing) {
      onSession(existing.sessionId);
      setAskRefs(null);
      setNotice('已回到正在处理这组资产的会话。');
      return;
    }
    setSending(true);
    try {
      const current = await request(`${KB}/status`);
      if (
        current.catalog_root !== status?.catalog_root ||
        current.catalog_id !== catalog.catalog_id ||
        current.catalog_fingerprint !== catalog.catalog_fingerprint
      ) {
        await loadCatalog();
        throw new Error('知识目录已变化，请基于刷新后的内容重新发问。');
      }
      if (askRefs.some(r => r.catalog_id !== current.catalog_id)) {
        throw new Error('引用与当前知识目录不一致。');
      }
      let sid = sessionId;
      if (!sid) {
        const s = await request('/api/sessions', json({ name: askRefs[0].title || '资产问答' }));
        sid = s.id;
      }
      const result = await request('/api/messages', json({ session_id: sid, content: question }));
      if (result.task_id) inflight.current.set(key, { taskId: result.task_id, sessionId: result.session_id });
      onSession(result.session_id);
      setAskRefs(null);
      setNotice('问题已发送，可在对话中查看分析进展。');
    } catch (e) {
      setNotice(String(e));
    } finally {
      setSending(false);
    }
  }

  async function switchCatalog() {
    if (!switchTo || switching) return;
    setSwitching(true);
    try {
      await request(
        `${KB}/sync`,
        json({ catalog_id: listing.find(c => c.catalog_root === switchTo)?.catalog_id, catalog_root: switchTo }),
      );
      await loadCatalog();
      if (isAtlas) navigate('#/atlas');
      channel.current?.postMessage({ type: 'catalog' });
      setSwitchTo('');
    } catch (e) {
      setNotice(String(e));
    } finally {
      setSwitching(false);
    }
  }

  return (
    <>
      {atlasVisited && (
        <div className="atlas-studio-shell" hidden={!isAtlas}>
          <header className="atlas-studio-bar">
            <a className="ws-header-link" href={chatHref} onClickCapture={rememberAtlas}>
              <ArrowLeft size={15} /> 返回对话工作台
            </a>
            <div className="context-title">
              <span className="eyebrow">TOPOLOGY STUDIO · 独立知识大屏</span>
              <strong>{catalog?.title || catalog?.catalog_id || '知识地图'}</strong>
            </div>

            <div className="catalog-control">
              <label htmlFor="catalog">当前知识目录</label>
              <select
                id="catalog"
                aria-label="当前知识目录"
                value={status?.catalog_root || ''}
                onChange={e => {
                  if (e.target.value !== status?.catalog_root) setSwitchTo(e.target.value);
                }}
              >
                <option value="" disabled>选择知识目录</option>
                {listing.map((c: any) => (
                  <option key={c.catalog_root} value={c.catalog_root}>
                    {c.title || c.catalog_id}
                  </option>
                ))}
              </select>
              <span className="catalog-context">
                <span className="live-dot" />
                共享指纹 <code title={catalog?.catalog_fingerprint}>{catalog?.catalog_fingerprint?.slice(0, 8) || '—'}</code>
              </span>
            </div>

            <a className="icon-link" aria-label="待我处理" title="待我处理" href="#/review" onClickCapture={rememberAtlas}>
              <Inbox size={18} />
              <span>{inbox}</span>
            </a>

            <button onClick={toggleTheme} title="切换主题">
              {theme === 'light' ? <Moon size={16} /> : <Sun size={16} />}
              {theme === 'light' ? '深色模式' : '浅色模式'}
            </button>

            <a
              className="icon-link"
              href={location.hash || '#/atlas'}
              target="_blank"
              rel="noreferrer"
              aria-label="在新标签打开地图"
            >
              <ArrowUpRight size={18} />
            </a>
          </header>

          {notice && isAtlas && (
            <div className="notice" role="status">
              {notice}
              <button aria-label="关闭提示" onClick={() => setNotice('')}>
                <X size={16} />
              </button>
            </div>
          )}
          {error && isAtlas && (
            <div className="error" role="alert">
              {error}
              <button onClick={() => void loadCatalog()}>重新连接</button>
            </div>
          )}

          <main className="atlas-studio-main">
            <Suspense fallback={<div className="empty-state">正在加载知识地图…</div>}>
              {catalog ? (
                <Atlas
                  key={catalog.catalog_id + status?.catalog_root}
                  catalog={catalog}
                  fingerprint={catalog.catalog_fingerprint}
                  selection={selection}
                  onSelect={select}
                  onAsk={ask}
                  onIndex={onIndex}
                  focus={focus}
                  onFocusConsumed={consumeFocus}
                />
              ) : (
                <div className="empty-state">
                  <Network size={40} />
                  <h2>从一份知识目录开始</h2>
                  <p>在顶部选择已加载的知识目录，探索业务域、数据对象和来源。</p>
                </div>
              )}
            </Suspense>
          </main>

          {selection.length > 0 && isAtlas && (
            <div className="selection-tray">
              <span className="tray-label">
                <Layers size={16} />
                已选择 {selection.length}
              </span>
              <div className="selection-items">
                {selection.map(r => (
                  <button className="chip" key={refKey(r)} onClick={() => select(r)} title="移出选择">
                    {r.title || r.id}
                    {r.sub && <small>{r.sub}</small>}
                    <X size={12} />
                  </button>
                ))}
              </div>
              <button className="primary" onClick={() => ask(selection)}>
                围绕选择发问 <ChevronRight size={15} />
              </button>
              <button
                className="quiet"
                onClick={() => {
                  setSelection([]);
                  channel.current?.postMessage({
                    type: 'selection',
                    catalog_id: catalog?.catalog_id,
                    catalog_root: status?.catalog_root,
                    catalog_fingerprint: catalog?.catalog_fingerprint,
                    refs: [],
                  });
                }}
              >
                清空
              </button>
            </div>
          )}
        </div>
      )}

      {chatVisited && (
        <div hidden={isAtlas}>
          <Suspense fallback={<div className="empty-state">正在打开对话工作台…</div>}>
            {notice && !isAtlas && (
              <div className="host-notice" role="status" style={{ position: 'fixed', top: 12, right: 20, zIndex: 90, margin: 0 }}>
                <span>{notice}</span>
                <button aria-label="关闭提示" onClick={() => setNotice('')}>
                  <X size={14} />
                </button>
              </div>
            )}
            <Chat
              sessionId={sessionId}
              onSession={onSession}
              onNavigateAsset={navigateAsset}
              catalogId={catalog?.catalog_id || ''}
              catalogFingerprint={catalog?.catalog_fingerprint || ''}
              catalogRoot={status?.catalog_root || ''}
              assetIndex={index}
              catalogListing={listing}
              onRequestCatalogSwitch={setSwitchTo}
              atlasHref={atlasHref}
              pendingQaCount={pendingQa}
              publicationApproval={publicationApproval}
              onRefreshInbox={() => void refreshInbox()}
              theme={theme}
              onToggleTheme={toggleTheme}
              initialWorkTab={requestedWorkTab}
              onInitialWorkTabConsumed={consumeWorkTab}
            />
          </Suspense>
        </div>
      )}

      {switchTo && (
        <div className="modal-backdrop">
          <section className="modal" role="dialog" aria-modal="true" aria-labelledby="switch-title">
            <h2 id="switch-title">切换知识目录</h2>
            <p>Agent 和所有工作空间将共同使用新的知识目录。</p>
            {busyTask && <p className="warning">当前会话有运行中的任务，后续工具读取将使用新目录。</p>}
            <div className="modal-actions">
              <button onClick={() => setSwitchTo('')} disabled={switching}>
                取消
              </button>
              <button className="primary" disabled={switching} onClick={() => void switchCatalog()}>
                {switching ? '切换中…' : '确认切换'}
              </button>
            </div>
          </section>
        </div>
      )}

      {askRefs && (
        <div className="modal-backdrop">
          <section className="modal ask-modal" role="dialog" aria-modal="true" aria-labelledby="ask-title">
            <div className="section-heading">
              <div>
                <span className="eyebrow">从资产到问题</span>
                <h2 id="ask-title">让 Agent 帮你理解</h2>
              </div>
              <button aria-label="关闭发问" disabled={sending} onClick={() => setAskRefs(null)}>
                <X size={18} />
              </button>
            </div>
            <div className="chips">
              {askRefs.map(r => (
                <span className="chip" key={refKey(r)}>
                  {r.title || r.id}
                </span>
              ))}
            </div>
            <label>
              问题类型
              <select
                value={template}
                onChange={e => {
                  setTemplate(e.target.value);
                  setQuestion(buildPrompt(e.target.value, askRefs, catalog.catalog_fingerprint));
                }}
              >
                {templates.map(t => (
                  <option key={t.id} value={t.id} disabled={!t.enabled(askRefs)}>
                    {t.title}
                  </option>
                ))}
              </select>
            </label>
            <label>
              提交前预览与编辑
              <textarea value={question} onChange={e => setQuestion(e.target.value)} rows={12} />
            </label>
            <p className="muted">
              {sessionId ? '发送到当前绑定会话' : '自动创建一个资产问答会话'} · 回答进入对话工作台
            </p>
            <div className="modal-actions">
              <button onClick={() => setAskRefs(null)} disabled={sending}>
                取消
              </button>
              <button className="primary" onClick={() => void sendQuestion()} disabled={sending || !question.trim()}>
                <Send size={16} />
                {sending ? '正在发送…' : '发送问题'}
              </button>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
