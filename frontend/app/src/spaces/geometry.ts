export type Lod = 'compact' | 'normal' | 'detail';
export type Point = {x:number; y:number; w:number; h:number};
export type Geometry = {positions:Record<string,Point>; width:number; height:number; shownIds:string[]; violated:boolean};

/** Only places the backend's selected nodes. Filtering must happen after layout. */
export function computeGeometry(view:any, lod:Lod='normal'):Geometry {
  const cap = Math.min(100, Math.max(0, view.budget?.max_display ?? 100));
  const supplied = (view.nodes || []).filter((n:any)=>n.display?.state==='shown');
  const violated = supplied.length > cap;
  const shown = violated ? [...supplied].sort((a:any,b:any)=>(b.display?.priority??0)-(a.display?.priority??0)).slice(0,cap) : supplied;
  const sizes = {compact:[218,54],normal:[260,108],detail:[292,188]};
  const [w,h] = sizes[lod];
  const gapX=100,gapY=22,pad=48;
  const columns = new Map<string,number>();
  (view.layers||[]).forEach((layer:any)=>layer.node_ids.forEach((id:string,index:number)=>columns.set(id,index)));
  const bands = new Map<number,any[]>();
  shown.forEach((n:any)=>{const rank=n.layout?.component_rank??0; bands.set(rank,[...(bands.get(rank)||[]),n]);});
  const positions:Record<string,Point>={};
  let bandY=pad+30,maxLayer=0;
  [...bands.keys()].sort((a,b)=>a-b).forEach(rank=>{
    const items=bands.get(rank)!; const layers=new Map<number,any[]>();
    items.forEach(n=>{const col=n.layout?.layer_index??0; layers.set(col,[...(layers.get(col)||[]),n]); maxLayer=Math.max(maxLayer,col);});
    let count=1;
    layers.forEach((nodes,col)=>{
      nodes.sort((a,b)=>(columns.get(a.node_id)??0)-(columns.get(b.node_id)??0));
      count=Math.max(count,nodes.length);
      nodes.forEach((n,index)=>{positions[n.node_id]={x:pad+col*(w+gapX),y:bandY+index*(h+gapY),w,h};});
    });
    bandY+=count*(h+gapY)+34;
  });
  return {positions,width:Math.max(520,pad*2+(maxLayer+1)*w+maxLayer*gapX),height:Math.max(300,bandY+pad),shownIds:shown.map((n:any)=>n.node_id),violated};
}

export type DrawnEdge = {id:string; path:string; kind:string; labelX:number;labelY:number; hub?:{x:number;y:number}};
export function edgePaths(view:any,geo:Geometry):DrawnEdge[] {
  const results:DrawnEdge[]=[]; const parallels=new Map<string,any[]>();
  for(const edge of view.edges||[]){
    if(edge.kind==='association'){
      const ends=(edge.node_ids||[]).filter((id:string)=>geo.positions[id]);
      if(ends.length<2) continue;
      const centers=ends.map((id:string)=>{const p=geo.positions[id];return{x:p.x+p.w/2,y:p.y+p.h/2};});
      const hub={x:centers.reduce((s:number,p:any)=>s+p.x,0)/centers.length+32,y:centers.reduce((s:number,p:any)=>s+p.y,0)/centers.length-28};
      const path=centers.map((p:any)=>`M ${p.x} ${p.y} L ${hub.x} ${hub.y}`).join(' ');
      results.push({id:edge.edge_id,path,kind:edge.kind,labelX:hub.x,labelY:hub.y,hub});
    }else if(geo.positions[edge.from_node_id] && geo.positions[edge.to_node_id]){
      const key=[edge.from_node_id,edge.to_node_id].sort().join('|');parallels.set(key,[...(parallels.get(key)||[]),edge]);
    }
  }
  parallels.forEach(edges=>edges.forEach((edge,index)=>{
    const a=geo.positions[edge.from_node_id],b=geo.positions[edge.to_node_id];
    const shift=(index-(edges.length-1)/2)*18;
    let path,labelX,labelY;
    if(edge.from_node_id===edge.to_node_id){
      const x=a.x+a.w,y=a.y+a.h/2;const radius=48+index*18;
      path=`M ${x} ${y-12} C ${x+radius*2} ${y-radius}, ${x+radius*2} ${y+radius}, ${x} ${y+12}`;
      labelX=x+radius;labelY=y;
    }else if(a.x===b.x){
      const x=a.x+a.w,ay=a.y+a.h/2,by=b.y+b.h/2,curve=x+54+index*22;
      path=`M ${x} ${ay} C ${curve} ${ay}, ${curve} ${by}, ${x} ${by}`;
      labelX=curve;labelY=(ay+by)/2;
    }else{
      const forward=b.x>a.x;
      const ax=a.x+(forward?a.w:0),bx=b.x+(forward?0:b.w),ay=a.y+a.h/2+shift,by=b.y+b.h/2+shift;
      const dx=Math.max(40,Math.abs(bx-ax)/2),sign=forward?1:-1;
      path=`M ${ax} ${ay} C ${ax+sign*dx} ${ay+shift}, ${bx-sign*dx} ${by+shift}, ${bx} ${by}`;
      labelX=(ax+bx)/2;labelY=(ay+by)/2;
    }
    results.push({id:edge.edge_id,path,kind:'lineage',labelX,labelY});
  }));
  return results;
}

export function hiddenNeighbors(view:any,id:string):{upstream:string[];downstream:string[];association:string[]} {
  const hidden=new Set((view.nodes||[]).filter((n:any)=>n.display?.state==='hidden').map((n:any)=>n.node_id));
  const result={upstream:new Set<string>(),downstream:new Set<string>(),association:new Set<string>()};
  (view.edges||[]).forEach((edge:any)=>{
    if(edge.kind==='lineage'){
      if(edge.to_node_id===id && hidden.has(edge.from_node_id))result.upstream.add(edge.from_node_id);
      if(edge.from_node_id===id && hidden.has(edge.to_node_id))result.downstream.add(edge.to_node_id);
    }else if(edge.node_ids.includes(id))edge.node_ids.filter((nid:string)=>hidden.has(nid)).forEach((nid:string)=>result.association.add(nid));
  });
  return {upstream:[...result.upstream],downstream:[...result.downstream],association:[...result.association]};
}
