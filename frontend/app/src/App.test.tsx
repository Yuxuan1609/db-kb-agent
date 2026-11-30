import { StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import App from './App';

const { requestMock } = vi.hoisted(() => ({ requestMock: vi.fn() }));
vi.mock('./api/http', async importOriginal => ({ ...(await importOriginal<typeof import('./api/http')>()), request: requestMock }));
vi.mock('./spaces/Atlas', () => ({ default: ({ catalog, onSelect, onAsk }: any) => {
  const ref = { catalog_id: catalog.catalog_id, kind: 'node', id: 'node_shipment', title: '发运记录' };
  return <section data-testid="atlas-stub"><span>{catalog.catalog_id}:{catalog.catalog_fingerprint}</span><button onClick={() => onSelect(ref)}>选择发运记录</button><button onClick={() => onSelect({ ...ref, catalog_id: 'foreign' })}>选择其他目录引用</button><button onClick={() => onAsk([ref])}>从地图发问</button></section>;
} }));
vi.mock('./spaces/Chat', () => ({ default: ({ sessionId, initialWorkTab }: any) => <section data-testid="chat-stub">当前会话 {sessionId} 面板:{initialWorkTab || 'none'}</section> }));

class Channel {
  static instances: Channel[] = [];
  onmessage: ((event: MessageEvent) => void) | null = null;
  closed = false;
  postMessage = vi.fn();
  constructor(public name: string) { Channel.instances.push(this); }
  close() { this.closed = true; }
  static receive(data: any) { for (const instance of Channel.instances) if (!instance.closed) instance.onmessage?.({ data } as MessageEvent); }
}

let activeId: string;
let activeRoot: string;
let choices: any[];
let fingerprint: string;
let deferMessage: boolean;
let completeMessage: (() => void) | undefined;
const sends = () => requestMock.mock.calls.filter(([path]) => path === '/api/messages');
const switches = () => requestMock.mock.calls.filter(([path]) => path.endsWith('/sync'));
const currentStatus = () => ({ catalog_id: activeId || null, catalog_root: activeRoot, catalog_fingerprint: activeId ? fingerprint : null });

beforeEach(() => {
  localStorage.clear(); sessionStorage.clear(); sessionStorage.setItem('workbench.session', 'session-a');
  window.history.replaceState(null, '', '/#/atlas');
  activeId = 'catalog-a'; fingerprint = 'fp-a'; deferMessage = false; completeMessage = undefined;
  activeRoot = 'C:/catalog-a';
  choices = [{ catalog_id: 'catalog-a', title: '目录 A', catalog_root: activeRoot }, { catalog_id: 'catalog-b', title: '目录 B', catalog_root: 'C:/catalog-b' }];
  Channel.instances = []; vi.stubGlobal('BroadcastChannel', Channel);
  requestMock.mockReset();
  requestMock.mockImplementation(async (path: string, init?: RequestInit) => {
    const url = new URL(path, 'http://test');
    if (url.pathname.endsWith('/status')) return currentStatus();
    if (url.pathname.endsWith('/catalogs')) return { active_catalog_id: activeId, active_catalog_root: activeRoot, catalog_fingerprint: fingerprint, catalogs: choices };
    if (url.pathname.endsWith('/view/catalog')) return { catalog_id: activeId, catalog_fingerprint: fingerprint, title: activeId, domains: [], global_texts: [] };
    if (url.pathname.endsWith('/view/graph')) return { nodes: [{ node_id: 'node_shipment', title: '发运记录' }], edges: [] };
    if (url.pathname.endsWith('/locks/proposals')) return { proposals: [{ status: 'pending' }, { status: 'confirmed' }] };
    if (url.pathname.endsWith('/qa/questions')) return { questions: [{ status: 'pending', expires_at: Date.now() / 1000 + 60 }, { status: 'pending', expires_at: Date.now() / 1000 - 60 }] };
    if (url.pathname.endsWith('/tasks')) return { tasks: [{ id: 'task-one', status: 'running' }] };
    if (url.pathname.endsWith('/sync')) { const body = JSON.parse(String(init?.body)); activeId = body.catalog_id; activeRoot = body.catalog_root; fingerprint = 'fp-b'; return currentStatus(); }
    if (url.pathname === '/api/messages') {
      if (deferMessage) await new Promise<void>(resolve => { completeMessage = resolve; });
      return { task_id: 'task-one', session_id: 'session-a' };
    }
    throw new Error(`Unexpected request: ${path}`);
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

async function mount() {
  render(<StrictMode><App /></StrictMode>);
  await screen.findByTestId('atlas-stub');
}
async function openAsk() { fireEvent.click(screen.getByRole('button', { name: '从地图发问' })); return screen.findByRole('dialog', { name: '让 Agent 帮你理解' }); }
function goAtlas() { act(() => { location.hash = '#/atlas'; window.dispatchEvent(new HashChangeEvent('hashchange')); }); }

describe('App shared Catalog and question workflows', () => {
  it('constructs the asset prompt and sends once while pending, then reuses the active task', async () => {
    deferMessage = true; await mount();
    const dialog = await openAsk();
    const preview = within(dialog).getByLabelText('提交前预览与编辑') as HTMLTextAreaElement;
    expect(preview.value).toContain('Catalog: catalog-a (fingerprint fp-a)');
    expect(preview.value).toContain('node_shipment');
    expect(preview.value).toContain('```db-kb-refs');
    fireEvent.click(within(dialog).getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(sends()).toHaveLength(1));
    const pending = screen.getByRole('button', { name: '正在发送…' });
    expect(pending).toBeDisabled(); fireEvent.click(pending);
    expect(sends()).toHaveLength(1);
    const body = JSON.parse(String(sends()[0][1].body));
    expect(body).toEqual({ session_id: 'session-a', content: preview.value });
    await act(async () => { completeMessage?.(); });
    await screen.findByTestId('chat-stub');
    goAtlas(); await screen.findByTestId('atlas-stub');
    const again = await openAsk();
    fireEvent.click(within(again).getByRole('button', { name: '发送问题' }));
    await screen.findByText('已回到正在处理这组资产的会话。');
    expect(sends()).toHaveLength(1);
  });

  it('blocks sending when the server Catalog has changed since preview', async () => {
    await mount(); const dialog = await openAsk(); fingerprint = 'fp-new';
    fireEvent.click(within(dialog).getByRole('button', { name: '发送问题' }));
    await screen.findByText(/知识目录已变化，请基于刷新后的内容重新发问/);
    expect(sends()).toHaveLength(0);
  });

  it('requires explicit Catalog switch confirmation and clears its old selection', async () => {
    await mount(); fireEvent.click(screen.getByRole('button', { name: '选择发运记录' }));
    expect(screen.getByText('已选择 1')).toBeInTheDocument();
    const select = screen.getByLabelText('当前知识目录');
    fireEvent.change(select, { target: { value: 'C:/catalog-b' } });
    let dialog = await screen.findByRole('dialog', { name: '切换知识目录' });
    expect(switches()).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }));
    expect(switches()).toHaveLength(0);
    fireEvent.change(select, { target: { value: 'C:/catalog-b' } });
    dialog = await screen.findByRole('dialog', { name: '切换知识目录' });
    fireEvent.click(within(dialog).getByRole('button', { name: '确认切换' }));
    await screen.findByText('catalog-b:fp-b');
    expect(switches()).toHaveLength(1);
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
  });

  it('switches to the selected root when two Catalogs share one logical ID', async () => {
    choices.push({ catalog_id: 'catalog-a', title: '目录 A 交付副本', catalog_root: 'C:/delivery-copy' });
    await mount();
    fireEvent.change(screen.getByLabelText('当前知识目录'), { target: { value: 'C:/delivery-copy' } });
    const dialog = await screen.findByRole('dialog', { name: '切换知识目录' });
    fireEvent.click(within(dialog).getByRole('button', { name: '确认切换' }));
    await waitFor(() => expect(switches()).toHaveLength(1));
    expect(JSON.parse(String(switches()[0][1].body))).toEqual({ catalog_id: 'catalog-a', catalog_root: 'C:/delivery-copy' });
    await waitFor(() => expect(screen.getByLabelText('当前知识目录')).toHaveValue('C:/delivery-copy'));
  });

  it('counts only pending/unexpired inbox items and rejects foreign Catalog selections', async () => {
    await mount();
    await waitFor(() => expect(screen.getByRole('link', { name: '待我处理' })).toHaveTextContent('2'));
    fireEvent.click(screen.getByRole('button', { name: '选择其他目录引用' }));
    await screen.findByText('该引用属于其他知识目录，请先切换目录。');
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
    act(() => Channel.receive({ type: 'selection', catalog_id: 'catalog-b', refs: [{ catalog_id: 'catalog-b', kind: 'node', id: 'foreign' }] }));
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
  });

  it('invalidates an open question preview when another tab updates the same Catalog', async () => {
    await mount(); fireEvent.click(screen.getByRole('button', { name: '选择发运记录' }));
    await openAsk(); fingerprint = 'fp-revised';
    act(() => Channel.receive({ type: 'catalog' }));
    await screen.findByText('catalog-a:fp-revised');
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '让 Agent 帮你理解' })).not.toBeInTheDocument();
    expect(sends()).toHaveLength(0);
  });

  it('only synchronizes selections from the same physical Catalog snapshot', async () => {
    await mount();
    const event = { type: 'selection', catalog_id: activeId, catalog_root: activeRoot,
      catalog_fingerprint: fingerprint, refs: [{ catalog_id: activeId, kind: 'node', id: 'node_shipment' }] };
    act(() => Channel.receive({ ...event, catalog_root: 'C:/other-copy' }));
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
    act(() => Channel.receive({ ...event, catalog_fingerprint: 'fp-old' }));
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
    act(() => Channel.receive(event));
    expect(screen.getByText('已选择 1')).toBeInTheDocument();
  });

  it('removes stale selection when the active Catalog becomes unavailable', async () => {
    await mount(); fireEvent.click(screen.getByRole('button', { name: '选择发运记录' }));
    activeId = ''; act(() => window.dispatchEvent(new Event('catalog-stale')));
    await screen.findByText('从一份知识目录开始');
    expect(screen.queryByText('已选择 1')).not.toBeInTheDocument();
  });

  it('opens the conversational workspace by default at / and routes #/ops into WorkPanel tabs', async () => {
    window.history.replaceState(null, '', '/');
    render(<StrictMode><App /></StrictMode>);
    const chat = await screen.findByTestId('chat-stub');
    expect(chat).toHaveTextContent('当前会话 session-a 面板:none');
    expect(screen.queryByTestId('atlas-stub')).not.toBeInTheDocument();

    act(() => { location.hash = '#/ops'; window.dispatchEvent(new HashChangeEvent('hashchange')); });
    await waitFor(() => expect(screen.getByTestId('chat-stub')).toHaveTextContent('面板:tasks'));
  });
});
