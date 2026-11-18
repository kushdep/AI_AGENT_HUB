export type HubEvent = {run_id:string;seq:number;type:string;payload:Record<string,unknown>};
export type ClientOptions = {baseUrl:string;getToken:()=>Promise<string>;fetch?:typeof fetch};
export type Run = {id:string;status:string;output?:{message:string}|null};
export type SSEMessage = {id:string;event:string;data:string};

export async function* parseSSE(body:ReadableStream<Uint8Array>):AsyncGenerator<SSEMessage> {
  const reader=body.getReader(); const decoder=new TextDecoder();
  let buffer="", id="", event="message", data:string[]=[], eventSize=0;
  try {
    while(true) {
      const chunk=await reader.read();
      buffer+=chunk.done ? decoder.decode() : decoder.decode(chunk.value,{stream:true});
      if(buffer.length>1048576) throw new Error("SSE event exceeds 1 MiB");
      let end:number;
      while((end=buffer.indexOf("\n"))>=0) {
        let line=buffer.slice(0,end);buffer=buffer.slice(end+1);
        if(line.endsWith("\r")) line=line.slice(0,-1);
        if(line==="") {
          if(data.length) yield {id,event,data:data.join("\n")};
          data=[];eventSize=0;event="message";continue;
        }
        if(line.startsWith(":")) continue;
        const colon=line.indexOf(":");
        const field=colon<0 ? line : line.slice(0,colon);
        let value=colon<0 ? "" : line.slice(colon+1);
        if(value.startsWith(" ")) value=value.slice(1);
        if(field==="data") {
          eventSize+=value.length+1;
          if(eventSize>1048576) throw new Error("SSE event exceeds 1 MiB");
          data.push(value);
        }
        if(field==="event") event=value;
        if(field==="id" && !value.includes("\0")) id=value;
      }
      if(chunk.done) break;
    }
  } finally { await reader.cancel().catch(()=>{});reader.releaseLock(); }
}

function delay(ms:number,signal?:AbortSignal):Promise<void> {
  return new Promise((resolve,reject)=>{
    if(signal?.aborted) {reject(signal.reason);return;}
    const abort=()=>{clearTimeout(timer);reject(signal?.reason);};
    const timer=setTimeout(()=>{signal?.removeEventListener("abort",abort);resolve();},ms);
    signal?.addEventListener("abort",abort,{once:true});
  });
}

export class HubClient {
  private readonly base:string;
  private readonly getToken:()=>Promise<string>;
  private readonly transport:typeof fetch;
  constructor(options:ClientOptions) {
    this.base=options.baseUrl.replace(/\/$/,"");this.getToken=options.getToken;
    this.transport=options.fetch ?? fetch;
  }
  private async request(path:string,method="GET",body?:unknown,key?:string,signal?:AbortSignal):Promise<Response> {
    const headers:Record<string,string>={Authorization:`Bearer ${await this.getToken()}`};
    if(body!==undefined) headers["Content-Type"]="application/json";
    if(key) headers["Idempotency-Key"]=key;
    const response=await this.transport(this.base+path,{method,headers,signal,body:body===undefined ? undefined : JSON.stringify(body)});
    if(!response.ok) throw new Error(`Hub request failed (${response.status}): ${(await response.text()).slice(0,1000)}`);
    return response;
  }
  async createSession(agentId:string):Promise<{id:string}> {
    return (await this.request("/v1/sessions","POST",{agent_id:agentId},crypto.randomUUID())).json();
  }
  async createRun(input:{agent_id?:string;session_id?:string;input:{message:string}},key=crypto.randomUUID()):Promise<Run> {
    return (await this.request("/v1/runs","POST",input,key)).json();
  }
  async getRun(id:string):Promise<Run> {return (await this.request(`/v1/runs/${encodeURIComponent(id)}`)).json();}
  async cancelRun(id:string):Promise<Run> {return (await this.request(`/v1/runs/${encodeURIComponent(id)}/cancel`,"POST",{reason:"User cancelled"})).json();}
  async decideApproval(id:string,decision:"approve"|"reject",note=""):Promise<unknown> {
    return (await this.request(`/v1/approvals/${encodeURIComponent(id)}/decision`,"POST",{decision,note},crypto.randomUUID())).json();
  }
  async *events(runId:string,options:{after?:number;signal?:AbortSignal;maxRetries?:number}={}):AsyncGenerator<HubEvent> {
    let last=options.after ?? 0;let retries=0;
    while(!options.signal?.aborted) {
      try {
        const response=await this.transport(`${this.base}/v1/runs/${encodeURIComponent(runId)}/events`,{
          headers:{Authorization:`Bearer ${await this.getToken()}`,Accept:"text/event-stream","Last-Event-ID":String(last)},signal:options.signal});
        if(!response.ok || !response.body) {
          if(response.status>=400 && response.status<500 && ![401,408,429].includes(response.status)) throw new FatalStreamError(`Stream rejected (${response.status})`);
          throw new Error(`Stream unavailable (${response.status})`);
        }
        for await(const message of parseSSE(response.body)) {
          if(!message.data) continue;
          const event=JSON.parse(message.data) as HubEvent;
          if(event.run_id!==runId || !Number.isSafeInteger(event.seq) || event.seq<=last) continue;
          last=event.seq;retries=0;yield event;
          if(["run.completed","run.failed","run.cancelled"].includes(event.type)) return;
        }
        throw new Error("Stream ended before the run finished");
      } catch(error) {
        if(options.signal?.aborted) throw options.signal.reason;
        if(error instanceof FatalStreamError || retries++>=(options.maxRetries ?? 8)) throw error;
        await delay(Math.min(100*2**retries,5000),options.signal);
      }
    }
  }
}
class FatalStreamError extends Error {}
