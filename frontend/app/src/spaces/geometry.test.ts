import {describe,it,expect} from 'vitest';
import {computeGeometry,edgePaths,hiddenNeighbors} from './geometry';
const node=(id:string,col=0,rank=0,state='shown')=>({node_id:id,display:{state,priority:10},layout:{layer_index:col,component_rank:rank}});
describe('backend graph geometry',()=>{
  it('aligns WCC swimlanes across columns and respects supplied within-column order',()=>{
    const view={nodes:[node('a'),node('b',0),node('c',1),node('d',0,1),node('e',1,1)],layers:[{node_ids:['b','a','d']},{node_ids:['c','e']}]};
    const g=computeGeometry(view);expect(g.positions.b.y).toBe(g.positions.c.y);expect(g.positions.a.y).toBeGreaterThan(g.positions.b.y);expect(g.positions.d.y).toBe(g.positions.e.y);expect(g.positions.d.y).toBeGreaterThan(g.positions.a.y);
  });
  it('keeps hidden records out and defensively caps violating backend output',()=>{
    const view={nodes:[...Array.from({length:103},(_,i)=>node(String(i))),node('hidden',0,0,'hidden')],budget:{max_display:100},layers:[]};
    const g=computeGeometry(view);expect(g.shownIds).toHaveLength(100);expect(g.positions.hidden).toBeUndefined();expect(g.violated).toBe(true);
  });
  it('separates parallel edges, preserves self loops and multi-end associations',()=>{
    const view={nodes:[node('a'),node('b',1),node('c',1)],layers:[],edges:[{edge_id:'ab',kind:'lineage',from_node_id:'a',to_node_id:'b'},{edge_id:'ab2',kind:'lineage',from_node_id:'a',to_node_id:'b'},{edge_id:'aa',kind:'lineage',from_node_id:'a',to_node_id:'a'},{edge_id:'abc',kind:'association',node_ids:['a','b','c']}]};
    const paths=edgePaths(view,computeGeometry(view));expect(paths).toHaveLength(4);expect(paths.find(e=>e.id==='ab')!.path).not.toBe(paths.find(e=>e.id==='ab2')!.path);expect(paths.find(e=>e.id==='aa')!.path).toContain('C');expect(paths.find(e=>e.id==='abc')!.path.match(/M/g)).toHaveLength(3);
  });
  it('counts unique hidden neighbors by direction without inferring a path',()=>{
    const view={nodes:[node('a'),node('h',0,0,'hidden')],edges:[{kind:'lineage',from_node_id:'h',to_node_id:'a'},{kind:'lineage',from_node_id:'h',to_node_id:'a'},{kind:'association',node_ids:['a','h']}]};
    expect(hiddenNeighbors(view,'a')).toEqual({upstream:['h'],downstream:[],association:['h']});
  });
});
