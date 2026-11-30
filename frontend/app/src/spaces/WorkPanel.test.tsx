import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import WorkPanel from './WorkPanel';
import { request } from '../api/http';

vi.mock('../api/http', async importOriginal => ({
  ...(await importOriginal<typeof import('../api/http')>()), request: vi.fn(),
}));
vi.mock('./Chat', () => ({ ToolCall: () => null }));

const props = {
  activeTab: 'assets' as const,
  onTabChange: vi.fn(), onClose: vi.fn(), sessionId: 's1',
  catalogId: 'catalog-a', catalogRoot: 'C:/catalog-a', catalogFingerprint: 'fp-a',
  inspectedAsset: null, onInspectAsset: vi.fn(), onOpenAtlasAsset: vi.fn(),
};
const continuation = { query: '运单', offset: 2, limit: 2, expected_catalog_fingerprint: 'fp-a' };
const row = (id: string, title: string, kind = 'node') => ({ asset_kind: kind, asset_id: id, title });
const result = (assets: ReturnType<typeof row>[], next: unknown = null) => ({
  status: next ? 'partial' : 'ok', catalog_fingerprint: 'fp-a', coverage: { complete: true },
  domains: [{ domain_id: 'dispatch', assets }],
  page: { total: 3, total_kind: 'exact', next_query: next ? { arguments: next } : null },
});
function search() {
  fireEvent.change(screen.getByLabelText('在工作面板检索知识资产'), { target: { value: '运单' } });
  fireEvent.click(screen.getByRole('button', { name: '检索' }));
}

beforeEach(() => { vi.mocked(request).mockReset(); vi.clearAllMocks(); });
afterEach(cleanup);

describe('traditional workspace Catalog search', () => {
  it('shows the node identity basis alongside the business definition', async () => {
    vi.mocked(request).mockResolvedValue({identity: {title: '审核表', basis: 'inferred'}, business_definition: '审核用途'});
    render(<WorkPanel {...props} inspectedAsset={{catalog_id: 'catalog-a', kind: 'node', id: 'audit'}} />);
    expect(await screen.findByText(/依据：推断/)).toBeTruthy();
  });

  it('uses the snapshot-aware v2 search and exact continuation without silently dropping later assets', async () => {
    vi.mocked(request)
      .mockResolvedValueOnce(result([row('node_orders', '运单事实表'), row('text_script', '运单加工脚本', 'script')], continuation))
      .mockResolvedValueOnce(result([row('node_orders', '运单事实表'), row('text_note', '统计说明', 'text')]));
    render(<WorkPanel {...props} />);
    search();
    await screen.findByRole('button', { name: /运单事实表/ });
    expect(screen.getByRole('status').textContent).toContain('已显示 2 / 3');
    const [path, init] = vi.mocked(request).mock.calls[0];
    expect(path).toBe('/api/plugins/db_kb/view/search');
    expect(JSON.parse(String(init?.body))).toMatchObject({ query: '运单', expected_catalog_fingerprint: 'fp-a', limit: 20 });
    fireEvent.click(screen.getByRole('button', { name: /运单加工脚本/ }));
    expect(props.onInspectAsset).toHaveBeenCalledWith(expect.objectContaining({ kind: 'text', id: 'text_script', catalog_id: 'catalog-a' }));
    fireEvent.click(screen.getByRole('button', { name: '读取更多检索结果' }));
    await screen.findByRole('button', { name: /统计说明/ });
    expect(JSON.parse(String(vi.mocked(request).mock.calls[1][1]?.body))).toEqual(continuation);
    expect(screen.getAllByRole('button', { name: /运单事实表/ })).toHaveLength(1);
    expect(screen.getByRole('status').textContent).toContain('已显示 3 / 3');
    expect(screen.queryByRole('button', { name: '读取更多检索结果' })).toBeNull();
  });

  it.each(['catalogId', 'catalogRoot', 'catalogFingerprint'] as const)(
    'clears old results and ignores a late page after %s changes', async changed => {
      let completeOldPage!: (value: unknown) => void;
      let oldSignal: AbortSignal | null | undefined;
      vi.mocked(request)
        .mockResolvedValueOnce(result([row('node_old', '旧目录结果')], continuation))
        .mockImplementationOnce((_path, init) => {
          oldSignal = init?.signal;
          return new Promise(resolve => { completeOldPage = resolve; });
        });
      const { rerender } = render(<WorkPanel {...props} />);
      search();
      await screen.findByRole('button', { name: /旧目录结果/ });
      fireEvent.click(screen.getByRole('button', { name: '读取更多检索结果' }));
      await waitFor(() => expect(completeOldPage).toBeTypeOf('function'));
      rerender(<WorkPanel {...props} {...{ [changed]: `next-${changed}` }} />);
      expect(oldSignal?.aborted).toBe(true);
      expect(screen.queryByRole('button', { name: /旧目录结果/ })).toBeNull();
      expect((screen.getByLabelText('在工作面板检索知识资产') as HTMLInputElement).value).toBe('');
      await act(async () => completeOldPage(result([row('node_late', '迟到的旧结果')])));
      expect(screen.queryByRole('button', { name: /迟到的旧结果/ })).toBeNull();
      expect(screen.queryByRole('button', { name: '读取更多检索结果' })).toBeNull();
      expect(screen.queryByText('正在检索知识资产…')).toBeNull();
    },
  );

  it('shows structured query failures and distinguishes incomplete zero results from a complete search', async () => {
    vi.mocked(request)
      .mockResolvedValueOnce({ status: 'error', error: { code: 'response_item_too_large', message: '请缩小检索范围' } })
      .mockResolvedValueOnce({
        status: 'partial', catalog_fingerprint: 'fp-a', domains: [], coverage: { complete: false },
        page: { total: null, total_kind: 'unknown', next_query: null },
      });
    render(<WorkPanel {...props} />);
    search();
    expect((await screen.findByRole('alert')).textContent).toContain('请缩小检索范围');
    fireEvent.click(screen.getByRole('button', { name: '检索' }));
    expect((await screen.findByRole('status')).textContent).toContain('部分来源未完成检索');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
