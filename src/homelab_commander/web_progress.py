"""Transient, operator-visible progress of existing browser requests.

No operation is initiated here. The original handler remains responsible for
authentication, validation and dispatch. Snapshots contain no request arguments,
target names, diagnostic evidence or secrets.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition
from time import monotonic
from uuid import UUID
import json

_callback = ContextVar("web_operation_progress", default=None)


@contextmanager
def observe(callback):
    token = _callback.set(callback)
    try:
        yield
    finally:
        _callback.reset(token)


def current_callback():
    return _callback.get()


def active():
    return current_callback() is not None


def emit(**event):
    callback = _callback.get()
    if callback is not None:
        callback(event)


def step(name, status="running"):
    emit(step=name, status=status)


def counts(sources):
    """Only confirmed unique provider-native IDs, no raw row IDs in events."""
    seen = {}
    incomplete = False
    for source in sources:
        incomplete |= source.get("status") != "complete"
        for row in source.get("items", ()):
            kind, key = row.get("kind"), row.get("id")
            if isinstance(kind, str) and isinstance(key, str):
                seen.setdefault(kind, set()).add(key)
    return {k: len(v) for k, v in sorted(seen.items())}, incomplete


def inventory_summary(sources, translate, *, confirmed=None):
    from html import escape
    if confirmed is None:
        totals,incomplete=counts(sources)
    else:
        totals,incomplete=confirmed
    t=translate
    labels={"vm":t("VMs","VMs"),"container":t("Containers","Container"),
            "node":t("Nodes","Knoten"),"host":t("Hosts","Hosts"),"service":t("Services","Dienste")}
    rows="".join(f"<li>{escape(labels.get(k,k))}: {v}</li>" for k,v in totals.items())
    if incomplete:
        rows+=f"<li>{t('Some sources incomplete or unavailable.','Einige Quellen unvollständig oder nicht erreichbar.')}</li>"
    title=t("Last completed scan","Letzter abgeschlossener Scan") if confirmed is not None else t("Current inventory","Aktuelles Inventar")
    return f'<div class="live-operation-summary"><p>{title}</p><ul class="live-operation-results">{rows}</ul></div>'


def inventory(sources, *, retained_prefix=False):
    totals, incomplete = counts(sources)
    # A transport-internal hint only: no source or resource identities leave Core.
    emit(counts=totals, incomplete=incomplete, **({"retained_prefix": True} if retained_prefix else {}))


def valid_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


class Jobs:
    def __init__(self):
        self._changed = Condition()
        self._rows = {}
        self._last_scan = None

    def remember_inventory(self, sources):
        with self._changed:
            self._last_scan=counts(sources)

    def last_inventory(self):
        with self._changed:
            if self._last_scan is None:return None
            totals,incomplete=self._last_scan
            return dict(totals),incomplete

    def begin(self, key, kind):
        if not valid_id(key):
            return False
        with self._changed:
            expired = [k for k, row in self._rows.items()
                       if row["state"] != "running" and monotonic() - row["time"] > 600]
            for k in expired:
                del self._rows[k]
            if key in self._rows:
                return False
            self._rows[key] = dict(kind=kind, state="running", revision=1,
                                   time=monotonic(), steps={}, counts={}, incomplete=False)
            self._changed.notify_all()
            return True

    def progress(self, key, event):
        with self._changed:
            row = self._rows.get(key)
            if row is None or row["state"] != "running":
                return
            name, status = event.get("step"), event.get("status")
            if isinstance(name, str) and len(name) <= 64 and status in {
                "running", "works", "failing", "unknown", "not_available",
                "permission", "completed"
            }:
                row["steps"][name] = status
            if isinstance(event.get("counts"), dict):
                row["counts"] = {k:v for k,v in event["counts"].items()
                                 if isinstance(k,str) and len(k)<=64 and type(v) is int and v>=0}
                row["incomplete"] = event.get("incomplete") is True
            if event.get("phase") in {"download", "install", "verify", "waiting"}:
                row["phase"] = event["phase"]
                have, total = event.get("bytes"), event.get("total")
                row["bytes"] = have if type(have) is int and have>=0 else None
                row["total"] = total if type(total) is int and total>0 and type(have) is int and 0<=have<=total else None
            row["revision"] += 1
            self._changed.notify_all()

    def finish(self, key, status, location=None, body=None):
        with self._changed:
            row = self._rows.get(key)
            if row is None or row["state"] != "running":
                return
            row.update(state="completed" if 200<=status<400 else "failed",
                       status=status, location=location, body=body, time=monotonic())
            row["revision"] += 1
            self._changed.notify_all()

    def snapshot(self, key, after=0, wait=0):
        with self._changed:
            self._changed.wait_for(lambda: key not in self._rows or
                                   self._rows[key]["revision"]>after, timeout=wait)
            row = self._rows.get(key)
            return None if row is None else json.loads(json.dumps(
                {k:v for k,v in row.items() if k not in {"body","time"}}))

    def result(self, key):
        with self._changed:
            row = self._rows.get(key)
            if row and row["state"]!="running":
                return row.get("status"),row.get("location"),row.get("body")
            return None


def wait_receipt(read, states, *, timeout=900, interval=1):
    """Read the exact existing receipt; never submit or repeat the job."""
    from time import sleep
    end = monotonic()+timeout
    while True:
        try:
            result = read()
        except (OSError,ValueError):
            return None
        if not isinstance(result,dict):
            return None
        status = result.get("status")
        if status not in states:
            return result
        observed = result.get("progress")
        if isinstance(observed,dict):
            emit(**observed)
        elif status == "awaiting_reconnect":
            emit(phase="verify")
        else:
            emit(phase="waiting")
        if monotonic()>=end:
            return result
        sleep(interval)


SCRIPT = r"""(() => {
  const de=document.documentElement.lang==="de";
  const t=(en,ger)=>de?ger:en;
  const routes=new Set(["/operator/releases/refresh","/operator/tune/thelyn/refresh","/operator/tune/thelyn/update","/operator/triage/start","/operator/tune/docker/apply","/operator/tune/docker/check","/operator/tune/job","/operator/tune/check","/operator/host-agents/update","/operator/host-agents"]);
  if(document.querySelector("[data-core-update-pending]")) setTimeout(()=>location.reload(),3500);
  const storage="thelyn-live-operation";
  const main=()=>document.querySelector("#main");
  const active=new Map();
  const stored=()=>{try{return JSON.parse(sessionStorage.getItem(storage))||[];}catch(_){return [];}};
  const forget=job=>sessionStorage.setItem(storage,JSON.stringify(stored().filter(x=>x.job!==job)));
  function classify(form,button) {
    const path=new URL(form.action,location.href).pathname;
    if(path==="/inventory" && button?.name==="refresh") return "scan";
    if(routes.has(path)) return path==="/operator/triage/start"?"diagnosis":"update";
    return null;
  }
  function decorate(form,button,kind) {
    const badge=document.createElement("span");
    badge.className="live-operation-status";
    badge.setAttribute("role","status");
    badge.innerHTML='<span class="live-operation-spinner" aria-hidden="true"></span>';
    const label=document.createElement("span");
    label.textContent=t("Running…","Läuft…"); badge.append(label);
    button.disabled=true;
    if(kind==="update") button.hidden=true;
    button.after(badge);
    const list=document.createElement("ul");
    list.className="live-operation-results";
    list.setAttribute("aria-live","polite");
    form.after(list);
    const previous=kind==="scan"?document.querySelector(".live-operation-summary"):null;
    if(previous)previous.hidden=true;
    return {badge,label,list,button,kind,previous};
  }
  const categories={vm:t("VMs","VMs"),container:t("Containers","Container"),node:t("Nodes","Knoten"),host:t("Hosts","Hosts"),service:t("Services","Dienste"),"host-agent":t("Host Agents","Host-Agenten"),"installation-host":t("Installation hosts","Installationssysteme")};
  const checks={reachability:t("Reachability","Erreichbarkeit"),api:t("API","API"),guest:t("Guest transport","Gasttransport"),engine:t("Engine","Docker-Engine"),service:t("Service","Dienst"),health:t("Health","Zustand"),logs:t("Logs","Protokolle"),endpoint:t("Endpoint","Endpunkt"),client_resolver:t("Client resolver","Client-Resolver"),upstream_resolver:t("Upstream resolver","Upstream-Resolver"),forwarding_path:t("Forwarding path","Weiterleitungsweg")};
  const statuses={running:t("Running","Läuft"),works:t("Passed","Bestanden"),completed:t("Completed","Abgeschlossen"),failing:t("Failed","Fehler"),unknown:t("Unconfirmed","Unbestätigt"),not_available:t("Not available","Nicht verfügbar"),permission:t("Not checked","Nicht geprüft")};
  function render(row,view) {
    const {list,label}=view;
    list.replaceChildren();
    for(const [key,value] of Object.entries(row.steps||{})) {
      const item=document.createElement("li"); item.textContent=(checks[key]||key)+": "+(statuses[value]||value);
      if(value==="running"){const spin=document.createElement("span");spin.className="live-operation-spinner";item.prepend(spin);}
      list.append(item);
    }
    for(const [key,value] of Object.entries(row.counts||{})) {
      const item=document.createElement("li"); item.textContent=(categories[key]||key)+": "+value; list.append(item);
    }
    if(row.incomplete) {const item=document.createElement("li");item.textContent=t("Some sources incomplete or unavailable.","Einige Quellen unvollständig oder nicht erreichbar.");list.append(item);}
    if(view.kind==="update" && row.phase) {
      label.textContent=({download:t("Downloading reported layers","Download gemeldeter Layer"),install:t("Installing","Installation"),verify:t("Verifying","Prüfung"),waiting:t("Waiting","Wartet")})[row.phase]||t("Running","Läuft");
      view.badge.querySelector("progress")?.remove();
      if(row.phase==="download") {
        const bar=document.createElement("progress");
        if(Number.isInteger(row.total)&&row.total>0) {bar.max=row.total;bar.value=row.bytes;}
        bar.setAttribute("aria-label",label.textContent);view.badge.append(bar);
      }
    }
  }
  function reset(view,message) {
    view.badge.querySelector(".live-operation-spinner")?.remove();
    view.button.hidden=false;view.button.disabled=false;view.label.textContent=message;
    if(view.previous)view.previous.hidden=false;
    forget(view.job); active.delete(view.button);
  }
  async function complete(job,row,view) {
    try {
      const rsp=await fetch("/operator/operations/result?job="+encodeURIComponent(job),{credentials:"same-origin",cache:"no-store"});
      if(!rsp.ok) throw Error();
      const page=new DOMParser().parseFromString(await rsp.text(),"text/html");
      const replacement=page.querySelector("#main");
      if(!replacement||!main()) throw Error();
      if(active.size>1){reset(view,t("Result recorded. Open status.","Ergebnis gespeichert. Status öffnen.")); const link=document.createElement("a");link.href=rsp.redirected?rsp.url:location.href;link.textContent=t("View result","Ergebnis anzeigen");view.badge.append(" ",link);return;}
      main().replaceChildren(...replacement.childNodes);

      if(rsp.redirected)history.replaceState(null,"",rsp.url);
      forget(job);active.delete(view.button);
    } catch(_) { reset(view,t("Result unavailable; check the recorded result.","Ergebnis nicht verfügbar; gespeichertes Ergebnis prüfen.")); }
  }
  function listen(job,view) {
    const source=new EventSource("/operator/operations/events?job="+encodeURIComponent(job));
    let missing=0;
    view.job=job;
    source.onmessage=event=>{
      const row=JSON.parse(event.data);
      if(row.state==="missing"){if(++missing>=4){source.close();reset(view,t("Status unavailable; check the recorded result.","Status nicht verfügbar; gespeichertes Ergebnis prüfen."));}return;}
      missing=0;
      render(row,view);
      if(row.state!=="running"){
        source.close();
        if(row.state==="completed")complete(job,row,view);
        else reset(view,t("Operation failed or unconfirmed.","Auftrag fehlgeschlagen oder unbestätigt."));
      }
    };
    source.onerror=()=>{view.label.textContent=t("Reconnecting…","Verbindung wird wiederhergestellt…");};
    active.set(view.button,{job,source,view});
  }
  document.addEventListener("submit",event=>{
    const form=event.target,button=event.submitter;
    if(!(form instanceof HTMLFormElement)||!button)return;
    const kind=classify(form,button);if(!kind)return;
    if(active.has(button)){event.preventDefault();return;}
    const data=new URLSearchParams(new FormData(form,button));
    const job=crypto.randomUUID?crypto.randomUUID():[...crypto.getRandomValues(new Uint8Array(16))].map((v,i)=>(i===4||i===6||i===8||i===10?"-":"")+v.toString(16).padStart(2,"0")).join("");
    event.preventDefault();
    const view=decorate(form,button,kind);
    const url=new URL(form.action,location.href);
    const method=form.method.toUpperCase();
    if(method==="GET")url.search=data.toString();
    sessionStorage.setItem(storage,JSON.stringify([...stored(),{job,path:location.pathname,action:url.pathname,kind,index:[...document.forms].indexOf(form)}]));
    listen(job,view);
    fetch(url,{method,headers:{"X-Thelyn-Operation":job},body:method==="POST"?data:undefined,credentials:"same-origin",cache:"no-store"})
      .catch(()=>{view.label.textContent=t("Connection interrupted; checking status.","Verbindung unterbrochen; Status wird geprüft.");});
  });
  try {
    for(const saved of stored()){
      if(saved.path!==location.pathname)continue;
      const form=document.forms[saved.index];
      if(!form||new URL(form.action,location.href).pathname!==saved.action)continue;
      const button=form?.querySelector(saved.kind==="scan"?'button[name="refresh"]':'button[type="submit"],button:not([type])');
      if(form&&button)listen(saved.job,decorate(form,button,saved.kind));
    }
  } catch(_) {}
})();"""
STYLE = """.live-operation-status{display:inline-flex;align-items:center;gap:.45rem;margin-inline-start:.5rem}.live-operation-spinner{display:inline-block;width:.9em;height:.9em;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:thelyn-operation-spin .8s linear infinite;margin-inline-end:.3em;vertical-align:middle}.live-operation-results{list-style:none;padding-inline-start:0;margin:.5rem 0}.live-operation-results:empty{display:none}.live-operation-status progress{width:7rem}@keyframes thelyn-operation-spin{to{transform:rotate(360deg)}}@media(prefers-reduced-motion:reduce){.live-operation-spinner{animation:none}}"""
