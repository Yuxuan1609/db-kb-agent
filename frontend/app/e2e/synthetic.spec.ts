import {test,expect,type Page} from '@playwright/test';
import path from 'node:path';
import {readFileSync,mkdirSync} from 'node:fs';

const fixture=JSON.parse(readFileSync(new URL('./fixtures/synthetic.json',import.meta.url),'utf8'));
const out=path.resolve(process.cwd(),'../../runs/frontend_v1');
const cid=fixture.catalog.catalog_id,fp=fixture.catalog.catalog_fingerprint;
async function setup(page:Page){
  mkdirSync(out,{recursive:true});
  page.on('pageerror',error=>console.error('Synthetic browser exception:',error.message));
  await page.route(url=>url.pathname.startsWith('/api/'),async route=>{
    const url=new URL(route.request().url()),p=url.pathname;
    if(route.request().method()!=='GET')throw new Error(`Browser synthetic acceptance must be read-only: ${p}`);
    let value:any;
    if(p.endsWith('/status'))value={catalog_id:cid,catalog_root:'C:/synthetic',catalog_fingerprint:fp,status:'ready'};
    else if(p.endsWith('/catalogs'))value={active_catalog_id:cid,active_catalog_root:'C:/synthetic',catalogs:[{catalog_id:cid,catalog_root:'C:/synthetic',title:fixture.catalog.title}]};
    else if(p.endsWith('/view/catalog'))value=fixture.catalog;
    else if(p.endsWith('/view/graph'))value=fixture.graphs[url.searchParams.get('domain')||'all'];
    else if(p.includes('/view/domain/'))value=fixture.domains[decodeURIComponent(p.split('/').at(-1)!)];
    else if(p.includes('/view/node/'))value=fixture.nodes[decodeURIComponent(p.split('/').at(-1)!)];
    else if(p.includes('/view/edge/'))value=fixture.edges[decodeURIComponent(p.split('/').at(-1)!)];
    else if(p.endsWith('/view/search'))value={results:[]};
    else if(p.endsWith('/locks/proposals'))value={proposals:[]};
    else if(p==='/api/sessions')value={sessions:[],active_id:null};
    if(value===undefined)return route.fulfill({status:404,json:{detail:`No synthetic fixture for ${p}`}});
    return route.fulfill({json:value});
  });
  await page.goto(`./#/atlas/${cid}/d/dom_synthetic`);
  await expect(page.locator('.atlas-node')).toHaveCount(15);
  await page.getByTitle('适应整个图',{exact:true}).click();
}
const card=(page:Page,id:string)=>page.locator('.atlas-node').filter({has:page.locator('strong',{hasText:fixture.graphs.all.nodes.find((n:any)=>n.node_id===id).title})});
const edge=(page:Page,id:string)=>page.getByRole('button',{name:`查看关系 ${fixture.graphs.all.edges.find((e:any)=>e.edge_id===id).title}`,exact:true});

test('U01 layout origins, missing type, unknown basis and future enums are visible',async({page})=>{
 const errors:string[]=[];page.on('pageerror',e=>errors.push(e.message));await setup(page);
 for(const id of ['node_a','node_c','node_d','node_f','node_j','node_k','node_n','node_o']){
  const expected=fixture.graphs.all.nodes.find((n:any)=>n.node_id===id);
  await expect(card(page,id)).toHaveAttribute('title',new RegExp(expected.layout.layout_source_label));
 }
 await expect(card(page,'node_j').locator('.atlas-badge')).toHaveText('未知');
 const stroke=await edge(page,'edge_ab').locator('.atlas-edge-line').evaluate(el=>getComputedStyle(el).stroke);
 expect(stroke).not.toBe('none');expect(stroke).not.toBe('');
 await page.getByLabel('地图信息密度').selectOption('detail');
 await expect(card(page,'node_j').locator('.atlas-node-fields code')).toHaveText('—');
 await page.getByTitle('适应整个图',{exact:true}).click();
 await page.screenshot({path:path.join(out,'synthetic-u01-origins.png'),fullPage:true});expect(errors).toEqual([]);
});

