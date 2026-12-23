const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {pick, mixContext, timeAffinity} = require('node:vm').runInNewContext(
  fs.readFileSync(__dirname+'/static/mix.js','utf8')+'\n({pick:pickMixTrack,mixContext,timeAffinity})'
);
const tracks = [{id:1,artist:'A'}, {id:2,artist:'A',liked:true}, {id:3,artist:'B'}, {id:4,artist:'C'}];

test('a short library can loop and never picks unavailable songs', ()=>{
  const bad = [{id:5,broken:true},{id:6,failed:true}];
  assert.equal(pick(bad,[],[]),null);
  assert.equal(pick([...bad,tracks[0]],[],[1]).id,1);
  assert.equal(pick(tracks,[],[1,2,3]).id,4);
});
test('start with a favourite, respect early skips and avoid adjacent artists', ()=>{
  assert.equal(pick(tracks,[],[],true).id,2);
  assert.equal(pick(tracks,[],[1],true,()=>0).id,3);
  assert.equal(pick(tracks.map(t=>t.id===2?{...t,skippedUntil:Infinity}:t),[],[],true,()=>0).id,1);
});
test('use common playlists and allow rediscovery', ()=>{
  assert.equal(pick(tracks,[{trackIds:[1,3]}],[1],false,()=>.8).id,3);
  assert.equal(pick([...tracks,{id:5,playCount:2,lastPlayedAt:1}],[],[],false,()=>.5).id,5);
});

test('time of day wraps at midnight and remains a weak signal', ()=>{
  assert.equal(timeAffinity({},4),1);
  assert.equal(timeAffinity({23:8},12),1);
  assert(timeAffinity({23:8},1)>timeAffinity({23:1},1));
  assert(timeAffinity({23:100},0)<1.31);
});

test('session reacts to artists and shared playlists, then expires', ()=>{
  const score=(value,now)=>mixContext(tracks,[{trackIds:[1,3]}],[{id:1,value,at:0}],now,a=>[a]);
  assert(score(1,0)(tracks[1])>score(1,900)(tracks[1]));
  assert(score(-.85,0)(tracks[2])<0);
  assert.equal(score(-.85,0)(tracks[3]),0);
  assert.equal(score(1,1801)(tracks[1]),0);
});

test('repeated skips can temporarily outweigh an old favourite', ()=>{
  const signals=[1,2].map(id=>({id,value:-.85,at:0}));
  const context=mixContext(tracks,[],signals,0,a=>[a]);
  assert.equal(pick(tracks,[],[],true,()=>0,context).id,3);
  assert.equal(pick(tracks,[],[],true,()=>0).id,2);
});
