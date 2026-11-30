import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import Review from './Review';

const { requestMock } = vi.hoisted(() => ({ requestMock: vi.fn() }));
vi.mock('../api/http', async importOriginal => ({ ...(await importOriginal<typeof import('../api/http')>()), request: requestMock }));

let activeCatalog: string;
let activeRoot: string;
let activeFingerprint: string;
let proposals: any[];
let questions: any[];
let failConfirm: boolean;
const first = {
  proposal_id: 'p1', asset_id: 'shipment', asset_kind: 'node', status: 'pending', diff_count: 25,
  diff_fingerprint: 'diff-frozen', offset: 0, limit: 20, returned: 20,
  diff_summary: [{ target_path: 'shipment#field.cost', action: 'modify_locked', existing_lock_note: '已核定口径', before: { cost: 'old' }, after: { cost: 'new' } }],
  next_query: { params: { offset: 20, limit: 20, expected_diff_fingerprint: 'diff-frozen' } },
};

function mount() {
  const props = { sessionId: 's1', catalogId: 'catalog-a', catalogRoot: 'C:/catalog-a', catalogFingerprint: 'fp', onNavigateAsset: vi.fn(), onInboxCount: vi.fn() };
  return { ...render(<Review {...props} />), props };
}

beforeEach(() => {
  activeCatalog = 'catalog-a'; proposals = [first]; questions = []; failConfirm = false;
  activeRoot = 'C:/catalog-a'; activeFingerprint = 'fp';
  requestMock.mockReset();
  requestMock.mockImplementation(async (path: string, init?: RequestInit) => {
    const url = new URL(path, 'http://test');
    if (url.pathname.endsWith('/locks/proposals')) return { proposals };
    if (url.pathname.endsWith('/status')) return { catalog_id: activeCatalog, catalog_root: activeRoot, catalog_fingerprint: activeFingerprint };
    if (url.pathname.endsWith('/qa/questions')) return { questions };
    if (url.pathname.endsWith('/locks/p1/diffs')) {
      return url.searchParams.get('offset') === '20'
        ? { ...first, offset: 20, returned: 5, diff_summary: [{ target_path: 'shipment#field.total', action: 'unlock', before: { locked: true }, after: { locked: false } }], next_query: null }
        : first;
    }
    if (url.pathname.endsWith('/confirm')) {
      if (failConfirm) throw new Error('Lock proposal is stale; recompute the complete change');
      proposals = []; return { status: 'applied' };
    }
    if (url.pathname.endsWith('/reject')) { proposals = []; return { status: 'rejected' }; }
    if (url.pathname.endsWith('/answer')) {
      const answer = JSON.parse(String(init?.body)).answer;
      questions = questions.map(q => q.id === 'q1' ? { ...q, status: 'answered', answer } : q);
      return { accepted: true };
    }
    if (url.pathname.endsWith('/view/catalog')) return { catalog_fingerprint: 'fp', global_texts: [], domains: [{ domain_id: 'd1' }] };
    if (url.pathname.endsWith('/view/graph')) return { nodes: [{ node_id: 'hidden', name: '隐藏对象', basis: 'pending', display: { state: 'hidden' } }], edges: [], budget: { omitted_count: 5 } };
    if (url.pathname.endsWith('/view/domain/d1')) return { texts: [{ text_id: 'issue1', title: '待确认口径', kind: 'issue' }], pages: { texts: { next_query: null } } };
    if (url.pathname.endsWith('/view/waterfall')) return { headwater_probe_recommendations: [{ rank: 1, target_path: 'shipment#field.cost', asset_kind: 'node', summary: '需要核对费用来源', basis: 'pending', waterfall_taint_cone_size: 8, downstream_nodes: ['a'], affected_texts: [] }] };
    throw new Error(`Unexpected request: ${path}`);
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('Review decisions', () => {
  it('requires explicit confirmation and allows an unread page with a clear notice', async () => {
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    await screen.findByText(/已查看 1\/2 页/);
    fireEvent.click(screen.getByRole('button', { name: '确认变更' }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText(/仍有 1 页未查看/)).toBeInTheDocument();
    expect(requestMock.mock.calls.some(([path]) => path.endsWith('/confirm'))).toBe(false);
    fireEvent.click(within(dialog).getByRole('button', { name: '确认并应用' }));
    await screen.findByText('提案已确认，变更已应用。');
    expect(requestMock.mock.calls.filter(([path]) => path.endsWith('/confirm'))).toHaveLength(1);
  });

  it('preserves the diff fingerprint across page navigation and reports read pages', async () => {
    const { props } = mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    await screen.findByText(/已查看 1\/2 页/);
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await screen.findByText(/已查看 2\/2 页/);
    const pageCall = requestMock.mock.calls.find(([path]) => path.includes('offset=20'));
    expect(pageCall?.[0]).toContain('expected_diff_fingerprint=diff-frozen');
    fireEvent.click(screen.getByRole('button', { name: 'shipment#field.total' }));
    expect(props.onNavigateAsset).toHaveBeenCalledWith(expect.objectContaining({ id: 'shipment', sub: '#field.total', catalog_id: 'catalog-a' }));
    fireEvent.click(screen.getByRole('button', { name: '上一页' }));
    await screen.findByText('shipment#field.cost');
    expect(screen.getByText(/已查看 2\/2 页/)).toBeInTheDocument();
  });

  it('keeps a stale proposal reviewable without automatically retrying the write', async () => {
    failConfirm = true; mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    fireEvent.click(await screen.findByRole('button', { name: '确认变更' }));
    fireEvent.click(screen.getByRole('button', { name: '确认并应用' }));
    await screen.findByRole('alert');
    fireEvent.click(screen.getByRole('button', { name: '重新载入提案' }));
    await screen.findByText(/已查看 1\/2 页/);
    expect(requestMock.mock.calls.filter(([path]) => path.endsWith('/confirm'))).toHaveLength(1);
  });

  it('blocks a decision if the global catalog has switched', async () => {
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    fireEvent.click(await screen.findByRole('button', { name: '确认变更' }));
    activeCatalog = 'elsewhere';
    fireEvent.click(screen.getByRole('button', { name: '确认并应用' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Catalog 已切换');
    expect(requestMock.mock.calls.some(([path]) => path.endsWith('/confirm'))).toBe(false);
  });

  it.each(['root', 'fingerprint'])('blocks confirmation when the same Catalog ID changes %s', async changed => {
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    fireEvent.click(await screen.findByRole('button', { name: '确认变更' }));
    if (changed === 'root') activeRoot = 'C:/copy-of-catalog-a';
    else activeFingerprint = 'new-fp';
    fireEvent.click(screen.getByRole('button', { name: '确认并应用' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Catalog 已切换或更新');
    expect(requestMock.mock.calls.some(([path]) => path.endsWith('/confirm'))).toBe(false);
  });

  it('invalidates an open confirmation and old diff when the snapshot changes', async () => {
    const { props, rerender } = mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    fireEvent.click(await screen.findByRole('button', { name: '确认变更' }));
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    activeFingerprint = 'new-fp';
    rerender(<Review {...props} catalogFingerprint={activeFingerprint} />);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByText('shipment#field.cost')).not.toBeInTheDocument();
    expect(requestMock.mock.calls.some(([path]) => path.endsWith('/confirm'))).toBe(false);
  });

  it('discards a late diff page after switching to a different root with the same ID', async () => {
    const implementation = requestMock.getMockImplementation()!;
    let resolvePage!: (value: unknown) => void;
    requestMock.mockImplementation((path: string, init?: RequestInit) => path.includes('/locks/p1/diffs')
      ? new Promise(resolve => { resolvePage = resolve; }) : implementation(path, init));
    const { props, rerender } = mount();
    fireEvent.click(await screen.findByRole('button', { name: /shipment.*25 处变更/ }));
    await waitFor(() => expect(resolvePage).toBeTypeOf('function'));
    activeRoot = 'C:/copy-of-catalog-a';
    rerender(<Review {...props} catalogRoot={activeRoot} />);
    await act(async () => resolvePage(first));
    expect(screen.queryByText('shipment#field.cost')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '确认变更' })).not.toBeInTheDocument();
  });

  it('clears quality results when the Catalog fingerprint changes', async () => {
    const { props, rerender } = mount();
    fireEvent.click(screen.getByRole('button', { name: '待确认与冲突' }));
    fireEvent.click(screen.getByRole('button', { name: '读取当前快照' }));
    await screen.findByText('隐藏对象');
    activeFingerprint = 'new-fp';
    rerender(<Review {...props} catalogFingerprint={activeFingerprint} />);
    expect(screen.queryByText('隐藏对象')).not.toBeInTheDocument();
    expect(screen.getByText('读取快照，查看需要复核的资产。')).toBeInTheDocument();
  });

  it('discards late quality results from a previous snapshot', async () => {
    const implementation = requestMock.getMockImplementation()!;
    let resolveGraph!: (value: unknown) => void;
    requestMock.mockImplementation((path: string, init?: RequestInit) => path.includes('/view/graph')
      ? new Promise(resolve => { resolveGraph = resolve; }) : implementation(path, init));
    const { props, rerender } = mount();
    fireEvent.click(screen.getByRole('button', { name: '待确认与冲突' }));
    fireEvent.click(screen.getByRole('button', { name: '读取当前快照' }));
    await waitFor(() => expect(resolveGraph).toBeTypeOf('function'));
    activeFingerprint = 'new-fp';
    rerender(<Review {...props} catalogFingerprint={activeFingerprint} />);
    await act(async () => resolveGraph({ nodes: [{ node_id: 'old', name: '旧快照对象', basis: 'pending' }], edges: [], budget: { omitted_count: 0 } }));
    expect(screen.queryByText('旧快照对象')).not.toBeInTheDocument();
    expect(screen.getByText('读取快照，查看需要复核的资产。')).toBeInTheDocument();
  });

  it('uses the originating session/question and excludes expired questions from inbox count', async () => {
    questions = [
      { id: 'q1', status: 'pending', question: '请确认统计周期', expires_at: Date.now() / 1000 + 120 },
      { id: 'q2', status: 'pending', question: '已过期的问题', expires_at: Date.now() / 1000 - 1 },
    ];
    const { props } = mount();
    const input = await screen.findByLabelText('你的回答');
    expect(screen.getAllByRole('textbox')).toHaveLength(1);
    await waitFor(() => expect(props.onInboxCount).toHaveBeenLastCalledWith(2));
    fireEvent.change(input, { target: { value: '  按自然日  ' } });
    fireEvent.click(screen.getByRole('button', { name: '提交回答' }));
    await screen.findByText('回答已交给发起问题的 Agent。');
    const call = requestMock.mock.calls.find(([path]) => path.endsWith('/answer'));
    expect(call?.[0]).toBe('/api/sessions/s1/qa/questions/q1/answer');
    expect(JSON.parse(String(call?.[1].body))).toEqual({ answer: '按自然日' });
  });

  it('shows hidden conflict candidates, issue documents and incomplete coverage', async () => {
    const { props } = mount();
    fireEvent.click(screen.getByRole('button', { name: '待确认与冲突' }));
    fireEvent.click(screen.getByRole('button', { name: '读取当前快照' }));
    await screen.findByText('隐藏对象');
    expect(screen.getByText(/图索引另有 5 个对象未返回/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /待确认口径/ }));
    expect(props.onNavigateAsset).toHaveBeenCalledWith(expect.objectContaining({ id: 'issue1', kind: 'text' }));
  });

  it('renders impact findings and allows navigation without asset writes', async () => {
    const { props } = mount();
    fireEvent.click(screen.getByRole('button', { name: '质量与影响' }));
    fireEvent.click(screen.getByRole('button', { name: '查看影响' }));
    await screen.findByText('需要核对费用来源', { selector: 'strong' });
    fireEvent.click(screen.getByRole('button', { name: '查看资产' }));
    expect(props.onNavigateAsset).toHaveBeenCalledWith(expect.objectContaining({ id: 'shipment', sub: '#field.cost' }));
    expect(requestMock.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
  });
});
