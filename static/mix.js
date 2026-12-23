// UTC buckets keep the server timezone out of the comparison. Midnight wraps around.
function timeAffinity(hours, hour){
  let total=0, nearby=0;
  for(const [h,count] of Object.entries(hours||{})){
    const distance=Math.abs(hour-Number(h));
    total+=count;
    if(Math.min(distance,24-distance)<=2) nearby+=count;
  }
  return 1+.3*nearby/(total+3);
}

// Only actual listening and explicit choices steer the session, never pending suggestions.
function mixContext(tracks,playlists,signals,now,artistKeys){
  const artists=new Map(), neighbours=new Map();
  const byId=new Map(tracks.map(t=>[t.id,t]));
  const add=(map,key,value)=>map.set(key,(map.get(key)||0)+value);
  for(const {id,value,at} of signals){
    const t=byId.get(id);
    if(!t||now-at>1800) continue;
    const strength=value*2**(-(now-at)/900);
    for(const key of artistKeys(t.artist)) add(artists,key,strength);
    for(const p of playlists){
      if(!p.trackIds?.includes(id)) continue;
      const weight=strength*.65/Math.max(1,p.trackIds.length/50);
      for(const other of p.trackIds) add(neighbours,other,weight);
    }
  }
  return t=>{
    const keys=artistKeys(t.artist);
    const artist=keys.reduce((sum,key)=>sum+(artists.get(key)||0),0)/Math.max(1,keys.length);
    return Math.max(-2,Math.min(2,artist+(neighbours.get(t.id)||0)));
  };
}

// Pick from the local library. History is already decayed by the server.
function pickMixTrack(tracks, playlists, recent, first=false, random=Math.random,context=()=>0){
  const valid=tracks.filter(t=>!t.broken&&!t.failed);
  if(valid.length<2) return valid[0]||null;
  const blocked=new Set(recent.slice(-Math.min(30,valid.length-1)));
  let pool=valid.filter(t=>!blocked.has(t.id));
  const now=Date.now()/1000;
  const fresh=pool.filter(t=>!(t.skippedUntil>now));
  if(fresh.length) pool=fresh;
  const artist=valid.find(t=>t.id===recent.at(-1))?.artist;
  const other=pool.filter(t=>!t.artist||t.artist!==artist);
  if(other.length) pool=other;

  // After repeated negative feedback, prefer other directions even over a favourite.
  const alternatives=pool.filter(t=>context(t)>-1);
  if(alternatives.length) pool=alternatives;
  const seed=new Set(recent.slice(-4).filter(id=>!valid.some(t=>t.id===id&&t.skippedUntil>now)));
  const related=new Set(), pinned=new Set();
  for(const p of playlists){
    if(!p.trackIds) continue;
    if(p.pinned) for(const id of p.trackIds) pinned.add(id);
    if(p.trackIds.some(id=>seed.has(id))) for(const id of p.trackIds) related.add(id);
  }
  const interest=t=>Math.max(0,(t.interest||0)+2*Number(!!t.liked)+Number(pinned.has(t.id)));
  const roll=first?0:random();
  const candidates=pool.filter(t=>{
    if(roll<.40) return interest(t)>.1||context(t)>.25;
    if(roll<.65) return t.playCount && now-t.lastPlayedAt>21*86400;
    if(roll<.85) return (related.has(t.id)&&context(t)>=0)||context(t)>.25;
    return !t.playCount;
  });
  const choices=candidates.length?candidates:pool;
  const hour=Math.floor(now/3600)%24;
  const weights=choices.map(t=>(1+Math.sqrt(interest(t))+.25*Math.log1p(t.playCount||0)) *
    timeAffinity(t.hourlyPlays,hour)*2**context(t)*
    (t.lastPlayedAt>now-3600 ? .2:1));
  let draw=random()*weights.reduce((a,b)=>a+b,0);
  return choices.find((_,i)=>(draw-=weights[i])<=0)||choices[choices.length-1];
}
