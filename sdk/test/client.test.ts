import {test} from "node:test";
import assert from "node:assert/strict";
import {HubClient,parseSSE} from "../src/client.ts";

function body(text:string):ReadableStream<Uint8Array> {
  const bytes=new TextEncoder().encode(text);
  return new ReadableStream({start(c){for(const byte of bytes)c.enqueue(new Uint8Array([byte]));c.close();}});
}
test("SSE parses fragmented Unicode, comments and multiline data",async()=>{
 const values=[];
 for await(const event of parseSSE(body(": ping\r\nid: 1\r\nevent: test\r\ndata: こんにちは\r\ndata: second\r\n\r\n"))) values.push(event);
 assert.deepEqual(values,[{id:"1",event:"test",data:"こんにちは\nsecond"}]);
});
test("reconnect resumes after the last event and suppresses duplicates",async()=>{
 const calls:RequestInit[]=[];
 const event=(seq:number,type:string)=>`id: ${seq}\ndata: ${JSON.stringify({run_id:"run_a",seq,type,payload:{}})}\n\n`;
 const fake=async(_url:unknown,options:RequestInit)=>{calls.push(options);return new Response(body(calls.length===1 ? event(1,"run.started") : event(1,"run.started")+event(2,"run.completed")),{headers:{"Content-Type":"text/event-stream"}});};
 const client=new HubClient({baseUrl:"https://gateway.example",getToken:async()=>"short-lived",fetch:fake as typeof fetch});
 const ids=[];for await(const e of client.events("run_a")) ids.push(e.seq);
 assert.deepEqual(ids,[1,2]);assert.equal((calls[1].headers as Record<string,string>)["Last-Event-ID"],"1");
});
