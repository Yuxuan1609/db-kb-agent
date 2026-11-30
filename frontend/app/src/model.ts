export type AssetRef={catalog_id:string;kind:'node'|'edge'|'text'|'domain'|'source'|'pipeline_step';id:string;sub?:string;title?:string;object_type?:string};
export const refKey=(r:AssetRef)=>`${r.catalog_id}/${r.kind}/${r.id}${r.sub??''}`;
export const templates=[
 {id:'explain_node',title:'解释口径与上下游',enabled:(s:AssetRef[])=>s.length===1&&s[0].kind==='node'},
 {id:'explain_edge',title:'解释加工关系与脚本依据',enabled:(s:AssetRef[])=>s.length===1&&s[0].kind==='edge'},
 {id:'compare_nodes',title:'比较业务口径与差异',enabled:(s:AssetRef[])=>s.length>=2&&s.length<=6&&s.every(x=>x.kind==='node')},
 {id:'path_between',title:'梳理加工路径与缺口',enabled:(s:AssetRef[])=>s.length===2&&s.every(x=>x.kind==='node')},
 {id:'pipeline_walk',title:'按步骤讲解管道',enabled:(s:AssetRef[])=>s.length===1&&s[0].object_type==='temp_pipeline'},
 {id:'open_issues',title:'梳理待确认问题与证据边界',enabled:(s:AssetRef[])=>s.length>0},
 {id:'field_usage',title:'说明字段含义、来源与使用',enabled:(s:AssetRef[])=>s.length===1&&!!s[0].sub?.startsWith('#field.')},
];
export function buildPrompt(template:string,refs:AssetRef[],fingerprint:string,note=''){return [`【知识地图提问 · ${templates.find(t=>t.id===template)?.title??template}】`,`Catalog: ${refs[0]?.catalog_id} (fingerprint ${fingerprint})`,'目标资产:',...refs.map(r=>`- ${r.id}${r.sub??''}「${r.title??r.id}」`),note,'请通过 db_kb 读取工具获取内容后回答，并引用证据；回答中引用资产时使用 [[资产ID]] 格式。','```db-kb-refs',JSON.stringify({v:1,origin:'atlas',template,catalog_id:refs[0]?.catalog_id,refs}),'```'].filter(Boolean).join('\n');}
export function extractRefs(text:string,index:Record<string,AssetRef>):AssetRef[]{const found=new Map<string,AssetRef>();for(const id of Object.keys(index)){if(text.includes(`[[${id}]]`)||new RegExp(`(^|[^\\w])${id.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')}(?=$|[^\\w])`).test(text))found.set(id,index[id]);}return [...found.values()];}
