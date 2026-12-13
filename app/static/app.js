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
     ["Remove",async()=>{if(confirm("Remove runner and its container?")){const pat=prompt("Optional GitHub PAT to also unregister this runner. Leave blank to remove only the container.");await api("/api/runners/"+runner.id,{method:"DELETE",body:new URLSearchParams({pat:pat||""})});await load();}}]]
    .forEach(([label,action])=>{const button=document.createElement("button");button.textContent=label;button.className="secondary";button.onclick=()=>action().catch(showError);actions.append(button);});
    row.append(details,actions);$("runners").append(row);
  });
}
function showError(error){alert(error.message||String(error));}
$("login-form").addEventListener("submit",async(event)=>{event.preventDefault();$("login-error").textContent="";
 try{await api("/api/login",{method:"POST",body:body(event.currentTarget)});showDashboard(true);await load();}
 catch(error){$("login-error").textContent=error.message;}});
$("runner-form").addEventListener("submit",async(event)=>{event.preventDefault();$("runner-error").textContent="";
 try{await api("/api/runners",{method:"POST",body:body(event.currentTarget)});event.currentTarget.reset();await load();}
 catch(error){$("runner-error").textContent=error.message;}});
$("refresh").onclick=()=>load().catch(showError);
$("logout").onclick=async()=>{await api("/api/logout",{method:"POST"});showDashboard(false);};
$("setup-2fa").onclick=async()=>{const data=await api("/api/2fa/setup",{method:"POST",body:new URLSearchParams()});
 $("twofa-output").hidden=false;$("twofa-output").textContent="Secret: "+data.secret+"\nAdd it to your authenticator, then confirm below.";$("twofa-confirm").hidden=false;};
$("twofa-confirm").onsubmit=async(event)=>{event.preventDefault();await api("/api/2fa/setup",{method:"POST",body:body(event.currentTarget)});
 $("twofa-output").hidden=true;$("twofa-confirm").hidden=true;await load();};
$("disable-2fa").onclick=async()=>{const code=prompt("Current authenticator code");if(code){await api("/api/2fa",{method:"DELETE",body:new URLSearchParams({code})});await load();}};
$("test-email").onclick=async()=>{try{await api("/api/test-email",{method:"POST"});$("email-result").textContent="Test email sent.";}catch(error){$("email-result").textContent=error.message;}};
api("/api/status").then(()=>{showDashboard(true);return load();}).catch(()=>showDashboard(false));
