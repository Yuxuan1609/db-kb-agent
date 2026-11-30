import {useEffect,useMemo,useRef,useState} from 'react';
import type {PointerEvent as ReactPointerEvent} from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {ArrowLeft,ArrowUpRight,ChevronRight,Focus,Layers,Maximize2,Minus,Plus,Search,SlidersHorizontal,X,GitBranch,FileText,Pin,MessageSquare,ExternalLink} from 'lucide-react';
import {request,qs,json,KB} from '../api/http';
import type {AssetRef} from '../model';
import {computeGeometry,edgePaths,hiddenNeighbors} from './geometry';
import type {Lod} from './geometry';
import './Atlas.css';

type Props={catalog:any;fingerprint:string;selection:AssetRef[];onSelect:(ref:AssetRef)=>void;onAsk:(refs:AssetRef[])=>void;onIndex:(items:Record<string,AssetRef>)=>void;focus?:AssetRef;onFocusConsumed?:()=>void};
const BASIS:Record<string,string>={verified:'人工核实',direct:'实质证据',inferred:'推断',pending:'待确认',conflict:'口径冲突',unknown:'未知'};
const ROLES:Record<string,string>={upstream:'上游',reference:'参考',intermediate:'中间加工',result:'结果',pipeline:'管道',unknown:'未定'};
const LABELS:Record<string,string>={business_definition:'业务定义',summary:'摘要',kind:'类别',basis:'依据',status:'状态',position:'位置',stage:'阶段',scope:'范围',source_version_id:'来源版本',source_node_id:'起点',target_node_id:'终点',from_node_id:'起点',to_node_id:'终点',reason:'说明',reason_code:'状态说明',reason_label:'说明',note:'说明',source:'来源',target:'目标',expression:'表达式',from_field:'来源字段',to_field:'目标字段',source_field:'来源字段',target_field:'目标字段',join_logic:'关联逻辑',join_keys:'关联键',cardinality:'基数',verification:'核验',verified_by:'核验人',locked:'已锁定',availability:'可用性',paths:'来源路径',line_ranges:'行号区间',locator:'定位',lines:'行号',char_range:'字符区间',code_path:'脚本路径',abs_path:'文件路径',content_sha256:'内容指纹',version_id:'版本',time_variant:'时间变体',fully_qualified_name:'限定名称',schemas:'Schema',physical_variants:'物理变体',time_variants:'时间变体',semantic:'语义',detail:'说明',operation:'操作',op_type:'操作类型',local_id:'内部 ID',record_type:'记录类型',field_count:'字段数',title:'名称',name:'名称',text:'内容',claim_id:'陈述 ID',field_id:'字段 ID',data_type:'类型',offset:'偏移',total:'总数',partial:'部分结果',path:'路径',verdict:'结论',evidence_status:'证据状态',proven:'已证明',unknown:'未知',no_path:'未找到路径'};
function show(value:any):string{return value===null||value===undefined?'—':typeof value==='boolean'?(value?'是':'否'):String(value);}
function errorText(error:any){return error?.message||'读取失败，请重试';}
function readRoute(){const hash=window.location.hash;const path=hash.split('?')[0].split('/');const d=path.indexOf('d');const params=new URLSearchParams(hash.split('?')[1]||'');return {domain:d>=0?decodeURIComponent(path[d+1]||''):'',focus:params.get('focus')||'',kind:params.get('kind')||'node'};}
function stored(key:string,fallback:any){try{return JSON.parse(sessionStorage.getItem(key)||'null')||fallback;}catch{return fallback;}}
function Badge({value}:{value?:string}){return <span className={`atlas-badge atlas-basis-${value||'unknown'}`}>{BASIS[value||'unknown']||value||'未知'}</span>;}
function Semantic({value,depth=0}:{value:any;depth?:number}){
  if(value===null||value===undefined)return <span className="atlas-muted">暂无信息</span>;
  if(typeof value!=='object')return <span className="atlas-semantic-value">{show(value)}</span>;
  if(Array.isArray(value)){if(!value.length)return <span className="atlas-muted">暂无记录</span>;return <div className="atlas-semantic-list">{value.map((item,i)=><div key={i}><Semantic value={item} depth={depth+1}/></div>)}</div>;}
  return <dl className={`atlas-semantic atlas-depth-${Math.min(depth,2)}`}>{Object.entries(value).filter(([,v])=>v!==null&&v!==undefined).map(([key,item])=><div key={key}><dt>{LABELS[key]||key}</dt><dd><Semantic value={item} depth={depth+1}/></dd></div>)}</dl>;
}

function DomainFlows({domains,flows,onOpen}:{domains:any[];flows:any[];onOpen:(id:string)=>void}){
  const points=Object.fromEntries(domains.map((d:any,i:number)=>{const a=2*Math.PI*i/domains.length-Math.PI/2;return[d.domain_id,{x:425+285*Math.cos(a),y:220+155*Math.sin(a)}];}));
  return <svg className="atlas-domain-diagram" viewBox="0 0 850 440" role="img" aria-label="业务域间血缘流向图">
    <defs><marker id="domain-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto"><path d="M0 0L10 5L0 10Z" fill="#8ea88e"/></marker></defs>
    {flows.map((flow:any)=>{
      const a=points[flow.from_domain_id],b=points[flow.to_domain_id];if(!a||!b)return null;
      const dx=b.x-a.x,dy=b.y-a.y,len=Math.hypot(dx,dy),ux=dx/len,uy=dy/len;
      const trim=Math.min(78/Math.max(.01,Math.abs(ux)),23/Math.max(.01,Math.abs(uy)));
      const end={x:b.x-ux*trim,y:b.y-uy*trim};const ctrl={x:(a.x+b.x)/2-uy*28,y:(a.y+b.y)/2+ux*28};
      return <g key={`${flow.from_domain_id}-${flow.to_domain_id}`}><path d={`M${a.x} ${a.y} Q${ctrl.x} ${ctrl.y} ${end.x} ${end.y}`} fill="none" stroke="#adc2a6" strokeWidth={Math.min(3,1+Math.log2(flow.edge_count+1)/4)} markerEnd="url(#domain-arrow)"/><text x={(a.x+2*ctrl.x+end.x)/4} y={(a.y+2*ctrl.y+end.y)/4-3} textAnchor="middle">{flow.edge_count}</text><title>{flow.edge_count} 条已登记血缘边</title></g>;
    })}
    {domains.map((domain:any)=>{const p=points[domain.domain_id];return <g key={domain.domain_id} transform={`translate(${p.x} ${p.y})`} role="button" tabIndex={0} aria-label={`进入业务域 ${domain.title}`} onClick={()=>onOpen(domain.domain_id)} onKeyDown={e=>{if(e.key==='Enter')onOpen(domain.domain_id);}}><rect x="-75" y="-21" width="150" height="42" rx="8"/><text textAnchor="middle" y="4" className="atlas-domain-diagram-title">{domain.title.length>15?domain.title.slice(0,14)+'…':domain.title}</text><title>{domain.title}</title></g>;})}
  </svg>;
}

