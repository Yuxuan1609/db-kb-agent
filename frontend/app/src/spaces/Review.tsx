import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { ArrowRight, Check, ChevronLeft, ChevronRight, CircleHelp, Clock, GitBranch, LockKeyhole, RefreshCw, Search, ShieldCheck, X } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import { request, json, qs, KB } from '../api/http';
import type { AssetRef } from '../model';
import './Review.css';

type Row = Record<string, any>;
type Props = { sessionId: string; catalogId: string; catalogFingerprint: string; catalogRoot: string; onNavigateAsset: (ref: AssetRef) => void; onInboxCount: (count: number) => void };
type Question = { id: string; status: string; question: string; expires_at: number; answer?: string; head_name?: string; task_id?: string };
type DiffPage = { proposal_id: string; asset_id: string; asset_kind: string; status: string; diff_count: number; diff_fingerprint: string; offset: number; limit: number; returned: number; diff_summary: Row[]; next_query?: { params: Row } | null };
const textError = (error: unknown) => error instanceof Error ? error.message : String(error);
const actionLabels: Record<string, string> = { modify_locked: '修改锁定内容', unlock: '解除锁定', delete_locked: '删除锁定内容' };
const statusLabels: Record<string, string> = { answered: '已回答', timed_out: '已超时', cancelled: '已取消', paused: '已暂停', interrupted: '已中断', pending: '待回答' };

/** Structured field values stay readable, with deep values available on demand. */
function Values({ value, level = 0 }: { value: any; level?: number }) {
  if (value === null || value === undefined) return <span className="rv-muted">无</span>;
  if (typeof value !== 'object') return <span className="rv-value">{typeof value === 'boolean' ? value ? '是' : '否' : String(value)}</span>;
  if (level > 2) return <details><summary>展开详细内容</summary><pre>{JSON.stringify(value, null, 2)}</pre></details>;
  if (Array.isArray(value)) return value.length ? <ul className="rv-values-list">{value.map((v, i) => <li key={i}><Values value={v} level={level + 1} /></li>)}</ul> : <span className="rv-muted">空列表</span>;
  return <dl className="rv-values">{Object.entries(value).map(([k, v]) => <div key={k}><dt>{k}</dt><dd><Values value={v} level={level + 1} /></dd></div>)}</dl>;
}

function Empty({ children }: { children: ReactNode }) { return <div className="rv-empty"><ShieldCheck size={28} /><p>{children}</p></div>; }

