// Runs only for local M4A files the browser can't play. No upload.
import decode from './vendor/decode-aac/decode-aac.js';

self.onmessage=async ({data:file})=>{
 try{
  const {channelData,sampleRate}=await decode(new Uint8Array(await file.arrayBuffer()));
  const channels=channelData.length,frames=channelData[0].length;
  if(!frames||!sampleRate)throw Error('Empty audio');
  const bytes=frames*channels*2,buffer=new ArrayBuffer(44+bytes);
  const view=new DataView(buffer);
  function text(offset,value){
   for(const ch of value)view.setUint8(offset++,ch.charCodeAt(0));
  }
  text(0,'RIFF');text(8,'WAVEfmt ');text(36,'data');
  for(const [i,x] of [[4,bytes+36],[16,16],[24,sampleRate],[28,sampleRate*channels*2],[40,bytes]])view.setUint32(i,x,true);
  for(const [i,x] of [[20,1],[22,channels],[32,2*channels],[34,16]])view.setUint16(i,x,true);
  let offset=44;
  for(let i=0;i<frames;i++)for(let ch=0;ch<channels;ch++){
   view.setInt16(offset,Math.max(-32768,Math.min(32767,channelData[ch][i]*32768)),true);
   offset+=2;
  }
  self.postMessage(buffer,[buffer]);
 }catch{self.postMessage(null)}
};