export default function Atlas({catalog,fingerprint,selection,onSelect,onAsk,onIndex,focus:externalFocus,onFocusConsumed}:Props){
  const catalogId=catalog?.catalog_id||catalog?.id||'';
  const initial=readRoute();
  const initialPrefs=stored(`dbkb.atlas.${catalogId}.${fingerprint}.${initial.domain}`,{});
  const initialFocus=initialPrefs.routeFocus===initial.focus||!initial.focus
    ? initialPrefs.focusIds||[] : initial.kind==='node'?[initial.focus]:initialPrefs.focusIds||[];
  const [domain,setDomain]=useState(initial.domain);
  const [focusIds,setFocusIds]=useState<string[]>(initialFocus);
  const [pinned,setPinned]=useState<string[]>(initialPrefs.pinned||[]);
  const [graph,setGraph]=useState<any>(null),[overview,setOverview]=useState<any>(null),[domainInfo,setDomainInfo]=useState<any>(null);
  const [loading,setLoading]=useState(true),[error,setError]=useState('');
  const [inspect,setInspect]=useState<AssetRef|null>(initial.focus?{catalog_id:catalogId,id:initial.focus,kind:initial.kind as AssetRef['kind']}:null);
  const [detail,setDetail]=useState<any>(null),[detailBusy,setDetailBusy]=useState(false),[detailError,setDetailError]=useState('');
  const [query,setQuery]=useState(''),[remoteHits,setRemoteHits]=useState<any[]>([]),[searchBusy,setSearchBusy]=useState(false);
  const [searchError,setSearchError]=useState(''),[searchNext,setSearchNext]=useState<any>(null);
  const [fieldQuery,setFieldQuery]=useState(''),[inspectorHistory,setInspectorHistory]=useState<AssetRef[]>([]);
  const stateKey=`dbkb.atlas.${catalogId}.${fingerprint}.${domain}`;
  const [lod,setLod]=useState<Lod>(initialPrefs.lod||'normal');
  const [roleFilter,setRoleFilter]=useState(initialPrefs.role||''),[basisFilter,setBasisFilter]=useState(initialPrefs.basis||'');
  const [lineage,setLineage]=useState(initialPrefs.lineage!==false),[associations,setAssociations]=useState(initialPrefs.associations!==false);
  const [viewport,setViewport]=useState(initialPrefs.viewport||{x:24,y:16,k:.8});
  const [filtersOpen,setFiltersOpen]=useState(false),[graphMode,setGraphMode]=useState(initialPrefs.graphMode??(!!initial.domain||!!initialFocus.length));
  const [aux,setAux]=useState<any>(null),[auxTitle,setAuxTitle]=useState(''),[auxBusy,setAuxBusy]=useState(false),[auxError,setAuxError]=useState('');
  const [traceFrom,setTraceFrom]=useState(''),[traceTo,setTraceTo]=useState(''),[traceOpen,setTraceOpen]=useState(false);
  const [traceResult,setTraceResult]=useState<any>(null);
  const [hoverEdge,setHoverEdge]=useState('');
  const [reload,setReload]=useState(0);
  const generation=useRef(0),detailGeneration=useRef(0),auxGeneration=useRef(0),searchGeneration=useRef(0);
  const canvas=useRef<HTMLDivElement>(null),drag=useRef<any>(null);
  const pendingCenter=useRef(!initialPrefs.viewport&&!!initialFocus.length);
  const indexCallback=useRef(onIndex);indexCallback.current=onIndex;
  const inspectedRef=useRef(inspect);inspectedRef.current=inspect;

  function ref(kind:AssetRef['kind'],id:string,title?:string,object_type?:string):AssetRef{return {catalog_id:catalogId,kind,id,title,object_type};}
  function navigateDomain(id:string){
    const prefs=stored(`dbkb.atlas.${catalogId}.${fingerprint}.${id}`,{});
    pendingCenter.current=false;
    setDomain(id);setFocusIds(prefs.focusIds||[]);setPinned(prefs.pinned||[]);setGraphMode(prefs.graphMode??!!id);setInspect(null);setAux(null);setTraceResult(null);
    setViewport(prefs.viewport||{x:24,y:16,k:.8});setLod(prefs.lod||'normal');setRoleFilter(prefs.role||'');setBasisFilter(prefs.basis||'');
    setLineage(prefs.lineage!==false);setAssociations(prefs.associations!==false);
    window.location.hash=`/atlas/${encodeURIComponent(catalogId)}${id?`/d/${encodeURIComponent(id)}`:''}`;
  }
  function openAsset(value:AssetRef){
    if(value.kind==='domain'){navigateDomain(value.id);return;}
    if(value.kind==='source'){void loadAux('来源变更影响',`/view/sources/${encodeURIComponent(value.id)}/impacts`,{expected_catalog_fingerprint:fingerprint||undefined});return;}
    if(inspect&&inspect.id!==value.id)setInspectorHistory(old=>[...old.slice(-19),inspect]);
    setInspect(value);setAux(null);setFieldQuery('');
    const params=new URLSearchParams({focus:value.id,kind:value.kind});
    history.replaceState(null,'',`#/atlas/${encodeURIComponent(catalogId)}${domain?`/d/${encodeURIComponent(domain)}`:''}?${params}`);
  }
  function focusNode(id:string){pendingCenter.current=true;setFocusIds([id]);setGraphMode(true);setRoleFilter('');setBasisFilter('');openAsset(ref('node',id));}
  function closeInspector(){setInspect(null);detailGeneration.current++;if(/^#\/atlas(?:[/?]|$)/.test(window.location.hash))history.replaceState(null,'',window.location.hash.split('?')[0]);}
  useEffect(()=>{
    const update=()=>{
      if(!/^#\/atlas(?:[/?]|$)/.test(window.location.hash))return;
      const route=readRoute();
      if(route.domain!==domain){
        const prefs=stored(`dbkb.atlas.${catalogId}.${fingerprint}.${route.domain}`,{});
        pendingCenter.current=false;setDomain(route.domain);setFocusIds(prefs.focusIds||[]);setPinned(prefs.pinned||[]);setGraphMode(prefs.graphMode??!!route.domain);
        setViewport(prefs.viewport||{x:24,y:16,k:.8});setLod(prefs.lod||'normal');setRoleFilter(prefs.role||'');setBasisFilter(prefs.basis||'');setLineage(prefs.lineage!==false);setAssociations(prefs.associations!==false);
      }
      if(route.focus){setInspect({catalog_id:catalogId,kind:route.kind as AssetRef['kind'],id:route.focus});if(route.kind==='node'&&route.focus!==inspect?.id){pendingCenter.current=true;setFocusIds([route.focus]);setGraphMode(true);}}
    };
    window.addEventListener('hashchange',update);return()=>window.removeEventListener('hashchange',update);
  },[catalogId,fingerprint,domain,inspect?.id]);
  useEffect(()=>{
    if(!externalFocus||externalFocus.catalog_id!==catalogId)return;
    setInspect(externalFocus);setAux(null);
    if(externalFocus.kind==='node'){pendingCenter.current=true;setDomain('');setFocusIds([externalFocus.id]);setGraphMode(true);}
    onFocusConsumed?.();
  },[externalFocus?.id,externalFocus?.sub,externalFocus?.catalog_id,onFocusConsumed]);
  useEffect(()=>{if(/^#\/atlas(?:[/?]|$)/.test(window.location.hash))sessionStorage.setItem(stateKey,JSON.stringify({lod,role:roleFilter,basis:basisFilter,lineage,associations,viewport,graphMode,pinned,focusIds,routeFocus:inspect?.id||''}));},[stateKey,lod,roleFilter,basisFilter,lineage,associations,viewport,graphMode,pinned,focusIds,inspect?.id]);
  useEffect(()=>{auxGeneration.current++;setAuxTitle('');setAux(null);},[catalogId,fingerprint,domain]);
  useEffect(()=>{setTraceResult(null);},[catalogId,fingerprint]);
  useEffect(()=>{
    if(!catalogId)return;
    const token=++generation.current,abort=new AbortController();setLoading(true);setError('');setAux(null);
    setGraph((old:any)=>old?.domain===(domain||null)?old:null);
    setDomainInfo((old:any)=>old?.domain_id===domain?old:null);
    const args={domain:domain||undefined,focus_node_ids:focusIds,pinned_node_ids:pinned,expected_catalog_fingerprint:fingerprint||undefined};
    Promise.all([
      request(`${KB}/view/catalog?${qs({expected_catalog_fingerprint:fingerprint||undefined})}`,{signal:abort.signal}),
      request(`${KB}/view/graph?${qs(args)}`,{signal:abort.signal}),
      domain?request(`${KB}/view/domain/${encodeURIComponent(domain)}?${qs({limit:100,expected_catalog_fingerprint:fingerprint||undefined})}`,{signal:abort.signal}):Promise.resolve(null),
    ]).then(([nextOverview,nextGraph,nextDomain])=>{
      if(token!==generation.current)return;
      if(nextGraph.catalog_id!==catalogId||(fingerprint&&nextGraph.catalog_fingerprint!==fingerprint))throw new Error('Catalog 已变化，请刷新当前视图。');
      setOverview(nextOverview);setGraph(nextGraph);setDomainInfo(nextDomain);
      const index:Record<string,AssetRef>={};
      nextGraph.nodes.forEach((node:any)=>{index[node.node_id]={catalog_id:catalogId,kind:'node',id:node.node_id,title:node.title||node.name,object_type:node.object_type};});
      nextGraph.edges.forEach((edge:any)=>{index[edge.edge_id]={catalog_id:catalogId,kind:'edge',id:edge.edge_id,title:edge.title||'加工关系'};});
      nextOverview.domains.forEach((item:any)=>{index[item.domain_id]={catalog_id:catalogId,kind:'domain',id:item.domain_id,title:item.title};});
      [...(nextOverview.global_texts||[]),...(nextDomain?.texts||[])].forEach((item:any)=>{index[item.text_id]={catalog_id:catalogId,kind:'text',id:item.text_id,title:item.title};});
      indexCallback.current(index);
    }).catch(e=>{if(e.name!=='AbortError'&&token===generation.current)setError(errorText(e));}).finally(()=>{if(token===generation.current)setLoading(false);});
    return()=>{abort.abort();generation.current++;};
  },[catalogId,fingerprint,domain,focusIds.join('|'),pinned.join('|'),reload]);
  const geometry=useMemo(()=>graph?computeGeometry(graph,lod):null,[graph,lod]);
  const paths=useMemo(()=>graph&&geometry?edgePaths(graph,geometry):[],[graph,geometry]);
  const traced=useMemo(()=>{
    const nodes=new Set<string>(),edges=new Set<string>();
    if(traceResult&&['found','unknown'].includes(traceResult.status)){
      [traceResult.source_node_id,traceResult.target_node_id].filter(Boolean).forEach(id=>nodes.add(id));
      (traceResult.segments||traceResult.path||[]).forEach((segment:any)=>{[segment.from_node_id,segment.to_node_id,segment.pipeline_node_id].filter(Boolean).forEach(id=>nodes.add(id));if(segment.edge_id)edges.add(segment.edge_id);});
    }
    return {nodes,edges};
  },[traceResult]);
  const neighborhood=useMemo(()=>{
    if(traced.nodes.size)return traced.nodes;
    if(inspect?.kind==='edge')return new Set<string>((graph?.edges||[]).find((e:any)=>e.edge_id===inspect.id)?.node_ids||[]);
    if(!inspect||inspect.kind!=='node')return null;
    const ids=new Set([inspect.id]);
    (graph?.edges||[]).filter((e:any)=>e.node_ids.includes(inspect.id)).forEach((e:any)=>e.node_ids.forEach((id:string)=>ids.add(id)));
    return ids;
  },[graph,inspect?.id,inspect?.kind,traced]);
  useEffect(()=>{
    if(!geometry||!focusIds[0]||!canvas.current||!pendingCenter.current)return;
    const p=geometry.positions[focusIds[0]];if(p){setViewport({x:canvas.current.clientWidth/2-(p.x+p.w/2)*.9,y:250-(p.y+p.h/2)*.9,k:.9});pendingCenter.current=false;}
  },[geometry,focusIds.join('|')]);
  useEffect(()=>{void readDetail(inspect);return()=>{detailGeneration.current++;};},[inspect?.id,inspect?.kind,inspect?.sub,fingerprint]);

  async function readDetail(target:AssetRef|null,args:any={},append=false){
    const token=++detailGeneration.current;setDetailError('');
    if(!target||!['node','edge','text'].includes(target.kind)){setDetail(null);return;}
    if(!append)setDetail(null);setDetailBusy(true);
    try{
      const extra=target.sub?.startsWith('#field.')?{field_id:target.sub.slice(7),section:'fields'}:{};
      const payload=await request(`${KB}/view/${target.kind}/${encodeURIComponent(target.id)}?${qs({limit:20,...extra,...args,expected_catalog_fingerprint:fingerprint||undefined})}`);
      if(token!==detailGeneration.current)return;
      if(payload.catalog_id!==catalogId)throw new Error('资产属于其他 Catalog，请重新选择。');
      setDetail((previous:any)=>{
        if(!append||!previous)return payload;
        const merged={...previous,...payload,pages:{...previous.pages,...payload.pages}};
        Object.keys(payload.pages||{}).forEach(key=>{if(Array.isArray(payload[key])&&Array.isArray(previous[key]))merged[key]=[...previous[key],...payload[key]];});
        if(args.section==='body')merged.body=(previous.body||'')+(payload.body||'');
        if(payload.provenance)merged.provenance={...previous.provenance,...payload.provenance,sources:[...(previous.provenance?.sources||[]),...(payload.provenance.sources||[])],evidence_locators:[...(previous.provenance?.evidence_locators||[]),...(payload.provenance.evidence_locators||[])]};
        return merged;
      });
    }catch(e){if(token===detailGeneration.current)setDetailError(errorText(e));}finally{if(token===detailGeneration.current)setDetailBusy(false);}
  }
  const nodeMap=useMemo(()=>Object.fromEntries((graph?.nodes||[]).map((n:any)=>[n.node_id,n])),[graph]);
  const edgeMap=useMemo(()=>Object.fromEntries((graph?.edges||[]).map((e:any)=>[e.edge_id,e])),[graph]);
  const shelf=domainInfo?.texts||overview?.global_texts||[];
  const localHits=useMemo(()=>{
    if(!query.trim())return [];
    const needle=query.trim().toLocaleLowerCase();
    const nodes=(graph?.nodes||[]).filter((n:any)=>`${n.node_id} ${n.name} ${n.title} ${n.summary}`.toLocaleLowerCase().includes(needle)).map((n:any)=>({...ref('node',n.node_id,n.title||n.name,n.object_type),hidden:n.display.state==='hidden'}));
    const texts=shelf.filter((t:any)=>`${t.title} ${t.text_id} ${t.summary}`.toLocaleLowerCase().includes(needle)).map((t:any)=>ref('text',t.text_id,t.title));
    return [...nodes,...texts];
  },[graph,shelf,query,catalogId]);
  function mapSearch(result:any){
    if(result.status==='error')throw new Error(result.error?.message||result.error?.code||'检索请求失败');
    const rows=(result.domains||[]).flatMap((item:any)=>item.assets||[]);
    const refs=rows.map((item:any)=>({catalog_id:catalogId,kind:item.asset_kind==='script'?'text':item.asset_kind,id:item.asset_id,title:item.title||item.name||item.asset_id}));
    indexCallback.current(Object.fromEntries(refs.map((item:any)=>[item.id,item])));
    return refs;
  }
  useEffect(()=>{
    const token=++searchGeneration.current;
    setRemoteHits([]);setSearchError('');setSearchNext(null);if(query.trim().length<2)return;
    const abort=new AbortController();const timer=window.setTimeout(()=>{
      setSearchBusy(true);
      request(`${KB}/view/search`,{...json({query:query.trim(),domain_ids:domain?[domain]:undefined,search_scopes:['identity','fields','definition','body'],expected_catalog_fingerprint:fingerprint||undefined,limit:20}),signal:abort.signal}).then(result=>{
        if(token!==searchGeneration.current)return;
        setRemoteHits(mapSearch(result));setSearchNext(result.page?.next_query?.arguments||null);
      }).catch(e=>{if(e.name!=='AbortError')setSearchError(errorText(e));}).finally(()=>setSearchBusy(false));
    },350);return()=>{clearTimeout(timer);abort.abort();};
  },[query,domain,catalogId,fingerprint]);
  async function moreSearch(){
    const token=searchGeneration.current;setSearchBusy(true);
    try{const result=await request(`${KB}/view/search`,json(searchNext));if(token!==searchGeneration.current)return;setRemoteHits(old=>[...old,...mapSearch(result)]);setSearchNext(result.page?.next_query?.arguments||null);}
    catch(e){if(token===searchGeneration.current)setSearchError(errorText(e));}finally{if(token===searchGeneration.current)setSearchBusy(false);}
  }
  const hits=useMemo(()=>{const seen=new Set<string>();return [...localHits,...remoteHits].filter(item=>{if(seen.has(item.id))return false;seen.add(item.id);return true;});},[localHits,remoteHits]);
  async function loadAux(title:string,path:string,args:any={}){
    const token=++auxGeneration.current;setAuxTitle(title);setAux(null);setAuxBusy(true);setAuxError('');
    try{
      const result=await request(`${KB}${path}?${qs(args)}`);
      const current=await request(`${KB}/status`);
      if(current.catalog_id!==catalogId||(fingerprint&&current.catalog_fingerprint!==fingerprint))throw new Error('Catalog 已变化，请重新读取。');
      if(token===auxGeneration.current){setAux(result);setTraceResult(title==='路径追踪'?result:null);}
    }catch(e){if(token===auxGeneration.current)setAuxError(errorText(e));}finally{if(token===auxGeneration.current)setAuxBusy(false);}
  }
  function fit(){if(!geometry||!canvas.current)return;const k=Math.max(.05,Math.min(1,(canvas.current.clientWidth-32)/geometry.width,520/geometry.height));setViewport({x:16,y:20,k});}
  function panStart(event:ReactPointerEvent<SVGSVGElement>){if(event.button!==0)return;drag.current={clientX:event.clientX,clientY:event.clientY,x:viewport.x,y:viewport.y};event.currentTarget.setPointerCapture(event.pointerId);}
  function panMove(event:ReactPointerEvent<SVGSVGElement>){if(drag.current)setViewport((v:any)=>({...v,x:drag.current.x+event.clientX-drag.current.clientX,y:drag.current.y+event.clientY-drag.current.clientY}));}
  function zoom(factor:number){setViewport((v:any)=>({...v,k:Math.max(.05,Math.min(2.5,v.k*factor))}));}
  useEffect(()=>{
    const element=canvas.current;if(!element)return;
    const wheel=(event:WheelEvent)=>{
      event.preventDefault();
      if(event.ctrlKey||event.metaKey){
        const rect=element.getBoundingClientRect(),px=event.clientX-rect.left,py=event.clientY-rect.top;
        setViewport((v:any)=>{const k=Math.max(.05,Math.min(2.5,v.k*(event.deltaY<0?1.1:1/1.1)));return {k,x:px-(px-v.x)*k/v.k,y:py-(py-v.y)*k/v.k};});
      }else setViewport((v:any)=>({...v,x:v.x-event.deltaX,y:v.y-event.deltaY}));
    };
    element.addEventListener('wheel',wheel,{passive:false});return()=>element.removeEventListener('wheel',wheel);
  },[graphMode,domain,!!graph]);
  useEffect(()=>{
    const key=(event:KeyboardEvent)=>{
      if((event.target as HTMLElement)?.closest('input,textarea,select,[contenteditable=true]'))return;
      if(event.key==='/'){event.preventDefault();document.querySelector<HTMLInputElement>('[aria-label="搜索知识资产"]')?.focus();}
      if(event.key.toLowerCase()==='a'&&!event.ctrlKey&&!event.metaKey){event.preventDefault();fit();}
      if(event.key==='Escape'){closeInspector();setAuxTitle('');setTraceResult(null);setQuery('');}
      if(inspect?.kind==='node'&&['ArrowLeft','ArrowRight'].includes(event.key)){
        const upstream=event.key==='ArrowLeft';const edge=(graph?.edges||[]).find((e:any)=>e.kind==='lineage'&&(upstream?e.to_node_id:e.from_node_id)===inspect.id);
        if(edge){event.preventDefault();const id=upstream?edge.from_node_id:edge.to_node_id;openAsset(ref('node',id,nodeMap[id]?.title));}
      }
      if(inspect?.kind==='node'&&geometry&&['ArrowUp','ArrowDown'].includes(event.key)){
        const point=geometry.positions[inspect.id];
        if(point){const ordered=geometry.shownIds.filter(id=>geometry.positions[id].x===point.x).sort((a,b)=>geometry.positions[a].y-geometry.positions[b].y);const index=ordered.indexOf(inspect.id)+(event.key==='ArrowUp'?-1:1);const id=ordered[index];if(id){event.preventDefault();openAsset(ref('node',id,nodeMap[id]?.title));}}
      }
    };window.addEventListener('keydown',key);return()=>window.removeEventListener('keydown',key);
  },[inspect,graph,geometry,viewport]);
  const hiddenForInspect=inspect?.kind==='node'&&graph?hiddenNeighbors(graph,inspect.id):null;
  const selectedNodes=selection.filter(item=>item.kind==='node'&&item.catalog_id===catalogId);
  function continuation(key:string){const page=detail?.pages?.[key];if(!page)return null;return <div className="atlas-page-note"><span>已读取 {page.offset+page.returned} / {page.total}{key==='body'?' 字符':' 条'}</span>{page.next_query&&<button disabled={detailBusy} onClick={()=>void readDetail(inspect,page.next_query,true)}>继续读取 <ChevronRight size={13}/></button>}</div>;}
  function links(items:any[]=[]){return items.map((item,i)=><button className="atlas-link-row" key={`${item.text_id}-${i}`} onClick={()=>openAsset(ref('text',item.text_id,item.title))}><FileText size={15}/><span>{item.title||item.text_id}<small>{item.kind||'文本'} · {item.summary||item.role||''}</small></span><ChevronRight size={14}/></button>);}
  function relationList(key:string){return detail?.[key]?.length?<section className="atlas-inspector-section"><h4>{{upstream:'上游依赖',downstream:'下游使用',associations:'关联对象'}[key]}</h4>{detail[key].map((item:any)=><div className="atlas-relation" key={item.edge_id}><button className="atlas-link-row" onClick={()=>openAsset(ref('edge',item.edge_id,item.summary||'加工关系'))}><GitBranch size={14}/>{item.summary||'查看关系与字段映射'}<Badge value={item.basis}/></button>{item.nodes?.map((n:any)=><button className="atlas-text-button" key={n.node_id} onClick={()=>openAsset(ref('node',n.node_id,n.title||n.name,n.object_type))}>{n.title||n.name}<ArrowUpRight size={12}/></button>)}</div>)}{continuation(key)}</section>:null;}

  return <div className="atlas-space">
    <header className="atlas-heading"><div><div className="atlas-eyebrow">KNOWLEDGE ATLAS</div><h1>{domain?(domainInfo?.title||'业务域地图'):'知识地图'}</h1><p>{domain?(domainInfo?.summary||'沿着数据流理解对象、加工关系与证据。'):'从业务域出发，找到数据背后的知识与联系。'}</p></div><div className="atlas-heading-actions">{domain&&<button onClick={()=>navigateDomain('')}><ArrowLeft size={16}/>全部业务域</button>}<a className="atlas-open-tab" href={window.location.hash} target="_blank" rel="noreferrer"><ExternalLink size={15}/>新标签打开</a></div></header>
    {error&&<div className="atlas-error" role="alert">{error}<button onClick={()=>setReload(n=>n+1)}>重新读取</button></div>}
    <div className="atlas-searchbar"><Search size={18}/><input aria-label="搜索知识资产" placeholder="搜索对象、字段线索、脚本与知识文本…" value={query} onChange={e=>setQuery(e.target.value)}/>{query&&<button aria-label="清空搜索" onClick={()=>setQuery('')}><X size={15}/></button>}<span>{graph?.budget?.in_scope_total??'—'} 个对象</span></div>
    {query&&<div className="atlas-search-results">{hits.map(item=><div key={item.id}><button onClick={()=>openAsset(item)}><span className="atlas-result-type">{item.kind==='node'?'对象':item.kind==='text'?'文本':'关系'}</span><span>{item.title||item.id}<small>{item.id}</small></span>{item.hidden&&<em>当前未显示</em>}</button><button title="加入选择托盘" onClick={()=>onSelect(item)}><Plus size={15}/></button></div>)}{!hits.length&&<p>{searchBusy?'正在检索…':'当前范围未找到匹配资产。'}</p>}{searchError&&<p className="atlas-error">{searchError}</p>}{searchNext&&<button disabled={searchBusy} onClick={()=>void moreSearch()}>读取更多检索结果</button>}</div>}
    {loading&&!graph?<div className="atlas-loading">正在读取知识结构…</div>:null}
    {!domain&&!graphMode&&overview&&<>
      <div className="atlas-overview-bar"><span><strong>{overview.domains?.length||0}</strong> 业务域</span><span><strong>{overview.counts?.tables||0}</strong> 逻辑表</span><span><strong>{overview.counts?.pipelines||0}</strong> 管道</span><span><strong>{overview.counts?.texts||0}</strong> 知识与脚本</span><button onClick={()=>setGraphMode(true)}><Layers size={15}/>浏览全局图</button></div>
      <div className="atlas-domain-grid">{overview.domains?.map((item:any,index:number)=><button className="atlas-domain-card" key={item.domain_id} onClick={()=>navigateDomain(item.domain_id)}><span className="atlas-domain-number">{String(index+1).padStart(2,'0')}</span><ArrowUpRight className="atlas-domain-arrow" size={20}/><h3>{item.title}</h3><p>{item.summary||'进入业务域，查看对象与加工关系。'}</p><footer><span>{(item.counts?.tables||0)+(item.counts?.pipelines||0)} 对象</span><span>{item.counts?.texts||0} 文本</span></footer></button>)}</div>
      {!!graph?.domain_flows?.length&&<section className="atlas-flow-section"><div className="atlas-section-title"><h3>业务域之间的联系</h3><span>基于已登记血缘边 · 多域对象可参与多个方向</span></div><DomainFlows domains={overview.domains} flows={graph.domain_flows} onOpen={navigateDomain}/><details><summary className="atlas-flow-detail-summary">查看每个方向的关系数量</summary><div className="atlas-domain-flows">{graph.domain_flows.map((flow:any)=><button key={`${flow.from_domain_id}-${flow.to_domain_id}`} onClick={()=>navigateDomain(flow.from_domain_id)}><span>{overview.domains.find((d:any)=>d.domain_id===flow.from_domain_id)?.title||flow.from_domain_id}</span><div><i/><span>{flow.edge_count} 条关系 →</span></div><span>{overview.domains.find((d:any)=>d.domain_id===flow.to_domain_id)?.title||flow.to_domain_id}</span></button>)}</div></details></section>}
      {overview.meta&&Object.keys(overview.meta).length>0&&<details className="atlas-meta"><summary>Catalog 约定与全局说明</summary><Semantic value={overview.meta}/></details>}
    </>}
    {(domain||graphMode)&&graph&&geometry&&<div className="atlas-map-shell">
      <div className="atlas-map-toolbar"><div><span className="atlas-live-dot"/><strong>显示 {graph.budget.display_count} / {graph.budget.in_scope_total}</strong><span className="atlas-muted">{graph.budget.hidden_count} 个对象可在索引中查阅</span>{loading&&<span>更新中…</span>}</div><div><button onClick={()=>setFiltersOpen(!filtersOpen)} aria-pressed={filtersOpen}><SlidersHorizontal size={15}/>筛选</button><select aria-label="地图信息密度" value={lod} onChange={e=>setLod(e.target.value as Lod)}><option value="compact">紧凑</option><option value="normal">标准</option><option value="detail">字段预览</option></select><button title="缩小" onClick={()=>zoom(1/1.2)}><Minus size={15}/></button><span>{Math.round(viewport.k*100)}%</span><button title="放大" onClick={()=>zoom(1.2)}><Plus size={15}/></button><button title="适应整个图" onClick={fit}><Maximize2 size={15}/></button></div></div>
      {filtersOpen&&<div className="atlas-filter-panel"><label>角色<select value={roleFilter} onChange={e=>setRoleFilter(e.target.value)}><option value="">全部角色</option>{Object.entries(ROLES).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label><label>依据<select value={basisFilter} onChange={e=>setBasisFilter(e.target.value)}><option value="">全部依据</option>{[...new Set(graph.nodes.map((n:any)=>n.basis||'unknown'))].map((k:any)=><option key={k} value={k}>{BASIS[k]||k}</option>)}</select></label><label><input type="checkbox" checked={lineage} onChange={e=>setLineage(e.target.checked)}/>血缘</label><label><input type="checkbox" checked={associations} onChange={e=>setAssociations(e.target.checked)}/>关联</label><span>筛选仅控制可见性，保留布局位置</span></div>}
      {geometry.violated&&<div className="atlas-error">后端返回超出显示上限，当前按优先级仅显示前 100 个对象。</div>}
      {graph.budget.omitted_count>0&&<div className="atlas-notice">范围内另有 {graph.budget.omitted_count} 个对象未返回，请通过检索定位。</div>}
      {graph.edge_counts?.omitted_count>0&&<div className="atlas-notice">另有 {graph.edge_counts.omitted_count} 条关系的完整端点未纳入本视图；图中未截短多端关联，详情可继续查询。</div>}
      <div className="atlas-canvas" ref={canvas}>
        <svg aria-label="知识资产关系图" width="100%" height="580" onPointerDown={panStart} onPointerMove={panMove} onPointerUp={()=>drag.current=null} onPointerCancel={()=>drag.current=null}>
          <defs><marker id="atlas-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor"/></marker><pattern id="atlas-grid" width="24" height="24" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r=".7" fill="#cbd5d5"/></pattern></defs>
          <rect width="100%" height="100%" fill="url(#atlas-grid)"/>
          <g transform={`translate(${viewport.x} ${viewport.y}) scale(${viewport.k})`}>
            {graph.layers.map((layer:any)=>{const first=layer.node_ids.find((id:string)=>geometry.positions[id]);return first?<text className="atlas-column-title" key={layer.index} x={geometry.positions[first].x} y={40}>L{layer.index} · {layer.node_ids.length} 个对象</text>:null;})}
            {(graph.groups||[]).map((group:any)=>{const points=group.node_ids.map((id:string)=>geometry.positions[id]).filter(Boolean);if(points.length<2&&!group.node_ids.some((id:string)=>nodeMap[id]?.layout?.in_cycle))return null;const left=Math.min(...points.map((p:any)=>p.x))-12,top=Math.min(...points.map((p:any)=>p.y))-23,right=Math.max(...points.map((p:any)=>p.x+p.w))+12,bottom=Math.max(...points.map((p:any)=>p.y+p.h))+12;return <g className="atlas-group-frame" key={group.group_id}><rect x={left} y={top} width={right-left} height={bottom-top} rx="14"/><text x={left+10} y={top+13}>{group.kind==='lineage_scc'?'SCC · 环内同层':'关联组'}</text></g>;})}
            {paths.map(path=>{const edge=edgeMap[path.id];const ids=edge.node_ids;const visible=ids.every((id:string)=>!nodeMap[id]||(nodeMap[id].display.state==='hidden')||(!roleFilter||nodeMap[id].role===roleFilter)&&(!basisFilter||nodeMap[id].basis===basisFilter));const shown=visible&&(path.kind==='lineage'?lineage:associations);return <g key={path.id} style={{display:shown?undefined:'none',opacity:neighborhood&&!ids.some((id:string)=>neighborhood.has(id))?.25:1}} className={`atlas-edge atlas-edge-${edge.basis||'unknown'} ${inspect?.id===path.id?'atlas-edge-selected':''} ${traced.edges.has(path.id)?'atlas-edge-traced':''}`} onPointerDown={e=>e.stopPropagation()} onClick={e=>{e.stopPropagation();openAsset(ref('edge',path.id,edge.title));}} onMouseEnter={()=>setHoverEdge(path.id)} onMouseLeave={()=>setHoverEdge('')} role="button" tabIndex={0} aria-label={`查看关系 ${edge.title||path.id}`} onKeyDown={e=>{if(e.key==='Enter')openAsset(ref('edge',path.id,edge.title));}}><title>{edge.title||path.id} · {BASIS[edge.basis]||edge.basis||'未知'}</title><path d={path.path} className="atlas-edge-hit"/><path d={path.path} className={`atlas-edge-line ${path.kind==='association'?'atlas-association':''}`} markerEnd={path.kind==='lineage'?'url(#atlas-arrow)':undefined}/>{path.hub&&<rect x={path.hub.x-5} y={path.hub.y-5} width="10" height="10" transform={`rotate(45 ${path.hub.x} ${path.hub.y})`} className="atlas-association-hub"/>}</g>;})}
            {paths.filter(path=>path.id===hoverEdge||path.id===inspect?.id||viewport.k>=1.2).map(path=>{const edge=edgeMap[path.id];if(path.kind==='lineage'&&!lineage||path.kind==='association'&&!associations)return null;return <g key={path.id} className="atlas-edge-label" transform={`translate(${path.labelX} ${path.labelY-10})`} role="button" tabIndex={0} aria-label={`关系标签 ${edge.title||path.id}`} onPointerDown={e=>e.stopPropagation()} onClick={()=>openAsset(ref('edge',path.id,edge.title))} onKeyDown={e=>{if(e.key==='Enter')openAsset(ref('edge',path.id,edge.title));}}><rect x="-55" y="-11" width="110" height="19" rx="4"/><text textAnchor="middle" y="2">{(edge.title||'查看关系').slice(0,15)}</text><title>{edge.title||path.id}</title></g>;})}
            {geometry.shownIds.map(id=>{const node=nodeMap[id],p=geometry.positions[id],hidden=hiddenNeighbors(graph,id),hiddenCount=new Set([...hidden.upstream,...hidden.downstream,...hidden.association]).size;const visible=(!roleFilter||node.role===roleFilter)&&(!basisFilter||node.basis===basisFilter);return <g key={id} style={{display:visible?undefined:'none',opacity:neighborhood&&!neighborhood.has(id)?.25:1}} transform={`translate(${p.x} ${p.y})`} onPointerDown={e=>e.stopPropagation()}><foreignObject width={p.w} height={p.h}><div className={`atlas-node atlas-stage-${node.stage||node.role} atlas-node-${node.basis||'unknown'} ${node.object_type==='temp_pipeline'?'atlas-pipeline-node':''} ${inspect?.id===id?'atlas-node-focused':''} ${traced.nodes.has(id)?'atlas-node-traced':''} ${selection.some(r=>r.id===id)?'atlas-node-selected':''}`} role="button" tabIndex={0} onDoubleClick={()=>{if(node.object_type==='temp_pipeline')void loadAux('管道内部步骤',`/assets/pipelines/${encodeURIComponent(id)}`,{limit:20});}} onClick={e=>{if(e.shiftKey)onSelect(ref('node',id,node.title||node.name,node.object_type));else openAsset(ref('node',id,node.title||node.name,node.object_type));}} onKeyDown={e=>{if(e.key==='Enter')openAsset(ref('node',id,node.title||node.name,node.object_type));}} title={`${node.name}\n${node.display.reason_label}\n${node.layout?.layout_source_label}: ${node.layout?.layout_reason}`}><div className="atlas-node-top"><span>{node.object_type==='temp_pipeline'?'◈ 管道':ROLES[node.role]||node.role}</span><span>{node.locked?'🔒':''}{node.has_conflict?' ◉':''}{node.layout?.in_cycle?' ↻':''}</span></div><strong>{node.title||node.name}</strong>{lod!=='compact'&&<><small>{node.name}</small><div className="atlas-node-bottom"><Badge value={node.basis}/><span>{node.field_count} 字段{node.issue_count?` · ${node.issue_count} 问题`:''}</span></div></>}{lod==='detail'&&<div className="atlas-node-fields">{node.field_preview?.map((field:any,i:number)=><div key={i}><span>{field.name||field.field_id}</span><code>{!field.data_type||field.data_type==='unknown'?'—':field.data_type}</code></div>)}</div>}</div></foreignObject>{hiddenCount>0&&<g transform={`translate(${p.w+4} ${p.h/2})`} role="button" tabIndex={0} className="atlas-hidden-badge" aria-label={`${hiddenCount} 个隐藏邻居`} onClick={()=>openAsset(ref('node',id,node.title))} onKeyDown={e=>{if(e.key==='Enter')openAsset(ref('node',id,node.title));}}><line x1="0" x2="12"/><rect x="10" y="-11" rx="10" width="38" height="22"/><text x="29" y="4" textAnchor="middle">+{hiddenCount}</text></g>}</g>;})}
          </g>
        </svg>
        <div className="atlas-canvas-hint">拖动画布 · 滚轮平移 · Ctrl + 滚轮缩放 · Shift + 点击加入选择</div>
      </div>
      <footer className="atlas-map-footer"><span title={graph.budget.policy_id}>{graph.budget.policy_label}</span><button onClick={()=>setTraceOpen(!traceOpen)}><GitBranch size={14}/>路径追踪</button>{!domain&&<button onClick={()=>setGraphMode(false)}>返回业务域总览</button>}</footer>
      {traceOpen&&<div className="atlas-trace-controls"><label>起点<select value={traceFrom||selectedNodes[0]?.id||''} onChange={e=>setTraceFrom(e.target.value)}><option value="">选择起点</option>{graph.nodes.map((n:any)=><option key={n.node_id} value={n.node_id}>{n.title||n.name}</option>)}</select></label><span>→</span><label>终点<select value={traceTo||selectedNodes[1]?.id||''} onChange={e=>setTraceTo(e.target.value)}><option value="">选择终点</option>{graph.nodes.map((n:any)=><option key={n.node_id} value={n.node_id}>{n.title||n.name}</option>)}</select></label><button disabled={!(traceFrom||selectedNodes[0]?.id)||!(traceTo||selectedNodes[1]?.id)} onClick={()=>void loadAux('路径追踪','/assets/trace',{source_node_id:traceFrom||selectedNodes[0]?.id,target_node_id:traceTo||selectedNodes[1]?.id})}>追踪路径</button></div>}
    </div>}
    {!!shelf.length&&<section className="atlas-shelf"><div className="atlas-section-title"><h3>{domain?'业务域知识与脚本':'全局知识与说明'}</h3><span>{shelf.length} 项已载入</span></div>{[...new Set(shelf.map((t:any)=>t.kind||'knowledge'))].map((kind:any)=><div key={kind}><h4>{kind==='script'?'脚本':kind==='knowledge'?'业务知识':kind==='issue'?'待确认问题':kind}</h4><div className="atlas-shelf-grid">{shelf.filter((t:any)=>(t.kind||'knowledge')===kind).map((item:any)=><button key={item.text_id} onClick={()=>openAsset(ref('text',item.text_id,item.title))}><FileText size={17}/><span>{item.title||item.text_id}<small>{item.summary}</small></span><ArrowUpRight size={14}/></button>)}</div></div>)}{domainInfo?.pages?.texts?.next_query&&<button onClick={async()=>{const token=generation.current;try{const more=await request(`${KB}/view/domain/${encodeURIComponent(domain)}?${qs(domainInfo.pages.texts.next_query)}`);if(token!==generation.current)return;setDomainInfo((old:any)=>({...old,texts:[...old.texts,...more.texts],pages:{...old.pages,texts:more.pages.texts}}));}catch(e){setError(errorText(e));}}}>读取更多文本</button>}</section>}
    {inspect&&<aside className="atlas-inspector" aria-label="资产检查器"><header>{inspectorHistory.length>0&&<button aria-label="返回上一个资产" onClick={()=>{setInspect(inspectorHistory[inspectorHistory.length-1]);setInspectorHistory(old=>old.slice(0,-1));}}><ArrowLeft size={15}/></button>}<span>{inspect.kind==='node'?'对象':inspect.kind==='edge'?'关系':'文本'}详情</span><button aria-label="关闭资产检查器" onClick={closeInspector}><X size={18}/></button></header><div className="atlas-inspector-content"><div className="atlas-inspector-title"><h2>{detail?.identity?.title||detail?.title||inspect.title||inspect.id}</h2><code>{detail?.identity?.name||inspect.id}{inspect.sub||''}</code><Badge value={detail?.identity?.basis||detail?.basis}/></div><div className="atlas-inspector-actions"><button onClick={()=>onSelect(inspect)}><Plus size={14}/>加入选择</button><button onClick={()=>navigator.clipboard.writeText(`[[${inspect.id}${inspect.sub||''}]]`).catch(()=>setDetailError('无法复制，请从标题中的标识手动复制。'))}>复制引用</button><button className="atlas-primary" onClick={()=>onAsk([inspect])}><MessageSquare size={14}/>就此提问</button>{inspect.kind==='node'&&<><button onClick={()=>focusNode(inspect.id)}><Focus size={14}/>在图中显示</button><button onClick={()=>setPinned(old=>old.includes(inspect.id)?old.filter(x=>x!==inspect.id):[...old,inspect.id])}><Pin size={14}/>{pinned.includes(inspect.id)?'取消固定':'固定显示'}</button></>}</div>{detailBusy&&!detail&&<p>正在读取资产…</p>}{detailError&&<div className="atlas-error">{detailError}</div>}{nodeMap[inspect.id]?.omitted_edge_count>0&&<div className="atlas-notice">此对象有 {nodeMap[inspect.id].omitted_edge_count} 条关系未完整纳入当前图，可在下方上下游详情继续查阅。</div>}{detail&&<>
      <section className="atlas-inspector-section"><h3>01 · 身份与逻辑变体</h3><Semantic value={{name:detail.identity?.name||detail.title,object_type:detail.identity?.object_type||detail.kind,schemas:detail.schemas,domain_ids:detail.domain_ids}}/>{detail.physical_variants?.length>0&&<details><summary>物理变体 · {detail.pages.physical_variants?.total}</summary><Semantic value={detail.physical_variants}/>{continuation('physical_variants')}</details>}{detail.time_variants?.length>0&&<details><summary>时间变体 · {detail.pages.time_variants?.total}</summary><Semantic value={detail.time_variants}/>{continuation('time_variants')}</details>}</section>
      <section className="atlas-inspector-section"><h3>02 · 业务定义与规则</h3>{detail.business_definition&&<p>{detail.business_definition}</p>}{detail.summary&&<p>{detail.summary}</p>}{detail.body&&<div className="atlas-markdown"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml>{detail.body}</ReactMarkdown>{continuation('body')}</div>}{detail.position&&Object.keys(detail.position).length>0&&<Semantic value={detail.position}/>}</section>
      <section className="atlas-inspector-section"><h3>03 · 上下游与使用</h3>{relationList('upstream')}{relationList('downstream')}{relationList('associations')}{detail.nodes?.map((n:any)=><button className="atlas-link-row" key={n.node_id} onClick={()=>openAsset(ref('node',n.node_id,n.title||n.name,n.object_type))}>{n.title||n.name}<ArrowUpRight size={14}/></button>)}{hiddenForInspect&&Object.entries(hiddenForInspect).map(([key,ids])=>ids.length>0&&<div key={key} className="atlas-hidden-neighbors"><h4>当前隐藏的{key==='upstream'?'上游':key==='downstream'?'下游':'关联对象'} · {ids.length}</h4>{ids.map(id=><div key={id}><button onClick={()=>openAsset(ref('node',id,nodeMap[id]?.title))}>{nodeMap[id]?.title||nodeMap[id]?.name||id}</button><button onClick={()=>focusNode(id)} title="在图中显示"><Focus size={14}/></button></div>)}</div>)}{inspect.kind==='node'&&<button onClick={()=>void loadAux('下游影响复核','/view/waterfall',{mode:'downstream_cone',seed_path:inspect.id,max_hops:2,expected_catalog_fingerprint:fingerprint||undefined})}>查看下游影响</button>}{detail.effect_outlook&&<Semantic value={{effect_outlook:detail.effect_outlook}}/>}</section>
      <section className="atlas-inspector-section"><h3>04 · 字段与加工规则</h3>{detail.fields&&<><input className="atlas-field-search" aria-label="搜索已读取字段" placeholder="搜索已读取字段…" value={fieldQuery} onChange={e=>setFieldQuery(e.target.value)}/><div className="atlas-fields"><table><thead><tr><th>字段 / 类型</th><th>含义与依据</th></tr></thead><tbody>{detail.fields.filter((field:any)=>`${field.name} ${field.meaning}`.toLowerCase().includes(fieldQuery.toLowerCase())).map((field:any)=><tr key={field.field_id}><td><button className="atlas-text-button" onClick={()=>onSelect({...inspect,sub:`#field.${field.field_id}`,title:`${inspect.title||detail.identity?.title||inspect.id} · ${field.name}`})}>{field.name}<Plus size={12}/></button><code>{!field.data_type||field.data_type==='unknown'?'—':field.data_type}</code></td><td>{field.meaning||'尚无说明'}<Badge value={field.basis}/>{field.variant_note&&<small>{field.variant_note}</small>}</td></tr>)}</tbody></table></div>{continuation('fields')}</>}{detail.field_mappings&&<><Semantic value={detail.field_mappings}/>{continuation('field_mappings')}</>}{detail.join_logic&&<Semantic value={{join_logic:detail.join_logic,join_keys:detail.join_keys,cardinality:detail.cardinality}}/>}{detail.claims?.length>0&&<><Semantic value={detail.claims}/>{continuation('claims')}</>}{detail.pipeline&&<button onClick={()=>void loadAux('管道内部步骤',`/assets/pipelines/${encodeURIComponent(inspect.id)}`,{limit:20})}><Layers size={15}/>打开管道透镜</button>}</section>
      <section className="atlas-inspector-section"><h3>05 · 挂载知识与脚本</h3>{links(detail.linked_texts)}{continuation('linked_texts')}{detail.links&&<><Semantic value={detail.links}/>{continuation('links')}</>}{detail.script_versions&&<><h4>登记脚本版本</h4><Semantic value={detail.script_versions}/>{continuation('script_versions')}<button onClick={()=>void readDetail(inspect,{include_raw_preview:true})}>读取源码预览</button></>}{detail.raw_previews?.map((preview:any)=><div key={preview.version_id}><h4>{preview.version_id} · 前 {preview.line_count} 行</h4><pre className="atlas-code">{preview.code}</pre>{preview.partial&&<p className="atlas-notice">这是源码预览，完整逻辑需通过 Agent 继续定位与回读。</p>}</div>)}</section>
      <section className="atlas-inspector-section"><h3>06 · 版本、核验与证据</h3>{detail.variant_summary&&<div className="atlas-notice"><p>{detail.variant_summary.note}</p><span>{detail.variant_summary.assertion_count} 项版本记录 · {detail.variant_summary.field_count} 个字段</span></div>}{detail.verification&&<Semantic value={detail.verification}/>}{detail.variant_assertions?.length>0&&<details><summary>版本差异与边界</summary><Semantic value={detail.variant_assertions}/>{continuation('variant_assertions')}</details>}{detail.provenance&&<><h4>来源 · {detail.provenance.source_version_count} 个版本</h4>{detail.provenance.sources?.map((source:any)=><div className="atlas-source" key={source.source_version_id}><Semantic value={source}/><button onClick={()=>void loadAux('来源变更影响',`/view/sources/${encodeURIComponent(source.source_version_id)}/impacts`,{expected_catalog_fingerprint:fingerprint||undefined})}>查看影响范围</button></div>)}{continuation('provenance')}{detail.provenance.evidence_locators?.length>0&&<Semantic value={detail.provenance.evidence_locators}/>}{continuation('evidence')}<button onClick={()=>void readDetail(inspect,{section:'evidence',include_evidence_locators:true},true)}>读取证据定位</button></>}</section>
      <details className="atlas-debug"><summary>查看接口详情</summary><pre>{JSON.stringify(detail,null,2)}</pre></details>
    </>}</div></aside>}
    {(auxTitle&&(aux||auxBusy||auxError))&&<aside className="atlas-aux" aria-label={auxTitle}><header><h3>{auxTitle}</h3><button aria-label="关闭分析面板" onClick={()=>{setAuxTitle('');setAux(null);setTraceResult(null);auxGeneration.current++;}}><X size={18}/></button></header><div>{auxBusy&&<p>正在读取…</p>}{auxError&&<div className="atlas-error">{auxError}</div>}{aux&&<>{aux.status&&<div className="atlas-notice">{aux.status==='found'||aux.status==='proven'?'已找到路径；请结合下方证据状态判断结论':aux.status==='unknown'?'证据不足，尚不能确认':aux.status==='not_found'||aux.status==='no_path'?'当前证据未找到路径':aux.status}</div>}{traced.nodes.size>0&&<button onClick={()=>{setDomain('');setGraphMode(true);setFocusIds([]);setPinned([...traced.nodes]);}}>在全局图中查看路径对象（{traced.nodes.size}）</button>}{aux.records?<><p>内部记录 {aux.offset+Object.keys(aux.records).length} / {aux.total} · 只读管道透镜</p>{Object.entries(aux.records).map(([id,item])=><details key={id}><summary>{(item as any).title||(item as any).name||(item as any).operation||id}</summary><Semantic value={item}/></details>)}{aux.records_page?.next_offset!==null&&aux.records_page?.next_offset!==undefined&&<button onClick={()=>void loadAux('管道内部步骤',`/assets/pipelines/${encodeURIComponent(aux.pipeline_node_id)}`,{offset:aux.records_page.next_offset,limit:20})}>下一页内部记录</button>}<details><summary>边界与诊断</summary><Semantic value={{boundaries:aux.boundaries,diagnostics:aux.diagnostics,unbound_diagnostics:aux.unbound_diagnostics}}/></details></>:<Semantic value={aux}/>}</>}</div></aside>}
  </div>;
}
