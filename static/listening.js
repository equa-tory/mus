// One logical play can span several <audio> elements or output devices.
// Merge played ranges so a seek, pause or replay of the handoff boundary
// never contributes unheard or duplicate seconds.
function listeningRanges(prior, played){
  const intervals = prior.slice();
  for(let i=0;i<played.length;i++) intervals.push([played.start(i),played.end(i)]);
  const merged=[];
  for(const [start,end] of intervals.sort((a,b)=>a[0]-b[0])){
    const last=merged.at(-1);
    if(last && start<=last[1]) last[1]=Math.max(last[1],end);
    else merged.push([start,end]);
  }
  return merged;
}

function newListening(id,source,repeatKind="none",saved=null){
  if(saved?.id===id && saved.playId && Array.isArray(saved.ranges)) return saved;
  const playId=Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16).padStart(8,"0")).join("");
  return {id,playId,source,repeatKind,ranges:[],seconds:0,background:0,pauses:0,seeks:0,started:null,counted:false};
}

function sampleListening(entry,played,hidden){
  entry.ranges=listeningRanges(entry.ranges,played);
  const seconds=entry.ranges.reduce((sum,[a,b])=>sum+b-a,0);
  if(hidden) entry.background+=seconds-entry.seconds;
  entry.seconds=seconds;
  if(seconds && !entry.started) entry.started=Date.now()-seconds*1000;
  return entry;
}

function listeningSignal({skipped,source,fraction,seconds},liked=false){
  if(skipped) return -.85;
  if(fraction>=.7 || (source==="manual" && seconds>=15))
    return liked?1.5:source==="manual"?1:.55;
  return null;
}

function addMixSignal(signals,id,value,at){
  const i=signals.findIndex(s=>s.id===id);
  if(i>=0) signals.splice(i,1);
  signals.push({id,value,at});
  if(signals.length>5) signals.shift();
}

if(typeof module!=="undefined") module.exports={listeningSignal,addMixSignal};
