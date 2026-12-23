const mixEffects=[['1','Organic spectrum'],['6','Drift lights'],['7','Home wave'],['8','Echo wave']];
function mixVisualizer(canvas,wave,paused,reducedMotion){
 const c=canvas.getContext('2d'),pi=Math.PI,tau=pi*2,{sin,cos,exp,pow}=Math;
 let an,pcm,bins,mode='7',last=0,W,H,D,bass=0,mid=0,high=0;
 const levels=new Float32Array(72);
function resize(){
 const r=canvas.getBoundingClientRect();W=r.width;H=r.height;D=Math.min(devicePixelRatio,2);
 canvas.width=W*D;canvas.height=H*D;draw();
}
function color(a,h=36){return 'hsla('+h+',95%,68%,'+a+')'}
function path(n,point,ink,width=1,close=false){
 c.beginPath();for(let j=0;j<=n;j++){let [x,y]=point(j/n);c.lineTo(x,y)}
 if(close)c.closePath();c.lineWidth=width;c.strokeStyle=ink;c.stroke();
}

function light(x,y,r,a,hue){
 const g=c.createRadialGradient(x,y,0,x,y,r);
 g.addColorStop(0,color(a,hue));g.addColorStop(.45,color(.4*a,hue));g.addColorStop(1,color(0,hue));
 c.fillStyle=g;c.fillRect(x-r,y-r,2*r,2*r);
}
function sample(row,x){
 const k=Math.min(70.999,Math.max(0,x*71)),i=k|0;return row[i]+(row[i+1]-row[i])*(k-i);
}
// A fixed spatial map for each effect. Only measured audio changes the geometry.
function organic(){
 const r=Math.min(H*.255,W*.21);
 for(let j=0;j<96;j++){
  const a=tau*j/96,v=sample(levels,Math.abs(j/48-1));
  const start=r+7*bass,end=start+3+v*r*.54;
  path(1,x=>{const l=x?end:start;return [l*sin(a),l*cos(a)]},color(.38+.62*v,31+13*v),2.6);
 }
}
// Smooth energy controls drift speed. Each light also blooms in its own frequency band.
const lights=[
 {x:-.8,y:.1,hue:6,r:.57,a:.44,phase:2.6},
 {x:.7,y:-.3,hue:27,r:.55,a:.43,phase:-.6}
].map(l=>({...l,vx:0,vy:0,bloom:0}));
let baseline=.18,drift=0,boost=0,tint=0,loudness=0;
function advanceLights(dt){
 // Emphasize attacks relative to the recent volume instead of saturating on sustained bass.
 baseline+=(loudness-baseline)*(1-exp(-dt/.65));
 const hit=Math.max(0,loudness-baseline);
 const energy=Math.min(1,loudness+.25*bass+2*hit);
 boost+=(energy-boost)*(1-exp(-dt/(energy>boost ? .32 : 1.15)));
 drift+=dt*(.29+.54*boost);
 tint+=dt*.19;
 for(const l of lights){
  const band=l===lights[0]?bass:mid+.8*high;
  const target=Math.min(1,band*(.35+1.25*loudness)+2.6*hit);
  l.bloom+=(target-l.bloom)*(1-exp(-dt/(target>l.bloom ? .048 : .23)));
  const t=drift+l.phase;
  const x=.88*cos(t)+.15*sin(1.7*t);
  const y=.62*sin(1.6*t)+.15*cos(t);
  // Spring attraction and drag allow a small overshoot on turns.
  const drag=exp(-2.15*dt);
  l.vx=(l.vx+4*(x-l.x)*dt)*drag;
  l.vy=(l.vy+4*(y-l.y)*dt)*drag;
  l.x+=l.vx*dt;l.y+=l.vy*dt;
 }
}
function drawLights(){
 c.save();c.globalCompositeOperation='lighter';
 for(const l of lights){
  const hue=l.hue+11*sin(tint+l.phase);
  const radius=Math.min(H,W*.78)*l.r*(.83+.49*l.bloom);
  light(l.x*W*.255,l.y*H*.32,radius,l.a*(.74+1.02*l.bloom),hue);
 }
 c.restore();
}
// Same silhouette as Home, mirrored around the transport control.
const homeBars=[4,8,7,10,16,12,6,9,15,23,17,9,5,11,18,14,9,16,29,39,26,13,8,16,22,12,9,16,31,45,34,21,12,19,10];
const wings=[0,1].map(()=>{
 const wing=document.createElement('span');
 wing.className='mix-wave';
 wave.append(wing);
 return homeBars.map(h=>{
  const bar=document.createElement('i');
  bar.style.height=h+'px';
  wing.append(bar);
  return bar;
 });
});
// Home's five clusters each span bass to treble. A single note moves only
// the matching bars. Keep the original silhouette and scale range at rest.
function homeWave(){
 for(let i=0;i<homeBars.length;i++){
  const band=(i%7)*5+Math.floor(i/7);
  const v=Math.max(levels[band*2],levels[band*2+1]);
  const response=Math.min(1,v*(1.45+band*.085));
  const scale=active ? .38+.74*response : 1;
  for(const wing of wings)wing[i].style.transform='scaleY('+scale+')';
 }
}
// The same 480 ms window advances through music, silence and pause.
const echoes=[], travel=480;
function recordEcho(t,value){
 if(!value&&!echoes.length)return;
 echoes.unshift({time:t,value});
 while(echoes.length>1&&echoes.at(-2).time<=t-travel)echoes.pop();
 if(!value&&!echoes.some(point=>point.value))echoes.length=0;
}
function echoWave(){
 const span=Math.min(334,W*.47-39),count=Math.floor(span/5);
 const newest=echoes[0]?.time||0;
 c.lineCap='round';
 let k=0;
 for(let i=0;i<=count;i++){
  const f=i/count,x=39+span*f,time=newest-travel*f;
  while(k+1<echoes.length&&echoes[k+1].time>time)k++;
  const a=echoes[k],b=echoes[k+1];
  const u=b?Math.min(1,(a.time-time)/(a.time-b.time)):0;
  const energy=a?(b?a.value+(b.value-a.value)*u:a.value*Math.max(0,1-(a.time-time)/40)):0;
  const h=1.5+energy**1.55*88*(.55+.45*sin(pi*f))*(1-f*f);
  const alpha=(.45+.55*energy)*(1-f**2);
  c.strokeStyle=color(alpha,43-23*f);c.lineWidth=Math.min(3,span/count*.53);
  for(const side of [-1,1]){
   c.beginPath();c.moveTo(side*x,-h);c.lineTo(side*x,h);c.stroke();
  }
 }
 c.lineCap='butt';
}
function draw(){
 if(!W||!H)return;
 c.setTransform(D,0,0,D,W*D/2,H*D/2);c.clearRect(-W/2,-H/2,W,H);
 if(mode==='6')return drawLights();
 const g=c.createRadialGradient(0,0,25,0,0,H*.51);
 g.addColorStop(0,color(.12+.16*bass,26));g.addColorStop(1,color(0,26));c.fillStyle=g;c.fillRect(-W/2,-H/2,W,H);
 if(mode==='8')light(0,0,H*.37,.15*bass,24);
 if(mode==='1')organic();else if(mode==='7')homeWave();else echoWave();
}
// Follow recent strong passages, keeping short-term dynamics intact.
// This gain is applied only to analysis data, never to an audio node.
let reference=0,settling=0;
function newTrack(){reference=0;settling=350}
function measure(dt){
 an.getFloatTimeDomainData(pcm);
 const n=Math.min(pcm.length,Math.round(an.context.sampleRate*.012));
 let power=0,transient=0;
 for(let i=0;i<pcm.length;i++){
  power+=pcm[i]*pcm[i];
  if(i===pcm.length-n-1)transient=power;
 }
 const rms=Math.sqrt(power/pcm.length);
 if(rms<.0001){loudness=0;return 0}
 // Discard residual audio from the previous track in the first few FFT windows.
 reference=Math.max(rms,reference*exp(-dt/(settling>0?40:5000)));
 settling-=dt;
 const gain=Math.min(64,.25/reference);
 loudness=Math.tanh(3*gain*Math.sqrt((power-transient)/n));
 return gain;
}
let active=false;
function frame(t){
 if(!visible||reducedMotion?.matches)return;
 raf=requestAnimationFrame(frame);
 if(t-last<15)return;
 const idle=paused();
 if(mode==='6'&&!idle)advanceLights(Math.min(.05,(t-last)/1000));
 if(!an||(!active&&idle)){
  last=t;
  const draining=echoes.length>0;
  if(draining)recordEcho(t,0);
  if((mode==='6'&&!idle)||(mode==='8'&&draining))draw();
  return;
 }
 const release=exp(-(t-last)/32);
 const gain=idle?0:measure(Math.min(100,t-last));
 last=t;
 if(gain)an.getFloatFrequencyData(bins);
 const offset=20*Math.log10(gain||1)-an.minDecibels;
 const hz=an.context.sampleRate/an.fftSize;
 const index=n=>Math.min(bins.length-1,Math.round(36*pow(420,n/72)/hz));
 let peak=0;
 for(let i=0;i<72;i++){
  const from=index(i),to=Math.max(from+1,index(i+1));let v=0;
  if(gain)for(let j=from;j<to;j++)v=Math.max(v,bins[j]+offset);
  v=Math.min(1,v/(an.maxDecibels-an.minDecibels));
  // Instant attack, short exponential release independent of monitor refresh rate.
  levels[i]=Math.max(v**1.45,levels[i]*release);
  peak=Math.max(peak,levels[i]);
 }
 if(peak<.015){
  const draining=echoes.length>0;
  recordEcho(t,0);
  if(active)reset(false);
  else if((mode==='6'&&!idle)||(mode==='8'&&draining))draw();
  return;
 }
 active=true;
 const avg=(a,b)=>levels.subarray(a,b).reduce((sum,v)=>sum+v,0)/(b-a);
 bass=avg(0,15);mid=avg(16,46);high=avg(47,72);
 recordEcho(t,idle?0:loudness);

 draw();
}
function reset(clear=true){active=false;levels.fill(0);if(clear){echoes.length=0;newTrack()}loudness=bass=mid=high=0;draw()}

 let visible=false,raf;
 reducedMotion?.addEventListener("change",()=>{cancelAnimationFrame(raf);reset();raf=requestAnimationFrame(frame)});
 new ResizeObserver(resize).observe(canvas);
 new IntersectionObserver(([entry])=>{
  visible=entry.isIntersecting;
  cancelAnimationFrame(raf);
  if(visible)raf=requestAnimationFrame(frame);
  else reset();
 }).observe(canvas);
 return {
  select(key){mode=key;wave.hidden=key!=='7';draw()},
  reset,
  newTrack,
  connect(context){
   an=context.createAnalyser();
   an.fftSize=2048;an.smoothingTimeConstant=0;an.minDecibels=-77;an.maxDecibels=-12;
   pcm=new Float32Array(an.fftSize);bins=new Float32Array(an.frequencyBinCount);
   return an;
  }
 };
}
