import {HubClient,type ClientOptions} from "./client.ts";

export class AgentHubChat extends HTMLElement {
  options?:ClientOptions & {agentId:string};
  private active?:AbortController;
  connectedCallback():void {
    if(this.shadowRoot) return;
    const root=this.attachShadow({mode:"open"});
    const log=document.createElement("div");log.setAttribute("role","log");log.setAttribute("aria-live","polite");
    const form=document.createElement("form");const input=document.createElement("textarea");
    input.setAttribute("aria-label","Message");input.required=true;
    const send=document.createElement("button");send.textContent="Send";
    const cancel=document.createElement("button");cancel.type="button";cancel.textContent="Cancel";cancel.disabled=true;
    form.append(input,send,cancel);root.append(log,form);
    let session:string|undefined,run:string|undefined;
    cancel.onclick=()=>{if(run && this.options) void new HubClient(this.options).cancelRun(run);this.active?.abort();};
    form.onsubmit=async(event)=>{
      event.preventDefault();if(!this.options || !input.value.trim()) return;
      const client=new HubClient(this.options);const text=input.value;input.value="";send.disabled=true;cancel.disabled=false;
      const user=document.createElement("p");user.textContent=text;const answer=document.createElement("p");log.append(user,answer);
      this.active=new AbortController();
      try {
        session ??= (await client.createSession(this.options.agentId)).id;
        run=(await client.createRun({session_id:session,input:{message:text}})).id;
        for await(const update of client.events(run,{signal:this.active.signal})) {
          if(update.type==="assistant.delta") answer.textContent+=(update.payload.text as string ?? "");
          if(update.type==="assistant.message") answer.textContent=String(update.payload.text ?? "");
          if(update.type==="run.waiting_approval") {
            for(const id of update.payload.ids as string[] ?? []) {
              const controls=document.createElement("div");controls.textContent="Approval requested. ";
              for(const decision of ["approve","reject"] as const) {
                const button=document.createElement("button");button.type="button";button.textContent=decision;
                button.onclick=async()=>{
                  button.disabled=true;
                  try {await client.decideApproval(id,decision);controls.remove();}
                  catch(error) {button.disabled=false;answer.textContent=String(error);}
                };controls.append(button);
              }
              log.append(controls);
            }
          }
          if(update.type==="run.failed") answer.textContent="The run failed. Please try again.";
        }
      } catch(error) {if(!this.active.signal.aborted) answer.textContent=error instanceof Error ? error.message : "Request failed";}
      finally {send.disabled=false;cancel.disabled=true;run=undefined;}
    };
  }
  disconnectedCallback():void {this.active?.abort();}
}
if(!customElements.get("agent-hub-chat")) customElements.define("agent-hub-chat",AgentHubChat);
