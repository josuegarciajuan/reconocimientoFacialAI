"""Pagina autocontenida /rf/lab/calibrate: calibracion de latencia en bucle.

Muestra una zona negra casi a pantalla completa que destella en blanco 300 ms
cada 2000 ms (24 destellos). La camara apunta SOLO a esa zona; el visor JVR1 se
decodifica en un canvas OFFSCREEN (nunca se muestra en pantalla para evitar
realimentacion). Detecta los flancos de subida y envia los pares al servidor.
"""

HTML = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>JosVision · Calibración de pantalla (LAT-01)</title>
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#000;color:#e2e8f0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
#flash{position:fixed;inset:0;background:#000;z-index:1}
#panel{position:fixed;z-index:2;top:0;left:0;right:0;padding:10px 14px;background:rgba(8,14,22,.88);border-bottom:1px solid #1e293b;display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center}
#panel h1{font-size:15px;margin:0;letter-spacing:.3px}
#panel .spacer{flex:1}
.btn{border:1px solid #334155;background:#132033;color:#e2e8f0;border-radius:8px;padding:7px 11px;font:inherit;cursor:pointer;text-decoration:none}
.btn:hover{border-color:#3b82f6}
.btn:disabled{opacity:.45;cursor:not-allowed}
.btn.ok{border-color:#1c6b41;color:#9aefb9}
.btn.bad{border-color:#7f1d1d;color:#fecaca}
select{background:#0b1420;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:6px 8px;font:inherit}
.pill{border:1px solid #334155;border-radius:999px;padding:2px 9px;font-size:12px;color:#cbd5e1}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
#status{position:fixed;z-index:2;left:0;right:0;bottom:0;padding:8px 14px;background:rgba(8,14,22,.88);border-top:1px solid #1e293b;display:flex;flex-wrap:wrap;gap:6px 18px;font-size:12px;color:#cbd5e1}
#result{position:fixed;z-index:3;left:50%;top:50%;transform:translate(-50%,-50%);max-width:640px;width:calc(100% - 40px);max-height:75vh;overflow:auto;background:#0b1420;border:1px solid #334155;border-radius:12px;padding:16px 18px;display:none;box-shadow:0 20px 60px rgba(0,0,0,.7)}
#result.on{display:block}
#result h2{margin:0 0 8px;font-size:16px}
#result .row{display:flex;gap:10px;flex-wrap:wrap;margin:6px 0}
#result .big{font-size:22px;font-weight:700}
.ok{color:#9aefb9}.warn{color:#fbd38d}.bad{color:#fecaca}
.notice{border:1px solid #334155;border-radius:8px;padding:8px 10px;margin:8px 0;background:#0f1b2b;font-size:13px}
.notice.warn{border-color:#7a5410}
#prep{position:fixed;z-index:2;top:56px;left:14px;right:14px;font-size:12px;color:#fbd38d;pointer-events:none}
</style>
</head>
<body>
<div id="flash"></div>
<div id="panel">
  <h1>📐 Calibración de pantalla · LAT-01</h1>
  <span class="pill" id="state">Listo</span>
  <span class="spacer"></span>
  <select id="cam-select" aria-label="Cámara para calibrar"><option>Cargando cámaras…</option></select>
  <button class="btn ok" id="start" disabled>▶ Iniciar calibración</button>
  <button class="btn" id="stop" disabled>■ Detener y analizar</button>
  <a class="btn" href="/rf/lab">← Volver a /rf/lab</a>
</div>
<div id="prep">Preparación: apunta la cámara SOLO a la zona de destellos (casi toda la pantalla), sin reflejos, sin personas en movimiento y con la pantalla estable. La serie son 24 destellos (≈ 48 s).</div>
<div id="status">
  <span>Reloj: <b class="mono" id="clock">0 ms</b></span>
  <span>Destellos: <b class="mono" id="flashes">0/24</b></span>
  <span>Frames JVR1: <b class="mono" id="frames">0</b></span>
  <span>Luma: <b class="mono" id="luma">—</b></span>
  <span>Refresco (p95 rAF): <b class="mono" id="refresh">— ms</b></span>
  <span id="msg" class="warn"></span>
</div>
<div id="result" role="dialog" aria-modal="true"></div>
<script src="/rf/lab/assets/bench.js"></script>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const CAMERA_SOURCES=[
  {key:'rf',label:'RF · Laboral',path:'/rf/admin/api_camaras_lab.php'},
  {key:'ojos',label:'Ojos · Personal',path:'/ojos/admin/api_camaras_lab.php'}
];
const CAMERA_STORAGE_KEY='josvision.benchCamera';
let selectedCameraKey='';try{selectedCameraKey=sessionStorage.getItem(CAMERA_STORAGE_KEY)||'';}catch(e){}
let cameraCatalog={sources:[],loadedAt:0};

const cal={
  ws:null,sessionId:null,leaseId:null,runtimeId:null,transport:null,camera:null,
  heartbeatTimer:0,heartbeatMs:2000,statusTimer:0,runId:0,decoding:false,pending:null,
  offscreen:null,octx:null,running:false,phase:'idle',rafId:0,lastRaf:0,rafDeltas:[],
  flashes:[],activeFlash:false,whiteUntil:0,nextFlashAt:0,nextIndex:0,totalFlashes:24,
  luma:[],frames:0,autoTimer:0,analyzeScheduled:false,startedAt:0,lastUiAt:0
};

function findCamera(key){for(const src of cameraCatalog.sources){const c=(src.cameras||[]).find(x=>x.key===key);if(c)return c;}return null;}
function saveSelectedCamera(key){selectedCameraKey=key||'';try{if(selectedCameraKey)sessionStorage.setItem(CAMERA_STORAGE_KEY,selectedCameraKey);else sessionStorage.removeItem(CAMERA_STORAGE_KEY);}catch(e){}}
async function loadCameraCatalog(){
  const sources=await Promise.all(CAMERA_SOURCES.map(async src=>{
    const out={key:src.key,label:src.label,path:src.path,cameras:[],error:''};
    try{
      const r=await fetch(src.path,{credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json'}});
      const ct=(r.headers.get('content-type')||'').toLowerCase();
      if(!ct.includes('application/json'))throw new Error(r.status===401?'Inicia sesión en el panel '+src.label.split(' ')[0]:'El panel no devolvió el catálogo (HTTP '+r.status+')');
      const d=await r.json();
      if(!r.ok)throw new Error((d.error&&d.error.message)||('HTTP '+r.status));
      out.cameras=window.JVBench?JVBench.normalizeCameras(src.key,d):[];
    }catch(e){out.error=(e&&e.message)||String(e);}
    return out;
  }));
  cameraCatalog={sources,loadedAt:Date.now()};
  renderCameras();
  return cameraCatalog;
}
function renderCameras(){
  const sel=$('cam-select');if(!sel)return;
  let h='<option value="">Selecciona una cámara…</option>';
  cameraCatalog.sources.forEach(src=>{
    if(src.cameras.length){
      h+='<optgroup label="'+esc(src.label)+'">';
      src.cameras.forEach(c=>{h+='<option value="'+esc(c.key)+'">'+esc(JVBench.cameraLabel(c))+'</option>';});
      h+='</optgroup>';
    }else{
      h+='<optgroup label="'+esc(src.label)+' (no disponible)"><option disabled>'+esc(src.error||'Sin cámaras encendidas')+'</option></optgroup>';
    }
  });
  sel.innerHTML=h;
  if(selectedCameraKey&&findCamera(selectedCameraKey))sel.value=selectedCameraKey;else sel.value='';
  $('start').disabled=!sel.value||cal.running;
}
function api(path,opts){return fetch('/rf/lab'+path,Object.assign({cache:'no-store',headers:{'Content-Type':'application/json'}},opts||{})).then(async r=>{const d=await r.json().catch(()=>({error:{message:'Respuesta no válida'}}));if(!r.ok){const e=d.error||{};const err=new Error(e.message||('HTTP '+r.status));err.code=e.code||'';throw err;}return d;});}
function setState(text,cls){const el=$('state');if(!el)return;el.textContent=text;el.className='pill '+(cls||'');}
function setMsg(text){$('msg').textContent=text||'';}

function parseJvr1(buffer){
  if(!(buffer instanceof ArrayBuffer)||buffer.byteLength<12)return null;
  const dv=new DataView(buffer);
  const magic=String.fromCharCode(dv.getUint8(0),dv.getUint8(1),dv.getUint8(2),dv.getUint8(3));
  if(magic!=='JVR1')return null;
  const metaLen=dv.getUint32(4);const payloadLen=dv.getUint32(8);
  if(12+metaLen+payloadLen>buffer.byteLength)return null;
  let meta=null;
  try{meta=JSON.parse(new TextDecoder().decode(new Uint8Array(buffer,12,metaLen)));}catch(e){return null;}
  return {meta:meta,payload:buffer.slice(12+metaLen,12+metaLen+payloadLen)};
}
function runtimeSocketUrl(t){
  const proto=location.protocol==='https:'?'wss:':'ws:';
  const lease=(t.lease_id||cal.leaseId||'');
  const rid=(t.runtime_id||cal.runtimeId||'');
  return proto+'//'+location.host+(t.ws_path||'/rf/lab/ws')+'?channel='+encodeURIComponent(t.channel)+'&lease_id='+encodeURIComponent(lease)+'&runtime_id='+encodeURIComponent(rid)+'&mode=video&token='+encodeURIComponent(t.ticket);
}
function onJvr1(buffer){
  if(!cal.running)return;
  const parsed=parseJvr1(buffer);
  if(!parsed)return;
  if(cal.decoding){cal.pending=parsed;return;}
  processJvr1(parsed);
}
async function processJvr1(parsed){
  cal.decoding=true;
  try{
    const bmp=await createImageBitmap(new Blob([parsed.payload],{type:'image/jpeg'}));
    if(!cal.running){try{bmp.close();}catch(e){}return;}
    const ctx=cal.octx;
    if(!ctx){try{bmp.close();}catch(e){}return;}
    ctx.drawImage(bmp,0,0,32,18);
    try{bmp.close();}catch(e){}
    const data=ctx.getImageData(0,0,32,18).data;
    let sum=0,n=0;
    for(let i=0;i<data.length;i+=4){sum+=0.299*data[i]+0.587*data[i+1]+0.114*data[i+2];n++;}
    const luma=sum/Math.max(1,n);
    cal.luma.push({t:performance.now(),luma});
    cal.frames++;
    if(cal.luma.length>6000)cal.luma.shift();
    $('frames').textContent=String(cal.frames);
    $('luma').textContent=luma.toFixed(1);
  }catch(e){
  }finally{
    cal.decoding=false;
    if(cal.pending&&cal.running){const p=cal.pending;cal.pending=null;processJvr1(p);}
  }
}
function median(values){
  if(!values.length)return 0;
  const a=values.slice().sort((x,y)=>x-y);
  return a[Math.floor(a.length/2)];
}
function percentileNearest(values,p){
  if(!values.length)return 0;
  const a=values.slice().sort((x,y)=>x-y);
  const i=Math.min(a.length-1,Math.max(0,Math.ceil((p/100)*a.length)-1));
  return a[i];
}
function displayRefreshMs(){
  const d=cal.rafDeltas.filter(x=>Number.isFinite(x)&&x>=1&&x<=120);
  if(!d.length)return 16;
  return Math.max(4,Math.round(percentileNearest(d,95)));
}
function updateStatus(now){
  $('clock').textContent=Math.round(now)+' ms';
  $('flashes').textContent=cal.flashes.length+'/'+cal.totalFlashes;
  $('refresh').textContent=displayRefreshMs()+' ms';
}
function rafLoop(ts){
  if(!cal.running)return;
  if(cal.lastRaf>0){
    const d=ts-cal.lastRaf;
    if(Number.isFinite(d)&&d>=1&&d<=120){cal.rafDeltas.push(d);if(cal.rafDeltas.length>4000)cal.rafDeltas.shift();}
  }
  cal.lastRaf=ts;
  const now=ts;
  if(!cal.activeFlash&&cal.nextIndex<cal.totalFlashes&&now>=cal.nextFlashAt){
    cal.activeFlash=true;
    cal.whiteUntil=now+300;
    cal.flashes.push(now); // t_flash_ms = timestamp del rAF en el que se pinta el blanco
    cal.nextIndex++;
    cal.nextFlashAt=now+2000;
    $('flash').style.background='#ffffff';
  }else if(cal.activeFlash&&now>=cal.whiteUntil){
    cal.activeFlash=false;
    $('flash').style.background='#000000';
    if(cal.nextIndex>=cal.totalFlashes&&!cal.analyzeScheduled){
      cal.analyzeScheduled=true;
      setState('Terminando serie…','warn');
      cal.autoTimer=setTimeout(()=>{cal.autoTimer=0;analyze();},1800);
    }
  }
  if(!cal.lastUiAt||now-cal.lastUiAt>80){cal.lastUiAt=now;updateStatus(now);}
  cal.rafId=requestAnimationFrame(rafLoop);
}
function detectPairs(){
  const series=cal.luma;
  const totalFlashes=cal.flashes.length;
  const out={pairs:[],missed:totalFlashes,threshold:0,median:0,max:0,edges:0};
  if(series.length<2||!totalFlashes)return out;
  const vals=series.map(s=>s.luma);
  const med=median(vals);
  const mx=Math.max.apply(null,vals);
  const threshold=med+Math.max(8,0.5*(mx-med));
  const edges=[];
  let above=false;
  for(let i=0;i<series.length;i++){
    const s=series[i];
    if(!above&&s.luma>=threshold){edges.push(s.t);above=true;}
    else if(above&&s.luma<threshold){above=false;}
  }
  const used=new Array(edges.length).fill(false);
  let missed=0;
  for(const tFlash of cal.flashes){
    let found=-1;
    for(let i=0;i<edges.length;i++){
      if(used[i])continue;
      const t=edges[i];
      if(t>=tFlash&&t<=tFlash+1500){found=i;break;}
    }
    if(found>=0){
      let tSeen=edges[found];
      used[found]=true;
      // corregir por si un borde muy anterior no usado cae dentro: buscar el primero >= tFlash
      const lat=tSeen-tFlash;
      if(lat>=0&&lat<=5000)out.pairs.push([tFlash,tSeen]);else missed++;
    }else{
      missed++;
    }
  }
  out.missed=missed;out.threshold=threshold;out.median=med;out.max=mx;out.edges=edges.length;
  return out;
}
async function startCalibration(){
  if(cal.running)return;
  const key=$('cam-select').value;
  if(!key){setMsg('Selecciona primero una cámara.');return;}
  saveSelectedCamera(key);
  await loadCameraCatalog();
  const cam=findCamera(key);
  if(!cam){setMsg('La cámara seleccionada ya no está disponible.');return;}
  cal.runId++;
  const run=cal.runId;
  $('result').classList.remove('on');
  setState('Solicitando sesión…','');
  setMsg('');
  let resp;
  try{
    resp=await api('/api/realtime/sessions',{method:'POST',body:JSON.stringify({
      camera:{source:cam.source,instance:cam.instance,id:cam.id,name:cam.name},
      profile:'GENERAL_REALTIME',provider:'auto'})});
  }catch(e){
    if(run!==cal.runId)return;
    setState('Runtime no disponible','bad');
    setMsg('No se pudo iniciar la sesión de runtime: '+((e&&e.message)||e));
    return;
  }
  if(run!==cal.runId)return;
  const s=resp.session||{};
  const tr=s.transport||{};
  if(!tr.channel||!tr.ticket){
    setState('Sin transporte','bad');
    setMsg('El servidor no devolvió el canal JVR1 de la sesión.');
    return;
  }
  cal.sessionId=s.session_id||null;
  cal.leaseId=s.lease_id||s.session_id||null;
  cal.runtimeId=s.runtime_id||null;
  cal.camera=cam;
  cal.transport=tr;
  cal.heartbeatMs=Math.max(500,Math.round(Number(s.heartbeat_interval_s||2)*1000));
  // Canvas OFFSCREEN: nunca se inserta en el DOM (la cámara apunta a esta pantalla).
  cal.offscreen=document.createElement('canvas');
  cal.offscreen.width=32;cal.offscreen.height=18;
  cal.octx=cal.offscreen.getContext('2d',{willReadFrequently:true});
  cal.luma=[];cal.frames=0;cal.flashes=[];cal.rafDeltas=[];
  cal.activeFlash=false;cal.nextIndex=0;cal.analyzeScheduled=false;cal.lastRaf=0;cal.lastUiAt=0;
  cal.decoding=false;cal.pending=null;
  cal.startedAt=performance.now();
  cal.nextFlashAt=cal.startedAt+600;
  // El registro autoritativo del servidor se crea/actualiza al consultar la sesión.
  refreshSessionStatus().catch(()=>{});
  cal.statusTimer=setInterval(()=>{if(cal.sessionId)refreshSessionStatus().catch(()=>{});},1000);
  cal.heartbeatTimer=setInterval(()=>{leaseHeartbeat().catch(()=>{});},Math.max(500,cal.heartbeatMs||2000));
  const ws=new WebSocket(runtimeSocketUrl(Object.assign({ws_path:'/rf/lab/ws'},tr,{
    lease_id:cal.leaseId,runtime_id:cal.runtimeId})));
  ws.binaryType='arraybuffer';cal.ws=ws;
  ws.onopen=()=>{if(run!==cal.runId)return;try{ws.send(JSON.stringify({type:'hello'}));}catch(e){}setState('Calibrando…','ok');};
  ws.onmessage=(ev)=>{if(run!==cal.runId)return;if(typeof ev.data==='string')return;onJvr1(ev.data);};
  ws.onclose=(ev)=>{if(run!==cal.runId)return;if(cal.running)setMsg('Transporte JVR1 cerrado ('+(ev&&ev.code)+').');};
  ws.onerror=()=>{if(run!==cal.runId)return;if(cal.running)setMsg('Error de transporte JVR1.');};
  cal.running=true;cal.phase='running';
  $('start').disabled=true;$('stop').disabled=false;
  $('flash').style.background='#000000';
  updateStatus(performance.now());
  cal.rafId=requestAnimationFrame(rafLoop);
}
async function refreshSessionStatus(){
  if(!cal.sessionId)return;
  try{await api('/api/realtime/sessions/'+encodeURIComponent(cal.sessionId));}catch(e){}
}
async function leaseHeartbeat(){
  if(!cal.sessionId)return;
  try{
    const out=await api('/api/realtime/sessions/'+encodeURIComponent(cal.sessionId)+'/heartbeat',{method:'POST',body:'{}'});
    if(out&&out.lease&&out.lease.ticket&&cal.transport)cal.transport.ticket=out.lease.ticket;
  }catch(e){
    if(cal.running)setMsg('Heartbeat falló: '+((e&&e.message)||e));
  }
}
function stopTimers(){
  if(cal.heartbeatTimer){clearInterval(cal.heartbeatTimer);cal.heartbeatTimer=0;}
  if(cal.statusTimer){clearInterval(cal.statusTimer);cal.statusTimer=0;}
  if(cal.autoTimer){clearTimeout(cal.autoTimer);cal.autoTimer=0;}
}
async function analyze(){
  if(cal.phase==='analyzing')return;
  cal.phase='analyzing';
  cal.running=false;
  if(cal.rafId)cancelAnimationFrame(cal.rafId);
  cal.rafId=0;
  if(cal.autoTimer){clearTimeout(cal.autoTimer);cal.autoTimer=0;}
  $('flash').style.background='#000000';
  $('stop').disabled=true;
  const res=detectPairs();
  const refresh=displayRefreshMs();
  const pairs=res.pairs;
  setState('Enviando medición…','');
  setMsg('');
  let server=null,error='';
  if(!cal.sessionId){
    error='No hay sesión de runtime para guardar la calibración.';
  }else{
    try{
      server=await api('/api/realtime/sessions/'+encodeURIComponent(cal.sessionId)+'/calibration',{
        method:'POST',
        body:JSON.stringify({pairs:pairs,display_refresh_ms:refresh,operator_reference:'rf-lab-calibrate-ui'})});
    }catch(e){
      error=((e&&e.message)||String(e));
    }
  }
  renderResult(res,pairs,refresh,server,error);
  cal.phase='done';
  $('start').disabled=!$('cam-select').value;
}
function latencyListHtml(pairs){
  const lats=pairs.map(p=>p[1]-p[0]).filter(v=>Number.isFinite(v)).sort((a,b)=>a-b);
  if(!lats.length)return '';
  let body='';
  if(lats.length<=48){
    body=lats.map(v=>v.toFixed(1)).join(', ')+' ms';
  }else{
    const min=lats[0],max=lats[lats.length-1],med=median(lats);
    body='min '+min.toFixed(1)+' ms · mediana '+med.toFixed(1)+' ms · max '+max.toFixed(1)+' ms ('+lats.length+' medidas)';
  }
  return '<div class="notice"><b>Latencias medidas ('+lats.length+')</b><div class="mono small">'+esc(body)+'</div></div>';
}
function metricsHtml(calObj,missed,refresh){
  let h='<div class="row"><div><div class="muted small">p50</div><div class="big">'+esc(calObj.p50_ms)+' ms</div></div>'+
    '<div><div class="muted small">p95</div><div class="big">'+esc(calObj.p95_ms)+' ms</div></div>'+
    '<div><div class="muted small">p99</div><div class="big">'+esc(calObj.p99_ms)+' ms</div></div>'+
    '<div><div class="muted small">incertidumbre</div><div class="big">'+esc(calObj.uncertainty_ms)+' ms</div></div></div>';
  h+='<div class="notice">Muestras válidas: <b>'+esc(calObj.samples)+'</b> · perdidas: <b>'+esc(missed)+'</b> · refresco medido: <b>'+esc(refresh)+' ms</b></div>';
  return h;
}
function internalHtml(internal){
  if(!internal)return '';
  const known=internal.timing_known?'sí':'no';
  return '<div class="notice"><b>Motor (interno)</b><div class="mono small">'+
    'p50 '+esc(internal.p50_ms)+' ms · p95 '+esc(internal.p95_ms)+' ms · p99 '+esc(internal.p99_ms)+' ms<br>'+
    'FPS entrada '+esc(internal.input_fps)+' · FPS analizada '+esc(internal.analyzed_fps)+
    ' · muestras '+esc(internal.samples)+' · duración '+esc(internal.duration_s)+' s · timing_known: '+esc(known)+
    '</div></div>';
}
function renderResult(res,pairs,refresh,server,error){
  const box=$('result');
  const valid=pairs.length;
  const missed=res.missed;
  const calObj=(server&&server.calibration)||null;
  let h='<h2>Resultado de la calibración</h2>';
  let ok=false,reasons=[];
  if(server&&server.ok&&calObj){
    ok=true;
    h+='<div class="row"><span class="pill ok">ACEPTADA</span><span class="pill">método '+esc(calObj.method||'screen_loopback_flash')+'</span></div>';
    h+=metricsHtml(calObj,missed,refresh);
  }else if(server&&server.ok===false&&calObj){
    reasons=(server.reasons&&server.reasons.length)?server.reasons:
      ((server.validation&&server.validation.reasons)||[]);
    h+='<div class="row"><span class="pill bad">NO ACEPTADA</span><span class="pill">método '+esc(calObj.method||'screen_loopback_flash')+'</span></div>';
    if(reasons.length)h+='<div class="notice bad"><b>Razones:</b> '+esc(reasons.join(' · '))+'</div>';
    h+=metricsHtml(calObj,missed,refresh);
    h+=latencyListHtml(pairs);
  }else{
    reasons=(server&&server.error&&server.error.message)?[server.error.message]:(error?[error]:[]);
    h+='<div class="row"><span class="pill bad">NO ACEPTADA</span></div>';
    if(reasons.length)h+='<div class="notice bad">'+esc(reasons.join(' · '))+'</div>';
  }
  if(server&&server.internal)h+=internalHtml(server.internal);
  h+='<div class="notice">Pares válidos: <b>'+esc(valid)+'</b> / destellos: <b>'+esc(cal.flashes.length)+'</b> · perdidos: <b>'+esc(missed)+'</b> · frames JVR1: <b>'+esc(cal.frames)+'</b> · refresco: <b>'+esc(refresh)+' ms</b></div>';
  if(valid<20)h+='<div class="notice warn">Menos de 20 pares válidos: repite la calibración apuntando la cámara solo a la zona de destellos, sin reflejos ni movimiento.</div>';
  h+='<div class="row"><button class="btn" id="res-close">Cerrar</button></div>';
  box.innerHTML=h;
  box.classList.add('on');
  const c=$('res-close');if(c)c.onclick=()=>box.classList.remove('on');
  setState(ok?'Calibración aceptada':'Calibración no aceptada',ok?'ok':'bad');
  if(!ok&&valid<20)setMsg('Repite: menos de 20 pares válidos.');
}
function beaconCloseSession(){
  stopTimers();
  const sid=cal.sessionId;if(!sid)return;
  try{
    const url='/rf/lab/api/realtime/sessions/'+encodeURIComponent(sid)+'/close';
    const blob=new Blob([JSON.stringify({session_id:sid})],{type:'application/json'});
    if(navigator.sendBeacon)navigator.sendBeacon(url,blob);
    else fetch(url,{method:'POST',body:'{}',keepalive:true,headers:{'Content-Type':'application/json'}}).catch(()=>{});
  }catch(e){}
  try{if(cal.ws){cal.ws.onclose=null;cal.ws.close(1000,'pagehide');cal.ws=null;}}catch(e){}
}
$('start').onclick=()=>startCalibration();
$('stop').onclick=()=>{if(cal.phase==='running')analyze();};
$('cam-select').onchange=()=>{
  saveSelectedCamera($('cam-select').value);
  $('start').disabled=!$('cam-select').value||cal.running;
};
window.addEventListener('pagehide',beaconCloseSession);
window.addEventListener('beforeunload',beaconCloseSession);
loadCameraCatalog();
</script>
</body>
</html>"""

__all__ = ["HTML"]
