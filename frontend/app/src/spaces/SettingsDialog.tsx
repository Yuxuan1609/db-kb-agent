import { useCallback, useEffect, useState } from 'react';
import { Moon, Plus, RefreshCw, Sun, X } from 'lucide-react';
import { json, request } from '../api/http';

type Row = Record<string, any>;

type Props = {
  open: boolean;
  sessionId: string;
  sessionName?: string;
  theme: string;
  onToggleTheme: () => void;
  onClose: () => void;
};

const CONSUMER_LABELS: Record<string, string> = {
  l1: '主控 Agent (L1)',
  default_tool: '默认工具模型',
  compact: '上下文压缩',
  custom_subagent: '并发子代理 (custom_subagent)',
};

export default function SettingsDialog({
  open,
  sessionId,
  sessionName,
  theme,
  onToggleTheme,
  onClose,
}: Props) {
  const [tab, setTab] = useState<'session' | 'snippets' | 'global'>('session');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  // Session settings
  const [home, setHome] = useState('');
  const [sessionRole, setSessionRole] = useState('');
  const [qa, setQa] = useState<{ enabled: boolean; timeout: number }>({ enabled: false, timeout: 300 });

  // Snippets
  const [snippets, setSnippets] = useState<Row[]>([]);
  const [snippetsDir, setSnippetsDir] = useState('');
  const [newSnippetName, setNewSnippetName] = useState('');

  // Global LLM & prompts
  const [roles, setRoles] = useState<{ roles: string[]; consumers: Row[] }>({ roles: [], consumers: [] });
  const [assignments, setAssignments] = useState<Record<string, string>>({});
  const [compactLimit, setCompactLimit] = useState(850000);
  const [configText, setConfigText] = useState('');
  const [testResult, setTestResult] = useState('');
  const [prompts, setPrompts] = useState<Row[]>([]);
  const [selectedPrompt, setSelectedPrompt] = useState<{ name: string; content: string } | null>(null);

  const load = useCallback(async () => {
    setError('');
    try {
      const [assignRes, compactRes, cfgRes, promptList] = await Promise.all([
        request('/api/llm/assignment'),
        request('/api/runtime/compact-config'),
        request('/api/llm/config'),
        request('/api/prompts'),
      ]);
      setRoles(assignRes);
      setAssignments(
        Object.fromEntries((assignRes.consumers || []).map((c: Row) => [c.name, c.explicit ? c.role : ''])),
      );
      setCompactLimit(compactRes.compact_max_input_tokens ?? 850000);
      setConfigText(cfgRes.text || '');
      setPrompts(Array.isArray(promptList) ? promptList : promptList.prompts || []);

      if (sessionId) {
        const [sess, sRole, qaCfg, snipRes] = await Promise.all([
          request(`/api/sessions/${encodeURIComponent(sessionId)}`),
          request(`/api/sessions/${encodeURIComponent(sessionId)}/llm-role`),
          request(`/api/sessions/${encodeURIComponent(sessionId)}/qa/config`),
          request(`/api/sessions/${encodeURIComponent(sessionId)}/snippets`),
        ]);
        setHome(sess.home_directory || '');
        setSessionRole(sRole.role || '');
        setQa({ enabled: !!qaCfg.enabled, timeout: Number(qaCfg.timeout || 300) });
        setSnippets(snipRes.snippets || []);
        setSnippetsDir(snipRes.snippets_dir || '');
      } else {
        setHome('');
        setSessionRole('');
        setSnippets([]);
        setSnippetsDir('');
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [sessionId]);

  useEffect(() => {
    if (!open) return;
    setNotice('');
    setTestResult('');
    void load();
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape' && !busy) onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, load, busy, onClose]);

  if (!open) return null;

  async function runAction(fn: () => Promise<void>, doneMsg?: string) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await fn();
      if (doneMsg) setNotice(doneMsg);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function testLlmRole(role: string) {
    setBusy(true);
    setTestResult(`正在测试 ${role}…`);
    try {
      const res = await request('/api/llm/test', json({ role, text: configText }));
      if (res.ok) {
        setTestResult(`✓ ${role} 连接正常 (${res.model || ''} · ${res.elapsed_ms ?? res.latency_ms ?? ''}ms)`);
      } else {
        setTestResult(`✗ ${role} 失败：${res.error || '未知错误'}`);
      }
    } catch (e) {
      setTestResult(`✗ ${role} 请求失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="ws-dialog-backdrop" onClick={e => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <section className="ws-dialog" role="dialog" aria-modal="true" aria-labelledby="settings-dialog-title">
        <header className="ws-dialog-heading">
          <div>
            <h2 id="settings-dialog-title">设置与资源</h2>
            <p className="ws-hint">{sessionId ? `当前查看会话：${sessionName || sessionId}` : '未选择会话（仅全局设置可编辑）'}</p>
          </div>
          <div className="ws-row">
            <button onClick={onToggleTheme} title="切换浅色/深色外观">
              {theme === 'light' ? <Moon size={15} /> : <Sun size={15} />}
              {theme === 'light' ? '深色模式' : '浅色模式'}
            </button>
            <button aria-label="关闭设置" onClick={onClose} disabled={busy}><X size={18} /></button>
          </div>
        </header>

        <nav className="ws-panel-tabs" aria-label="设置分类">
          <button className={tab === 'session' ? 'active' : ''} onClick={() => setTab('session')}>当前会话</button>
          <button className={tab === 'snippets' ? 'active' : ''} onClick={() => setTab('snippets')}>提示片段</button>
          <button className={tab === 'global' ? 'active' : ''} onClick={() => setTab('global')}>全局</button>
        </nav>

        <div className="ws-dialog-content">
          {error && <div className="ws-alert" role="alert">{error}</div>}
          {notice && <div className="ws-notice" role="status">{notice}</div>}

          {tab === 'session' && (
            <div className="ws-settings-stack">
              <p className="ws-hint">作用于当前查看的会话；查看会话不会自动激活它。</p>
              <details open className="ws-settings-box">
                <summary>工作目录</summary>
                <p className="ws-hint">当前会话的基准工作目录（相对路径附件与终端均基于此目录；留空恢复系统默认）。</p>
                <div className="ws-row">
                  <input
                    aria-label="工作目录路径"
                    placeholder="OS 默认目录"
                    value={home}
                    disabled={!sessionId || busy}
                    onChange={e => setHome(e.target.value)}
                  />
                  <button
                    disabled={!sessionId || busy}
                    onClick={() =>
                      void runAction(async () => {
                        const r = await request(
                          `/api/sessions/${encodeURIComponent(sessionId)}/home`,
                          json({ path: home }, 'PATCH'),
                        );
                        setHome(r.home_directory || '');
                      }, '会话工作目录已保存')
                    }
                  >
                    保存
                  </button>
                </div>
              </details>

              <details open className="ws-settings-box">
                <summary>主 Agent 模型 · 当前会话</summary>
                <div className="ws-row">
                  <label className="ws-inline-label">
                    下次 L1 请求使用
                    <select
                      aria-label="当前会话模型角色"
                      value={sessionRole}
                      disabled={!sessionId || busy}
                      onChange={e => setSessionRole(e.target.value)}
                    >
                      <option value="">使用全局配置默认值</option>
                      {roles.roles.map(r => (
                        <option key={r} value={r}>{r}</option>
                      ))}
                    </select>
                  </label>
                  <button
                    disabled={!sessionId || busy}
                    onClick={() =>
                      void runAction(async () => {
                        await request(
                          `/api/sessions/${encodeURIComponent(sessionId)}/llm-role`,
                          json({ role: sessionRole }, 'PUT'),
                        );
                      }, '会话模型已保存，下次 L1 请求生效')
                    }
                  >
                    保存
                  </button>
                </div>
              </details>

              <details open className="ws-settings-box">
                <summary>独立问答 · 当前会话</summary>
                <p className="ws-hint">开启后，Agent 调用提问工具或触发小规模锁定资产修改时可通过独立问答弹窗实时确认。</p>
                <div className="ws-row">
                  <label className="ws-check-label">
                    <input
                      type="checkbox"
                      checked={qa.enabled}
                      disabled={!sessionId || busy}
                      onChange={e => setQa(old => ({ ...old, enabled: e.target.checked }))}
                    />
                    允许 Agent 发起独立问答
                  </label>
                  <label className="ws-inline-label">
                    超时（秒）
                    <input
                      type="number"
                      min={1}
                      style={{ width: 96 }}
                      value={qa.timeout}
                      disabled={!sessionId || busy}
                      onChange={e => setQa(old => ({ ...old, timeout: Math.max(1, Number(e.target.value || 1)) }))}
                    />
                  </label>
                  <button
                    disabled={!sessionId || busy}
                    onClick={() =>
                      void runAction(async () => {
                        await request(
                          `/api/sessions/${encodeURIComponent(sessionId)}/qa/config`,
                          json(qa, 'PUT'),
                        );
                      }, '独立问答配置已保存')
                    }
                  >
                    保存设置
                  </button>
                </div>
              </details>
            </div>
          )}

          {tab === 'snippets' && (
            <div className="ws-settings-stack">
              <p className="ws-hint">
                L1 用户提示片段按会话工作目录隔离存放（<code>{snippetsDir || '.cognitive/snippets/*.md'}</code>）。
              </p>
              {!sessionId ? (
                <p className="ws-empty">请先选择一个会话以管理其提示片段。</p>
              ) : (
                <>
                  <div className="ws-row">
                    <input
                      aria-label="新提示片段名称"
                      placeholder="新片段名称（不含 .md）…"
                      value={newSnippetName}
                      disabled={busy}
                      onChange={e => setNewSnippetName(e.target.value)}
                    />
                    <button
                      disabled={busy || !newSnippetName.trim()}
                      onClick={() =>
                        void runAction(async () => {
                          await request(
                            `/api/sessions/${encodeURIComponent(sessionId)}/snippets`,
                            json({ name: newSnippetName.trim() }),
                          );
                          setNewSnippetName('');
                          await load();
                        }, '片段文件已创建，可在工作目录编辑 Markdown 内容')
                      }
                    >
                      <Plus size={14} /> 新建片段
                    </button>
                  </div>
                  {snippets.length === 0 ? (
                    <p className="ws-empty">当前会话尚无提示片段。</p>
                  ) : (
                    snippets.map((s, idx) => (
                      <details key={s.name} className="ws-settings-box">
                        <summary>{s.name} · {s.enabled ? '已启用' : '未启用'}</summary>
                        <div className="ws-row">
                          <label className="ws-check-label">
                            <input
                              type="checkbox"
                              checked={!!s.enabled}
                              onChange={e =>
                                setSnippets(old =>
                                  old.map((row, j) => (j === idx ? { ...row, enabled: e.target.checked } : row)),
                                )
                              }
                            />
                            启用
                          </label>
                          <label className="ws-inline-label">
                            注入位置
                            <select
                              aria-label={`${s.name} 注入位置`}
                              value={s.anchor || 'system'}
                              onChange={e =>
                                setSnippets(old =>
                                  old.map((row, j) => (j === idx ? { ...row, anchor: e.target.value } : row)),
                                )
                              }
                            >
                              <option value="system">system 提示</option>
                              <option value="user">user 上下文</option>
                            </select>
                          </label>
                          <small className="ws-hint">{s.path}</small>
                        </div>
                        <pre className="ws-code-preview">{s.content || '（空片段）'}</pre>
                      </details>
                    ))
                  )}
                  <div className="ws-row">
                    <button
                      className="primary"
                      disabled={busy || snippets.length === 0}
                      onClick={() =>
                        void runAction(async () => {
                          await request(
                            `/api/sessions/${encodeURIComponent(sessionId)}/snippets`,
                            json(
                              {
                                snippets: Object.fromEntries(
                                  snippets.map(s => [s.name, { enabled: !!s.enabled, anchor: s.anchor || 'system' }]),
                                ),
                              },
                              'PUT',
                            ),
                          );
                        }, '提示片段启用状态已保存')
                      }
                    >
                      保存片段状态
                    </button>
                  </div>
                </>
              )}
            </div>
          )}

          {tab === 'global' && (
            <div className="ws-settings-stack">
              <p className="ws-hint">以下配置在所有会话间共享。</p>
              <details open className="ws-settings-box">
                <summary>LLM 角色分配与压缩上限</summary>
                <div className="ws-row">
                  <label className="ws-inline-label">
                    压缩输入上限 (tokens)
                    <input
                      aria-label="压缩输入 token 上限"
                      type="number"
                      min={1}
                      step={1000}
                      style={{ width: 140 }}
                      value={compactLimit}
                      onChange={e => setCompactLimit(Math.max(1, Number(e.target.value || 1)))}
                    />
                  </label>
                  <button
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        await request(
                          '/api/runtime/compact-config',
                          json({ compact_max_input_tokens: compactLimit }, 'PUT'),
                        );
                      }, '压缩输入上限已保存')
                    }
                  >
                    保存上限
                  </button>
                </div>

                <table className="ws-table" style={{ marginTop: 10 }}>
                  <thead>
                    <tr>
                      <th>消费者</th>
                      <th>绑定 Role</th>
                    </tr>
                  </thead>
                  <tbody>
                    {roles.consumers.map(c => (
                      <tr key={c.name}>
                        <td>{CONSUMER_LABELS[c.name] || c.name}</td>
                        <td>
                          <select
                            aria-label={`${c.name} 角色分配`}
                            value={assignments[c.name] || ''}
                            onChange={e => setAssignments(old => ({ ...old, [c.name]: e.target.value }))}
                          >
                            <option value="">默认 ({c.role})</option>
                            {roles.roles.map(r => (
                              <option key={r} value={r}>{r}</option>
                            ))}
                          </select>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="ws-row">
                  <button
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        await request('/api/llm/assignment', json({ assignments }));
                      }, '模型分配已保存（工具立即生效，主链需重启）')
                    }
                  >
                    保存分配
                  </button>
                </div>
              </details>

              <details className="ws-settings-box">
                <summary>config.yaml 原文与连通性测试</summary>
                <p className="ws-hint">直接编辑本机 config.yaml。subagent 即时生效，L1 主链修改需重启服务。</p>
                <textarea
                  aria-label="模型配置 YAML"
                  className="ws-mono-textarea"
                  rows={12}
                  spellCheck={false}
                  value={configText}
                  onChange={e => setConfigText(e.target.value)}
                />
                <div className="ws-row">
                  <button
                    className="primary"
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        await request('/api/llm/config', json({ text: configText }));
                        await load();
                      }, 'config.yaml 已保存')
                    }
                  >
                    保存配置
                  </button>
                  <button
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        const r = await request('/api/llm/config');
                        setConfigText(r.text || '');
                      }, '已从磁盘重新加载 config.yaml')
                    }
                  >
                    <RefreshCw size={14} /> 重载
                  </button>
                  <button disabled={busy} onClick={() => void testLlmRole('main')}>测试 main</button>
                  <button disabled={busy} onClick={() => void testLlmRole('auxiliary')}>测试 auxiliary</button>
                </div>
                {testResult && <p className="ws-hint" role="status">{testResult}</p>}
              </details>

              <details className="ws-settings-box">
                <summary>基底 Prompts · 只读预览</summary>
                <div className="ws-row" style={{ flexWrap: 'wrap' }}>
                  {prompts.map((p: Row) => (
                    <button
                      key={p.name}
                      className={selectedPrompt?.name === p.name ? 'active' : ''}
                      onClick={() =>
                        void runAction(async () => {
                          const detail = await request(`/api/prompts/${encodeURIComponent(p.name)}`);
                          setSelectedPrompt(detail);
                        })
                      }
                    >
                      {p.name}
                    </button>
                  ))}
                </div>
                {selectedPrompt && (
                  <pre className="ws-code-preview">{selectedPrompt.content}</pre>
                )}
              </details>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
