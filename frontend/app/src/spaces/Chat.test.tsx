import {act,cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react';
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import Chat from './Chat';
import {request} from '../api/http';

vi.mock('../api/http',async importOriginal=>({...(await importOriginal<typeof import('../api/http')>()),request:vi.fn()}));
class MockStream{
  static CLOSED=2;static instances:MockStream[]=[];readyState=1;onerror:(()=>void)|null=null;listeners:Record<string,((event:any)=>void)[]>={};
  constructor(public url:string){MockStream.instances.push(this);}
  addEventListener(type:string,fn:(event:any)=>void){(this.listeners[type]||=[]).push(fn);}
  close(){this.readyState=2;}
  emit(type:string,data:any,id=1){this.listeners[type]?.forEach(fn=>fn({data:JSON.stringify(data),lastEventId:String(id)}));}
}
let messages:any[],tasks:any[],toolCalls:any[];
const props={sessionId:'s1',onSession:vi.fn(),onNavigateAsset:vi.fn(),catalogId:'catalog',catalogFingerprint:'fp',catalogRoot:'C:/catalog',assetIndex:{}};
beforeEach(()=>{
  localStorage.clear();
  vi.stubGlobal('EventSource',MockStream);MockStream.instances=[];messages=[];tasks=[];toolCalls=[];
  vi.mocked(request).mockReset();
  vi.mocked(request).mockImplementation(async(path:string,init?:RequestInit)=>{
    if(path==='/api/messages')return {task_id:'t1',session_id:'s1'} as any;
    if(path==='/api/sessions')return {sessions:[{id:'s1',name:'测试会话'}],active_id:'s1'} as any;
    if(path==='/api/sessions/s1')return {id:'s1',name:'测试会话',token_usage:{context_tokens:14200,context_limit:1000000,compact_trigger_ratio:0.7,last_prompt_tokens:13800,last_completion_tokens:400,total_prompt_tokens:26900,total_completion_tokens:1740,total_tokens:28640,call_count:3}} as any;
    if(path.includes('/messages?'))return {messages,has_more:false} as any;
    if(path.endsWith('/tasks'))return {tasks} as any;
    if(path.endsWith('/queue'))return {items:[]} as any;
    if(path.startsWith('/api/tool-calls?'))return {calls:toolCalls,total:toolCalls.length} as any;
    if(path.includes('/uploads?'))return {path:'C:/uploads/note.txt',name:'note.txt',mime:'',size:4} as any;
    if(path==='/api/commands')return [{name:'compact',usage:'/compact [方向]',description:'压缩历史消息为摘要'},{name:'cut',usage:'/cut [块名]',description:'切分上下文块'},{name:'head',usage:'/head [头名]',description:'切换上下文头'},{name:'clear',usage:'/clear',description:'清空当前对话'}] as any;
    if(path==='/api/settings')return {roles:[],models:[],config:{llm:{}},config_yaml:'llm: {}'} as any;
    if(path==='/api/prompt-snippets')return {snippets:[]} as any;
    if(path==='/api/prompts/base')return {prompts:[{layer:'l1',content:'# L1'}]} as any;
    if(path==='/api/sessions/s1/qa/questions')return {questions:[]} as any;
    throw new Error(`unexpected ${path} ${init?.method}`);
  });
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
describe('host chat integration',()=>{
  it('folds calls under their delegate and keeps calls with unloaded parents accessible', async () => {
    messages = [{id: 11, role: 'assistant', content: '准备就绪'}];
    toolCalls = [
      {id: 'p', name: 'custom_subagent', message_id: 11, status: 'done'},
      {id: 'c', name: 'terminal', parent_record_id: 'p', message_id: 11, status: 'done'},
      {id: 'f', name: 'catalog_finalize', message_id: 11, status: 'done'},
      {id: 'orphan', name: 'read_file', parent_record_id: 'other', message_id: 11, status: 'done'},
    ];
    render(<Chat {...props}/>);
    const group = (await screen.findByText('子代理工具活动（1）')).closest('details')!;
    expect(group.open).toBe(false);
    expect(group.textContent).toContain('终端命令');
    expect(screen.getByRole('button', {name: /执行目录后处理/})).toBeTruthy();
    expect(screen.getByRole('button', {name: /读取文件/})).toBeTruthy();
  });

  it('shows the reading checklist and material gaps without expanding the tool call', async () => {
    const previous = vi.mocked(request).getMockImplementation()!;
    vi.mocked(request).mockImplementation(async (path, init) => path.startsWith('/api/tool-calls/build?')
      ? { text: JSON.stringify({todo_path: 'dispatch/TODO.md', todo_done: 1, todo_total: 3,
          next_todos: ['阅读第 2 批'], material_warning: '交接.pdf 未完整读取'}) } : previous(path, init));
    messages = [{id: 12, role: 'assistant', content: '准备完成'}];
    toolCalls = [{id: 'build', name: 'catalog_builder', message_id: 12, status: 'done'}];
    render(<Chat {...props}/>);
    expect(await screen.findByText('阅读第 2 批')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('交接.pdf');
  });

  it('opens publication approval and sends only the selected decision', async () => {
    const previous = vi.mocked(request).getMockImplementation()!;
    vi.mocked(request).mockImplementation(async (path, init) => {
      if (path.endsWith('/qa/questions')) return {questions: [{id: 'risk', kind: 'publication_approval',
        status: 'pending', question: '物理表缺失', expires_at: Date.now() / 1000 + 60}]};
      if (path.endsWith('/risk/answer')) return {ok: true};
      return previous(path, init);
    });
    render(<Chat {...props} publicationApproval="risk"/>);
    const reject = await screen.findByRole('button', {name: '暂不发布'});
    expect(vi.mocked(request).mock.calls.some(([path]) => path.endsWith('/risk/answer'))).toBe(false);
    fireEvent.click(reject);
    await waitFor(() => expect(request).toHaveBeenCalledWith('/api/sessions/s1/qa/questions/risk/answer',
      expect.objectContaining({body: JSON.stringify({answer: '暂不发布'})})));
  });

  it('renders main-layer streaming turns once across replay and refresh',async()=>{
    messages=[{id:11,task_id:'t1',role:'assistant',partial:1,content:'已保存',extra:JSON.stringify({stream_turn_id:'turn1'})}];tasks=[{id:'t1',type:'top',status:'running'}];
    render(<Chat {...props}/>);await screen.findByText('已保存');await waitFor(()=>expect(MockStream.instances).toHaveLength(1));
    await act(async()=>{const s=MockStream.instances[0];s.emit('token',{layer:'l0_5_1',delta:'已保存',turn_id:'turn1',message_id:11},1);s.emit('token',{layer:'l0_5_1',delta:'，新内容',turn_id:'turn1',message_id:11},2);s.emit('token',{layer:'l0_5_1',delta:'，新内容',turn_id:'turn1',message_id:11},2);s.emit('token',{layer:'subagent',delta:'隐藏输出',turn_id:'turnX'},3);});
    expect(screen.getAllByText('已保存，新内容')).toHaveLength(1);expect(screen.queryByText('隐藏输出')).toBeNull();
    messages=[{...messages[0],partial:0,content:'已保存，新内容'}];tasks=[{id:'t1',type:'top',status:'done'}];
    await act(async()=>MockStream.instances[0].emit('status',{status:'done'},4));
    await waitFor(()=>expect(screen.getAllByText('已保存，新内容')).toHaveLength(1));expect(MockStream.instances[0].readyState).toBe(2);
  });
  it('submits local file references with explicit session without activation or heads/blocks polling',async()=>{
    render(<Chat {...props}/>);await screen.findByRole('heading',{name:'测试会话'});
    fireEvent.change(screen.getByLabelText('本机路径'),{target:{value:'C:/materials/a.sql'}});fireEvent.click(screen.getByText('添加引用'));
    fireEvent.change(screen.getByLabelText('消息'),{target:{value:'解释这个脚本'}});fireEvent.click(screen.getByRole('button',{name:'发送'}));
    await waitFor(()=>expect(request).toHaveBeenCalledWith('/api/messages',expect.objectContaining({method:'POST'})));
    const sent=vi.mocked(request).mock.calls.find(([path])=>path==='/api/messages')!;
    expect(JSON.parse(String(sent[1]?.body))).toEqual({session_id:'s1',content:'解释这个脚本',attachments:['C:/materials/a.sql']});
    expect(vi.mocked(request).mock.calls.some(([path])=>path.endsWith('/activate'))).toBe(false);
    expect(vi.mocked(request).mock.calls.some(([path])=>path.endsWith('/heads')||path.endsWith('/blocks'))).toBe(false);
  });
  it('uploads binary file bodies rather than multipart then preserves returned path',async()=>{
    const {container}=render(<Chat {...props}/>);await screen.findByRole('heading',{name:'测试会话'});
    const file=new File(['test'],'note.txt',{type:'text/plain'});fireEvent.change(container.querySelector('input[type=file]')!,{target:{files:[file]}});
    await screen.findByText('note.txt');const upload=vi.mocked(request).mock.calls.find(([path])=>path.includes('/uploads?'))!;
    expect(upload[1]?.body).toBe(file);expect(upload[0]).toContain('filename=note.txt');
  });
  it.each(['root','fingerprint'])('invalidates resolved text references after a same-ID %s change without clearing the draft',async changed=>{
    messages=[{id:11,role:'assistant',content:'请看 [[text_report]]'}];
    const implementation=vi.mocked(request).getMockImplementation()!;
    let current={...props};let exists=true;
    vi.mocked(request).mockImplementation(async(path:string,init?:RequestInit)=>{
      if(path.endsWith('/status'))return {catalog_id:current.catalogId,catalog_root:current.catalogRoot,catalog_fingerprint:current.catalogFingerprint} as any;
      if(path.includes('/view/text/')){if(!exists)throw new Error('Not found');return {catalog_id:current.catalogId,catalog_fingerprint:current.catalogFingerprint,title:'已验证文档'} as any;}
      return implementation(path,init);
    });
    const {rerender}=render(<Chat {...current}/>);
    await screen.findByRole('button',{name:'已验证文档 ↗'});
    fireEvent.change(screen.getByLabelText('消息'),{target:{value:'保留未发送草稿'}});
    exists=false;
    current={...current,...(changed==='root'?{catalogRoot:'C:/catalog-copy'}:{catalogFingerprint:'next-fp'})};
    rerender(<Chat {...current}/>);
    await waitFor(()=>expect(screen.queryByRole('button',{name:'已验证文档 ↗'})).toBeNull());
    expect((screen.getByLabelText('消息') as HTMLTextAreaElement).value).toBe('保留未发送草稿');
    expect(screen.getByText('请看 [[text_report]]')).toBeTruthy();
  });
  it('aborts and ignores a late reference result from an older Catalog snapshot',async()=>{
    messages=[{id:11,role:'assistant',content:'请看 [[text_report]]'}];
    const implementation=vi.mocked(request).getMockImplementation()!;
    let current={...props};let resolveOld!:(value:unknown)=>void;let oldSignal:AbortSignal|null|undefined;
    vi.mocked(request).mockImplementation(async(path:string,init?:RequestInit)=>{
      if(path.endsWith('/status'))return {catalog_id:current.catalogId,catalog_root:current.catalogRoot,catalog_fingerprint:current.catalogFingerprint} as any;
      if(path.includes('/view/text/')){
        if(path.endsWith('=fp')){oldSignal=init?.signal;return new Promise(resolve=>{resolveOld=resolve;}) as any;}
        throw new Error('Not found');
      }
      return implementation(path,init);
    });
    const {rerender}=render(<Chat {...current}/>);
    await waitFor(()=>expect(resolveOld).toBeTypeOf('function'));
    fireEvent.change(screen.getByLabelText('消息'),{target:{value:'保留草稿'}});
    current={...current,catalogFingerprint:'next-fp'};rerender(<Chat {...current}/>);
    expect(oldSignal?.aborted).toBe(true);
    await act(async()=>resolveOld({catalog_id:'catalog',catalog_fingerprint:'fp',title:'过期文档'}));
    expect(screen.queryByRole('button',{name:'过期文档 ↗'})).toBeNull();
    expect((screen.getByLabelText('消息') as HTMLTextAreaElement).value).toBe('保留草稿');
  });

  it('supports slash-command autocomplete while hiding cut/head, inline session creation, and dialogs',async()=>{
    const implementation=vi.mocked(request).getMockImplementation()!;
    vi.mocked(request).mockImplementation(async(path:string,init?:RequestInit)=>{
      if(path==='/api/sessions'&&init?.method==='POST'){
        const body=JSON.parse(String(init.body));
        return {id:'s2',name:body.name} as any;
      }
      return implementation(path,init);
    });
    render(<Chat {...props}/>);
    await screen.findByRole('heading',{name:'测试会话'});

    // Non-technical UX: cut, heads/blocks, and Stage-2 review buttons are absent
    expect(screen.queryByRole('button',{name:'切块'})).toBeNull();
    expect(screen.queryByRole('button',{name:'上下文'})).toBeNull();
    expect(screen.queryByRole('button',{name:/^审阅/})).toBeNull();

    // Slash command menu appears on `/` with /compact, while /cut and /head are filtered out
    const input=screen.getByLabelText('消息') as HTMLTextAreaElement;
    fireEvent.change(input,{target:{value:'/'}});
    const compactOption=await screen.findByRole('option',{name:/\/compact/});
    expect(screen.queryByRole('option',{name:/\/cut/})).toBeNull();
    expect(screen.queryByRole('option',{name:/\/head/})).toBeNull();
    fireEvent.click(compactOption);
    expect(input.value).toBe('/compact ');

    // Inline session creation calls POST /api/sessions and switches session
    const nameInput=screen.getByLabelText('新会话名称');
    fireEvent.change(nameInput,{target:{value:'供应链核查'}});
    fireEvent.click(screen.getByRole('button',{name:'新建'}));
    await waitFor(()=>expect(props.onSession).toHaveBeenCalledWith('s2'));

    // Settings and QA dialogs open and close cleanly
    fireEvent.click(screen.getByRole('button',{name:'设置与资源'}));
    expect(await screen.findByRole('dialog',{name:'设置与资源'})).toBeTruthy();
    fireEvent.click(screen.getByLabelText('关闭设置'));

    fireEvent.click(screen.getByRole('button',{name:/独立问答/}));
    expect(await screen.findByRole('dialog',{name:'独立问答'})).toBeTruthy();
  });

  it('folds all reasoning and tool calls with one click, updates token meter live, and keeps WorkPanel to 4 tabs',async()=>{
    messages=[{id:11,task_id:'t1',role:'assistant',content:'核查完毕',reasoning:'先读取表结构'}];
    tasks=[{id:'t1',type:'top',status:'running'}];
    toolCalls=[{id:'c1',message_id:11,name:'db_kb_get_node',status:'done',duration_ms:320}];
    render(<Chat {...props}/>);
    await screen.findByText('核查完毕');
    await waitFor(()=>expect(MockStream.instances).toHaveLength(1));

    // Prominent token meter shows context window and cumulative session usage
    const meter=screen.getByRole('button',{name:/Token · 上下文 14\.2k \/ 1M/});
    expect(meter.textContent).toContain('累计消耗 28.6k');
    fireEvent.click(meter);
    const popover=screen.getByRole('region',{name:'Token 用量明细'});
    expect(popover.textContent).toContain('28,640 tokens');
    expect(popover.textContent).toContain('共 3 次模型调用');

    // Live SSE usage event updates context and cumulative token counts immediately
    await act(async()=>{
      MockStream.instances[0].emit('usage',{layer:'l1',prompt_tokens:18500,completion_tokens:500,total_prompt_tokens:45400,total_completion_tokens:2240,calls:4},1);
    });
    expect(screen.getByRole('button',{name:/Token · 上下文 19k \/ 1M/}).textContent).toContain('累计消耗 47.6k');

    // One-click collapse folds both reasoning and tool calls into a compact summary pill
    expect(screen.getByText('读取数据对象')).toBeTruthy();
    fireEvent.click(screen.getByRole('button',{name:'折叠思考与工具'}));
    expect(await screen.findByText('已收起：思考过程 · 1 次工具调用')).toBeTruthy();
    fireEvent.click(screen.getByRole('button',{name:'展开思考与工具'}));
    expect(screen.queryByText('已收起：思考过程 · 1 次工具调用')).toBeNull();

    // WorkPanel exposes Tasks, Assets, Async, and Diagnostics only (Review deferred to Stage 2)
    fireEvent.click(screen.getByRole('button',{name:'工作面板'}));
    await screen.findByText('当前会话任务');
    const tabs=screen.getAllByRole('tab').map(el=>el.textContent?.trim());
    expect(tabs).toEqual(['任务','知识资产','异步池','诊断']);
  });

  it('opens WorkPanel read-only asset inspector when clicking an inline asset chip',async()=>{
    messages=[{id:11,role:'assistant',content:'请核对 [[node_orders]]'}];
    const indexWithNode={node_orders:{catalog_id:'catalog',kind:'node' as const,id:'node_orders',title:'订单事实表'}};
    const implementation=vi.mocked(request).getMockImplementation()!;
    vi.mocked(request).mockImplementation(async(path:string,init?:RequestInit)=>{
      if(path.includes('/view/node/node_orders')){
        return {catalog_id:'catalog',catalog_fingerprint:'fp',identity:{title:'订单事实表',name:'dwd.orders'},fields:[{name:'order_id',data_type:'bigint',description:'订单主键'}]} as any;
      }
      return implementation(path,init);
    });
    const {rerender}=render(<Chat {...props} assetIndex={indexWithNode}/>);
    const chip=await screen.findByRole('button',{name:'订单事实表 ↗'});
    fireEvent.click(chip);
    expect(await screen.findByText('order_id')).toBeTruthy();
    fireEvent.click(screen.getByRole('button',{name:/大屏定位/}));
    expect(props.onNavigateAsset).toHaveBeenCalledWith(expect.objectContaining({id:'node_orders'}));
    fireEvent.change(screen.getByLabelText('消息'),{target:{value:'保留未发送的建库要求'}});
    rerender(<Chat {...props} catalogRoot="C:/catalog-copy" assetIndex={indexWithNode}/>);
    await waitFor(()=>expect(screen.queryByText('order_id')).toBeNull());
    expect((screen.getByLabelText('消息') as HTMLTextAreaElement).value).toBe('保留未发送的建库要求');
  });
});
