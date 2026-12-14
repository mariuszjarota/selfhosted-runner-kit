/* Copyright (C) 2026 Mariusz Jarota; SPDX-License-Identifier: GPL-2.0 */
const $ = (id) => document.getElementById(id);
async function api(url, options = {}) {
  const response = await fetch(url, {credentials: "same-origin", ...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || data.detail || response.statusText);
  return data;
}
const body = (form) => new URLSearchParams(new FormData(form));
function showDashboard(show) {$("login").hidden=!show;$("dashboard").hidden=!show;$("logout").hidden=!show;}
async function load() {
  const data=await api("/api/status");
  $("runner-count").textContent=data.runners.length;
  $("docker-status").textContent="Connected";
  $("memory").textContent=data.host.memory_total?Math.round(data.host.memory_total/1048576)+" MiB":"—";
  $("twofa-state").textContent="TOTP: "+(data.totp_enabled?"enabled":"disabled");
  $("runners").replaceChildren();
  if(!data.runners.length)$("runners").textContent="No runners yet.";
  data.runners.forEach((runner)=>{
    const row=document.createElement("article");row.className="runner";
    const details=document.createElement("div");const title=document.createElement("strong");title.textContent=runner.name;
    const meta=document.createElement("small");meta.textContent=runner.target_url+" · "+runner.status+" · expires "+(runner.expires_at||"never");
    details.append(title,document.createElement("br"),meta);
    const actions=document.createElement("div");actions.className="actions";
    [["Logs",async()=>{const result=await api("/api/runners/"+runner.id+"/logs");alert(result.logs.slice(-12000));}],
     ["Extend 24h",async()=>{await api("/api/runners/"+runner.id+"/extend",{method:"POST",body:new URLSearchParams({hours:"24"})});await load();}],
     ["Remove",async()=>{if(confirm("Unregister runner from GitHub and remove its container?")){await api("/api/runners/"+runner.id,{method:"DELETE"});await load();}}]]
    .forEach(([label,action])=>{const button=document.createElement("button");button.textContent=label;button.className="secondary";button.onclick=()=>action().catch(showError);actions.append(button);});
    row.append(details,actions);$("runners").append(row);
  });
  const updates=await loadUpdates().catch((error)=>{$("update-error").textContent=error.message;return null;});
  if(updates&&((updates.in_progress&&updates.in_progress.running)||updates.pending_request)){waitingForRestart=true;pollUpdates();}
}
function showError(error){alert(error.message||String(error));}
const UPDATE_MESSAGES={unchecked:"Updates have not been checked yet.",up_to_date:"You are running the latest stable release.",
 update_available:"A new stable release is available.",no_releases:"No installable stable release has been published yet.",
 check_failed:"The last update check failed."};
let settingsDirty=false,pollTimer=null,pollCount=0,waitingForRestart=false;
const when=(value)=>value?new Date(value).toLocaleString():"never";
function renderUpdates(data){
  const installed=data.installed.version+(data.installed.development?" (development build)":"");
  const latest=data.latest?data.latest.version+" · published "+when(data.latest.published_at):"none";
  $("update-versions").textContent="Installed: "+installed+" · Latest stable: "+latest+" · Last check: "+when(data.checked_at);
  const running=data.in_progress&&data.in_progress.running,pending=data.pending_request;
  let message=UPDATE_MESSAGES[data.state]||"";
  if(data.state==="check_failed"&&data.error)message+=" "+data.error;
  if(data.installed.development&&data.state==="update_available")message+=" This is an unreleased development build; updating replaces it with the release.";
  if(running)message="Update to "+(data.in_progress.target||"?")+" is running ("+(data.in_progress.phase||"starting")+"). The panel will restart; this page reconnects automatically.";
  else if(data.in_progress&&data.in_progress.stale)message+=" A previous update looks interrupted; check the update history and the host logs.";
  else if(pending)message="Update request for "+pending.version+" is waiting for the host updater"+(pending.stale?" (it has been waiting for a long time: is selfhosted-runner-kit-update.path active?).":".");
  else if(data.state==="update_available"&&data.blocked_reason)message+=" "+data.blocked_reason;
  $("update-message").textContent=message;
  const release=data.latest&&data.state==="update_available";
  $("update-release").hidden=!release;$("update-notes").textContent=release?data.latest.notes:"";
  const link=$("update-link");link.hidden=!(release&&data.latest.url);if(!link.hidden)link.href=data.latest.url;
  const apply=$("apply-update");apply.hidden=!release;apply.disabled=Boolean(data.blocked_reason);apply.title=data.blocked_reason||"";
  apply.dataset.version=release?data.latest.version:"";
  $("cancel-update").hidden=!pending;
  if(!settingsDirty){const form=$("update-settings");form.elements.policy.value=data.policy;form.elements.interval_hours.value=data.interval_hours;}
  $("update-history").replaceChildren();
  if(!data.history.length)$("update-history").textContent="No updates have been attempted.";
  data.history.forEach((entry)=>{const line=document.createElement("small");line.style.display="block";
    line.textContent=when(entry.finished_at||entry.started_at)+" · "+entry.from_version+" → "+entry.to_version+" · "+entry.outcome+(entry.reason?" ("+entry.reason+")":"");
    $("update-history").append(line);});
}
async function loadUpdates(){$("update-error").textContent="";const data=await api("/api/updates");renderUpdates(data);return data;}
function pollUpdates(){clearTimeout(pollTimer);
  pollTimer=setTimeout(async()=>{pollCount+=1;
    try{const data=await loadUpdates();const busy=(data.in_progress&&data.in_progress.running)||data.pending_request;
      if(busy){waitingForRestart=true;}else if(waitingForRestart){waitingForRestart=false;pollCount=0;await load();return;}else{pollCount=0;return;}}
    catch(error){if(!waitingForRestart)return;$("update-message").textContent="Waiting for the panel to restart after the update…";}
    if(pollCount<180)pollUpdates();},5000);}
$("login-form").addEventListener("submit",async(event)=>{event.preventDefault();$("login-error").textContent="";
 try{await api("/api/login",{method:"POST",body:body(event.currentTarget)});showDashboard(true);await load();}
 catch(error){$("login-error").textContent=error.message;}});
$("runner-form").addEventListener("submit",async(event)=>{event.preventDefault();$("runner-error").textContent="";
 try{await api("/api/runners",{method:"POST",body:body(event.currentTarget)});event.currentTarget.reset();await load();}
 catch(error){$("runner-error").textContent=error.message;}});
$("refresh").onclick=()=>load().catch(showError);
$("check-updates").onclick=async()=>{$("update-error").textContent="";
 try{renderUpdates(await api("/api/updates/check",{method:"POST"}));}catch(error){$("update-error").textContent=error.message;}};
$("apply-update").onclick=async()=>{const version=$("apply-update").dataset.version;
 if(!version||!confirm("Install Runner Kit "+version+"?\n\nA backup is taken first, the panel restarts for a short time, and the previous version is restored automatically if the new one does not become healthy. Running runner containers are not touched."))return;
 $("update-error").textContent="";
 try{await api("/api/updates/apply",{method:"POST",body:new URLSearchParams({version})});waitingForRestart=true;pollCount=0;await loadUpdates();pollUpdates();}
 catch(error){$("update-error").textContent=error.message;}};
$("cancel-update").onclick=async()=>{try{await api("/api/updates/request",{method:"DELETE"});waitingForRestart=false;await loadUpdates();}catch(error){$("update-error").textContent=error.message;}};
$("update-settings").addEventListener("input",()=>{settingsDirty=true;});
$("update-settings").addEventListener("submit",async(event)=>{event.preventDefault();$("update-error").textContent="";
 const form=event.currentTarget,params=body(form);
 if(params.get("policy")==="automatic"){
  if(!confirm("Automatic mode installs every new stable release without asking, restarting the panel each time. Failed updates are rolled back and not retried. Enable it?"))return;
  params.set("confirm_automatic","true");}
 try{renderUpdates(await api("/api/updates/settings",{method:"POST",body:params}));settingsDirty=false;}
 catch(error){$("update-error").textContent=error.message;}});
$("logout").onclick=async()=>{await api("/api/logout",{method:"POST"});showDashboard(false);};
$("setup-2fa").onclick=async()=>{const data=await api("/api/2fa/setup",{method:"POST",body:new URLSearchParams()});
 $("twofa-output").hidden=false;$("twofa-output").textContent="Secret: "+data.secret+"\nAdd it to your authenticator, then confirm below.";$("twofa-confirm").hidden=false;};
$("twofa-confirm").onsubmit=async(event)=>{event.preventDefault();await api("/api/2fa/setup",{method:"POST",body:body(event.currentTarget)});
 $("twofa-output").hidden=true;$("twofa-confirm").hidden=true;await load();};
$("disable-2fa").onclick=async()=>{const code=prompt("Current authenticator code");if(code){await api("/api/2fa",{method:"DELETE",body:new URLSearchParams({code})});await load();}};
$("test-email").onclick=async()=>{try{await api("/api/test-email",{method:"POST"});$("email-result").textContent="Test email sent.";}catch(error){$("email-result").textContent=error.message;}};
api("/api/status").then(()=>{showDashboard(true);return load();}).catch(()=>showDashboard(false));
