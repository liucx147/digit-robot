from pathlib import Path
import shutil
import subprocess
import pytest

@pytest.mark.skipif(shutil.which('node') is None, reason='Node required for browser adapter contract')
def test_queued_heartbeats_keep_client_alive_before_start():
    source=Path(__file__).resolve().parents[1]/'web/voice-client.js'
    script=r'''
import fs from 'node:fs/promises';
import assert from 'node:assert/strict';
const raw=await fs.readFile(process.argv[1],'utf8');
const {createVoiceClient}=await import('data:text/javascript;base64,'+Buffer.from(raw).toString('base64'));
const timer=globalThis.setTimeout;
globalThis.setTimeout=(fn,ms,...args)=>timer(fn,ms===15000?30:ms,...args);
const identity={session_id:'session',session_epoch:0};
globalThis.fetch=async(url)=>{
 const path=new URL(url).pathname;
 if(path==='/v1/sessions')return Response.json({...identity,sentence_streaming:true});
 if(path.endsWith('/audio'))return new Response(new Blob(['RIFF']));
 const stream=new ReadableStream({async start(controller){
  const emit=value=>controller.enqueue(new TextEncoder().encode(JSON.stringify({...identity,...value})+'\n'));
  for(let i=0;i<8;i++){emit({type:'queued',utterance_id:null,position:1});await new Promise(resolve=>timer(resolve,10));}
  const common={utterance_id:'turn'};
  emit({...common,type:'start'});
  emit({...common,type:'meta',user_emotion:'neutral',expression_intent:{style:'calm',intensity:.5}});
  emit({...common,type:'sentence',segment_index:0,text:'你好。'});
  emit({...common,type:'audio_ready',segment_index:0,text:'你好。',audio:{url:'/v2/sessions/session/turns/turn/segments/0/audio',mime_type:'audio/wav',duration_ms:100,sample_rate_hz:16000,channels:1}});
  emit({...common,type:'done',reply:'你好。',status:'ok'});controller.close();
 }});
 return new Response(stream);
};
const client=createVoiceClient('http://127.0.0.1:18000');await client.open();
const events=[];
assert.equal(await client.streamText('你好',event=>events.push(event.type)),true);
assert.equal(events.filter(type=>type==='queued').length,8);
assert.equal(events.at(-1),'done');
'''
    result=subprocess.run(['node','--input-type=module','-e',script,str(source)],capture_output=True,text=True,encoding='utf-8',timeout=5)
    assert result.returncode==0,result.stdout+result.stderr
