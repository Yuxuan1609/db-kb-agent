import { useCallback, useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ArrowUpRight, RefreshCw, Search, X } from 'lucide-react';
import { KB, json, qs, request } from '../api/http';
import type { AssetRef } from '../model';
import { hostDate, statusLabel } from './hostModel';
import { ToolCall } from './Chat';

type Row = Record<string, any>;

export type WorkTab = 'tasks' | 'assets' | 'async' | 'trace';

type Props = {
  activeTab: WorkTab;
  onTabChange: (tab: WorkTab) => void;
  onClose: () => void;
  sessionId: string;
  catalogId: string;
  catalogRoot: string;
  catalogFingerprint: string;
  inspectedAsset: AssetRef | null;
  onInspectAsset: (ref: AssetRef | null) => void;
  onOpenAtlasAsset: (ref: AssetRef) => void;
};

const BASIS_LABELS: Record<string, string> = {
  verified: '人工核实',
  direct: '直接依据',
  inferred: '推断',
  pending: '待确认',
  conflict: '口径冲突',
  unknown: '未知',
};

export default function WorkPanel({
  activeTab,
  onTabChange,
  onClose,
  sessionId,
  catalogId,
  catalogRoot,
  catalogFingerprint,
  inspectedAsset,
  onInspectAsset,
  onOpenAtlasAsset,
}: Props) {
  const [tasks, setTasks] = useState<Row[]>([]);
  const [selectedTask, setSelectedTask] = useState('');
  const [trace, setTrace] = useState<Row>({});
  const [calls, setCalls] = useState<Row[]>([]);
  const [callOffset, setCallOffset] = useState(0);
  const [callTotal, setCallTotal] = useState(0);

  const [asyncRows, setAsyncRows] = useState<Row>({ tasks: [], total: 0, retention_seconds: 0 });
  const [asyncOffset, setAsyncOffset] = useState(0);
  const [asyncStatus, setAsyncStatus] = useState('');
  const [asyncScope, setAsyncScope] = useState<'current' | 'all'>('current');
  const [asyncDetail, setAsyncDetail] = useState<Row | null>(null);

  const [assetQuery, setAssetQuery] = useState('');
  const [searchHits, setSearchHits] = useState<AssetRef[]>([]);
  const [searchNext, setSearchNext] = useState<Row | null>(null);
  const [searchTotal, setSearchTotal] = useState<number | null>(null);
  const [searchComplete, setSearchComplete] = useState(true);
  const [searched, setSearched] = useState(false);
  const [searchLoading, setSearchLoading] = useState(false);
  const [assetDetail, setAssetDetail] = useState<Row | null>(null);
  const assetBasis = assetDetail?.basis || assetDetail?.identity?.basis;
  const [assetLoading, setAssetLoading] = useState(false);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const ticket = useRef(0);
  const searchTicket = useRef(0);
  const searchAbort = useRef<AbortController | null>(null);
  const catalogSnapshot = JSON.stringify([catalogId, catalogRoot, catalogFingerprint]);

  useEffect(() => {
    searchTicket.current += 1;
    searchAbort.current?.abort();
    setAssetQuery('');
    setSearchHits([]);
    setSearchNext(null);
    setSearchTotal(null);
    setSearchComplete(true);
    setSearched(false);
    setSearchLoading(false);
    setAssetDetail(null);
    setError('');
    return () => {
      searchTicket.current += 1;
      searchAbort.current?.abort();
    };
  }, [catalogSnapshot]);

  const loadRuntime = useCallback(async () => {
    const run = ++ticket.current;
    try {
      if (activeTab === 'tasks' || activeTab === 'trace') {
        if (!sessionId) {
          setTasks([]);
          setTrace({});
          setCalls([]);
          return;
        }
        const tData = await request(`/api/sessions/${encodeURIComponent(sessionId)}/tasks`);
        if (run !== ticket.current) return;
        setTasks(tData.tasks || []);
        if (activeTab === 'trace' || selectedTask) {
          const [tr, c] = await Promise.all([
            request(
              `/api/sessions/${encodeURIComponent(sessionId)}/trace?lines=80${
                selectedTask ? `&task_id=${encodeURIComponent(selectedTask)}` : ''
              }`,
            ),
            request(
              `/api/tool-calls?session_id=${encodeURIComponent(sessionId)}${
                selectedTask ? `&task_id=${encodeURIComponent(selectedTask)}` : ''
              }&offset=${callOffset}&limit=50`,
            ),
          ]);
          if (run !== ticket.current) return;
          setTrace(tr);
          setCalls(c.calls || []);
          setCallTotal(c.total || 0);
        }
      } else if (activeTab === 'async') {
        if (asyncScope === 'current' && !sessionId) {
          setAsyncRows({ tasks: [], total: 0, retention_seconds: 0 });
          return;
        }
        const query = qs({
          offset: asyncOffset,
          limit: 25,
          status: asyncStatus || undefined,
          session_id: asyncScope === 'current' && sessionId ? sessionId : undefined,
        });
        const data = await request(`/api/async-tasks?${query}`);
        if (run === ticket.current) setAsyncRows(data);
      }
      setError('');
    } catch (e) {
      if (run === ticket.current) setError(e instanceof Error ? e.message : String(e));
    }
  }, [activeTab, sessionId, selectedTask, callOffset, asyncScope, asyncOffset, asyncStatus]);

  useEffect(() => {
    setSelectedTask('');
    setTrace({});
    setAsyncDetail(null);
    setCallOffset(0);
  }, [sessionId]);

  useEffect(() => {
    if (activeTab === 'assets') return;
    void loadRuntime();
    const timer = setInterval(() => void loadRuntime(), 5000);
    return () => {
      clearInterval(timer);
      ticket.current += 1;
    };
  }, [activeTab, loadRuntime]);

  // Load inspected asset detail whenever `inspectedAsset` or Catalog snapshot changes
  useEffect(() => {
    if (!inspectedAsset || !catalogId || inspectedAsset.catalog_id !== catalogId) {
      setAssetDetail(null);
      setAssetLoading(false);
      return;
    }
    const abort = new AbortController();
    setAssetDetail(null);
    setAssetLoading(true);
    setError('');
    const viewKind =
      inspectedAsset.kind === 'domain'
        ? 'domain'
        : inspectedAsset.kind === 'edge'
          ? 'edge'
          : inspectedAsset.kind === 'text'
            ? 'text'
            : 'node';
    void request(
      `${KB}/view/${viewKind}/${encodeURIComponent(inspectedAsset.id)}?${qs({
        expected_catalog_fingerprint: catalogFingerprint || undefined,
      })}`,
      { signal: abort.signal },
    )
      .then(res => {
        if (!abort.signal.aborted) setAssetDetail(res);
      })
      .catch(e => {
        if (!abort.signal.aborted) {
          setAssetDetail(null);
          setError(e instanceof Error ? e.message : String(e));
        }
      })
      .finally(() => {
        if (!abort.signal.aborted) setAssetLoading(false);
      });
    return () => abort.abort();
  }, [inspectedAsset, catalogSnapshot]);

  async function runAssetSearch(next?: Row) {
    if (!catalogId || !catalogFingerprint || (!next && !assetQuery.trim())) return;
    const run = ++searchTicket.current;
    searchAbort.current?.abort();
    const abort = new AbortController();
    searchAbort.current = abort;
    setSearchLoading(true);
    setError('');
    if (!next) {
      setSearchHits([]);
      setSearchNext(null);
      setSearchTotal(null);
      setSearched(false);
    }
    try {
      const res = await request(`${KB}/view/search`, {
        ...json(next || {
          query: assetQuery.trim(),
          search_scopes: ['identity', 'fields', 'definition', 'body'],
          expected_catalog_fingerprint: catalogFingerprint,
          limit: 20,
        }),
        signal: abort.signal,
      });
      if (abort.signal.aborted || run !== searchTicket.current) return;
      if (res.status === 'error') throw new Error(res.error?.message || res.error?.code || '检索请求失败');
      if (res.catalog_fingerprint !== catalogFingerprint) throw new Error('知识目录已变化，请刷新后重新检索。');
      const hits: AssetRef[] = (res.domains || []).flatMap((domain: Row) => domain.assets || [])
        .map((asset: Row) => ({
          catalog_id: catalogId,
          kind: asset.asset_kind === 'script' ? 'text' : asset.asset_kind,
          id: asset.asset_id,
          title: asset.title || asset.name || asset.asset_id,
          object_type: asset.object_type,
        }));
      setSearchHits(previous => {
        const unique = new Map((next ? previous : []).map(hit => [`${hit.kind}/${hit.id}`, hit]));
        hits.forEach(hit => unique.set(`${hit.kind}/${hit.id}`, hit));
        return [...unique.values()];
      });
      setSearchNext(res.page?.next_query?.arguments || null);
      setSearchTotal(res.page?.total_kind === 'exact' ? res.page.total : null);
      setSearchComplete(res.coverage?.complete !== false);
      setSearched(true);
    } catch (e) {
      if (!abort.signal.aborted && run === searchTicket.current) {
        setError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (!abort.signal.aborted && run === searchTicket.current) setSearchLoading(false);
    }
  }

  async function taskAction(fn: () => Promise<unknown>) {
    setBusy(true);
    setError('');
    try {
      await fn();
      await loadRuntime();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <aside id="work-panel" aria-label="工作面板">
      <div className="work-heading">
        <h2>工作面板</h2>
        <button id="work-close" aria-label="关闭工作面板" onClick={onClose}><X size={18} /></button>
      </div>
      <nav className="panel-tabs" role="tablist" aria-label="工作面板分类">
        <button role="tab" aria-selected={activeTab === 'tasks'} className={activeTab === 'tasks' ? 'active' : ''} onClick={() => onTabChange('tasks')}>任务</button>
        <button role="tab" aria-selected={activeTab === 'assets'} className={activeTab === 'assets' ? 'active' : ''} onClick={() => onTabChange('assets')}>知识资产</button>
        <button role="tab" aria-selected={activeTab === 'async'} className={activeTab === 'async' ? 'active' : ''} onClick={() => onTabChange('async')}>异步池</button>
        <button role="tab" aria-selected={activeTab === 'trace'} className={activeTab === 'trace' ? 'active' : ''} onClick={() => onTabChange('trace')}>诊断</button>
      </nav>

      <div className="work-content">
        {error && <div className="ws-alert" role="alert">{error}</div>}

        {activeTab === 'tasks' && (
          <section className="ws-pane-section">
            <div className="ws-row ws-between">
              <strong>当前会话任务</strong>
              <button onClick={() => void loadRuntime()} disabled={!sessionId}><RefreshCw size={13} /> 刷新</button>
            </div>
            {!sessionId ? (
              <p className="ws-empty">请先在左侧选择或创建一个会话。</p>
            ) : tasks.length === 0 ? (
              <p className="ws-empty">暂无任务记录。</p>
            ) : (
              <table className="ws-table">
                <thead>
                  <tr>
                    <th>ID / 类型</th>
                    <th>状态</th>
                    <th>时间</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {tasks.map(t => (
                    <tr
                      key={t.id}
                      className={selectedTask === t.id ? 'is-selected' : ''}
                      onClick={() => setSelectedTask(t.id)}
                    >
                      <td>
                        <code>{String(t.id).slice(0, 8)}</code>
                        <small className="ws-block-hint">{t.tool_name || (t.type === 'top' ? '主对话' : t.type)}</small>
                      </td>
                      <td><span className={`ws-status status-${t.status}`}>{statusLabel(t.status)}</span></td>
                      <td><small>{hostDate(t.created_at)}</small></td>
                      <td onClick={e => e.stopPropagation()}>
                        {t.type === 'top' && t.status === 'running' && (
                          <div className="ws-row">
                            <button disabled={busy} onClick={() => void taskAction(() => request(`/api/tasks/${t.id}/pause`, { method: 'POST' }))}>暂停</button>
                            <button disabled={busy} onClick={() => void taskAction(() => request(`/api/tasks/${t.id}/abort`, { method: 'POST' }))}>Abort</button>
                          </div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {selectedTask && trace.task && (
              <div className="ws-card">
                <div className="ws-row ws-between">
                  <strong>任务摘要 · {selectedTask.slice(0, 8)}</strong>
                  <button onClick={() => onTabChange('trace')}>完整诊断 ↗</button>
                </div>
                <p className="ws-hint">{trace.task.result_summary || '暂无结果摘要'}</p>
              </div>
            )}
          </section>
        )}

        {activeTab === 'assets' && (
          <section className="ws-pane-section">
            <div className="ws-row ws-between">
              <strong>只读资产速览</strong>
              <a className="ws-link-btn" href="#/atlas">打开独立拓扑大屏 <ArrowUpRight size={13} /></a>
            </div>
            {!catalogId ? (
              <p className="ws-empty">当前尚未加载知识目录，请在对话顶栏选择 Catalog 或让 Agent 调用 db_kb_sync。</p>
            ) : (
              <>
                <form
                  className="ws-row"
                  onSubmit={e => {
                    e.preventDefault();
                    void runAssetSearch();
                  }}
                >
                  <input
                    aria-label="在工作面板检索知识资产"
                    placeholder="按表名、指标或关键词搜索…"
                    value={assetQuery}
                    onChange={e => setAssetQuery(e.target.value)}
                  />
                  <button type="submit" disabled={searchLoading || !assetQuery.trim()}><Search size={14} /> 检索</button>
                </form>

                {searchLoading && <p className="ws-hint">正在检索知识资产…</p>}
                {searched && (
                  <p className="ws-hint" role="status">
                    已显示 {searchHits.length}{searchTotal !== null ? ` / ${searchTotal}` : ''} 项检索结果
                    {!searchComplete && '；部分来源未完成检索，结果不代表全部资产。'}
                  </p>
                )}

                {searchHits.length > 0 && (
                  <div className="ws-hit-list">
                    {searchHits.map(hit => (
                      <button
                        key={`${hit.kind}/${hit.id}`}
                        className={`ws-hit-item ${inspectedAsset?.id === hit.id ? 'active' : ''}`}
                        onClick={() => onInspectAsset(hit)}
                      >
                        <span className="ws-tag">{hit.kind}</span>
                        <span>{hit.title || hit.id}</span>
                      </button>
                    ))}
                  </div>
                )}

                {searchNext && (
                  <button disabled={searchLoading} onClick={() => void runAssetSearch(searchNext)}>读取更多检索结果</button>
                )}

                {assetLoading && <p className="ws-hint">正在读取资产详情…</p>}

                {inspectedAsset && assetDetail && !assetLoading && (
                  <article className="ws-card ws-asset-inspector">
                    <div className="ws-row ws-between">
                      <div>
                        <span className="ws-tag">{inspectedAsset.kind}</span>{' '}
                        <strong>{assetDetail.title || assetDetail.identity?.title || assetDetail.identity?.name || inspectedAsset.id}</strong>
                      </div>
                      <button onClick={() => onOpenAtlasAsset(inspectedAsset)} title="在独立拓扑大屏中定位">
                        大屏定位 <ArrowUpRight size={13} />
                      </button>
                    </div>
                    <p className="ws-hint">
                      <code>{inspectedAsset.id}{inspectedAsset.sub || ''}</code>
                      {assetBasis && ` · 依据：${BASIS_LABELS[assetBasis] || assetBasis}`}
                    </p>
                    {(assetDetail.business_definition || assetDetail.summary) && (
                      <p style={{ marginTop: 8 }}>{assetDetail.business_definition || assetDetail.summary}</p>
                    )}
                    {assetDetail.body && (
                      <div className="ws-markdown-box">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>{String(assetDetail.body).slice(0, 3000)}</ReactMarkdown>
                      </div>
                    )}
                    {Array.isArray(assetDetail.fields) && assetDetail.fields.length > 0 && (
                      <details open>
                        <summary>字段列表 ({assetDetail.fields.length})</summary>
                        <ul className="ws-compact-list">
                          {assetDetail.fields.slice(0, 40).map((f: Row) => (
                            <li key={f.field_id || f.name}>
                              <code>{f.name || f.field_id}</code>
                              {f.data_type || f.type ? <small> ({f.data_type || f.type})</small> : null}
                              {(f.comment || f.usage_note) && <span> — {f.comment || f.usage_note}</span>}
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                    {Array.isArray(assetDetail.field_mappings) && assetDetail.field_mappings.length > 0 && (
                      <details open>
                        <summary>字段血缘映射 ({assetDetail.field_mappings.length})</summary>
                        <ul className="ws-compact-list">
                          {assetDetail.field_mappings.slice(0, 30).map((m: Row, i: number) => (
                            <li key={i}>
                              <code>{m.from_field} → {m.to_field}</code>
                              {m.note && <span>：{m.note}</span>}
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </article>
                )}
              </>
            )}
          </section>
        )}

        {activeTab === 'async' && (
          <section className="ws-pane-section">
            <div className="ws-row">
              <select
                aria-label="异步任务范围"
                value={asyncScope}
                onChange={e => {
                  setAsyncScope(e.target.value as 'current' | 'all');
                  setAsyncOffset(0);
                }}
              >
                <option value="current">当前会话</option>
                <option value="all">全部会话 / 后台</option>
              </select>
              <select
                aria-label="异步任务状态"
                value={asyncStatus}
                onChange={e => {
                  setAsyncStatus(e.target.value);
                  setAsyncOffset(0);
                }}
              >
                <option value="">全部状态</option>
                {['queued', 'running', 'cancelling', 'done', 'error', 'cancelled', 'timed_out', 'interrupted'].map(s => (
                  <option key={s} value={s}>{statusLabel(s)}</option>
                ))}
              </select>
              <button onClick={() => void loadRuntime()}><RefreshCw size={13} /> 刷新</button>
            </div>
            <p className="ws-hint">后台任务详情仅在进程内存临时保留，服务重启后不可领取。</p>
            {(asyncRows.tasks || []).length === 0 ? (
              <p className="ws-empty">暂无后台异步任务。</p>
            ) : (
              <div className="ws-async-list">
                {(asyncRows.tasks || []).map((t: Row) => {
                  const id = t.task_id || t.id;
                  return (
                    <div key={id} className="ws-card">
                      <div className="ws-row ws-between">
                        <strong>{t.tool_name || '后台子任务'} · <code>{String(id).slice(0, 8)}</code></strong>
                        <span className={`ws-status status-${t.status}`}>{statusLabel(t.status)}</span>
                      </div>
                      {t.result_summary && <p className="ws-hint">{t.result_summary}</p>}
                      <div className="ws-row">
                        <button onClick={() => void taskAction(async () => setAsyncDetail((await request(`/api/async-tasks/${encodeURIComponent(id)}`)).task))}>详情</button>
                        {['running', 'queued'].includes(t.status) && (
                          <button disabled={busy} onClick={() => void taskAction(() => request(`/api/async-tasks/${encodeURIComponent(id)}/cancel`, { method: 'POST' }))}>取消</button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
            <div className="ws-row ws-between">
              <button disabled={asyncOffset === 0} onClick={() => setAsyncOffset(Math.max(0, asyncOffset - 25))}>上一页</button>
              <small className="ws-hint">{asyncRows.total ? `${asyncOffset + 1}–${Math.min(asyncOffset + 25, asyncRows.total)} / ${asyncRows.total}` : '0 / 0'}</small>
              <button disabled={asyncOffset + 25 >= (asyncRows.total || 0)} onClick={() => setAsyncOffset(asyncOffset + 25)}>下一页</button>
            </div>
            {asyncDetail && (
              <div className="ws-card">
                <div className="ws-row ws-between">
                  <strong>异步任务详情</strong>
                  <button onClick={() => setAsyncDetail(null)}>关闭</button>
                </div>
                <pre className="ws-code-preview">{JSON.stringify(asyncDetail, null, 2)}</pre>
              </div>
            )}
          </section>
        )}

        {activeTab === 'trace' && (
          <section className="ws-pane-section">
            {!sessionId ? (
              <p className="ws-empty">请先选择一个会话以查看诊断与层日志。</p>
            ) : (
              <>
                <label className="ws-inline-label">
                  诊断目标
                  <select value={selectedTask} onChange={e => setSelectedTask(e.target.value)}>
                    <option value="">当前会话概览</option>
                    {tasks.map(t => (
                      <option key={t.id} value={t.id}>
                        {t.tool_name || (t.type === 'top' ? '主对话' : t.type)} · {String(t.id).slice(0, 8)} · {statusLabel(t.status)}
                      </option>
                    ))}
                  </select>
                </label>

                {trace.task && (
                  <div className="ws-card">
                    <div className="ws-row ws-between">
                      <strong>任务状态 · <code>{String(trace.task.id).slice(0, 8)}</code></strong>
                      <span className={`ws-status status-${trace.task.status}`}>{statusLabel(trace.task.status)}</span>
                    </div>
                    {trace.usage && (
                      <p className="ws-hint" style={{ marginTop: 6 }}>
                        最近模型调用：输入 {Number(trace.usage.prompt_tokens || 0).toLocaleString()} · 输出 {Number(trace.usage.completion_tokens || 0).toLocaleString()} tokens
                      </p>
                    )}
                    {trace.task.result_summary && (
                      <p className="ws-hint" style={{ marginTop: 6 }}>{trace.task.result_summary}</p>
                    )}
                  </div>
                )}

                <details open className="ws-settings-box">
                  <summary>工具调用记录 ({callTotal})</summary>
                  {calls.length === 0 ? (
                    <p className="ws-hint">暂无工具调用记录。</p>
                  ) : (
                    calls.map(c => <ToolCall key={c.id} call={c} />)
                  )}
                  {callTotal > 50 && (
                    <div className="ws-row ws-between">
                      <button disabled={callOffset === 0} onClick={() => setCallOffset(Math.max(0, callOffset - 50))}>上一页</button>
                      <small>{callOffset + 1}–{Math.min(callOffset + 50, callTotal)} / {callTotal}</small>
                      <button disabled={callOffset + 50 >= callTotal} onClick={() => setCallOffset(callOffset + 50)}>下一页</button>
                    </div>
                  )}
                </details>

                <details className="ws-settings-box">
                  <summary>执行轨迹与决策树（原始详情）</summary>
                  <pre className="ws-code-preview">
                    {JSON.stringify(
                      { task: trace.task, sub_tasks: trace.sub_tasks, usage: trace.usage, decision_tree: trace.decision_tree },
                      null,
                      2,
                    )}
                  </pre>
                </details>

                <details className="ws-settings-box">
                  <summary>层日志 (l0_5_1 / executor)</summary>
                  {Object.entries(trace.logs || {}).map(([layer, content]) => (
                    <div key={layer} style={{ marginTop: 8 }}>
                      <strong>{layer}</strong>
                      <pre className="ws-log-preview">{String(content || '暂无日志')}</pre>
                    </div>
                  ))}
                </details>
              </>
            )}
          </section>
        )}
      </div>
    </aside>
  );
}
