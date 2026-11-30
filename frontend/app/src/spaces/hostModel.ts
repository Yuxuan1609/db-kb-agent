import type { AssetRef } from '../model';

export const TERMINAL = new Set(['done', 'error', 'cancelled', 'paused', 'failed_resumable', 'superseded']);
export function parseExtra(raw: unknown): Record<string, any> {
  if (raw && typeof raw === 'object') return raw as Record<string, any>;
  try { const parsed=JSON.parse(String(raw || '{}'));return parsed&&typeof parsed==='object'&&!Array.isArray(parsed)?parsed:{}; } catch { return {}; }
}
export function answerRefs(text: string, catalog: string, index: Record<string, AssetRef>): AssetRef[] {
  const ids = new Set<string>();
  for (const match of text.matchAll(/\[\[([^\]\n]+)\]\]|\b((?:node|edge|text|script|dom|src)_[\w.#>\-]+)/g)) ids.add(match[1] || match[2]);
  return [...ids].flatMap(id => {
    const [base, sub] = id.split('#');
    const ref = index[id] || index[base];
    return ref?.catalog_id === catalog ? [{ ...ref, ...(sub ? { sub: `#${sub}` } : {}) }] : [];
  });
}
export type StreamTurn = { taskId: string; turnId: string; messageId?: number; text: string; reasoning: string };
export function mergeStreamMessage(message: Record<string, any>, turns: StreamTurn[]) {
  if (!message.partial) return message;
  const id = parseExtra(message.extra).stream_turn_id;
  const turn = turns.find(t => t.taskId === message.task_id && (t.turnId === id || t.messageId === message.id));
  if (!turn) return message;
  return { ...message, content: turn.text.length > String(message.content || '').length ? turn.text : message.content,
    reasoning: turn.reasoning.length > String(message.reasoning || '').length ? turn.reasoning : message.reasoning };
}
export const hostDate = (value: any) => value ? new Date(typeof value === 'number' ? value * 1000 : value).toLocaleString('zh-CN') : '—';
export const statusLabel = (status: string) => ({running:'运行中',queued:'排队中',done:'已完成',error:'出错',cancelled:'已取消',paused:'已暂停',failed_resumable:'可恢复失败',superseded:'已续接',cancelling:'取消中',interrupted:'已中断',timed_out:'已超时'}[status] || status);
