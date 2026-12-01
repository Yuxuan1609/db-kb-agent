import { useCallback, useEffect, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Clock, RefreshCw, X } from 'lucide-react';
import { json, request } from '../api/http';

type Question = {
  id: string;
  status: string;
  question: string;
  expires_at: number;
  kind?: string;
  answer?: string;
  head_name?: string;
  task_id?: string;
};

type Props = {
  open: boolean;
  sessionId: string;
  sessionName?: string;
  onClose: () => void;
  onAnswered?: () => void;
};

const STATUS_LABELS: Record<string, string> = {
  answered: '已回答',
  timed_out: '已超时',
  cancelled: '已取消',
  paused: '已暂停',
  interrupted: '已中断',
  pending: '待回答',
};

export default function QaDialog({ open, sessionId, sessionName, onClose, onAnswered }: Props) {
  const [questions, setQuestions] = useState<Question[]>([]);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [now, setNow] = useState(() => Date.now());

  const load = useCallback(async () => {
    if (!sessionId) {
      setQuestions([]);
      return;
    }
    try {
      const res = await request<{ questions: Question[] }>(
        `/api/sessions/${encodeURIComponent(sessionId)}/qa/questions`,
      );
      setQuestions(res.questions || []);
      setError('');
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [sessionId]);

  useEffect(() => {
    if (!open) return;
    void load();
    const poll = setInterval(() => void load(), 4000);
    const tick = setInterval(() => setNow(Date.now()), 1000);
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape' && !busyId) onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => {
      clearInterval(poll);
      clearInterval(tick);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, load, busyId, onClose]);

  if (!open) return null;

  async function submitAnswer(q: Question, decision?: string) {
    const text = (decision ?? answers[q.id] ?? '').trim();
    if (!sessionId || !text || busyId) return;
    setBusyId(q.id);
    setError('');
    setNotice('');
    try {
      await request(
        `/api/sessions/${encodeURIComponent(sessionId)}/qa/questions/${encodeURIComponent(q.id)}/answer`,
        json({ answer: text }),
      );
      setAnswers(old => ({ ...old, [q.id]: '' }));
      setNotice('回答已提交给发起提问的任务。');
      await load();
      onAnswered?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      await load();
    } finally {
      setBusyId('');
    }
  }

  return (
    <div className="ws-dialog-backdrop" onClick={e => { if (e.target === e.currentTarget && !busyId) onClose(); }}>
      <section className="ws-dialog ws-qa-dialog" role="dialog" aria-modal="true" aria-labelledby="qa-dialog-title">
        <header className="ws-dialog-heading">
          <div>
            <h2 id="qa-dialog-title">独立问答</h2>
            <p className="ws-hint">{sessionId ? `当前会话：${sessionName || sessionId}` : '未选择会话'}</p>
          </div>
          <button aria-label="关闭问答" onClick={onClose} disabled={!!busyId}><X size={18} /></button>
        </header>
        <div className="ws-dialog-content">
          <div className="ws-row ws-between">
            <span className="ws-hint">答复仅交回对应工具/锁确认调用，不会作为普通对话消息混入上下文。</span>
            <button onClick={() => void load()} disabled={!sessionId || !!busyId}><RefreshCw size={14} /> 刷新问答</button>
          </div>
          {error && <div className="ws-alert" role="alert">{error}</div>}
          {notice && <div className="ws-notice" role="status">{notice}</div>}
          {!sessionId ? (
            <p className="ws-empty">请先在左侧选择或创建一个会话。</p>
          ) : questions.length === 0 ? (
            <p className="ws-empty">当前会话暂无待答或历史独立问答。</p>
          ) : (
            <div className="ws-qa-list">
              {questions.map(q => {
                const seconds = Math.max(0, Math.ceil((q.expires_at * 1000 - now) / 1000));
                const isPending = q.status === 'pending' && (!q.expires_at || seconds > 0);
                const statusText = isPending
                  ? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
                  : STATUS_LABELS[q.status === 'pending' ? 'timed_out' : q.status] || q.status;
                return (
                  <article key={q.id} className={`ws-qa-item ${isPending ? 'is-pending' : 'is-resolved'}`}>
                    <div className="ws-qa-meta">
                      <strong>{q.head_name || '当前任务'}</strong>
                      <span><Clock size={12} /> {statusText}</span>
                    </div>
                    <div className="ws-qa-body">
                      <ReactMarkdown remarkPlugins={[remarkGfm]}>{q.question}</ReactMarkdown>
                    </div>
                    {isPending && q.kind === 'publication_approval' ? (
                      <div className="ws-row ws-end">
                        <button disabled={!!busyId} onClick={() => void submitAnswer(q, '暂不发布')}>暂不发布</button>
                        <button disabled={!!busyId} onClick={() => void submitAnswer(q, '确认发布')}>确认发布</button>
                      </div>
                    ) : isPending ? (
                      <form
                        onSubmit={e => {
                          e.preventDefault();
                          void submitAnswer(q);
                        }}
                      >
                        <textarea
                          aria-label={`回答问题 ${q.id}`}
                          rows={3}
                          placeholder="输入你的确认或补充说明…"
                          value={answers[q.id] || ''}
                          onChange={e => setAnswers(old => ({ ...old, [q.id]: e.target.value }))}
                        />
                        <div className="ws-row ws-end">
                          <button
                            type="submit"
                            className="primary"
                            disabled={!!busyId || !(answers[q.id] || '').trim()}
                          >
                            {busyId === q.id ? '提交中…' : '提交回答'}
                          </button>
                        </div>
                      </form>
                    ) : (
                      q.answer && <div className="ws-qa-answer">答复：{q.answer}</div>
                    )}
                  </article>
                );
              })}
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
