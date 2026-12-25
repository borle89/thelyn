// Run actual production script against a minimal browser API harness.
// Real authenticated HTTP/SSE behavior is separately tested in Python.
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const code=fs.readFileSync(process.argv[2],"utf8");
let sources=[], requests=[], listeners={}, storage=new Map();
class E {
  constructor(tag){this.tagName=tag;this.children=[];this.hidden=false;this.disabled=false;this._text="";}
  get childNodes(){return this.children;}
  set textContent(v){this._text=v;this.children=[];} get textContent(){return this._text+this.children.map(x=>typeof x==="string"?x:x.textContent).join("");}
  set innerHTML(v){this.children=[];if(v.includes("live-operation-spinner")){let s=new E("span");s.className="live-operation-spinner";this.append(s);}}
  append(...c){this.children.push(...c);for(let x of c)if(typeof x!=="string")x.parent=this;}
  prepend(x){this.children.unshift(x);x.parent=this;}
  after(x){(this.following??=[]).push(x);}
  replaceChildren(...c){this.children=[];this.append(...c);}
  remove(){if(this.parent)this.parent.children=this.parent.children.filter(x=>x!==this);}
  setAttribute(){}
  querySelector(q){return this.children.find(x=>typeof x!=="string" && (q==="progress"?x.tagName==="progress":q==="."+x.className))||null;}
}
class Form extends E {
 constructor(path,method,name){super("form");this.action="https://fixture"+path;this.method=method;this.button=new E("button");this.button.name=name;this.button.value="1";}
 querySelector(){return this.button;}
}
class Source {constructor(url){this.url=url;sources.push(this);} close(){this.closed=true;} send(row){this.onmessage({data:JSON.stringify(row)});}}
let path="/inventory", form=new Form(path,"get","refresh"), main=new E("main");
let context={URL,URLSearchParams,crypto:require("node:crypto").webcrypto,HTMLFormElement:Form,
 FormData:class{constructor(f,b){return [[b.name,b.value]];}},
 document:{documentElement:{lang:"en"},get forms(){return [form]},createElement:t=>new E(t),
   querySelector:q=>q==="#main"?main:null,addEventListener:(name,fn)=>listeners[name]=fn},
 location:{href:"https://fixture/inventory",pathname:path,reload(){throw Error("unexpected reload")}},
 sessionStorage:{getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
 EventSource:Source,fetch:(url,opts)=>{requests.push([String(url),opts]);return Promise.resolve({ok:false});},history:{replaceState(){}}};
vm.createContext(context);vm.runInContext(code,context);
let prevented=false;
listeners.submit({target:form,submitter:form.button,preventDefault(){prevented=true;}});
assert(prevented);assert(form.button.disabled);assert.equal(requests.length,1);
assert(requests[0][0].includes("refresh=1"));assert.equal(sources[0].url.split("job=")[1],requests[0][1].headers["X-Thelyn-Operation"]);
let list=form.following[0], badge=form.button.following[0];
assert(badge.querySelector(".live-operation-spinner"));
sources[0].send({state:"running",steps:{},counts:{vm:2},incomplete:false});
assert.equal(list.children.length,1);assert.equal(list.children[0].textContent,"VMs: 2");
sources[0].send({state:"running",steps:{},counts:{vm:3,container:4},incomplete:false});
assert.equal(list.children.length,2);assert(list.textContent.includes("VMs: 3"));assert(list.textContent.includes("Containers: 4"));
const original=sources[0].url;
// Simulate reopening the page with persisted job ID, without sending the scan again.
form=new Form(path,"get","refresh");
vm.runInContext(code,context);
assert.equal(sources.at(-1).url,original);assert(form.button.disabled);assert.equal(requests.length,1);
sources.at(-1).send({state:"failed",steps:{},counts:{vm:3},incomplete:true});
assert(!form.button.disabled);assert(!form.button.following[0].querySelector(".live-operation-spinner"));assert(sources.at(-1).closed);
console.log("production JS: scan spinner, disabled action, aggregated live rows, reconnect without replay, terminal reset verified");

async function further() {
  path="/operator/triage/start";
  form=new Form(path,"post","start");
  context.location.pathname=path;
  vm.runInContext(code,context);
  listeners.submit({target:form,submitter:form.button,preventDefault(){}});
  let diag=sources.at(-1),list=form.following[0];
  diag.send({state:"running",steps:{reachability:"running"},counts:{}});
  assert.equal(list.children.length,1);assert(list.children[0].querySelector(".live-operation-spinner"));
  diag.send({state:"running",steps:{reachability:"works",api:"running"},counts:{}});
  assert(!list.children[0].querySelector(".live-operation-spinner"));
  assert(list.children[1].querySelector(".live-operation-spinner"));
  const result=new E("main"),label=new E("p");label.textContent="Confirmed result";result.append(label);
  context.DOMParser=class{parseFromString(){return {querySelector:()=>result};}};
  context.fetch=(url,options)=>{
    requests.push([String(url),options]);
    return Promise.resolve({ok:true,redirected:false,text:async()=>"<main>fixture</main>"});
  };
  diag.send({state:"completed",steps:{reachability:"works",api:"works"},counts:{}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(main.textContent,"Confirmed result");
  assert(diag.closed);
  path="/operator/tune/docker";
  context.location.pathname=path;
  form=new Form(path+"/apply","post","apply");
  vm.runInContext(code,context);
  listeners.submit({target:form,submitter:form.button,preventDefault(){}});
  const update=sources.at(-1),badge=form.button.following[0];
  assert(form.button.hidden&&form.button.disabled);
  update.send({state:"running",phase:"download",bytes:10,total:20});
  const bar=badge.querySelector("progress");
  assert.equal(bar.value,10);assert.equal(bar.max,20);
  update.send({state:"running",phase:"install"});
  assert(!badge.querySelector("progress"));
  assert(badge.textContent.includes("Installing"));
  update.send({state:"running",phase:"verify"});
  assert(badge.textContent.includes("Verifying"));
  update.send({state:"failed",steps:{},counts:{}});
  assert(!form.button.hidden&&!form.button.disabled);
  console.log("production JS: actual step spinner, no-reload result replacement, update byte bar and install/verify transitions verified");
}
further().catch(error=>{console.error(error);process.exitCode=1;});
