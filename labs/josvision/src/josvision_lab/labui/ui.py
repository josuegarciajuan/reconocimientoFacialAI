"""HTML autocontenido del catálogo y banco visual de /rf/lab."""
from __future__ import annotations

HTML = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>JosVision · Catálogo de capacidades</title>
<style>
:root{color-scheme:dark;--bg:#080d14;--panel:#0f1722;--panel2:#131e2c;--line:#233247;--txt:#e7eef7;--mut:#8fa2b8;--acc:#38bdf8;--acc2:#818cf8;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;--viol:#a78bfa}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1100px 600px at 15% -10%,#10233b 0,transparent 60%),var(--bg);color:var(--txt);font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
button,textarea,select{font:inherit}button{cursor:pointer}button:disabled{cursor:not-allowed;opacity:.45}
.top{display:flex;gap:18px;align-items:center;justify-content:space-between;padding:18px 24px;border-bottom:1px solid var(--line);background:rgba(8,13,20,.86);backdrop-filter:blur(8px);position:sticky;top:0;z-index:20}
.brand{display:flex;gap:12px;align-items:center}.logo{width:42px;height:42px;border-radius:12px;background:linear-gradient(135deg,#0ea5e9,#6366f1);display:grid;place-items:center;font-weight:800;letter-spacing:-1px;box-shadow:0 0 26px rgba(56,189,248,.25)}
h1{font-size:19px;margin:0}.sub{color:var(--mut);font-size:12px}.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 9px;border-radius:99px;border:1px solid var(--line);font-size:11px;font-weight:700;letter-spacing:.02em}
.topstats{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.wrap{display:grid;grid-template-columns:245px minmax(0,1fr);min-height:calc(100vh - 79px)}
aside{border-right:1px solid var(--line);padding:18px 14px;background:rgba(15,23,34,.62);position:sticky;top:79px;height:calc(100vh - 79px);overflow:auto}
.side-title{font-size:11px;text-transform:uppercase;letter-spacing:.1em;color:var(--mut);margin:16px 8px 8px}
.navitem{display:flex;justify-content:space-between;gap:8px;padding:8px 10px;border-radius:8px;margin:2px 0;color:#c7d5e5;cursor:pointer;border:1px solid transparent}.navitem:hover{background:#152131}.navitem.on{background:#10283d;border-color:#1c4c6e;color:#e9f7ff}
.count{color:var(--mut);font-size:12px}.side-note{font-size:12px;color:var(--mut);margin:16px 8px;padding-top:12px;border-top:1px solid var(--line)}
main{padding:22px 24px 60px;min-width:0}
.gatebar{display:flex;gap:8px;overflow:auto;padding:4px 2px 18px}.gchip{min-width:82px;border:1px solid var(--line);border-radius:10px;padding:8px 10px;background:var(--panel);flex:0 0 auto}.gchip b{display:block;font-size:12px}.gchip small{color:var(--mut);font-size:10px}.gchip.accepted{border-color:#17633a;background:#0c2118}.gchip.ready{border-color:#1e5f86;background:#0d2435}.gchip.waiting_approval{border-color:#7a5410;background:#261d0a}.gchip.failed{border-color:#7f1d1d;background:#2a1010}.gchip.current{box-shadow:0 0 0 2px rgba(56,189,248,.25)}
.banner{border:1px solid var(--line);background:linear-gradient(125deg,#101b2a,#0c1420);border-radius:14px;padding:16px 18px;margin-bottom:18px;display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.banner h2{margin:0 0 3px;font-size:17px}.banner p{margin:0;color:var(--mut);max-width:760px}.banner.failed{border-color:#7f1d1d;background:linear-gradient(125deg,#2a1212,#1c0e0e)}.banner.ready{border-color:#1b5e83}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}.filter{border:1px solid var(--line);background:var(--panel);color:#cbd8e8;padding:6px 10px;border-radius:99px;font-size:12px}.filter.on{background:#14324a;border-color:#2671a0;color:#e9f7ff}
h3.section{font-size:13px;color:#b8c9dc;margin:26px 0 10px;text-transform:uppercase;letter-spacing:.08em}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(255px,1fr));gap:11px}
.card{background:linear-gradient(160deg,#111c29,#0d151f);border:1px solid var(--line);border-radius:12px;padding:14px;cursor:pointer;transition:.14s;position:relative;overflow:hidden;min-height:142px}
.card:hover{border-color:#315273;transform:translateY(-1px)}
.card.available{background:linear-gradient(155deg,#0d3147,#0b1f31);border:2px solid #38bdf8;box-shadow:inset 5px 0 0 #38bdf8,0 0 24px rgba(56,189,248,.18)}
.card.available:hover{border-color:#7dd3fc;box-shadow:inset 5px 0 0 #7dd3fc,0 0 30px rgba(56,189,248,.28)}
.card.review{background:linear-gradient(155deg,#33260d,#21190b);border:2px solid #f59e0b;box-shadow:inset 5px 0 0 #f59e0b,0 0 20px rgba(245,158,11,.14)}
.card.obsolete{background:linear-gradient(155deg,#23143a,#181026);border:2px solid #a78bfa;box-shadow:inset 5px 0 0 #a78bfa}
.card.accepted{background:linear-gradient(155deg,#0e3520,#0a2115);border:2px solid #22c55e;box-shadow:inset 5px 0 0 #22c55e,0 0 18px rgba(34,197,94,.15)}
.card.failed{background:linear-gradient(155deg,#3a1717,#241010);border:2px solid #ef4444;box-shadow:inset 5px 0 0 var(--bad)}
.card.unavailable{opacity:.46;filter:saturate(.35)}.card.unavailable.next{border-style:dashed;border-color:#52647a}.card.unavailable:hover{opacity:.65}
.legend{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:0 0 14px;color:#9fb3c8;font-size:11px}.legend span{display:inline-flex;gap:5px;align-items:center}.legend i{width:10px;height:10px;border-radius:3px;display:inline-block;border:1px solid transparent}.legend .lg-ready{background:#0d3147;border-color:#38bdf8}.legend .lg-review{background:#33260d;border-color:#f59e0b}.legend .lg-ok{background:#0e3520;border-color:#22c55e}.legend .lg-bad{background:#3a1717;border-color:#ef4444}.legend .lg-off{background:#1b2838;border-color:#3a4d63}
.card-top{display:flex;justify-content:space-between;gap:8px;align-items:flex-start}.card-id{font:700 11px ui-monospace,monospace;color:#7ea4c9}.card h4{margin:5px 0 6px;font-size:14px}.card p{margin:0;color:var(--mut);font-size:12px}
.state{font-size:10px;font-weight:800;border-radius:99px;padding:2px 7px;white-space:nowrap;background:#1b2838;color:#a9bdd2}
.state.lista_para_probar{background:#0c3552;color:#8ddcff}.state.en_revision{background:#3a2b0b;color:#fbd38d}.state.superada{background:#0f3a22;color:#86efac}.state.fallida{background:#421616;color:#fca5a5}.state.obsoleta{background:#332052;color:#d8b4fe}
.card-meta{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px;color:#74889d;font-size:10px}.dot{width:6px;height:6px;border-radius:50%;background:#3b4e63;display:inline-block;margin-right:4px}
.drawer-scrim{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:40;display:none}.drawer-scrim.on{display:block}
.drawer{position:fixed;z-index:50;right:0;top:0;bottom:0;width:min(760px,96vw);background:#0b121c;border-left:1px solid #2a3b51;box-shadow:-25px 0 70px rgba(0,0,0,.5);transform:translateX(105%);transition:.2s;display:flex;flex-direction:column}.drawer.on{transform:none}
.drawer-head{padding:18px 20px;border-bottom:1px solid var(--line);display:flex;gap:12px;justify-content:space-between;align-items:flex-start}.drawer-body{padding:18px 20px 30px;overflow:auto;flex:1}
.x{background:#172334;color:#dbe8f5;border:1px solid var(--line);border-radius:8px;padding:6px 10px}.drawer h2{margin:2px 0 4px;font-size:19px}.drawer h3{font-size:13px;margin:18px 0 8px;color:#bcd0e5;text-transform:uppercase;letter-spacing:.06em}
.observable{padding:11px 13px;border-radius:10px;background:#0d2637;border:1px solid #1a5274;color:#c8efff}.instruction{margin:0;padding-left:20px}.instruction li{margin:5px 0}.negative li{color:#e2b9b9}
.stage{border:1px solid #293d54;border-radius:13px;overflow:hidden;background:#070c12;position:relative;min-height:255px;display:grid;place-items:center}
.stage img{width:100%;max-height:420px;display:block;background:#05090e}.stage canvas{width:100%;max-height:420px;display:block;background:transparent}.stage-placeholder{text-align:center;padding:30px;color:var(--mut)}.stage-placeholder .big{font-size:36px;margin-bottom:8px}
.stage-badge{position:absolute;left:10px;top:10px;background:rgba(5,10,16,.75);border:1px solid #2b4560;padding:4px 8px;border-radius:99px;font-size:11px;color:#bfe8ff;z-index:2}.stage-actions{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0;align-items:center}
.stage-actions select{background:#0b141f;color:var(--txt);border:1px solid #2a3f57;border-radius:8px;padding:8px 10px;min-width:min(340px,100%);max-width:100%}
.stage .view{position:relative;width:100%;display:none;background:#05090e;aspect-ratio:16/9}.stage .view canvas.frame{width:100%;height:100%;display:block;background:#05090e}.stage .view canvas#ovl{position:absolute;left:0;top:0;width:100%;height:100%;display:block;max-height:none;background:transparent;pointer-events:none;z-index:1}
.rt-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:9px;margin-top:9px}.rt-cell{border:1px solid #293d54;border-radius:9px;padding:9px 11px;background:#0d1621}.rt-cell h5{margin:0 0 5px;font-size:11px;text-transform:uppercase;letter-spacing:.07em;color:#8fb4d4}.rt-cell div{font-size:12px;margin:3px 0}.rt-k{color:#8fa2b8}.rt-bad{color:#fca5a5}.rt-warn{color:#fbd38d}.rt-ok{color:#86efac}.rt-diag{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}.rt-chip{font:11px ui-monospace,monospace;border-radius:99px;padding:2px 8px;border:1px solid #7f1d1d;background:#2a1010;color:#fecaca}.rt-chip.susp{border-color:#7c5915;background:#261e0d;color:#fde3a7}.rt-chip.ok{border-color:#1c6b41;background:#0d2519;color:#b9f6cf}
.bench-hud{margin-top:8px;padding:9px 12px;border:1px solid #293d54;border-radius:9px;background:#0d1621}.bench-hud b{color:#a5f3fc}.bench-hud.susp b{color:#fcd34d}
.bench-big{font-size:16px;font-weight:700;margin:6px 0}.bench-line{margin:4px 0}
.btn{background:#173b56;color:#e8f6ff;border:1px solid #27668f;border-radius:8px;padding:8px 12px}.btn:hover{background:#1b4768}.btn.ok{background:#14532d;border-color:#22824b}.btn.bad{background:#5a1717;border-color:#9b2c2c}.btn.ghost{background:#101b29;border-color:#2b3e55}.btn.warn{background:#5b3b08;border-color:#a66a0a}
.notice{padding:11px 13px;border-radius:9px;border:1px solid var(--line);background:#111b28;margin:10px 0;color:#bed0e2}.notice.bad{border-color:#7f1d1d;background:#291111;color:#fecaca}.notice.warn{border-color:#7c5915;background:#261e0d;color:#fde3a7}.notice.ok{border-color:#1c6b41;background:#0d2519;color:#b9f6cf}
.choice{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}.choice label{display:flex;gap:7px;align-items:center;border:1px solid var(--line);border-radius:8px;padding:8px 11px;cursor:pointer;background:#101a27}.choice input{accent-color:#38bdf8}
textarea{width:100%;min-height:76px;background:#09111b;color:var(--txt);border:1px solid #2a3d54;border-radius:9px;padding:9px 11px;resize:vertical}
.row{display:flex;gap:9px;align-items:center;flex-wrap:wrap}.spacer{flex:1}.muted{color:var(--mut)}.small{font-size:12px}.mono{font:12px ui-monospace,monospace}.attempt{border:1px solid var(--line);border-radius:9px;padding:10px 12px;margin:7px 0;background:#0d1621}.attempt b{font-size:12px}.divider{height:1px;background:var(--line);margin:20px 0}
@media(max-width:850px){.wrap{grid-template-columns:1fr}aside{position:static;height:auto;border-right:0;border-bottom:1px solid var(--line);display:flex;gap:4px;overflow:auto;padding:10px}aside .side-title,aside .side-note{display:none}.navitem{white-space:nowrap}.top{position:static}.topstats{display:none}}
</style>
</head>
<body>
<header class="top">
  <div class="brand"><div class="logo">JV</div><div><h1>JosVision · Catálogo de capacidades</h1><div class="sub">Laboratorio visual · aprueba lo que observas, no lo que dice un test</div></div></div>
  <div class="topstats" id="topstats"></div>
</header>
<div class="wrap">
  <aside><div class="side-title">Categorías</div><div id="nav"></div><div class="side-note" id="sidenote"></div></aside>
  <main>
    <div class="gatebar" id="gates"></div>
    <div id="banner"></div>
    <div class="legend"><span><i class="lg-ready"></i>Lista para probar</span><span><i class="lg-review"></i>En revisión</span><span><i class="lg-ok"></i>Superada</span><span><i class="lg-bad"></i>Fallida</span><span><i class="lg-off"></i>Bloqueada / planificada</span></div>
    <div class="toolbar" id="filters"></div>
    <div id="catalog"><div class="muted">Cargando catálogo…</div></div>
  </main>
</div>
<div class="drawer-scrim" id="scrim"></div>
<aside class="drawer" id="drawer" aria-modal="true" role="dialog">
  <div class="drawer-head"><div><div class="card-id" id="d-id"></div><h2 id="d-title"></h2><div class="muted small" id="d-sub"></div></div><button class="x" id="d-close">Cerrar ✕</button></div>
  <div class="drawer-body" id="d-body"></div>
</aside>
<script src="/rf/lab/assets/bench.js"></script>
<script>
const LABEL={planificada:'Planificada',bloqueada:'Bloqueada',lista_para_probar:'Lista para probar',en_revision:'En revisión',superada:'Superada',fallida:'Fallida',obsoleta:'Obsoleta'};
const GLABEL={pending:'Pendiente',ready:'Listo para probar',waiting_approval:'En revisión',accepted:'Superado',failed:'Detenido'};
const CATS={entrada:'Entrada y calidad',personas:'Personas y movimiento',espacio:'Varias personas y espacio',objetos:'Objetos y acciones',entorno:'Entorno y comprensión',camaras:'Cámaras y puntos de vista',experiencias:'Experiencias',moviles:'Plataformas móviles'};
let S=null,selectedCategory='todas',selectedFilter='todas',draftOutcome='passed',currentCard=null,lastTest=null;
/* Consumidor visual del motor JosVision (LAT-01 y tarjetas de camara).
 * Imagen y postura llegan EN EL MISMO mensaje binario JVR1 del servidor.
 * El navegador NO ejecuta inferencia ni descarga imagenes por HTTP: solo
 * decodifica el JPEG publicado y dibuja su pose en el mismo fotograma. */
const rt={ws:null,sessionId:null,leaseId:null,runtimeId:null,camera:null,provider:null,profile:null,profileInfo:null,
  runId:0,decoding:false,pending:null,droppedClient:0,framesRecv:0,framesPresented:0,
  presentedSeq:0,analyzedSeq:0,generation:0,lastMsgAt:0,lastMeta:null,lastPose:null,
  recvTimes:[],presentTimes:[],ages:[],inferMs:[],stale:false,error:'',timer:0,
  statusTimer:0,heartbeatTimer:0,heartbeatMs:2000,leaseTtlMs:6000,serverStatus:null,transport:null,lastReport:null,
  reconnectTimer:0,reconnectAttempts:0,reconnecting:false};
const CAMERA_SOURCES=[
  {key:'rf',label:'RF · Laboral',path:'/rf/admin/api_camaras_lab.php'},
  {key:'ojos',label:'Ojos · Personal',path:'/ojos/admin/api_camaras_lab.php'}
];
const CAMERA_STORAGE_KEY='josvision.benchCamera';
let selectedCameraKey='';try{selectedCameraKey=sessionStorage.getItem(CAMERA_STORAGE_KEY)||'';}catch(e){}
let cameraCatalog={sources:[],loadedAt:0};
const bench={mode:null,img:null,work:null,frameCanvas:null,raf:0,runId:0,frameTimer:0,gotFirst:false,copying:false,camera:null,lastDetect:0,mpTs:0,t0:0,fps:[],last:0,frames:0,lastOut:'',abort:null,objectUrl:'',prevObjectUrl:'',latestSeq:0,lastReplaced:0,dropped:0,ages:[],inferMs:[],armTracker:null,armState:null,startedAt:0,
  gen:0,afterSeq:0,presentedSeq:0,analyzedSeq:0,skippedTotal:0,sameFrames:0,lastSame:false,
  analyzedTimes:[],presentedTimes:[],inputTimes:[],transitMs:[],lastReport:null,runtimeSessionId:null,lastFrameAt:0,lastAnalyzedAt:0};
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dt=s=>s?new Date(s).toLocaleString():'—';
function camSourceLabel(cam){const s=(cam&&cam.source)||'';const found=CAMERA_SOURCES.find(x=>x.key===s);return found?found.label:String(s||'Cámara');}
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
  return cameraCatalog;
}
function renderCameraControls(){
  const sel=$('cam-select');if(!sel)return;
  let h='<option value="">Selecciona una cámara…</option>';
  let total=0;
  cameraCatalog.sources.forEach(src=>{
    if(src.cameras.length){
      h+='<optgroup label="'+esc(src.label)+'">';
      src.cameras.forEach(c=>{h+='<option value="'+esc(c.key)+'">'+esc(JVBench.cameraLabel(c))+'</option>';total++;});
      h+='</optgroup>';
    }else{
      h+='<optgroup label="'+esc(src.label)+' (no disponible)"><option disabled>'+esc(src.error||'Sin cámaras encendidas')+'</option></optgroup>';
    }
  });
  sel.innerHTML=h;sel.disabled=false;
  if(selectedCameraKey&&findCamera(selectedCameraKey))sel.value=selectedCameraKey;else{sel.value='';if(selectedCameraKey)saveSelectedCamera('');}
  const btn=$('cam-start');if(btn)btn.disabled=!sel.value;
  const st=$('cam-status');
  if(st){
    const errs=cameraCatalog.sources.filter(s=>s.error).map(s=>s.label+': '+s.error);
    st.textContent=errs.length?errs.join(' · '):(total?(total+' cámara'+(total===1?'':'s')+' encendida'+(total===1?'':'s')+' disponibles'):'No hay cámaras encendidas en RF ni en Ojos.');
  }
}
async function refreshCamerasForCard(cardId){
  await loadCameraCatalog();
  if(currentCard&&currentCard.id===cardId)renderCameraControls();
}
function api(path,opts){return fetch('/rf/lab'+path,Object.assign({cache:'no-store',headers:{'Content-Type':'application/json'}},opts||{})).then(async r=>{const d=await r.json().catch(()=>({error:{message:'Respuesta no válida'}}));if(!r.ok){const e=d.error||{};throw new Error(e.message||('HTTP '+r.status));}return d;});}
function available(c){return ['lista_para_probar','en_revision','obsoleta'].includes(c.status)&&!S.global_blocked;}
function renderTop(){
  const counts={};S.cards.forEach(c=>counts[c.status]=(counts[c.status]||0)+1);
  $('topstats').innerHTML='<span class="pill">'+S.catalog_counts.cards+' capacidades</span><span class="pill">'+S.catalog_counts.gates+' gates</span>'+
    '<span class="pill" style="border-color:#1c6b41;color:#9aefb9">'+(counts.superada||0)+' superadas</span>'+
    '<span class="pill" style="border-color:#1e5f86;color:#a9e2ff">'+(counts.lista_para_probar||0)+' listas</span>';
  $('sidenote').innerHTML='<b>Regla de avance</b><br>Un gate solo se supera cuando todas sus tarjetas bloqueantes tienen aprobación manual. Un rechazo detiene todo el desarrollo posterior.';
}
function renderNav(){
  let h='<div class="navitem '+(selectedCategory==='todas'?'on':'')+'" data-cat="todas"><span>Todas</span><span class="count">'+S.cards.length+'</span></div>';
  Object.keys(CATS).forEach(k=>{const n=S.cards.filter(c=>c.category===k).length;h+='<div class="navitem '+(selectedCategory===k?'on':'')+'" data-cat="'+k+'"><span>'+esc(CATS[k])+'</span><span class="count">'+n+'</span></div>';});
  $('nav').innerHTML=h;document.querySelectorAll('[data-cat]').forEach(n=>n.onclick=()=>{selectedCategory=n.dataset.cat;renderNav();renderCatalog();});
}
function renderGates(){
  $('gates').innerHTML=S.gates.map(g=>{
    const cur=g.id===S.current_gate?' current':'';
    const sub=g.technical?'técnico':(g.cards.length+' tarjeta'+(g.cards.length===1?'':'s'));
    return '<div class="gchip '+g.status+cur+'" title="'+esc(g.summary)+'"><b>'+g.id+'</b><small>'+esc(g.title)+'</small><small>'+GLABEL[g.status]+' · '+sub+'</small></div>';
  }).join('');
  const g=S.gates.find(x=>x.id===S.current_gate);
  if(S.global_blocked&&S.failure){
    $('banner').innerHTML='<div class="banner failed"><div><h2>Desarrollo detenido por '+esc(S.failure.card_id)+'</h2><p><b>'+esc(S.failure.title)+'</b> fue rechazada. Corrige la funcionalidad, vuelve a ejecutar las verificaciones en OpenCode y prepara de nuevo el gate.</p><p>'+esc(S.failure.note||'')+'</p></div><span class="state fallida">BLOQUEADO</span></div>';
  }else if(!g){
    $('banner').innerHTML='<div class="banner"><div><h2>Catálogo completo</h2><p>Todas las tarjetas bloqueantes han sido superadas.</p></div></div>';
  }else if(g.status==='accepted'){
    $('banner').innerHTML='<div class="banner ready"><div><h2>'+g.id+' superado</h2><p>'+esc(g.summary)+'</p></div></div>';
  }else if(g.status==='pending'){
    $('banner').innerHTML='<div class="banner"><div><h2>'+g.id+' · '+esc(g.title)+'</h2><p>'+esc(g.summary)+'</p><p>Esta parte del algoritmo todavía no está habilitada. OpenCode debe implementarla, ejecutar sus verificaciones técnicas y marcar el gate como listo.</p></div><span class="pill">Pendiente de desarrollo</span></div>';
  }else{
    const done=S.cards.filter(c=>c.gate===g.id&&c.status==='superada').length;
    $('banner').innerHTML='<div class="banner ready"><div><h2>'+g.id+' · '+esc(g.title)+'</h2><p>'+esc(g.summary)+'</p><p>Revisión técnica: <span class="mono">'+esc((g.revision||'').slice(0,12)||'sin revisión')+'</span> · '+g.checks.length+' comprobaciones técnicas · '+done+'/'+g.cards.length+' aprobadas manualmente.</p></div><span class="pill" style="border-color:#7a5410;color:#fbd38d">'+(g.status==='waiting_approval'?'Decisión pendiente':'Listo para probar')+'</span></div>';
  }
}
function renderFilters(){
  const filters=[['todas','Todas'],['disponibles','Disponibles'],['bloqueantes','Del gate actual'],['superadas','Superadas'],['fallidas','Fallidas'],['obsoletas','Obsoletas']];
  $('filters').innerHTML=filters.map(f=>'<button class="filter '+(selectedFilter===f[0]?'on':'')+'" data-f="'+f[0]+'">'+f[1]+'</button>').join('');
  document.querySelectorAll('[data-f]').forEach(b=>b.onclick=()=>{selectedFilter=b.dataset.f;renderFilters();renderCatalog();});
}
function passFilter(c){
  if(selectedCategory!=='todas'&&c.category!==selectedCategory)return false;
  if(selectedFilter==='disponibles'&&!available(c))return false;
  if(selectedFilter==='bloqueantes'&&c.gate!==S.current_gate)return false;
  if(selectedFilter==='superadas'&&c.status!=='superada')return false;
  if(selectedFilter==='fallidas'&&c.status!=='fallida')return false;
  if(selectedFilter==='obsoletas'&&c.status!=='obsoleta')return false;
  return true;
}
function cardClass(c){if(c.status==='superada')return 'accepted';if(c.status==='fallida')return 'failed';if(c.status==='en_revision')return 'review';if(c.status==='obsoleta')return 'obsolete';if(c.status==='lista_para_probar')return 'available';if(c.status==='planificada'&&c.gate===S.current_gate)return 'unavailable next';return 'unavailable';}
function renderCatalog(){
  const cards=S.cards.filter(passFilter);
  if(!cards.length){$('catalog').innerHTML='<div class="notice">No hay tarjetas con estos filtros.</div>';return;}
  const groups=[];S.gates.forEach(g=>{if(g.technical)return;const cs=cards.filter(c=>c.gate===g.id);if(cs.length)groups.push([g,cs]);});
  $('catalog').innerHTML=groups.map(([g,cs])=>'<h3 class="section">'+g.id+' · '+esc(g.title)+' <span class="muted" style="text-transform:none;font-weight:400">— '+GLABEL[g.status]+'</span></h3><div class="grid">'+cs.map(c=>{
    return '<article class="card '+cardClass(c)+'" data-card="'+c.id+'"><div class="card-top"><span class="card-id">'+c.id+'</span><span class="state '+c.status+'">'+LABEL[c.status]+'</span></div><h4>'+esc(c.title)+'</h4><p>'+esc(c.description)+'</p><div class="card-meta"><span>'+esc(c.category_title)+'</span><span>·</span><span>'+c.gate+'</span>'+(c.status==='planificada'&&c.gate===S.current_gate?'<span>· siguiente gate</span>':'')+(c.blocking?'<span>· bloqueante</span>':'')+'</div></article>';
  }).join('')+'</div>').join('');
  document.querySelectorAll('[data-card]').forEach(el=>el.onclick=()=>openCard(el.dataset.card));
}
function deleteSessionKeepalive(sid){
  if(!sid)return Promise.resolve();
  try{
    return fetch('/rf/lab/api/realtime/sessions/'+encodeURIComponent(sid),
      {method:'DELETE',keepalive:true,cache:'no-store'}).catch(()=>{});
  }catch(e){return Promise.resolve();}
}
function stopRuntime(){
  rt.runId++;
  if(rt.timer){clearInterval(rt.timer);rt.timer=0;}
  if(rt.statusTimer){clearInterval(rt.statusTimer);rt.statusTimer=0;}
  if(rt.heartbeatTimer){clearInterval(rt.heartbeatTimer);rt.heartbeatTimer=0;}
  if(rt.reconnectTimer){clearTimeout(rt.reconnectTimer);rt.reconnectTimer=0;}
  rt.reconnecting=false;rt.reconnectAttempts=0;
  if(rt.ws){try{rt.ws.onclose=null;rt.ws.onerror=null;rt.ws.onmessage=null;rt.ws.close(1000,'stop');}catch(e){}rt.ws=null;}
  const sid=rt.sessionId;rt.sessionId=null;rt.leaseId=null;rt.runtimeId=null;
  rt.decoding=false;rt.pending=null;rt.droppedClient=0;rt.framesRecv=0;rt.framesPresented=0;
  rt.presentedSeq=0;rt.analyzedSeq=0;rt.generation=0;rt.lastMsgAt=0;rt.lastMeta=null;rt.lastPose=null;
  rt.recvTimes=[];rt.presentTimes=[];rt.ages=[];rt.inferMs=[];rt.stale=false;rt.error='';rt.serverStatus=null;rt.lastReport=null;rt.transport=null;
  rt.provider=null;rt.profile=null;rt.profileInfo=null;rt.camera=null;
  const fc=$('camf');if(fc){const fx=fc.getContext('2d');if(fx)fx.clearRect(0,0,fc.width,fc.height);}
  const ov=$('ovl');if(ov){const ctx=ov.getContext('2d');if(ctx)ctx.clearRect(0,0,ov.width,ov.height);}
  if(!sid)return Promise.resolve();
  try{
    return fetch('/rf/lab/api/realtime/sessions/'+encodeURIComponent(sid),
      {method:'DELETE',keepalive:true,cache:'no-store'}).catch(()=>{});
  }catch(e){return Promise.resolve();}
}
function stopBench(){
  const cleanup=stopRuntime();
  bench.runId++;
  if(bench.raf)cancelAnimationFrame(bench.raf);bench.raf=0;
  const fc=$('camf');if(fc){const fx=fc.getContext('2d');if(fx)fx.clearRect(0,0,fc.width,fc.height);}
  const ov=$('ovl');if(ov){const ctx=ov.getContext('2d');if(ctx)ctx.clearRect(0,0,ov.width,ov.height);}
  bench.mode=null;bench.camera=null;bench.lastOut='';
  bench.armTracker=null;bench.armState=null;bench.lastReport=null;
  return cleanup;
}
function closeDrawer(){stopBench();lastTest=null;$('drawer').classList.remove('on');$('scrim').classList.remove('on');currentCard=null;if(location.hash)history.replaceState(null,'',location.pathname+location.search);}
function setBadge(t){const b=$('badge');if(b)b.textContent=t;}
function showView(on,synthetic){const ph=$('ph'),fc=$('camf'),view=$('view');if(ph)ph.style.display=on?'none':'block';if(view){view.style.display=on?'block':'none';if(on)view.style.aspectRatio=synthetic?'16 / 9':'';}if(fc)fc.style.display=(on&&!synthetic)?'block':'none';}
function showBenchError(e){const out=$('bench-out');if(out)out.innerHTML='<div class="notice bad">'+esc(e.message||String(e))+'</div>';}
function cameraBadge(cam){return camSourceLabel(cam)+' · '+cam.name+' (cámara '+cam.id+')';}
function updateArmState(poses,now,scene,aspect){
  const B=window.JVBench;if(!B||!bench.armTracker)return;
  const pose=poses&&poses.length?poses[0]:null;
  bench.armState=bench.armTracker.update(pose,now,{scene:scene,aspect:aspect});
}
function windowCount(times, now){const cut=now-1000;while(times.length&&times[0]<cut)times.shift();return times.length;}
/* Convierte las articulaciones del servidor (dict por nombre) a la lista de
 * puntos que entiende JVBench (indices MediaPipe 0..32, con visibility=q). */
const MP_INDEX={nose:0,left_eye:2,right_eye:5,left_ear:7,right_ear:8,left_shoulder:11,right_shoulder:12,left_elbow:13,right_elbow:14,left_wrist:15,right_wrist:16,left_hip:23,right_hip:24,left_knee:25,right_knee:26,left_ankle:27,right_ankle:28};
function jointsToPose(joints){
  if(!joints||typeof joints!=='object')return [];
  const pose=[];
  let any=false;
  Object.keys(MP_INDEX).forEach(name=>{
    const j=joints[name];if(!j)return;
    if(j.visible&&typeof j.x==='number'&&typeof j.y==='number'){
      pose[MP_INDEX[name]]={x:j.x,y:j.y,z:0,visibility:(typeof j.q==='number'?j.q:0.5),presence:(typeof j.q==='number'?j.q:0.5)};
      any=true;
    }
  });
  return any?[pose]:[];
}
async function startCamera(){
  const sel=$('cam-select');const key=sel?sel.value:selectedCameraKey;
  if(!key){const out=$('bench-out');if(out)out.innerHTML='<div class="notice warn">Selecciona primero una cámara del desplegable.</div>';return;}
  await stopBench();const run=rt.runId;
  setBadge('Actualizando catálogo de cámaras…');
  try{
    await loadCameraCatalog();
    if(run!==rt.runId)return;
    if(currentCard&&currentCard.source==='camera')renderCameraControls();
    const cam=findCamera(key);
    if(!cam)throw new Error('La cámara seleccionada ya no está encendida o disponible. Elige otra.');
    saveSelectedCamera(cam.key);
    const out=$('bench-out');if(out)out.innerHTML='<div class="muted small">Solicitando sesión de percepción en el servidor (JosVision Runtime + proveedor real)…</div>';
    if(!$('camf')||!$('ovl'))return;
    showView(true,false);
    /* El navegador solo pide la IDENTIDAD de la camara. El servidor resuelve
     * la URL interna, captura, infiere con el modelo real y publica JVR1. */
    let resp;
    try{
      resp=await api('/api/realtime/sessions',{method:'POST',body:JSON.stringify({
        camera:{source:cam.source,instance:cam.instance,id:cam.id,name:cam.name},
        profile:'GENERAL_REALTIME',provider:'auto'})});
    }catch(e){
      if(run!==rt.runId)return;
      stopRuntime();setBadge('Runtime no disponible');
      showBenchError(new Error('No se pudo iniciar la percepción en servidor: '+((e&&e.message)||e)+'. No hay inferencia alternativa en el navegador.'));
      return;
    }
    if(run!==rt.runId)return;
    const s=resp.session||{};
    rt.sessionId=s.session_id||null;rt.leaseId=s.lease_id||s.session_id||null;rt.runtimeId=s.runtime_id||null;
    rt.camera=cam;rt.provider=s.provider||null;
    rt.profile=s.profile_id||'GENERAL_REALTIME';rt.profileInfo=null;rt.transport=s.transport||null;
    rt.heartbeatMs=Math.max(500,Math.round(Number(s.heartbeat_interval_s||2)*1000));
    rt.leaseTtlMs=Math.max(1500,Math.round(Number(s.ttl_s||6)*1000));
    rt.framesRecv=0;rt.framesPresented=0;rt.presentedSeq=0;rt.analyzedSeq=0;rt.generation=0;
    rt.recvTimes=[];rt.presentTimes=[];rt.ages=[];rt.inferMs=[];rt.droppedClient=0;rt.stale=false;rt.error='';rt.lastMeta=null;rt.lastPose=null;
    bench.mode='runtime';bench.camera=cam;bench.lastOut='';bench.startedAt=performance.now();bench.lastReport=null;
    bench.armTracker=window.JVBench?window.JVBench.createArmTracker():null;bench.armState=null;
    lastTest={mode:'camera',camera:{source:cam.source,instance:cam.instance,id:cam.id,name:cam.name}};
    openRuntimeSocket(run,cam,s);
    startLeaseHeartbeat(run,cam);
    /* Vigilancia de vigencia: si el runtime deja de publicar, la percepcion
     * vigente se invalida y la superposicion se limpia (nunca datos viejos). */
    rt.timer=setInterval(()=>{
      if(run!==rt.runId)return;
      const silent=rt.lastMsgAt?performance.now()-rt.lastMsgAt:0;
      if(!rt.lastMsgAt&&performance.now()-bench.startedAt>8000)markRuntimeStale(run,'Sin mensajes JVR1 del servidor en 8 s.');
      else if(rt.lastMsgAt&&silent>1200)markRuntimeStale(run,'Sin percepcion nueva ('+Math.round(silent)+' ms). Estado vigente invalidado.');
      else if(rt.stale&&rt.lastMsgAt&&silent<600)rt.stale=false;
    },250);
    rt.statusTimer=setInterval(()=>{refreshRuntimeStatus(run);},1000);
    refreshRuntimeStatus(run);
  }catch(e){
    if(run!==rt.runId)return;
    stopRuntime();setBadge('No se pudo iniciar la prueba');showBenchError(e);
  }
}
async function refreshRuntimeStatus(run){
  if(run!==rt.runId||!rt.sessionId)return;
  try{rt.serverStatus=await api('/api/realtime/sessions/'+encodeURIComponent(rt.sessionId));}catch(e){}
}
function runtimeSocketUrl(t){
  const proto=location.protocol==='https:'?'wss:':'ws:';
  const lease=(t.lease_id||rt.leaseId||'');
  const rid=(t.runtime_id||rt.runtimeId||'');
  return proto+'//'+location.host+(t.ws_path||'/rf/lab/ws')+'?channel='+encodeURIComponent(t.channel)+'&lease_id='+encodeURIComponent(lease)+'&runtime_id='+encodeURIComponent(rid)+'&mode=video&token='+encodeURIComponent(t.ticket);
}
function openRuntimeSocket(run,cam,s){
  const t=s.transport||{};
  if(!t.channel||!t.ticket){stopRuntime();setBadge('Sin transporte');showBenchError(new Error('El servidor no devolvió el canal JVR1 de la sesión.'));return;}
  rt.transport=t;
  const ws=new WebSocket(runtimeSocketUrl(t));ws.binaryType='arraybuffer';rt.ws=ws;
  setBadge(rt.reconnecting?'Reconectando transporte JVR1…':'Conectando transporte JVR1…');
  ws.onopen=()=>{if(run!==rt.runId)return;rt.reconnecting=false;rt.reconnectAttempts=0;if(rt.reconnectTimer){clearTimeout(rt.reconnectTimer);rt.reconnectTimer=0;}try{ws.send(JSON.stringify({type:'hello'}));}catch(e){}setBadge(cameraBadge(cam)+' · JVR1');};
  ws.onmessage=(ev)=>{
    if(run!==rt.runId)return;
    if(typeof ev.data==='string')return;
    handleJvr1(ev.data,run);
  };
  ws.onclose=(ev)=>{
    if(run!==rt.runId||rt.ws!==ws)return;
    rt.ws=null;
    scheduleRuntimeReconnect(run,cam,'Transporte JVR1 cerrado ('+(ev&&ev.code)+' '+(ev&&ev.reason||'')+')');
  };
  ws.onerror=()=>{
    if(run!==rt.runId||rt.ws!==ws)return;
    rt.ws=null;
    scheduleRuntimeReconnect(run,cam,'Error de transporte JVR1');
  };
}
function scheduleRuntimeReconnect(run,cam,msg){
  if(run!==rt.runId)return;
  if(rt.reconnecting&&rt.reconnectTimer)return;
  rt.error=msg;rt.stale=true;rt.lastMeta=null;rt.lastPose=null;
  clearOverlay();renderRuntimeHud(null);
  const attempt=rt.reconnectAttempts+1;
  if(attempt>8){markRuntimeDisconnected(run,msg+' · sin recuperación tras reintentos');return;}
  rt.reconnecting=true;rt.reconnectAttempts=attempt;
  const delay=Math.min(250*attempt,2500);
  setBadge('Reconectando JVR1 ('+attempt+'/8)…');
  if(rt.reconnectTimer)clearTimeout(rt.reconnectTimer);
  rt.reconnectTimer=setTimeout(()=>{rt.reconnectTimer=0;reconnectRuntimeSocket(run,cam).catch(()=>{});},delay);
}
async function reconnectRuntimeSocket(run,cam){
  if(run!==rt.runId)return;
  let t=null;
  if(rt.sessionId){
    try{
      const out=await api('/api/realtime/sessions/'+encodeURIComponent(rt.sessionId)+'/ticket',{method:'POST',body:'{}'});
      t=(out&&out.transport)||null;
    }catch(e){t=null;}
  }
  if(run!==rt.runId)return;
  if(t&&t.channel&&t.ticket){
    rt.transport=Object.assign({},rt.transport||{ws_path:'/rf/lab/ws'},t,{ws_path:(rt.transport&&rt.transport.ws_path)||'/rf/lab/ws'});
    openRuntimeSocket(run,cam,{transport:rt.transport});
    return;
  }
  // La lease/sesion ya no existe en el servidor: se recrea para la misma camara.
  try{
    const resp=await api('/api/realtime/sessions',{method:'POST',body:JSON.stringify({
      camera:{source:cam.source,instance:cam.instance,id:cam.id,name:cam.name},
      profile:rt.profile||'GENERAL_REALTIME',provider:'auto'})});
    if(run!==rt.runId)return;
    const s=resp.session||{};
    rt.sessionId=s.session_id||null;rt.leaseId=s.lease_id||s.session_id||null;rt.runtimeId=s.runtime_id||null;
    rt.provider=s.provider||rt.provider;
    rt.profile=s.profile_id||rt.profile;rt.transport=s.transport||null;
    rt.heartbeatMs=Math.max(500,Math.round(Number(s.heartbeat_interval_s||2)*1000));
    rt.leaseTtlMs=Math.max(1500,Math.round(Number(s.ttl_s||6)*1000));
    if(!rt.transport||!rt.transport.channel||!rt.transport.ticket)throw new Error('sesión sin transporte');
    rt.generation=0;rt.presentedSeq=0;rt.analyzedSeq=0;
    openRuntimeSocket(run,cam,{transport:rt.transport});
    startLeaseHeartbeat(run,cam);
  }catch(e){
    if(run!==rt.runId)return;
    rt.reconnecting=false;
    scheduleRuntimeReconnect(run,cam,(e&&e.message)||'No se pudo recuperar la sesión JVR1');
  }
}
function startLeaseHeartbeat(run,cam){
  if(run!==rt.runId||!rt.sessionId)return;
  if(rt.heartbeatTimer){clearInterval(rt.heartbeatTimer);rt.heartbeatTimer=0;}
  rt.heartbeatTimer=setInterval(()=>{leaseHeartbeatTick(run,cam).catch(()=>{});},Math.max(500,rt.heartbeatMs||2000));
}
async function leaseHeartbeatTick(run,cam){
  if(run!==rt.runId||!rt.sessionId)return;
  let out=null;
  try{
    out=await api('/api/realtime/sessions/'+encodeURIComponent(rt.sessionId)+'/heartbeat',{method:'POST',body:'{}'});
  }catch(e){out=null;}
  if(run!==rt.runId)return;
  if(out&&out.lease){
    const l=out.lease;
    if(l.expires_at_s)rt.leaseExpiresAt=l.expires_at_s;
    if(l.ticket&&rt.transport){rt.transport.ticket=l.ticket;}
    return;
  }
  // Lease expirada o servicio caido: renovar ticket y, si ya no existe, recrear.
  if(!rt.reconnecting)await reconnectRuntimeSocket(run,cam).catch(()=>{});
}
function markRuntimeDisconnected(run,msg){
  if(run!==rt.runId)return;
  rt.reconnecting=false;
  if(rt.reconnectTimer){clearTimeout(rt.reconnectTimer);rt.reconnectTimer=0;}
  rt.error=msg;rt.stale=true;rt.lastMeta=null;rt.lastPose=null;
  clearOverlay();
  renderRuntimeHud(null);
  setBadge('Desconectado');
}
function markRuntimeStale(run,msg){
  if(run!==rt.runId||rt.stale)return;
  rt.stale=true;rt.error=msg;
  clearOverlay();
  renderRuntimeHud(rt.lastMeta);
  setBadge('Percepción sin actualizar');
}
function clearOverlay(){
  const ov=$('ovl');if(ov){const ctx=ov.getContext('2d');if(ctx)ctx.clearRect(0,0,ov.width,ov.height);}
}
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
function handleJvr1(buffer,run){
  const parsed=parseJvr1(buffer);
  if(!parsed)return;
  const msg={meta:parsed.meta,payload:parsed.payload,recvMs:performance.now()};
  rt.framesRecv++;rt.lastMsgAt=performance.now();
  rt.recvTimes.push(performance.now());if(rt.recvTimes.length>240)rt.recvTimes.shift();
  /* Backpressure: como maximo un fotograma pendiente (el mas reciente). */
  if(rt.decoding){rt.pending=msg;rt.droppedClient++;return;}
  presentJvr1(msg,run);
}
async function presentJvr1(msg,run){
  rt.decoding=true;
  try{
    const meta=msg.meta||{};const frame=meta.frame||{};
    if(run!==rt.runId)return;
    const gen=Number(frame.generation||0);
    if(gen&&rt.generation&&gen<rt.generation){rt.droppedClient++;return;} // generacion anterior
    const sessId=frame.session_id;
    if(rt.runtimeId&&sessId&&sessId!==rt.runtimeId){rt.droppedClient++;return;} // otro runtime
    if(gen)rt.generation=gen;
    const bmp=await createImageBitmap(new Blob([msg.payload],{type:'image/jpeg'}));
    if(run!==rt.runId||!$('camf')||!$('ovl')){try{bmp.close();}catch(e){}return;}
    const fc=$('camf'),ov=$('ovl');
    if(fc.width!==bmp.width)fc.width=bmp.width;if(fc.height!==bmp.height)fc.height=bmp.height;
    if(ov.width!==bmp.width)ov.width=bmp.width;if(ov.height!==bmp.height)ov.height=bmp.height;
    /* Imagen y postura del MISMO mensaje: se dibujan juntas en este paso. */
    fc.getContext('2d',{alpha:false}).drawImage(bmp,0,0,bmp.width,bmp.height);
    const pose=jointsToPose(meta.pose&&meta.pose.joints);
    rt.lastPose=pose;rt.lastMeta=meta;
    const ctx=ov.getContext('2d');ctx.clearRect(0,0,ov.width,ov.height);
    if(meta.pose&&meta.pose.status!=='no_subject'&&pose.length){
      const B=window.JVBench;
      if(B){pose.forEach(p=>drawPose(ctx,p,ov.width,ov.height,currentCard?currentCard.id:'',B));}
    }
    try{bmp.close();}catch(e){}
    const seq=Number(frame.seq||0);
    if(seq){rt.presentedSeq=seq;rt.analyzedSeq=seq;}
    rt.framesPresented++;
    const now=performance.now();rt.presentTimes.push(now);if(rt.presentTimes.length>240)rt.presentTimes.shift();
    const ageMs=Number(frame.t_recv_us&&meta.t_pub_us?Math.max(0,(meta.t_pub_us-frame.t_recv_us)/1000):0);
    rt.ages.push(ageMs);if(rt.ages.length>240)rt.ages.shift();
    const infMs=(rt.serverStatus&&rt.serverStatus.snapshot&&rt.serverStatus.snapshot.processing&&rt.serverStatus.snapshot.processing.inference_p50_ms);
    if(typeof infMs==='number'){rt.inferMs.push(infMs);if(rt.inferMs.length>240)rt.inferMs.shift();}
    rt.stale=false;rt.error='';
    /* Confirmacion de presentacion (sellada por el servidor al recibirla). */
    if(rt.ws&&rt.ws.readyState===1){
      try{rt.ws.send(JSON.stringify({type:'present',seq:seq,frame_id:frame.frame_id||'',session_id:rt.sessionId,
        t_client_ms:Math.round(now),status:(meta.pose&&meta.pose.status)||'',generation:gen}));}catch(e){}
    }
    if(bench.armTracker&&currentCard&&(currentCard.id==='PER-04'||currentCard.id==='PER-05')&&pose.length){
      try{updateArmState(pose,now,{status:(meta.pose&&meta.pose.status)||'ok'},ov.width/Math.max(1,ov.height));}catch(e){}
    }
    renderRuntimeHud(meta);
  }catch(e){
    rt.error='Fallo al presentar el fotograma: '+((e&&e.message)||e);
  }finally{
    rt.decoding=false;
    if(rt.pending){const p=rt.pending;rt.pending=null;presentJvr1(p,run);}
  }
}
function renderRuntimeHud(meta){
  const out=$('bench-out');if(!out)return;
  const B=window.JVBench||{};
  const now=performance.now();
  const recvFps=windowCount(rt.recvTimes||[],now);
  const presFps=windowCount(rt.presentTimes||[],now);
  const srv=(rt.serverStatus&&rt.serverStatus.metrics)||{};
  const snap=(rt.serverStatus&&rt.serverStatus.snapshot)||{};
  const prof=rt.profileInfo||B.GENERAL_REALTIME_PROFILE||{id:'GENERAL_REALTIME',version:'general-realtime/1',maxP95Ms:100,minAnalyzedFps:20};
  const cam=rt.camera||{};
  const p=rt.provider||{};
  const frame=(meta&&meta.frame)||{};
  const pose=(meta&&meta.pose)||{};
  const inf=(srv.p95_ms!=null?srv:{});
  const s=B.summarizeLatency?B.summarizeLatency(rt.ages||[]):{n:0,p50:0,p95:0,p99:0,max:0};
  const analyzedFps=(typeof srv.analyzed_fps==='number')?srv.analyzed_fps:null;
  const visualFps=(typeof srv.visual_fps==='number')?srv.visual_fps:null;
  const seqOk=rt.presentedSeq>0&&rt.presentedSeq===rt.analyzedSeq&&!rt.stale;
  let h='';
  h+='<div class="bench-hud'+(rt.stale?' susp':'')+'"><b>ESTADO LAT-01: '+(rt.stale?'SIN PERCEPCIÓN VIGENTE':'Runtime JVR1 activo')+'</b>';
  if(rt.error)h+='<div class="notice bad">'+esc(rt.error)+'</div>';
  if(meta){
    const st=pose.status||'—';
    h+='<div class="bench-line">'+(seqOk?'✓ Imagen y postura del mismo fotograma (seq '+rt.presentedSeq+', frame '+esc(frame.frame_id||'')+')':'⚠ SINCRONÍA: imagen seq '+rt.presentedSeq+' / análisis '+rt.analyzedSeq)+' · generación '+rt.generation+'</div>';
    h+='<div class="bench-line">Pose servidor: <b>'+esc(st)+'</b>'+(pose.reason?' ('+esc(pose.reason)+')':'')+' · calidad '+(pose.quality!=null?esc(Number(pose.quality).toFixed(2)):'—')+' · entrada '+(frame.seq||'—')+'</div>';
  }else{
    h+='<div class="bench-line">Esperando el primer mensaje JVR1 del servidor…</div>';
  }
  h+='<div class="rt-grid">'+
    '<div class="rt-cell"><h5>Fuente</h5><div>'+esc(camSourceLabel(cam)+' · '+(cam.name||'—'))+' (# '+esc(cam.id||'—')+', instancia '+esc(cam.instance||'—')+')</div>'+
    '<div><span class="rt-k">Frames JVR1 recibidos:</span> '+rt.framesRecv+' · <span class="rt-k">mostrados:</span> '+rt.framesPresented+' · <span class="rt-k">descartados cliente:</span> '+rt.droppedClient+'</div>'+
    '<div><span class="rt-k">FPS recibidos:</span> '+recvFps+' · <span class="rt-k">mostrados:</span> '+presFps+' · <span class="rt-k">servidor analizados:</span> '+(analyzedFps!=null?analyzedFps.toFixed(1):'—')+'</div></div>'+
    '<div class="rt-cell"><h5>Procesamiento (SERVIDOR)</h5><div><span class="rt-k">Proveedor:</span> '+esc(p.name||'—')+(p.is_real?' (REAL)':' (NO REAL)')+' · <span class="rt-k">modelo:</span> '+esc(p.model||'—')+'</div>'+
    '<div><span class="rt-k">Hardware:</span> '+esc(p.hardware||'—')+' · <span class="rt-k">hash:</span> '+esc(String(p.model_hash||'').slice(0,12)||'—')+'</div>'+
    '<div><span class="rt-k">Inferencia p50/p95:</span> '+(snap.processing&&snap.processing.inference_p50_ms!=null?snap.processing.inference_p50_ms:'—')+' / '+(snap.processing&&snap.processing.inference_p95_ms!=null?snap.processing.inference_p95_ms:'—')+' ms</div></div>'+
    '<div class="rt-cell"><h5>Latencia (tramo servidor→navegador)</h5><div><span class="rt-k">Edad servidor→cliente:</span> p50 '+s.p50+' · p95 '+s.p95+' ms</div>'+
    '<div><span class="rt-k">Interna (servidor) p50/p95:</span> '+(srv.p50_ms!=null?srv.p50_ms:'—')+' / '+(srv.p95_ms!=null?srv.p95_ms:'—')+' ms</div>'+
    '<div><span class="rt-k">Latencia física completa:</span> <b>SIN MEDIR</b> (requiere calibración externa)</div></div>'+
    '<div class="rt-cell"><h5>Cumplimiento</h5><div><span class="rt-k">Perfil:</span> '+esc(prof.id||rt.profile)+' · '+(srv.profile_satisfied?'SATISFECHO':'NO SATISFECHO / midiendo')+'</div>'+
    '<div><span class="rt-k">Sesión:</span> <span class="mono">'+esc(rt.sessionId||'—')+'</span></div>'+
    '<div><span class="rt-k">Visual (confirmación navegador) FPS:</span> '+(visualFps!=null?visualFps.toFixed(1)+' (no es prueba física)':'—')+'</div></div>'+
    '</div>';
  h+='<div class="bench-line muted small">Transporte: WebSocket binario JVR1 · la inferencia y la captura ocurren en el servidor · sin inferencia en el navegador.</div></div>';
  if(h!==bench.lastOut){out.innerHTML=h;bench.lastOut=h;}
  rt.lastReport={
    card:'LAT-01',at:new Date().toISOString(),runtimeSessionId:rt.sessionId,
    camera:rt.camera?{source:rt.camera.source,instance:rt.camera.instance,id:rt.camera.id,name:rt.camera.name}:null,
    transport:{protocol:'JVR1',path:rt.transport&&rt.transport.ws_path,channel:rt.transport&&rt.transport.channel,mode:'video'},
    provider:rt.provider?{name:rt.provider.name,is_real:rt.provider.is_real,model:rt.provider.model,model_hash:rt.provider.model_hash,hardware:rt.provider.hardware}:null,
    profile:{id:rt.profile},
    client:{frames_received:rt.framesRecv,frames_presented:rt.framesPresented,dropped_client:rt.droppedClient,
      presented_seq:rt.presentedSeq,analyzed_seq:rt.analyzedSeq,generation:rt.generation,stale:rt.stale,error:rt.error,
      recv_fps:recvFps,pres_fps:presFps,known_age_ms:s},
    server_metrics:srv,server_snapshot_present:!!snap.processing,sync_ok:seqOk,
    physical_latency:'SIN MEDIR',browser_mediapipe_used:false,http_frames_requests:0,
  };
}
function startSynthetic(){
  if(!window.JVBench){setBadge('No se pudo cargar bench.js');return;}
  stopBench();
  const c=$('ovl');if(!c)return;
  showView(true,true);
  c.width=640;c.height=360;
  bench.mode='synthetic';bench.t0=performance.now();bench.fps=[];bench.last=0;bench.lastOut='';
  bench.armTracker=window.JVBench?window.JVBench.createArmTracker():null;bench.armState=null;bench.startedAt=performance.now();
  lastTest={mode:'synthetic'};
  setBadge('Escena sintética (sin cámara)');
  bench.raf=requestAnimationFrame(tick);
}
function tick(now){
  /* La escena sintetica es solo diagnostico del banco; las camaras reales las
   * consume el runtime del servidor por WebSocket JVR1 (presentJvr1). */
  if(bench.mode==='synthetic'&&window.JVBench){
    const f=JVBench.syntheticFrame((now-bench.t0)/1000);
    const prev=bench.last;bench.last=now;bench.fps.push(now);bench.frames++;
    const scene=JVBench.classifyScene(f.poses);updateArmState(f.poses,now,scene,16/9);
    renderBench(f.poses,now,true,f.note,prev?now-prev:0);
  }
  if(bench.mode)bench.raf=requestAnimationFrame(tick);
}
function sceneText(s){
  if(s.status==='ok')return 'Escena válida: una persona completa y fiable.';
  if(s.reason==='no_subject')return 'No se ve a ninguna persona (no_subject): no se evalúa.';
  if(s.reason==='multiple_persons')return 'Hay '+s.persons+' personas: la escena no es válida (multiple_persons).';
  if(s.reason==='body_cut')return 'Cuerpo cortado o punto en el borde del encuadre (body_cut): aléjate o recoloca la cámara para que quepa el cuerpo completo.';
  if(s.reason==='low_quality')return 'Puntos de poca confianza (low_quality): mejora la luz o el encuadre.';
  return '';
}
function drawLabel(ctx,text,x,y,color,W){
  ctx.save();ctx.translate(Math.min(Math.max(x,36),W-36),y);
  ctx.textAlign='center';ctx.textBaseline='bottom';ctx.lineWidth=4;ctx.strokeStyle='rgba(5,10,16,.9)';
  ctx.strokeText(text,0,0);ctx.fillStyle=color;ctx.fillText(text,0,0);ctx.restore();
}
function drawPose(ctx,pose,W,H,cardId,B){
  if(!Array.isArray(pose))return;
  const q=B.MIN_VISIBILITY,ok=p=>B.reliable(p,q);
  ctx.lineWidth=Math.max(2,W/300);
  B.SKELETON.forEach(e=>{
    const a=pose[e[0]],b=pose[e[1]];if(!a||!b||!ok(a)||!ok(b))return;
    ctx.strokeStyle='#38bdf8';ctx.globalAlpha=.9;ctx.beginPath();ctx.moveTo(a.x*W,a.y*H);ctx.lineTo(b.x*W,b.y*H);ctx.stroke();ctx.globalAlpha=1;
  });
  B.CORE.forEach(i=>{
    const p=pose[i];if(!p)return;const x=p.x*W,y=p.y*H;
    ctx.beginPath();ctx.arc(x,y,Math.max(3,W/170),0,Math.PI*2);
    if(ok(p)){const s=B.sideOf(i);ctx.fillStyle=s==='left'?'#22c55e':(s==='right'?'#f59e0b':'#38bdf8');ctx.fill();}
    else{ctx.strokeStyle='#94a3b8';ctx.lineWidth=2;ctx.setLineDash([4,4]);ctx.stroke();ctx.setLineDash([]);}
  });
  if(cardId==='PER-03'){
    ctx.font='bold '+Math.max(12,Math.round(W/55))+'px system-ui';
    [11,12,15,16].forEach(i=>{
      const p=pose[i];if(!p||!ok(p))return;
      const lab=B.sideLabel(i);if(!lab)return;
      const color=B.sideOf(i)==='left'?'#86efac':'#fcd34d';
      drawLabel(ctx,lab,p.x*W,p.y*H-Math.max(8,H/60),color,W);
    });
  }
}
function renderBench(poses,now,synthetic,note,ageMs){
  const c=$('ovl');if(!c)return;const B=window.JVBench;if(!B)return;
  const ctx=c.getContext('2d'),W=c.width,H=c.height;
  ctx.clearRect(0,0,W,H);
  if(synthetic){ctx.fillStyle='#071019';ctx.fillRect(0,0,W,H);}
  const scene=B.classifyScene(poses);
  poses.forEach(p=>drawPose(ctx,p,W,H,currentCard?currentCard.id:'',B));
  bench.fps=bench.fps.filter(x=>now-x<1000);
  const fps=bench.fps.length;
  const nowPerf=typeof performance!=='undefined'?performance.now():0;
  const inputFps=windowCount(bench.inputTimes,nowPerf);
  const presentedFps=windowCount(bench.presentedTimes,nowPerf);
  const analyzedFps=windowCount(bench.analyzedTimes,nowPerf);
  const rc=poses.length?B.reliableCount(poses[0]):{reliable:0,total:B.CORE.length};
  const id=currentCard?currentCard.id:'';
  let h='';
  if(bench.camera&&!synthetic)h+='<div class="bench-line">Cámara: '+esc(cameraBadge(bench.camera))+'</div>';
  if(synthetic&&note)h+='<div class="bench-line">Escena sintética: '+esc(note)+'</div>';
  h+='<div class="bench-hud'+(scene.status==='ok'?'':' susp')+'"><b>ESTADO: '+(scene.status==='ok'?'OK':'SUSPENDIDO ('+scene.reason+')')+'</b><div class="bench-line">'+esc(sceneText(scene))+'</div></div>';
  if(id==='PER-01')h+='<div class="bench-big">Personas detectadas: '+scene.persons+(scene.reason==='multiple_persons'?' → escena NO válida':(scene.persons===0?' → no hay persona':' → una persona'))+'</div>';
  if(id==='PER-02')h+='<div class="bench-line">Puntos fiables: '+rc.reliable+'/'+rc.total+' · los dudosos (q &lt; 0,5) se dibujan gris hueco y no se inventan.</div>';
  if(id==='PER-03')h+='<div class="bench-line">IZQ (verde) / DER (naranja) = lado anatómico de la persona, no el lado de la pantalla.</div>';
  if(id==='PER-04'&&bench.armState){
    const a=bench.armState;
    const sideText=(s,label)=>{const x=a[s],m=x.metrics||{};return label+': '+(m.usable?(m.cls+' ('+x.phase+(x.confirmed?' · confirmado':'')+', h='+(m.h_rel==null?'—':m.h_rel)+')'):('no usable ('+(m.reason||'sin dato')+')'));};
    const open=(a.left.confirmed?'IZQ ':'')+(a.right.confirmed?'DER':'');
    h+='<div class="bench-big">'+esc(sideText('left','Brazo IZQ'))+' · '+esc(sideText('right','Brazo DER'))+'</div>';
    h+='<div class="bench-line">Episodios abiertos: '+(open.trim()||'ninguno')+' · un brazo es raised cuando la muñeca supera el hombro con histéresis relativa a la separación de hombros.</div>';
  }
  if(id==='PER-05'&&bench.armState){
    const a=bench.armState,evs=a.allEvents||[];
    const phaseLbl={confirmed:'confirmado',closed:'cerrado'};
    const timeline=evs.slice(-8).map(e=>{const side=e.side==='left'?'IZQ':'DER';const rel=((e.at-(bench.startedAt||e.at))/1000).toFixed(2)+'s';return side+' '+phaseLbl[e.phase]+(e.reason?' ('+e.reason+')':'')+' @'+rel;}).join(' · ');
    const open=(a.left.confirmed?'IZQ ':'')+(a.right.confirmed?'DER':'');
    h+='<div class="bench-line">Episodios abiertos: '+(open.trim()||'ninguno')+'</div>';
    h+='<div class="bench-line">Cronología: '+esc(timeline||'sin episodios todavía (mantén un brazo levantado > 150 ms)')+'</div>';
  }
  if(id==='LAT-01'&&!synthetic){h+='<div class="notice">LAT-01 se representa con el consumidor JVR1 del servidor (no con la escena sintética).</div>';}
  h+='<div class="bench-line muted small">FPS analizados: '+fps+' · edad conocida: '+Math.max(0,Math.round(ageMs||0))+' ms · puntos visibles: '+rc.reliable+'/'+rc.total+'</div>';
  if(h!==bench.lastOut){const out=$('bench-out');if(out)out.innerHTML=h;bench.lastOut=h;}
}
function renderAttempts(card){
  const atts=(S.attempts||[]).filter(a=>a.card_id===card.id).slice(0,8);
  if(!atts.length)return '<div class="muted small">Todavía no hay intentos registrados para esta tarjeta.</div>';
  return atts.map(a=>{
    const v=a.validation;
    const vHtml=v?('<div class="small '+(v.eligible?'rt-ok':'rt-warn')+'">Validación servidor: '+(v.eligible?'ELEGIBLE':'NO ELEGIBLE'+(v.reasons&&v.reasons.length?' ('+esc(v.reasons.join(', '))+')':''))+'</div>'):'';
    return '<div class="attempt"><div class="row"><b>'+esc(a.outcome==='passed'?'Resultado esperado observado':'Resultado NO observado')+'</b><span class="spacer"></span><span class="muted small">'+esc(dt(a.created_at))+'</span></div>'+(a.camera?'<div class="small">Cámara: '+esc(camSourceLabel(a.camera)+' · '+a.camera.name+' (id '+a.camera.id+')')+'</div>':'')+(a.mode==='synthetic'?'<div class="small muted">Prueba con esqueleto sintético (sin cámara)</div>':'')+vHtml+(a.notes?'<div class="small">'+esc(a.notes)+'</div>':'')+'<div class="muted small mono">'+esc(a.revision.slice(0,12)||'sin revisión')+' · '+esc(a.id)+'</div></div>';
  }).join('');
}
function stageFor(card){
  if(card.source==='camera'){const syn=card.id==='LAT-01'?'':'<button class="btn ghost" id="syn-start">✨ Esqueleto sintético</button>';const latCalLink=card.id==='LAT-01'?'<a class="btn ghost" href="/rf/lab/calibrate" target="_blank" rel="noopener" style="text-decoration:none">📐 Calibrar pantalla de latencia</a>':'';return '<div class="stage" id="stage"><div class="stage-placeholder" id="ph"><div class="big">📷</div><b>Percepción en el servidor (JosVision Runtime)</b><div class="small">Elige una cámara autorizada y pulsa Iniciar prueba. El servidor resuelve la cámara, captura e infiere con el modelo real de pose y envía imagen + postura en el mismo mensaje binario JVR1 por WebSocket persistente. El navegador solo representa lo que recibe: no ejecuta MediaPipe ni descarga fotogramas por HTTP.'+(card.id==='LAT-01'?' LAT-01 exige cámara real y proveedor real; la imagen y el esqueleto mostrados pertenecen al mismo fotograma.':' También puedes ejecutar una escena sintética sin cámara.')+'</div></div><div class="view" id="view"><canvas id="camf" class="frame" aria-label="Fotograma analizado de la cámara seleccionada"></canvas><canvas id="ovl"></canvas></div><span class="stage-badge" id="badge">Cámara detenida</span></div><div class="stage-actions"><select id="cam-select" aria-label="Cámara del proyecto" disabled><option>Cargando cámaras…</option></select>'+latCalLink+'<button class="btn" id="cam-start" disabled>▶ Iniciar prueba</button><button class="btn ghost" id="cam-stop">■ Detener</button>'+syn+'<button class="btn ghost" id="lat-export" style="display:none">⬇ Exportar informe</button></div><div id="cam-status" class="muted small"></div><div id="bench-out"></div>';}
  if(card.source==='video')return '<div class="stage"><div class="stage-placeholder"><div class="big">🎞️</div><b>Escena de vídeo</b><div class="small">Banco de vídeo previsto para esta capacidad. Reproduce una toma de laboratorio o guía una toma en directo desde esta misma tarjeta cuando el gate se habilite.</div></div></div>';
  return '<div class="stage"><div class="stage-placeholder"><div class="big">✨</div><b>Escena interactiva / simulación</b><div class="small">El banco de esta capacidad se conectará aquí con la escena, los controles y el resultado en vivo correspondientes. La prueba siempre conservará instrucciones, casos negativos y evidencia.</div></div></div>';
}
function decisionArea(card){
  if(card.status==='superada'){
    const d=card.decision||{};return '<div class="notice ok"><b>Aprobación manual vigente</b><br>'+esc(dt(d.created_at))+' · '+esc(d.note||'Sin observaciones')+'</div>';
  }
  if(S.global_blocked)return '<div class="notice bad">El desarrollo está detenido globalmente por el rechazo de '+esc((S.failure||{}).card_id||'una tarjeta')+'. Corrige y vuelve a preparar el gate desde OpenCode.</div>';
  if(card.status==='en_revision'){
    return '<div class="divider"></div><h3>Decisión humana</h3><div class="notice warn">Hay un intento pendiente. Aprueba solo si has observado con tus propios ojos el resultado esperado y los casos negativos.</div><textarea id="decision-note" placeholder="Observaciones de la prueba (opcional pero recomendable)"></textarea><div class="choice" style="margin-top:10px"><button class="btn ok" id="approve">✓ Aprobar tarjeta</button><button class="btn bad" id="reject">✕ Rechazar tarjeta</button></div>';
  }
  if(card.status==='lista_para_probar'||card.status==='obsoleta'){
    const extra=card.id==='LAT-01'?'<div class="notice warn" style="margin-top:8px">LAT-01 se valida en el <b>servidor</b>: exige cámara real, sesión de runtime creada por el servidor, métricas suficientes, revisión vigente, sin diagnósticos bloqueantes y latencia física medida. La calibración física ahora puede hacerse en bucle con la propia pantalla desde el botón «📐 Calibrar pantalla de latencia» (método <span class="mono">screen_loopback_flash</span>); una calibración física válida cubre <span class="mono">source_timing_unknown</span>. Un resultado negativo se puede registrar aunque el motor no llegue al objetivo.</div>':'';
    return '<div class="divider"></div><h3>Registrar el intento</h3><div class="choice"><label><input type="radio" name="outcome" value="passed" checked> He observado el resultado esperado</label><label><input type="radio" name="outcome" value="failed"> No se ha cumplido</label></div><textarea id="attempt-note" placeholder="Describe lo que has visto, cámara/entorno y cualquier incidencia"></textarea>'+extra+'<div style="margin-top:10px"><button class="btn" id="record-attempt">Registrar intento</button></div><div class="muted small" style="margin-top:8px">Después del intento podrás aprobar o rechazar la tarjeta. Aprobar es siempre una decisión humana.</div>';
  }
  return '<div class="notice">Esta tarjeta aún no está habilitada. Se activará cuando OpenCode termine y verifique el gate <b>'+esc(card.gate)+'</b>.</div>';
}
function openCard(id){
  const card=S.cards.find(c=>c.id===id);if(!card)return;currentCard=card;lastTest=null;stopBench();
  $('d-id').textContent=card.id+' · '+card.category_title+' · '+card.gate;
  $('d-title').textContent=card.title;
  $('d-sub').innerHTML='<span class="state '+card.status+'">'+LABEL[card.status]+'</span>'+(card.blocking?' · tarjeta bloqueante':'');
  const canTest=available(card)||card.status==='superada';
  let h='<div class="observable"><b>Qué debe verse:</b> '+esc(card.observable)+'</div>';
  h+='<h3>Qué hacer</h3><ol class="instruction">'+card.steps.map(s=>'<li>'+esc(s)+'</li>').join('')+'</ol>';
  h+='<h3>Casos negativos</h3><ul class="instruction negative">'+card.negative.map(s=>'<li>'+esc(s)+'</li>').join('')+'</ul>';
  h+='<h3>Banco de prueba visual</h3>'+(canTest?stageFor(card):'<div class="notice">Disponible cuando el gate esté listo para probar.</div>');
  h+=decisionArea(card);
  h+='<div class="divider"></div><h3>Intentos recientes</h3>'+renderAttempts(card);
  $('d-body').innerHTML=h;
  $('drawer').classList.add('on');$('scrim').classList.add('on');
  if(canTest&&card.source==='camera')refreshCamerasForCard(card.id);
  const cs=$('cam-start');if(cs)cs.onclick=()=>startCamera();
  const camSel=$('cam-select');if(camSel)camSel.onchange=()=>{saveSelectedCamera(camSel.value);const btn=$('cam-start');if(btn)btn.disabled=!camSel.value;};
  const ct=$('cam-stop');if(ct)ct.onclick=()=>{stopBench();showView(false);const out=$('bench-out');if(out)out.innerHTML='';setBadge('Cámara detenida');};
  const sy=$('syn-start');if(sy)sy.onclick=()=>startSynthetic();
  const ex=$('lat-export');if(ex){
    if(currentCard.id==='LAT-01')ex.style.display='inline-block';
    ex.onclick=async()=>{
      if(!rt.lastReport&&!rt.sessionId){alert('Inicia la prueba antes de exportar el informe.');return;}
      const env=(S&&S.env)||{};
      let server=null;
      if(rt.sessionId){try{server=await api('/api/realtime/sessions/'+encodeURIComponent(rt.sessionId));}catch(e){}}
      const data=Object.assign({},rt.lastReport||{card:'LAT-01'},{
        exportedAt:new Date().toISOString(),
        revision:(env.loaded&&env.loaded.revision)||env.revision||'',
        runtimeSessionId:rt.sessionId,server_session:server,
        note:'Informe técnico de la MISMA sesión de runtime (sin imágenes, sin URLs y sin credenciales)'});
      const blob=new Blob([JSON.stringify(data,null,2)],{type:'application/json'});
      const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='lat01-informe.json';
      document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),1500);
    };
  }
  const ra=$('record-attempt');if(ra)ra.onclick=async()=>{
    const out=document.querySelector('input[name="outcome"]:checked').value;const note=$('attempt-note').value;
    if(card.source==='camera'&&!lastTest){alert('Inicia primero una prueba con una cámara o con el esqueleto sintético.');return;}
    if(card.id==='LAT-01'&&(!lastTest||lastTest.mode!=='camera')){alert('LAT-01 exige una cámara real: el esqueleto sintético no mide latencia.');return;}
    if(card.id==='LAT-01'&&!rt.sessionId){alert('LAT-01 exige una sesión de runtime del servidor (transport JVR1 activo).');return;}
    const payload={outcome:out,notes:note,mode:lastTest?lastTest.mode:(card.source==='camera'?'synthetic':card.source)};
    if(lastTest&&lastTest.camera)payload.camera=lastTest.camera;
    if(rt.sessionId)payload.runtime_session_id=rt.sessionId;
    try{await api('/api/cards/'+encodeURIComponent(card.id)+'/attempts',{method:'POST',body:JSON.stringify(payload)});await refresh();openCard(card.id);}catch(e){alert(e.message);}
  };
  const ap=$('approve');if(ap)ap.onclick=async()=>{try{await api('/api/cards/'+encodeURIComponent(card.id)+'/decision',{method:'POST',body:JSON.stringify({decision:'accepted',note:($('decision-note').value||'')})});await refresh();$('drawer').classList.remove('on');$('scrim').classList.remove('on');}catch(e){alert(e.message);}};
  const rj=$('reject');if(rj)rj.onclick=async()=>{if(!confirm('Rechazar esta tarjeta detendrá todo el desarrollo posterior hasta corregirla. ¿Continuar?'))return;try{await api('/api/cards/'+encodeURIComponent(card.id)+'/decision',{method:'POST',body:JSON.stringify({decision:'rejected',note:($('decision-note').value||'')})});await refresh();$('drawer').classList.remove('on');$('scrim').classList.remove('on');}catch(e){alert(e.message);}};
}
async function refresh(){
  try{S=await api('/api/status');renderTop();renderNav();renderGates();renderFilters();renderCatalog();
    const open=$('drawer').classList.contains('on')&&currentCard;if(open)openCard(currentCard.id);
  }catch(e){$('catalog').innerHTML='<div class="notice bad">No se pudo cargar el laboratorio: '+esc(e.message)+'</div>';}
}
function beaconCloseSession(){
  if(rt.heartbeatTimer){clearInterval(rt.heartbeatTimer);rt.heartbeatTimer=0;}
  const sid=rt.sessionId;if(!sid)return;
  try{
    const url='/rf/lab/api/realtime/sessions/'+encodeURIComponent(sid)+'/close';
    const blob=new Blob([JSON.stringify({session_id:sid})],{type:'application/json'});
    if(navigator.sendBeacon)navigator.sendBeacon(url,blob);
    else deleteSessionKeepalive(sid);
  }catch(e){}
  try{if(rt.ws){rt.ws.onclose=null;rt.ws.close(1000,'pagehide');}}catch(e){}
}
window.addEventListener('pagehide',beaconCloseSession);
window.addEventListener('beforeunload',beaconCloseSession);
$('d-close').onclick=closeDrawer;$('scrim').onclick=closeDrawer;
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeDrawer();});
refresh();setInterval(()=>{if(!document.hidden&&!$('drawer').classList.contains('on'))refresh();},4000);
</script>
</body>
</html>"""
