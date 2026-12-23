// Same random stream per prediction and variant. Run via mix_eval.py.
const fs = require('node:fs');
const {listeningSignal,addMixSignal} = require('./static/listening.js');
const readline = require('node:readline');

function rng(seed) {
  return () => ((seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0) / 2**32);
}

function picker(source) {
  const clock = {now: () => clock.at * 1000};
  const {pickMixTrack, mixContext} = new Function('Date', source + '\nreturn {pickMixTrack,mixContext}')(clock);
  return (tracks, frame, seed, session) => {
    clock.at = frame.at;
    const random = rng(seed);
    const keys = a => (a || '').toLowerCase().split('/').map(s => s.trim().replace(/\s+/g,' '))
      .filter(s => s && s !== 'unknown artist');
    const score = session && frame.signals.length ? mixContext(tracks, [], frame.signals, frame.at, keys) : () => 0;
    const context = new Map(tracks.map(t => [t,score(t)]));
    const recent = frame.recent.slice(), ids = [];
    for (let i = 0; i < Math.min(10, tracks.length); i++) {
      const t = pickMixTrack(tracks, [], recent, frame.first && !i, random, t => context.get(t));
      if (!t) break;
      ids.push(t.id);
      recent.push(t.id);
    }
    return ids;
  };
}

function metrics() {
  return {start:{n:0,hits:0}, continuation:{n:0,hits:0}, tracks:new Set(), artists:new Set(), repeats:0};
}
function measure(m, frame, ids, artists) {
  const group = frame.first ? m.start : m.continuation;
  group.n++;
  if (ids.includes(frame.target)) group.hits++;
  if (frame.first) m.recent = [];
  const id = ids[0];
  if (m.recent.includes(id)) m.repeats++;
  m.recent = [...m.recent.slice(-29), id];
  m.tracks.add(id);
  if (artists.get(id)) m.artists.add(artists.get(id));
}

async function run() {
  const lines = readline.createInterface({input:process.stdin})[Symbol.asyncIterator]();
  const h = JSON.parse((await lines.next()).value);
  const source = fs.readFileSync(__dirname + '/static/mix.js', 'utf8');
  const current = picker(source), equal = source === h.baseline;
  const variants = {current, withoutTime:current, withoutSession:current};
  if (!equal) variants.baseline = picker(h.baseline);
  const artists = new Map(h.tracks.map(t => [t.id, t.artist]));
  const result = Object.fromEntries(Object.keys(variants).map(k => [k,metrics()]));
  const signals = [];
  let index = 0, excluded = 0;
  for await (const line of lines) {
    const frame = JSON.parse(line);
    for (const e of frame.updates) {
      const value = listeningSignal(e);
      if (value != null) addMixSignal(signals, e.track_id, value, e.ended_at);
    }
    frame.signals = signals;
    const tracks = h.tracks.filter(t => t.added_at != null && t.added_at <= frame.at)
      .map(t => {
        const s = frame.stats[t.id] || {};
        return {id:t.id, artist:t.artist, playCount:s.playCount, lastPlayedAt:s.lastPlayedAt,
          interest:s.interest, hourlyPlays:s.hourlyPlays, skippedUntil:s.skippedUntil};
      });
    if (!tracks.some(t => t.id === frame.target)) { excluded++; continue; }
    const seed = h.seed ^ Math.imul(++index, 2654435761);
    const ids = current(tracks, frame, seed, true);
    for (const [name,pick] of Object.entries(variants)) {
      const timed = name !== 'withoutTime', session = name !== 'withoutSession';
      const pool = timed ? tracks : tracks.map(t => ({...t,hourlyPlays:undefined}));
      const same = pick === current && timed && (session || !frame.signals.length);
      measure(result[name], frame, same ? ids : pick(pool, frame, seed, session), artists);
    }
  }
  for (const m of Object.values(result)) {
    delete m.recent;
    m.tracks = m.tracks.size;
    m.artists = m.artists.size;
  }
  if (equal) result.baseline = result.current;
  console.log(JSON.stringify({version:h.version, dataset:h.dataset, seed:h.seed, excluded,
    replayTop10:result, observed:h.reactions, repeatedPairs:h.repeatedPairs}, null, 2));
}
run().catch(e => {console.error(e); process.exitCode=1;});
