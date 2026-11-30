import {describe,it,expect} from 'vitest';
import {templates,buildPrompt,extractRefs,type AssetRef} from './model';
const n:AssetRef={catalog_id:'a',kind:'node',id:'node_a',title:'表'};
describe('asset questions',()=>{
it('enables path only for two nodes, field and pipeline only with evidence of kind',()=>{expect(templates.find(t=>t.id==='path_between')!.enabled([n])).toBe(false);expect(templates.find(t=>t.id==='path_between')!.enabled([n,{...n,id:'node_b'}])).toBe(true);expect(templates.find(t=>t.id==='pipeline_walk')!.enabled([n])).toBe(false);expect(templates.find(t=>t.id==='field_usage')!.enabled([{...n,sub:'#field.x'}])).toBe(true);});
it('keeps stable catalog identities separate from presentation names',()=>{const p=buildPrompt('explain_node',[n],'fp');expect(p).toContain('fingerprint fp');expect(p).toContain('"id":"node_a"');expect(p).not.toContain('undefined');});
it('recognizes only validated catalog IDs and no prefix collisions',()=>{expect(extractRefs('[[node_a]] node_fake node_a_suffix',{node_a:n})).toEqual([n]);expect(extractRefs('node_a_suffix',{node_a:n})).toEqual([]);});});