export default function Review({ sessionId, catalogId, catalogFingerprint, catalogRoot, onNavigateAsset, onInboxCount }: Props) {
  const [tab, setTab] = useState<'inbox' | 'quality' | 'impact'>('inbox');
  const [proposals, setProposals] = useState<Row[]>([]);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [selected, setSelected] = useState('');
  const [page, setPage] = useState<DiffPage | null>(null);
  const [viewed, setViewed] = useState<Set<number>>(new Set());
  const [intent, setIntent] = useState<'confirm' | 'reject' | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [now, setNow] = useState(Date.now());
  const [quality, setQuality] = useState<Row | null>(null);
  const [report, setReport] = useState<Row | null>(null);
  const [mode, setMode] = useState('headwater_bottlenecks');
  const [seed, setSeed] = useState('');
  const [source, setSource] = useState('');
  const [domain, setDomain] = useState('');
  const [hops, setHops] = useState(2);
  const [loadingPage, setLoadingPage] = useState(false);
  const epoch = useRef(0);
  const pageSequence = useRef(0);
  const modal = useRef<HTMLElement>(null);
  const callback = useRef(onInboxCount);
  callback.current = onInboxCount;

  const refresh = useCallback(async (quiet = false) => {
    const version = epoch.current;
    try {
      const [locks, qa] = await Promise.all([
        catalogId ? request<Row>(`${KB}/locks/proposals`) : Promise.resolve({ proposals: [] }),
        sessionId ? request<Row>(`/api/sessions/${encodeURIComponent(sessionId)}/qa/questions`) : Promise.resolve({ questions: [] }),
      ]);
      if (version !== epoch.current) return;
      setProposals(locks.proposals || []); setQuestions(qa.questions || []);
      if (!quiet) setError('');
    } catch (e) { if (version === epoch.current) setError(textError(e)); }
  }, [sessionId, catalogId, catalogFingerprint, catalogRoot]);

  useEffect(() => {
    epoch.current += 1; pageSequence.current += 1;
    setSelected(''); setPage(null); setViewed(new Set()); setIntent(null);
    setBusy(''); setLoadingPage(false);
    setQuality(null); setReport(null); setAnswers({}); setProposals([]); setQuestions([]); setError(''); setNotice('');
    void refresh();
    const timer = setInterval(() => { void refresh(true); }, 8000);
    return () => { epoch.current += 1; pageSequence.current += 1; clearInterval(timer); };
  }, [refresh]);
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer); }, []);
  useEffect(() => {
    if (!intent) return;
    const previous = document.activeElement as HTMLElement | null;
    modal.current?.querySelector<HTMLButtonElement>('button')?.focus();
    const handle = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); setIntent(null); }
      if (event.key !== 'Tab') return;
      const buttons = [...(modal.current?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') || [])];
      const first = buttons[0], last = buttons[buttons.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    document.addEventListener('keydown', handle);
    return () => { document.removeEventListener('keydown', handle); previous?.focus(); };
  }, [intent]);
  const pendingQuestions = questions.filter(q => q.status === 'pending' && q.expires_at * 1000 > now);
  useEffect(() => { callback.current(proposals.length + pendingQuestions.length); }, [proposals.length, pendingQuestions.length]);

  function navigate(kind: string, id: string, title?: string) {
    const [base, sub] = id.split('#');
    onNavigateAsset({ catalog_id: catalogId, kind: kind as AssetRef['kind'], id: base, ...(sub ? { sub: `#${sub}` } : {}), title });
  }

  async function assertCatalog() {
    const status = await request<Row>(`${KB}/status`);
    if (!catalogId || status.catalog_id !== catalogId || status.catalog_root !== catalogRoot || status.catalog_fingerprint !== catalogFingerprint) {
      window.dispatchEvent(new Event('catalog-stale'));
      throw new Error('Catalog 已切换或更新，请基于当前目录快照重新审阅。');
    }
  }

  async function loadPage(id: string, offset = 0, fingerprint?: string) {
    const version = epoch.current;
    const sequence = ++pageSequence.current;
    setSelected(id); setLoadingPage(true); setError(''); setIntent(null);
    try {
      await assertCatalog();
      if (version !== epoch.current || sequence !== pageSequence.current) return;
      const result = await request<DiffPage>(`${KB}/locks/${encodeURIComponent(id)}/diffs?${qs({ offset, limit: 20, expected_diff_fingerprint: fingerprint })}`);
      if (version !== epoch.current || sequence !== pageSequence.current) return;
      setPage(result);
      setViewed(old => fingerprint && fingerprint === result.diff_fingerprint ? new Set([...old, offset]) : new Set([offset]));
    } catch (e) { if (version === epoch.current && sequence === pageSequence.current) { setError(`审阅未能继续：${textError(e)}。可从第一页重新载入。`); setPage(null); setViewed(new Set()); } }
    finally { if (version === epoch.current && sequence === pageSequence.current) setLoadingPage(false); }
  }

  async function act() {
    if (!page || !intent || busy) return;
    const version = epoch.current; const action = intent; const id = page.proposal_id;
    setBusy(id); setIntent(null); setError('');
    try {
      await assertCatalog();
      if (version !== epoch.current) return;
      await request(`${KB}/locks/${encodeURIComponent(id)}/${action}`, json({}));
      if (version !== epoch.current) return;
      setNotice(action === 'confirm' ? '提案已确认，变更已应用。' : '提案已驳回。');
      setPage(null); setSelected(''); setViewed(new Set()); await refresh();
    } catch (e) { if (version === epoch.current) setError(`操作未完成：${textError(e)}。若基线已变化，请重新载入提案；需要 Agent 重新生成的变更将继续保留待处理。`); }
    finally { if (version === epoch.current) setBusy(''); }
  }

  async function answer(q: Question) {
    if (busy || q.status !== 'pending' || q.expires_at * 1000 <= Date.now() || !answers[q.id]?.trim()) return;
    const version = epoch.current; setBusy(q.id); setError('');
    try {
      await request(`/api/sessions/${encodeURIComponent(sessionId)}/qa/questions/${encodeURIComponent(q.id)}/answer`, json({ answer: answers[q.id].trim() }));
      if (version !== epoch.current) return;
      setAnswers(old => ({ ...old, [q.id]: '' })); setNotice('回答已交给发起问题的 Agent。'); await refresh();
    } catch (e) { if (version === epoch.current) { setError(textError(e)); await refresh(true); } }
    finally { if (version === epoch.current) setBusy(''); }
  }

  async function loadQuality() {
    const version = epoch.current; setBusy('quality'); setError('');
    try {
      await assertCatalog();
      if (version !== epoch.current) return;
      const catalog = await request<Row>(`${KB}/view/catalog?${qs({ expected_catalog_fingerprint: catalogFingerprint })}`);
      if (version !== epoch.current) return;
      const fp = catalog.catalog_fingerprint;
      const graph = await request<Row>(`${KB}/view/graph?${qs({ expected_catalog_fingerprint: fp })}`);
      if (version !== epoch.current) return;
      const issues = new Map<string, Row>((catalog.global_texts || []).filter((row: Row) => row.kind === 'issue').map((row: Row) => [row.text_id, row]));
      for (const dom of catalog.domains || []) {
        let params: Row | null = { section: 'texts', limit: 100, expected_catalog_fingerprint: fp };
        while (params) {
          const result: Row = await request(`${KB}/view/domain/${encodeURIComponent(dom.domain_id)}?${qs(params)}`);
          for (const row of result.texts || []) if (row.kind === 'issue') issues.set(row.text_id, row);
          params = result.pages?.texts?.next_query || null;
          if (version !== epoch.current) return;
        }
      }
      if (version === epoch.current) setQuality({
        nodes: graph.nodes.filter((row: Row) => row.has_conflict || ['pending', 'conflict'].includes(row.basis)),
        edges: graph.edges.filter((row: Row) => row.has_conflict || ['pending', 'conflict'].includes(row.basis)),
        issues: [...issues.values()], budget: graph.budget,
      });
    } catch (e) { if (version === epoch.current) setError(textError(e)); }
    finally { if (version === epoch.current) setBusy(''); }
  }

  async function inspectImpact(isSource = false) {
    if (busy) return;
    const version = epoch.current; setBusy('impact'); setError(''); setReport(null);
    try {
      await assertCatalog();
      if (version !== epoch.current) return;
      const fp = catalogFingerprint || undefined;
      const result = await request<Row>(isSource
        ? `${KB}/view/sources/${encodeURIComponent(source.trim())}/impacts?${qs({ expected_catalog_fingerprint: fp })}`
        : `${KB}/view/waterfall?${qs({ mode, domain: domain.trim() || undefined, seed_path: mode === 'downstream_cone' ? seed.trim() || undefined : undefined, max_hops: hops, top_k: 20, expected_catalog_fingerprint: fp })}`);
      if (version === epoch.current) setReport({ ...result, report_kind: isSource ? 'source' : mode });
    } catch (e) { if (version === epoch.current) setError(textError(e)); }
    finally { if (version === epoch.current) setBusy(''); }
  }

  const totalPages = page ? Math.max(1, Math.ceil(page.diff_count / page.limit)) : 0;
  const unseen = Math.max(0, totalPages - viewed.size);
  const rows: Row[] = report?.headwater_probe_recommendations || report?.waterfall_review_queue || report?.review_candidates || [];

  return <div className="review-space">
    <header className="rv-heading"><div><p className="rv-eyebrow">HUMAN REVIEW</p><h1>审阅中心</h1><p>确认知识变更，回答待办问题，追踪需要复核的证据。</p></div><button onClick={() => void refresh()} disabled={!!busy}><RefreshCw size={16} />刷新待办</button></header>
    <nav className="rv-tabs" aria-label="审阅分类">{([
      ['inbox', '待我处理', LockKeyhole], ['quality', '待确认与冲突', ShieldCheck], ['impact', '质量与影响', GitBranch],
    ] as const).map(([key, label, Icon]) => <button key={key} aria-selected={tab === key} onClick={() => setTab(key)}><Icon size={17} />{label}{key === 'inbox' && <span>{proposals.length + pendingQuestions.length}</span>}</button>)}</nav>
    {error && <div className="rv-alert" role="alert">{error}{selected && <button disabled={loadingPage || !!busy} onClick={() => void loadPage(selected)}>重新载入提案</button>}</div>}
    {notice && <div className="rv-notice" role="status"><Check size={16} />{notice}<button aria-label="关闭通知" onClick={() => setNotice('')}><X size={14} /></button></div>}

    {tab === 'inbox' && <div className="rv-inbox">
      <section className="rv-panel rv-locks"><div className="rv-section-title"><LockKeyhole size={18} /><h2>锁变更提案</h2><span>{proposals.length}</span></div>
        {!catalogId ? <Empty>选择 Catalog 后查看知识变更。</Empty> : proposals.length === 0 ? <Empty>当前没有等待确认的锁变更。</Empty> : <div className="rv-proposal-list">{proposals.map(p => <button className={selected === p.proposal_id ? 'is-selected' : ''} key={p.proposal_id} onClick={() => void loadPage(p.proposal_id)}><span><strong>{p.asset_id || p.proposal_id}</strong><small>{p.asset_kind} · {p.diff_count ?? p.diff_summary?.length ?? 0} 处变更</small></span><ArrowRight size={17} /></button>)}</div>}
        {loadingPage && <p className="rv-muted" role="status">正在读取变更页…</p>}
        {page && !loadingPage && <div className="rv-review-detail"><div className="rv-detail-heading"><h3>{page.asset_id || page.proposal_id}</h3><button onClick={() => navigate(page.asset_kind, page.asset_id)}>在地图中查看<ArrowRight size={14} /></button></div>
          <div className="rv-review-progress">共 {page.diff_count} 处变更 · 已查看 {viewed.size}/{totalPages} 页 · {page.status === 'pending' ? '等待确认' : page.status}</div>
          {page.diff_summary.map((diff, i) => <article className="rv-diff" key={`${diff.target_path}-${i}`}><div className="rv-diff-title"><button onClick={() => navigate(page.asset_kind, diff.target_path || page.asset_id)}>{diff.target_path}</button><span>{actionLabels[diff.action] || diff.action}</span></div>{diff.existing_lock_note && <p className="rv-lock-note"><LockKeyhole size={13} />原锁定说明：{diff.existing_lock_note}</p>}<div className="rv-before-after"><section><h4>变更前</h4><Values value={diff.before} /></section><section><h4>变更后</h4><Values value={diff.after} /></section></div></article>)}
          <div className="rv-pagination"><button disabled={page.offset === 0 || !!busy} onClick={() => void loadPage(page.proposal_id, Math.max(0, page.offset - page.limit), page.diff_fingerprint)}><ChevronLeft size={16} />上一页</button><span>第 {Math.floor(page.offset / page.limit) + 1}/{totalPages} 页</span><button disabled={!page.next_query || !!busy} onClick={() => void loadPage(page.proposal_id, page.next_query!.params.offset, page.diff_fingerprint)}>下一页<ChevronRight size={16} /></button></div>
          <div className="rv-decision-bar"><span>{unseen ? `还有 ${unseen} 页未查看，仍可确认整份提案。` : '已查看全部变更页。'}</span><button disabled={!!busy || page.status !== 'pending'} onClick={() => setIntent('reject')}>驳回</button><button className="rv-primary" disabled={!!busy || page.status !== 'pending'} onClick={() => setIntent('confirm')}><Check size={16} />确认变更</button></div>
        </div>}
      </section>
      <section className="rv-panel rv-questions"><div className="rv-section-title"><CircleHelp size={18} /><h2>Agent 提问</h2><span>{pendingQuestions.length}</span></div><p className="rv-muted">问题来自当前会话，回答将回到发起问题的任务。</p>
        {!sessionId ? <Empty>先绑定一个会话。</Empty> : !questions.length ? <Empty>当前会话没有 Agent 提问。</Empty> : questions.map(q => {
          const seconds = Math.max(0, Math.ceil((q.expires_at * 1000 - now) / 1000));
          const pending = q.status === 'pending' && seconds > 0;
          return <article key={q.id} className={`rv-question ${pending ? '' : 'rv-resolved'}`}><div className="rv-question-meta"><span>{q.head_name || '当前任务'}</span><span><Clock size={12} />{pending ? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}` : statusLabels[q.status === 'pending' ? 'timed_out' : q.status] || q.status}</span></div><div className="rv-prose"><ReactMarkdown>{q.question}</ReactMarkdown></div>{pending ? <form onSubmit={e => { e.preventDefault(); void answer(q); }}><label htmlFor={`answer-${q.id}`}>你的回答</label><textarea id={`answer-${q.id}`} value={answers[q.id] || ''} onChange={e => setAnswers(old => ({ ...old, [q.id]: e.target.value }))} rows={3} /><button className="rv-primary" type="submit" disabled={!!busy || !answers[q.id]?.trim()}>提交回答<ArrowRight size={14} /></button></form> : q.answer && <p className="rv-answer">{q.answer}</p>}</article>;
        })}
      </section>
    </div>}

    {tab === 'quality' && <section className="rv-panel"><div className="rv-section-title"><ShieldCheck size={18} /><h2>待确认与冲突</h2><button disabled={!catalogId || !!busy} onClick={() => void loadQuality()}><RefreshCw size={15} />{busy === 'quality' ? '正在检查…' : '读取当前快照'}</button></div><p className="rv-muted">汇总图中明确标记的缺口与问题文档；具体判断请打开资产核对来源。</p>
      {quality ? <><div className="rv-stats"><span>对象 <strong>{quality.nodes.length}</strong></span><span>关系 <strong>{quality.edges.length}</strong></span><span>问题文档 <strong>{quality.issues.length}</strong></span></div>{quality.budget.omitted_count > 0 && <p className="rv-coverage">图索引另有 {quality.budget.omitted_count} 个对象未返回；此处对象与关系列表不代表全库穷尽检查。</p>}<div className="rv-quality-list">{[...quality.nodes.map((r: Row) => ({ ...r, kind: 'node', id: r.node_id })), ...quality.edges.map((r: Row) => ({ ...r, kind: 'edge', id: r.edge_id })), ...quality.issues.map((r: Row) => ({ ...r, kind: 'text', id: r.text_id }))].map((r: Row) => <button key={`${r.kind}/${r.id}`} onClick={() => navigate(r.kind, r.id, r.title || r.name)}><div><span className="rv-tag">{r.kind}</span><strong>{r.title || r.name || r.id}</strong><p>{r.summary || r.business_definition || r.id}</p></div><span>{r.basis || (r.kind === 'text' ? '问题文档' : '待复核')}<ArrowRight size={15} /></span></button>)}</div>{!quality.nodes.length && !quality.edges.length && !quality.issues.length && <Empty>当前返回范围中未发现已标记的问题。</Empty>}</> : <Empty>读取快照，查看需要复核的资产。</Empty>}
    </section>}

    {tab === 'impact' && <section className="rv-panel"><div className="rv-section-title"><GitBranch size={18} /><h2>质量与影响</h2></div><p className="rv-muted">查看优先确认的上游问题，或追踪指定对象、字段、来源的影响范围。</p><div className="rv-impact-forms"><form onSubmit={e => { e.preventDefault(); void inspectImpact(); }}><label>检查方式<select value={mode} onChange={e => setMode(e.target.value)}><option value="headwater_bottlenecks">上游瓶颈</option><option value="downstream_cone">下游影响</option></select></label><label>业务域（可选）<input value={domain} onChange={e => setDomain(e.target.value)} placeholder="业务域 ID" /></label>{mode === 'downstream_cone' && <><label>起点对象或字段<input value={seed} onChange={e => setSeed(e.target.value)} placeholder="node_id 或 node_id#field.name，多个用逗号分隔" /></label><label>最大跳数<input type="number" min={0} max={20} value={hops} onChange={e => setHops(Math.max(0, Number(e.target.value)))} /></label></>}<button className="rv-primary" disabled={!catalogId || !!busy}><Search size={15} />查看影响</button></form><form onSubmit={e => { e.preventDefault(); void inspectImpact(true); }}><label>来源版本<input value={source} onChange={e => setSource(e.target.value)} placeholder="source_version_id" /></label><button disabled={!catalogId || !source.trim() || !!busy}><Search size={15} />查看来源影响</button></form></div>
      {busy === 'impact' && <p role="status">正在读取影响范围…</p>}{report && <div className="rv-report"><div className="rv-section-title"><h3>{report.report_kind === 'source' ? '来源变更影响' : report.report_kind === 'downstream_cone' ? '下游复核队列' : '上游瓶颈建议'}</h3><span>{rows.length} 项</span></div>{report.report_kind === 'source' && <p className="rv-coverage">以下是待复核候选；来源变化不会自动改写知识。</p>}{rows.length === 0 && <Empty>本次查询未返回候选项。</Empty>}{rows.map((row, index) => <article className="rv-report-card" key={`${row.target_path || row.target_id}-${index}`}><div><span className="rv-rank">{row.rank || row.step || index + 1}</span><strong>{row.summary || row.target_path || row.target_id || row.asset_id}</strong><button onClick={() => navigate(row.asset_kind || row.target_type || 'node', row.target_path || row.target_id || row.asset_id)}>查看资产<ArrowRight size={14} /></button></div>{row.basis && <p>依据状态：{row.basis}</p>}{row.waterfall_taint_cone_size !== undefined && <p>影响范围权重 {row.waterfall_taint_cone_size} · 下游对象 {row.downstream_nodes?.length || 0} · 相关文本 {row.affected_texts?.length || 0}</p>}<details><summary>查看复核依据</summary><Values value={row} /></details></article>)}{report.consistency_issues?.length > 0 && <section><h3>一致性问题 · {report.consistency_issues.length}</h3><Values value={report.consistency_issues} /></section>}{report.pipeline_impacts?.length > 0 && <section><h3>管道内部影响 · {report.pipeline_impacts.length}</h3>{report.pipeline_impacts.map((item: Row) => <article className="rv-report-card" key={item.pipeline_node_id}><button onClick={() => navigate('node', item.pipeline_node_id)}>{item.pipeline_node_id}<ArrowRight size={14} /></button><p>相关内部记录 {item.local_ids?.length || 0} · 语义缺口 {item.source_matched_gap_counts?.semantic ?? '未知'} · 结构诊断 {item.source_matched_gap_counts?.structural ?? '未知'}</p><details><summary>查看记录与范围</summary><Values value={item} /></details></article>)}</section>}</div>}
    </section>}

    {intent && page && <div className="rv-modal-backdrop"><section ref={modal} className="rv-modal" role="dialog" aria-modal="true" aria-labelledby="rv-confirm-title"><LockKeyhole size={25} /><h2 id="rv-confirm-title">{intent === 'confirm' ? '确认整份变更提案' : '驳回这份提案'}</h2><p>{page.asset_id} · 共 {page.diff_count} 处变更。</p>{intent === 'confirm' && <p className={unseen ? 'rv-coverage' : ''}>{unseen ? `仍有 ${unseen} 页未查看。确认后将应用整份提案，包括未查看页。` : '已查看全部页面。确认后将应用整份提案。'}</p>}<div><button onClick={() => setIntent(null)}>返回审阅</button><button className="rv-primary" onClick={() => void act()} disabled={!!busy}>{intent === 'confirm' ? '确认并应用' : '确定驳回'}</button></div></section></div>}
  </div>;
}
