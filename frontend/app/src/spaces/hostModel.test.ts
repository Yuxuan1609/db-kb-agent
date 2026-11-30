import {describe,it,expect} from 'vitest';
import {answerRefs,mergeStreamMessage,parseExtra,TERMINAL} from './hostModel';
import type {AssetRef} from '../model';

describe('host replay and references',()=>{
  const turn={taskId:'task1',turnId:'turn1',messageId:11,text:'已经保存的新内容',reasoning:'完整推理'};
  it('replaces partial content only after replay catches up, without appending saved prefix twice',()=>{
    const message={id:11,task_id:'task1',partial:1,content:'已经保存',reasoning:'完整推理',extra:JSON.stringify({stream_turn_id:'turn1'})};
    expect(mergeStreamMessage(message,[{...turn,text:'已经'}]).content).toBe('已经保存');
    expect(mergeStreamMessage(message,[turn]).content).toBe('已经保存的新内容');
  });
  it('never overwrites finished messages or uses another task stream',()=>{
    const message={id:11,task_id:'task1',partial:0,content:'最终输出'};
    expect(mergeStreamMessage(message,[turn])).toBe(message);
    expect(mergeStreamMessage({...message,partial:1},[{...turn,taskId:'other'}]).content).toBe('最终输出');
  });
  it('only creates asset links for known IDs in current catalog, preserving field address',()=>{
    const index:Record<string,AssetRef>={node_one:{catalog_id:'current',id:'node_one',kind:'node'},text_old:{catalog_id:'old',id:'text_old',kind:'text'}};
    expect(answerRefs('[[node_one#field.status]] text_old [[node_forged]]','current',index)).toEqual([{catalog_id:'current',id:'node_one',kind:'node',sub:'#field.status'}]);
  });
  it('handles absent or malformed legacy extra metadata and terminal pause',()=>{
    expect(parseExtra('broken')).toEqual({});expect(parseExtra(null)).toEqual({});expect(parseExtra('null')).toEqual({});expect(parseExtra('3')).toEqual({});
    expect(TERMINAL.has('paused')).toBe(true);expect(TERMINAL.has('running')).toBe(false);
  });
});