test('U02 opposite directions and self-loop have distinct selectable SVG paths',async({page})=>{
 await setup(page);
 for(let i=0;i<5;i++)await page.getByTitle('放大',{exact:true}).click();
 const ab=edge(page,'edge_ab'),ba=edge(page,'edge_ba'),aa=edge(page,'edge_aa');
 const abPath=await ab.locator('.atlas-edge-line').getAttribute('d'),baPath=await ba.locator('.atlas-edge-line').getAttribute('d'),loopPath=await aa.locator('.atlas-edge-line').getAttribute('d');
 expect(abPath).not.toBe(baPath);expect(abPath).not.toBe(loopPath);expect(loopPath).toContain('C');
 for(const item of [ab,ba,aa])await expect(item.locator('.atlas-edge-line')).toHaveAttribute('marker-end','url(#atlas-arrow)');
 for(const id of ['edge_ab','edge_ba','edge_aa']){
  await edge(page,id).focus();await page.keyboard.press('Enter');
  await expect(page.getByRole('complementary',{name:'资产检查器'})).toBeVisible();
  await expect(page.locator('.atlas-inspector-title code')).toContainText(id);
  await expect(page.locator('.atlas-inspector-content')).toContainText('环路甲');
  if(id!=='edge_aa')await expect(page.locator('.atlas-inspector-content')).toContainText('环路乙');
  await page.screenshot({path:path.join(out,`synthetic-u02-${id}.png`),fullPage:true});
  await page.getByRole('button',{name:'关闭资产检查器'}).click();
 }
});

test('U03 WCC lanes align across columns and titles stay neutral',async({page})=>{
 await setup(page);
 const titles=await page.locator('.atlas-column-title').allTextContents();expect(titles.length).toBeGreaterThan(1);expect(titles.every(t=>/^L\d+ · \d+ 个对象$/.test(t))).toBe(true);
 const transform=async(id:string)=>card(page,id).evaluate(el=>el.closest('foreignObject')!.parentElement!.getAttribute('transform'));
 const f=await transform('node_f'),g=await transform('node_g'),h=await transform('node_h'),i=await transform('node_i');
 const y=(t:string|null)=>Number(t!.match(/translate\([^ ]+ ([^)]+)\)/)![1]);
 // The middle column contains the late reference and intermediate node; the
 // component band's start aligns, not every individual edge's endpoint row.
 expect(y(f)).toBe(Math.min(y(g),y(i)));expect(y(f)).toBe(y(h));
 await expect(card(page,'node_i').locator('.atlas-node-top')).toContainText('参考');
 await page.screenshot({path:path.join(out,'synthetic-u03-layout.png'),fullPage:true});
});

test('U04 hiding edges keeps positions; hyperedge preserves all members; domain navigation reloads scope',async({page})=>{
 await setup(page);
 for(let i=0;i<4;i++)await page.getByTitle('放大',{exact:true}).click();
 const transforms=()=>page.locator('.atlas-node').evaluateAll(els=>els.map(el=>el.closest('foreignObject')!.parentElement!.getAttribute('transform')));
 const before=await transforms();await expect(page.locator('.atlas-association-hub')).toHaveCount(2);
 const assoc=edge(page,'edge_anchor');const spokes=await assoc.locator('.atlas-edge-line').getAttribute('d');expect((spokes!.match(/M /g)||[])).toHaveLength(3);
 await page.getByRole('button',{name:'筛选',exact:true}).click();await page.getByLabel('关联',{exact:true}).uncheck();await expect(assoc).toBeHidden();expect(await transforms()).toEqual(before);
 await page.getByLabel('关联',{exact:true}).check();await expect(assoc).toBeVisible();
 await assoc.focus();await page.keyboard.press('Enter');
 const inspector=page.getByRole('complementary',{name:'资产检查器'});for(const title of ['环路乙','关联甲','关联乙'])await expect(inspector.getByText(title,{exact:true})).toBeVisible();
 await page.screenshot({path:path.join(out,'synthetic-u04-association.png'),fullPage:true});
 await page.getByRole('button',{name:'关闭资产检查器'}).click();await page.getByRole('button',{name:'全部业务域',exact:true}).click();
 await page.locator('.atlas-domain-card').filter({hasText:'简单加工域'}).click();await expect(page.locator('.atlas-node')).toHaveCount(4);await expect(page.locator('.atlas-column-title')).toHaveCount(3);
 await page.screenshot({path:path.join(out,'synthetic-u04-domain.png'),fullPage:true});
});
