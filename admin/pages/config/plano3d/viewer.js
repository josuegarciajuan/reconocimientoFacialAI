/*
 * viewer.js — Visor 3D de la maqueta del local (Fase 2026-12-07).
 *
 * Lee `plano3d_<local>.json` (vía acciones_ajax.php?a=23) y dibuja:
 *   - plantas apiladas según su cota,
 *   - forjado, salas, muros, puertas, escaleras y mobiliario,
 *   - cámaras como conos rosas con su nombre, clicables (stream en directo
 *     vía onCamara; la pestaña Plano abre el modal de cámara).
 *
 * Se monta con `crearVisor(contenedor, maqueta, opciones)` y devuelve un
 * objeto de control para que la pestaña Plano cambie de planta o enfoque una
 * cámara. Sin dependencias fuera de three.js (vendor local en admin/files).
 */

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { CSS2DRenderer, CSS2DObject } from 'three/addons/renderers/CSS2DRenderer.js';

const COLORES = {
  forjado: 0x9a9484,
  forjadoArriba: 0xb3ad9c,
  sala: 0xdcd6c8,
  muro: 0xf4efe4,
  muroTapa: 0xd8d1c0,
  mesa: 0xb08d57,
  mesaTablero: 0xd9c9a3,
  silla: 0x39424f,
  armario: 0x6b7280,
  copiadora: 0x9aa3ad,
  mostrador: 0x7c5c3b,
  cafetera: 0x3f4a58,
  camara: 0xe2568f,
  camaraCono: 0xff7ab0,
  escalera: 0x8b8f96,
};

function aColor(hex, def) {
  if (typeof hex === 'string' && /^#[0-9a-fA-F]{6}$/.test(hex)) {
    return new THREE.Color(hex);
  }
  return new THREE.Color(def);
}

function caja(w, h, d, color, opacidad) {
  const geo = new THREE.BoxGeometry(w, h, d);
  const mat = new THREE.MeshStandardMaterial({
    color,
    roughness: 0.85,
    metalness: 0.04,
    transparent: opacidad !== undefined && opacidad < 1,
    opacity: opacidad === undefined ? 1 : opacidad,
  });
  const mesh = new THREE.Mesh(geo, mat);
  mesh.castShadow = true;
  mesh.receiveShadow = true;
  return mesh;
}

/** Polígono (x,z) -> ShapeGeometry tumbada en el plano XZ. Admite huecos. */
function forjadoDePuntos(puntos, color, alturaRecorte, huecos) {
  const shape = new THREE.Shape();
  puntos.forEach((p, i) => {
    const x = p[0];
    const y = -p[1];
    if (i === 0) shape.moveTo(x, y);
    else shape.lineTo(x, y);
  });
  shape.closePath();
  (huecos || []).forEach((pts) => {
    if (!Array.isArray(pts) || pts.length < 3) return;
    const hole = new THREE.Path();
    pts.forEach((p, i) => {
      const x = p[0];
      const y = -p[1];
      if (i === 0) hole.moveTo(x, y);
      else hole.lineTo(x, y);
    });
    hole.closePath();
    shape.holes.push(hole);
  });
  const geo = new THREE.ShapeGeometry(shape);
  const mat = new THREE.MeshStandardMaterial({ color, roughness: 0.95, metalness: 0.0, side: THREE.DoubleSide });
  const mesh = new THREE.Mesh(geo, mat);
  mesh.rotation.x = -Math.PI / 2;
  mesh.position.y = alturaRecorte || 0;
  mesh.receiveShadow = true;
  return mesh;
}

function etiquetaCamara(texto, altura) {
  const el = document.createElement('div');
  el.className = 'p3d-cam-label';
  el.textContent = texto;
  const obj = new CSS2DObject(el);
  if (altura !== undefined) obj.position.y = altura;
  return obj;
}

function rumboAVector(rumbo) {
  const r = (rumbo || 0) * Math.PI / 180;
  return new THREE.Vector3(Math.cos(r), 0, Math.sin(r));
}

/* --- Capa de líneas de vigilancia (v2 2026-12-09) --- */

const COLOR_LINEA = 0x000000;

function puntosDeLinea(linea) {
  if (Array.isArray(linea.puntos) && linea.puntos.length >= 2) {
    return linea.puntos
      .filter((p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(+p[0]) && Number.isFinite(+p[1]))
      .map((p) => [+p[0], +p[1]]);
  }
  if ([linea.ax, linea.az, linea.bx, linea.bz].every((v) => Number.isFinite(+v))) {
    return [[+linea.ax, +linea.az], [+linea.bx, +linea.bz]];
  }
  return [];
}

/**
 * Construye el objeto visual de una línea: polilínea NEGRA sobre la
 * superficie transitable + etiqueta negra con texto blanco.
 */
function montarLineaVisual(linea) {
  const g = new THREE.Group();
  const cota = +linea.cota || 0;
  const pts = puntosDeLinea(linea);
  if (pts.length < 2) return g;

  // Trazo negro segmento a segmento (cajas finas, no Line: grosor fiable).
  for (let i = 0; i < pts.length - 1; i++) {
    const [ax, az] = pts[i];
    const [bx, bz] = pts[i + 1];
    const dx = bx - ax;
    const dz = bz - az;
    const largo = Math.hypot(dx, dz);
    if (largo < 1e-4) continue;
    const seg = new THREE.Mesh(
      new THREE.BoxGeometry(largo, 0.04, 0.10),
      new THREE.MeshBasicMaterial({ color: COLOR_LINEA })
    );
    seg.position.set((ax + bx) / 2, cota + 0.05, (az + bz) / 2);
    seg.rotation.y = -Math.atan2(dz, dx);
    g.add(seg);
  }

  // Etiqueta negra, texto blanco, en el punto medio del primer segmento.
  const mid = [(pts[0][0] + pts[1][0]) / 2, (pts[0][1] + pts[1][1]) / 2];
  const el = document.createElement('div');
  el.className = 'p3d-linea-label';
  el.textContent = linea.linea_nombre || ('Línea ' + linea.linea_id);
  const et = new CSS2DObject(el);
  et.position.set(mid[0], cota + 0.9, mid[1]);
  g.add(et);

  g.userData.lineaId = linea.linea_id;
  g.userData.estado = linea.estado;
  g.userData.etiqueta = et;
  return g;
}

/** Retira un grupo de línea y sus etiquetas DOM de forma completa. */
function eliminarLineaGroup(g) {
  if (!g) return;
  g.traverse((o) => {
    if (o.isCSS2DObject && o.element && o.element.parentNode) {
      o.element.parentNode.removeChild(o.element);
    }
    o.geometry?.dispose?.();
    if (o.material) {
      if (Array.isArray(o.material)) o.material.forEach((m) => m.dispose?.());
      else o.material.dispose?.();
    }
  });
  if (g.parent) g.parent.remove(g);
}

/** Mesa con sus sillas. */
function montarMesa(item) {
  const g = new THREE.Group();
  const alto = item.alto || 0.74;
  const tablero = caja(item.w, 0.06, item.d, COLORES.mesaTablero);
  tablero.position.y = alto;
  g.add(tablero);
  const patas = [
    [-item.w / 2 + 0.06, -item.d / 2 + 0.06],
    [item.w / 2 - 0.06, -item.d / 2 + 0.06],
    [-item.w / 2 + 0.06, item.d / 2 - 0.06],
    [item.w / 2 - 0.06, item.d / 2 - 0.06],
  ];
  patas.forEach(([px, pz]) => {
    const pata = caja(0.05, alto, 0.05, COLORES.mesa);
    pata.position.set(px, alto / 2, pz);
    g.add(pata);
  });
  // Pantalla orientativa sobre la mesa.
  const monitor = caja(Math.min(0.45, item.w * 0.4), 0.32, 0.04, 0x2b3441);
  monitor.position.set(0, alto + 0.2, -item.d / 2 + 0.16);
  g.add(monitor);
  return g;
}

function montarSilla(x, z, giro) {
  const g = new THREE.Group();
  const asiento = caja(0.44, 0.06, 0.44, COLORES.silla);
  asiento.position.y = 0.45;
  g.add(asiento);
  const respaldo = caja(0.44, 0.42, 0.05, COLORES.silla);
  respaldo.position.set(0, 0.66, -0.2);
  g.add(respaldo);
  const pie = caja(0.06, 0.45, 0.06, 0x2a313b);
  pie.position.y = 0.22;
  g.add(pie);
  g.position.set(x, 0, z);
  g.rotation.y = -((giro || 0) * Math.PI / 180);
  return g;
}

/** Escalera recta: peldaños paralelos a los lados del rectángulo dado. */
function montarEscalera(e) {
  const g = new THREE.Group();
  const xmin = Math.min(e.x0, e.x1);
  const xmax = Math.max(e.x0, e.x1);
  const zmin = Math.min(e.z0, e.z1);
  const zmax = Math.max(e.z0, e.z1);
  const n = Math.max(3, Math.min(40, e.peldaños || 14));
  const altoTotal = (e.cota_fin || 0) - (e.cota_ini || 0);
  const altoPeldano = Math.max(0.08, altoTotal / n);
  const anchoX = xmax - xmin;
  const anchoZ = zmax - zmin;

  // "sube" indica hacia dónde asciende; por defecto hacia el lado de menor z.
  const sube = e.sube || (anchoZ >= anchoX ? 'n' : 'o');
  const aLoLargoDeZ = sube === 'n' || sube === 's';
  const bajo = sube === 'n' ? zmax : (sube === 's' ? zmin : (sube === 'e' ? xmin : xmax));
  const paso = aLoLargoDeZ ? anchoZ / n : anchoX / n;

  for (let i = 0; i < n; i++) {
    const t = (i + 0.5) / n;
    const altoPaso = altoPeldano;
    const fw = aLoLargoDeZ ? anchoX : paso;
    const fd = aLoLargoDeZ ? paso : anchoZ;
    const cajaPaso = caja(Math.max(0.12, fw), altoPaso, Math.max(0.12, fd), COLORES.escalera);
    let px, pz;
    if (aLoLargoDeZ) {
      px = (xmin + xmax) / 2;
      pz = sube === 'n' ? bajo - xstep(i) : bajo + xstep(i);
    } else {
      pz = (zmin + zmax) / 2;
      px = sube === 'e' ? bajo + xstep(i) : bajo - xstep(i);
    }
    cajaPaso.position.set(px, (e.cota_ini || 0) + altoTotal * ((i + 1) / n) - altoPaso / 2, pz);
    g.add(cajaPaso);
  }
  return g;

  function xstep(i) {
    return (i + 0.5) * paso;
  }
}

/** Cámara: cono negro colgado (punta en el anclaje, base hacia donde enfoca). */
function montarCamara(cam, plantaAlto, onClic) {
  const g = new THREE.Group();
  const y = (cam.alto || 2.4);
  const rumbo = cam.rumbo || 0;
  const rad = rumbo * Math.PI / 180;
  const fov = Math.max(20, Math.min(150, cam.fov || 68));
  const alcance = Math.max(1.5, Math.min(40, cam.alcance || 6.5));

  // Cono: punta en el anclaje (colgada de pared/techo), base ancha hacia el foco.
  const altoCono = 0.42;
  const conoGeo = new THREE.ConeGeometry(0.15, altoCono, 18);
  conoGeo.translate(0, -altoCono / 2, 0); // punta en el origen local, base en -Y local
  const cono = new THREE.Mesh(
    conoGeo,
    new THREE.MeshStandardMaterial({ color: 0x0a0a0a, roughness: 0.5, metalness: 0.2 })
  );
  const foco = new THREE.Vector3(Math.cos(rad), -0.35, Math.sin(rad)).normalize();
  cono.quaternion.setFromUnitVectors(new THREE.Vector3(0, -1, 0), foco);
  cono.position.y = y;
  g.add(cono);

  // Haz de cobertura: sector plano sobre el suelo.
  const medio = (fov * Math.PI) / 360;
  const sector = new THREE.Mesh(
    new THREE.CircleGeometry(alcance, 24, -(rad + medio), medio * 2),
    new THREE.MeshBasicMaterial({
      color: COLORES.camaraCono,
      transparent: true,
      opacity: 0.13,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
  );
  sector.rotation.x = -Math.PI / 2;
  sector.position.y = 0.06;
  g.add(sector);

  const et = etiquetaCamara(cam.nombre || (cam.num ? String(cam.num) : ''), y + 0.32);
  et.element.dataset.camaraId = String(cam.id);
  et.element.title = cam.nombre || '';
  g.add(et);

  // Zona de acierto: esfera INVISIBLE alrededor del anclaje. Raycaster no mira
  // material.visible, así que sigue siendo clicable; el cono por sí solo es muy
  // estrecho para apuntar con el ratón.
  const zona = new THREE.Mesh(
    new THREE.SphereGeometry(0.7, 12, 10),
    new THREE.MeshBasicMaterial({ visible: false })
  );
  zona.position.y = y;
  g.add(zona);

  // Anillo de selección en el suelo bajo la cámara; oculto hasta que se elige.
  const halo = new THREE.Mesh(
    new THREE.RingGeometry(0.55, 0.7, 32),
    new THREE.MeshBasicMaterial({ color: COLORES.camaraCono, transparent: true, opacity: 0.9, depthWrite: false })
  );
  halo.rotation.x = -Math.PI / 2;
  halo.position.y = 0.08;
  halo.visible = false;
  g.add(halo);

  [cono, zona].forEach((m) => {
    m.userData.camaraId = cam.id;
    m.userData.onClic = onClic;
  });
  g.userData.camaraId = cam.id;
  g.userData.halo = halo;
  g.userData.ancla = new THREE.Vector3(0, y, 0); // punto de referencia en coords locales
  return g;
}

function montarMobiliario(item) {
  const g = new THREE.Group();
  const tipo = item.tipo || 'mesa';
  if (tipo === 'mesa') {
    g.add(montarMesa(item));
  } else if (tipo === 'armario' || tipo === 'estanteria') {
    const m = caja(item.w, item.alto || 2.0, item.d, COLORES.armario);
    m.position.y = (item.alto || 2.0) / 2;
    g.add(m);
  } else if (tipo === 'mostrador') {
    const m = caja(item.w, item.alto || 1.05, item.d, COLORES.mostrador);
    m.position.y = (item.alto || 1.05) / 2;
    g.add(m);
  } else if (tipo === 'fotocopiadora') {
    const m = caja(item.w, item.alto || 1.1, item.d, COLORES.copiadora);
    m.position.y = (item.alto || 1.1) / 2;
    g.add(m);
  } else if (tipo === 'cafetera') {
    const m = caja(item.w, item.alto || 1.4, item.d, COLORES.cafetera);
    m.position.y = (item.alto || 1.4) / 2;
    g.add(m);
  } else {
    const m = caja(item.w, item.alto || 0.9, item.d, COLORES.armario);
    m.position.y = (item.alto || 0.9) / 2;
    g.add(m);
  }
  g.position.set(item.x, 0, item.z);
  g.rotation.y = -((item.giro || 0) * Math.PI / 180);
  return g;
}

/** Sillas de un mueble. Sus coordenadas ya son absolutas (no van en el grupo girado). */
function montarSillas(item) {
  const g = new THREE.Group();
  (item.sillas || []).forEach((s) => g.add(montarSilla(s.x, s.z, s.giro)));
  return g;
}

function montarPlanta(pl, onClic, recorte) {
  const corte = recorte === undefined ? 2.3 : recorte;
  const g = new THREE.Group();
  g.name = 'planta-' + pl.id;
  g.position.y = pl.cota || 0;

  const alto = pl.alto || 2.7;

  // Forjado exterior (con huecos: escalera y zona sin suelo).
  if (Array.isArray(pl.contorno) && pl.contorno.length >= 3) {
    g.add(forjadoDePuntos(pl.contorno, COLORES.forjado, 0, pl.huecos));
    g.add(forjadoDePuntos(pl.contorno, COLORES.forjadoArriba, -0.06, pl.huecos));

    // Suelo de cada sala (ligeramente elevado para que se lea).
    (pl.salas || []).forEach((s) => {
      if (!Array.isArray(s.contorno) || s.contorno.length < 3) return;
      const col = aColor(s.color, COLORES.sala);
      const suelo = forjadoDePuntos(s.contorno, col, 0.02);
      suelo.material.opacity = 0.9;
      g.add(suelo);
    });
  }

  // Muros.
  (pl.muros || []).forEach((m) => {
    const dx = m.x2 - m.x1;
    const dz = m.z2 - m.z1;
    const largo = Math.hypot(dx, dz);
    if (largo < 0.05) return;
    const altoMuro = Math.min(m.alto || alto, corte);
    const muro = caja(largo, altoMuro, m.grosor || 0.12, COLORES.muro);
    muro.position.set((m.x1 + m.x2) / 2, altoMuro / 2, (m.z1 + m.z2) / 2);
    muro.rotation.y = -Math.atan2(dz, dx);
    g.add(muro);
    const tapa = caja(largo, 0.03, (m.grosor || 0.12) + 0.01, COLORES.muroTapa);
    tapa.position.set((m.x1 + m.x2) / 2, altoMuro + 0.015, (m.z1 + m.z2) / 2);
    tapa.rotation.y = muro.rotation.y;
    g.add(tapa);
  });

  // Puertas: marco oscuro en el hueco.
  (pl.puertas || []).forEach((p) => {
    const w = p.eje === 'z' ? 0.1 : (p.ancho || 0.9);
    const d = p.eje === 'z' ? (p.ancho || 0.9) : 0.1;
    const altoPuerta = Math.min(2.05, corte + 0.35);
    const marca = caja(w, altoPuerta, d, 0x4b3b2a, 0.95);
    marca.position.set(p.x, altoPuerta / 2, p.z);
    g.add(marca);
  });

  // Escaleras.
  (pl.escaleras || []).forEach((e) => g.add(montarEscalera(e)));

  // Mobiliario (con sus sillas en coordenadas absolutas).
  (pl.mobiliario || []).forEach((item) => {
    g.add(montarMobiliario(item));
    g.add(montarSillas(item));
  });

  // Cámaras (cada una en su posición del plano).
  (pl.camaras || []).forEach((cam) => {
    const cg = montarCamara(cam, alto, onClic);
    cg.position.set(cam.x, 0, cam.z);
    g.add(cg);
  });

  return g;
}

/**
 * Crea el visor dentro de `contenedor`.
 * @param {HTMLElement} contenedor
 * @param {object} maqueta JSON validado
 * @param {{onCamara?:Function, fondo?:number}} opciones
 */
export function crearVisor(contenedor, maqueta, opciones) {
  const opts = opciones || {};
  const escena = new THREE.Scene();
  escena.background = new THREE.Color(opts.fondo === undefined ? 0x0d1117 : opts.fondo);

  const ancho = () => Math.max(200, contenedor.clientWidth || 600);
  const altoEl = () => Math.max(240, contenedor.clientHeight || 460);

  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
  renderer.setSize(ancho(), altoEl(), false);
  renderer.shadowMap.enabled = false;
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  contenedor.appendChild(renderer.domElement);

  const renderEtiquetas = new CSS2DRenderer();
  renderEtiquetas.domElement.style.position = 'absolute';
  renderEtiquetas.domElement.style.top = '0';
  renderEtiquetas.domElement.style.left = '0';
  renderEtiquetas.domElement.style.pointerEvents = 'none';
  renderEtiquetas.setSize(ancho(), altoEl());
  contenedor.appendChild(renderEtiquetas.domElement);

  const cam = new THREE.PerspectiveCamera(45, ancho() / altoEl(), 0.1, 500);

  escena.add(new THREE.HemisphereLight(0xffffff, 0x2a2f38, 1.15));
  const dir = new THREE.DirectionalLight(0xfff3e0, 1.5);
  dir.position.set(-14, 26, -10);
  escena.add(dir);
  const relleno = new THREE.DirectionalLight(0xcfe0ff, 0.5);
  relleno.position.set(18, 12, 16);
  escena.add(relleno);

  const raiz = new THREE.Group();
  escena.add(raiz);

  // Centro del modelo para encuadrar la cámara.
  let minX = Infinity, maxX = -Infinity, minZ = Infinity, maxZ = -Infinity;
  let maxY = 0;
  (maqueta.plantas || []).forEach((pl) => {
    (pl.contorno || []).forEach((p) => {
      minX = Math.min(minX, p[0]); maxX = Math.max(maxX, p[0]);
      minZ = Math.min(minZ, p[1]); maxZ = Math.max(maxZ, p[1]);
    });
    maxY = Math.max(maxY, (pl.cota || 0) + (pl.alto || 2.7));
  });
  if (!isFinite(minX)) { minX = 0; maxX = 20; minZ = 0; maxZ = 14; }
  const cx = (minX + maxX) / 2;
  const cz = (minZ + maxZ) / 2;
  raiz.position.set(-cx, 0, -cz);

  const grupos = {};
  const onClic = typeof opts.onCamara === 'function' ? opts.onCamara : null;
  (maqueta.plantas || []).forEach((pl) => {
    const g = montarPlanta(pl, onClic, opts.recorte);
    grupos[pl.id] = g;
    raiz.add(g);
  });

  /* Capa de líneas de vigilancia (independiente de las plantas). */
  const capaLineas = new THREE.Group();
  capaLineas.name = 'lineas3d';
  capaLineas.visible = false;
  raiz.add(capaLineas);
  const lineasPorId = new Map();
  const datosLineas = new Map();

  /* Capas de la calibración manual (pines + líneas en fantasma). */
  const capaPines = new THREE.Group();
  capaPines.name = 'pines3d';
  raiz.add(capaPines);
  const capaFantasma = new THREE.Group();
  capaFantasma.name = 'fantasma3d';
  raiz.add(capaFantasma);
  const pines = new Map();
  let edicion = null; // {lineaId, cota, alto, a:Mesh, b:Mesh, g:Group}
  const onLineaEditada = typeof opts.onLineaEditada === 'function' ? opts.onLineaEditada : null;

  const tam = Math.max(maxX - minX, maxZ - minZ, 8);
  cam.position.set(tam * 0.62, tam * 0.68, tam * 0.72);
  cam.lookAt(0, Math.min(2.4, maxY / 2), 0);

  const controles = new OrbitControls(cam, renderer.domElement);
  controles.target.set(0, Math.min(2.4, maxY / 2), 0);
  controles.enableDamping = true;
  controles.dampingFactor = 0.08;
  controles.maxPolarAngle = Math.PI * 0.495;
  controles.minDistance = 4;
  controles.maxDistance = tam * 3.2;
  controles.update();

  // Rejilla suave de referencia.
  const grid = new THREE.GridHelper(tam * 2.2, Math.round(tam * 2.2), 0x1e2a38, 0x16202b);
  grid.position.y = -0.12;
  escena.add(grid);

  let pendiente = false;
  function pintar() {
    if (pendiente) return;
    pendiente = true;
    requestAnimationFrame(() => {
      pendiente = false;
      controles.update();
      renderer.render(escena, cam);
      renderEtiquetas.render(escena, cam);
    });
  }
  controles.addEventListener('change', pintar);

  function redimensionar() {
    renderer.setSize(ancho(), altoEl(), false);
    renderEtiquetas.setSize(ancho(), altoEl());
    cam.aspect = ancho() / altoEl();
    cam.updateProjectionMatrix();
    pintar();
  }
  const ro = (typeof ResizeObserver !== 'undefined') ? new ResizeObserver(redimensionar) : null;
  if (ro) ro.observe(contenedor);
  window.addEventListener('resize', redimensionar);

  // Clic y hover sobre cámaras.
  const raycaster = new THREE.Raycaster();
  const raton = new THREE.Vector2();
  let down = null;

  /** Radio de acierto en píxeles alrededor del anclaje de cada cámara. */
  const RADIO_ACIERTO_PX = 40;

  /** ¿El objeto y todos sus ancestros hasta la raíz están visibles? */
  function visibleEnEscena(o) {
    for (let p = o; p && p !== raiz; p = p.parent) {
      if (!p.visible) return false;
    }
    return true;
  }

  /** Id de la cámara bajo el puntero (o null).
   *  1º raycast exacto (cono, esfera de acierto); 2º cámara cuyo anclaje
   *  proyectado queda a menos de RADIO_ACIERTO_PX del puntero, para que el área
   *  de clic no dependa de la distancia de la cámara al visor. */
  function camaraEnPunto(e) {
    const r = renderer.domElement.getBoundingClientRect();
    raton.x = ((e.clientX - r.left) / r.width) * 2 - 1;
    raton.y = -((e.clientY - r.top) / r.height) * 2 + 1;
    raycaster.setFromCamera(raton, cam);
    const hits = raycaster.intersectObjects(raiz.children, true);
    for (const h of hits) {
      const id = h.object.userData && h.object.userData.camaraId;
      if (id) return id;
    }
    raiz.updateMatrixWorld();
    let mejor = null;
    let mejorD = RADIO_ACIERTO_PX;
    const punto = new THREE.Vector3();
    raiz.traverse((o) => {
      if (!o.userData || !o.userData.ancla || !visibleEnEscena(o)) return;
      punto.copy(o.userData.ancla).applyMatrix4(o.matrixWorld).project(cam);
      if (punto.z > 1) return; // detrás de la cámara
      const px = r.left + (punto.x + 1) / 2 * r.width;
      const py = r.top + (1 - punto.y) / 2 * r.height;
      const d = Math.hypot(e.clientX - px, e.clientY - py);
      if (d < mejorD) { mejorD = d; mejor = o.userData.camaraId; }
    });
    return mejor;
  }

  /** Muestra el anillo solo en la cámara indicada (null = ninguna). */
  function marcarCamara(id) {
    raiz.traverse((o) => {
      if (o.userData && o.userData.halo) {
        o.userData.halo.visible = id !== null && String(o.userData.camaraId) === String(id);
      }
    });
    pintar();
  }

  renderer.domElement.addEventListener('pointermove', (e) => {
    const id = camaraEnPunto(e);
    renderer.domElement.style.cursor = id ? 'pointer' : '';
  });
  renderer.domElement.addEventListener('pointerleave', () => {
    renderer.domElement.style.cursor = '';
  });
  renderer.domElement.addEventListener('pointerdown', (e) => { if (edicion) return; down = { x: e.clientX, y: e.clientY }; });
  renderer.domElement.addEventListener('pointerup', (e) => {
    if (edicion) return;
    if (!down) return;
    const movido = Math.hypot(e.clientX - down.x, e.clientY - down.y);
    down = null;
    if (movido > 6) return;
    const id = camaraEnPunto(e);
    if (!id) return;
    marcarCamara(id);
    if (onClic) onClic(id);
  });

  /* ---------- Edición cenital de una línea (dos tiradores) ---------- */
  let arrastre = null;
  function ratonNormalizado(e) {
    const r = renderer.domElement.getBoundingClientRect();
    raton.x = ((e.clientX - r.left) / r.width) * 2 - 1;
    raton.y = -((e.clientY - r.top) / r.height) * 2 + 1;
    return r;
  }
  function puntoEnSuelo(e, cota) {
    ratonNormalizado(e);
    raycaster.setFromCamera(raton, cam);
    const plano = new THREE.Plane(new THREE.Vector3(0, 1, 0), -cota);
    const p = new THREE.Vector3();
    if (!raycaster.ray.intersectPlane(plano, p)) return null;
    raiz.updateMatrixWorld();
    return raiz.worldToLocal(p.clone());
  }
  renderer.domElement.addEventListener('pointerdown', (e) => {
    if (!edicion) return;
    ratonNormalizado(e);
    raycaster.setFromCamera(raton, cam);
    const hits = raycaster.intersectObjects([edicion.a, edicion.b], false);
    if (!hits.length) return;
    arrastre = hits[0].object.userData.handle;
    controles.enabled = false;
    renderer.domElement.setPointerCapture?.(e.pointerId);
  });
  renderer.domElement.addEventListener('pointermove', (e) => {
    if (!edicion || !arrastre) return;
    const p = puntoEnSuelo(e, edicion.cota);
    if (!p) return;
    const h = arrastre === 'a' ? edicion.a : edicion.b;
    h.position.set(p.x, edicion.cota + 0.12, p.z);
    actualizarEdicion();
    pintar();
  });
  renderer.domElement.addEventListener('pointerup', () => {
    if (arrastre) {
      arrastre = null;
      controles.enabled = true;
      if (onLineaEditada) onLineaEditada(coordsEdicion());
    }
  });

  /* ---------------- Marcado de puntos para calibrar ---------------- */
  let marcado = null;      // {plantaId, cota, onPunto, down: {x,y}|null}
  const UMBRAL_CLIC_PX = 6;

  renderer.domElement.addEventListener('pointerdown', (e) => {
    if (!marcado) return;
    marcado.down = { x: e.clientX, y: e.clientY };
  });
  renderer.domElement.addEventListener('pointerup', (e) => {
    if (!marcado || !marcado.down) return;
    const dx = e.clientX - marcado.down.x;
    const dy = e.clientY - marcado.down.y;
    marcado.down = null;
    // Solo cuenta como clic si no se ha arrastrado (girar la vista no marca).
    if (Math.hypot(dx, dy) > UMBRAL_CLIC_PX) return;
    const p = puntoEnSuelo(e, marcado.cota);
    if (!p) return;
    if (marcado.onPunto) marcado.onPunto({ x: p.x, z: p.z });
  });

  function crearPin(n, x, z, cota, color) {
    const g = new THREE.Group();
    const esfera = new THREE.Mesh(
      new THREE.SphereGeometry(0.16, 14, 10),
      new THREE.MeshBasicMaterial({ color: color })
    );
    esfera.position.set(x, cota + 0.10, z);
    g.add(esfera);
    const barra = new THREE.Mesh(
      new THREE.CylinderGeometry(0.02, 0.02, 0.9, 6),
      new THREE.MeshBasicMaterial({ color: color, transparent: true, opacity: 0.7 })
    );
    barra.position.set(x, cota + 0.55, z);
    g.add(barra);
    const et = etiquetaCamara(String(n), cota + 1.05);
    et.position.set(x, cota + 1.05, z);
    g.add(et);
    return g;
  }

  function quitarGrupo(g) {
    if (!g) return;
    g.traverse((o) => {
      if (o.geometry) o.geometry.dispose();
      if (o.material && o.material.dispose) o.material.dispose();
      if (o.isCSS2DObject && o.element && o.element.parentNode) {
        o.element.parentNode.removeChild(o.element);
      }
    });
    if (g.parent) g.parent.remove(g);
  }

  function quitarFantasma() {
    [...capaFantasma.children].forEach((c) => quitarGrupo(c));
  }

  function coordsEdicion() {
    if (!edicion) return null;
    return {
      linea_id: edicion.lineaId,
      ax: +edicion.a.position.x.toFixed(3),
      az: +edicion.a.position.z.toFixed(3),
      bx: +edicion.b.position.x.toFixed(3),
      bz: +edicion.b.position.z.toFixed(3),
      cota: edicion.cota,
      alto: edicion.alto,
      planta_id: edicion.plantaId,
    };
  }

  function quitarEdicion() {
    if (!edicion) return;
    eliminarLineaGroup(edicion.g);
    eliminarLineaGroup(edicion.a);
    eliminarLineaGroup(edicion.b);
    edicion = null;
    arrastre = null;
    controles.enabled = true;
  }

  function actualizarEdicion() {
    if (!edicion) return;
    const ax = edicion.a.position.x, az = edicion.a.position.z;
    const bx = edicion.b.position.x, bz = edicion.b.position.z;
    eliminarLineaGroup(edicion.g);
    edicion.g = montarLineaVisual({
      linea_id: edicion.lineaId,
      linea_nombre: edicion.nombre,
      estado: 'verificada',
      ax, az, bx, bz, cota: edicion.cota, alto: edicion.alto,
    });
    capaLineas.add(edicion.g);
  }

  /* ================= Capa de trayectos (senderos en metros) ================= */
  const COLOR_TRAYECTO = 0x9a6bff;
  const capaTrayectos = new THREE.Group();
  capaTrayectos.name = 'trayectos3d';
  capaTrayectos.visible = false;
  raiz.add(capaTrayectos);
  const capaNodosTra = new THREE.Group();
  capaNodosTra.name = 'trayectosNodos';
  capaNodosTra.visible = false;
  raiz.add(capaNodosTra);
  let trayectosDatos = new Map();   // id -> sendero
  let nodosTraDatos = new Map();    // key -> nodo
  const trayectosPorId = new Map(); // id -> group

  function cotaDePlanta(pid) {
    const p = (maqueta.plantas || []).find((x) => String(x.id) === String(pid));
    return p ? (Number(p.cota) || 0) : 0;
  }
  function cotaDeNodo(n) {
    if (!n) return 0;
    return (n.cota !== undefined && n.cota !== null) ? Number(n.cota) : cotaDePlanta(n.planta_id);
  }
  function nodoDe(key) { return nodosTraDatos.get(String(key)) || null; }
  function puntosMundoSendero(s) {
    const a = nodoDe(s.nodo_a);
    const b = nodoDe(s.nodo_b);
    const pts = [];
    if (a) pts.push({ x: +a.x, z: +a.z, cota: cotaDeNodo(a) });
    (s.puntos_m || []).forEach((p) => {
      pts.push({
        x: +p.x, z: +p.z,
        cota: (p.cota !== undefined && p.cota !== null) ? +p.cota : cotaDePlanta(p.planta_id),
      });
    });
    if (b) pts.push({ x: +b.x, z: +b.z, cota: cotaDeNodo(b) });
    return pts;
  }
  function montarTrayectoVisual(s) {
    const g = new THREE.Group();
    const pts = puntosMundoSendero(s);
    for (let i = 0; i < pts.length - 1; i++) {
      const A = pts[i], B = pts[i + 1];
      const dx = B.x - A.x, dz = B.z - A.z;
      const largo = Math.hypot(dx, dz);
      if (largo < 1e-3) continue;
      const y = (A.cota + B.cota) / 2;
      const seg = new THREE.Mesh(
        new THREE.BoxGeometry(largo, 0.05, 0.14),
        new THREE.MeshBasicMaterial({ color: COLOR_TRAYECTO })
      );
      seg.position.set((A.x + B.x) / 2, y + 0.07, (A.z + B.z) / 2);
      seg.rotation.y = -Math.atan2(dz, dx);
      seg.userData.senderoId = s.id;
      seg.userData.segIdx = i;
      g.add(seg);
    }
    g.userData.senderoId = s.id;
    return g;
  }
  function montarNodoVisual(key, n) {
    const g = new THREE.Group();
    const cota = cotaDeNodo(n);
    const color = n.tipo === 'camara' ? 0xd22829 : 0x2596be;
    const esf = new THREE.Mesh(
      new THREE.SphereGeometry(0.2, 16, 12),
      new THREE.MeshBasicMaterial({ color })
    );
    esf.position.set(+n.x, cota + 0.14, +n.z);
    esf.userData.trayectoNodo = key;
    g.add(esf);
    const el = document.createElement('div');
    el.className = 'p3d-cam-label';
    el.textContent = n.nombre || key;
    const et = new CSS2DObject(el);
    et.position.set(+n.x, cota + 0.55, +n.z);
    g.add(et);
    g.userData.trayectoNodo = key;
    return g;
  }

  /* Estado del editor de trayectos. */
  let tEdit = null;   // {plantaId, cota, onCrear, onNodo, onPunto, down}
  let tSel = null;    // key del primer nodo seleccionado
  let tPuntos = null; // {senderoId, handles:[{mesh,idx}], onMover, onBorrarPunto}

  renderer.domElement.addEventListener('pointerdown', (e) => {
    if (tEdit) { tEdit.down = { x: e.clientX, y: e.clientY }; }
  });
  renderer.domElement.addEventListener('pointerup', (e) => {
    if (!tEdit || !tEdit.down) return;
    const movido = Math.hypot(e.clientX - tEdit.down.x, e.clientY - tEdit.down.y);
    tEdit.down = null;
    if (movido > 6) return;
    ratonNormalizado(e);
    raycaster.setFromCamera(raton, cam);
    const hits = raycaster.intersectObjects(capaNodosTra.children, true);
    let key = null;
    for (const h of hits) {
      if (h.object && h.object.userData && h.object.userData.trayectoNodo) { key = h.object.userData.trayectoNodo; break; }
    }
    if (key) {
      if (!tSel) {
        tSel = key;
        if (tEdit.onNodo) tEdit.onNodo(key);
      } else if (String(key) !== String(tSel)) {
        const a = tSel; tSel = null;
        if (tEdit.onCrear) tEdit.onCrear(a, key);
      }
      pintar();
      return;
    }
    const p = puntoEnSuelo(e, tEdit.cota);
    if (p && tEdit.onPunto) tEdit.onPunto({ x: p.x, z: p.z });
  });

  function quitarPuntosEdit() {
    if (!tPuntos) return;
    (tPuntos.handles || []).forEach((h) => { quitarGrupo(h.mesh); });
    tPuntos = null;
    pintar();
  }
  renderer.domElement.addEventListener('pointerdown', (e) => {
    if (!tPuntos) return;
    ratonNormalizado(e);
    raycaster.setFromCamera(raton, cam);
    const objs = (tPuntos.handles || []).map((h) => h.mesh);
    const hits = raycaster.intersectObjects(objs, false);
    if (!hits.length) return;
    if (e.shiftKey) {
      const idx = hits[0].object.userData.puntoIdx;
      if (tPuntos.onBorrarPunto) tPuntos.onBorrarPunto(tPuntos.senderoId, idx);
      return;
    }
    tPuntos.arrastre = hits[0].object.userData.puntoIdx;
    tPuntos.moverHandle = hits[0].object;
    controles.enabled = false;
    renderer.domElement.setPointerCapture?.(e.pointerId);
  });
  renderer.domElement.addEventListener('pointermove', (e) => {
    if (!tPuntos || tPuntos.arrastre === undefined || tPuntos.arrastre === null) return;
    const s = trayectosDatos.get(String(tPuntos.senderoId));
    const cota = s ? (puntosMundoSendero(s)[tPuntos.arrastre + 1] || {}).cota || 0 : 0;
    const p = puntoEnSuelo(e, cota);
    if (!p) return;
    tPuntos.moverHandle.position.set(p.x, cota + 0.14, p.z);
    pintar();
  });
  renderer.domElement.addEventListener('pointerup', () => {
    if (!tPuntos || tPuntos.arrastre === undefined || tPuntos.arrastre === null) return;
    const idx = tPuntos.arrastre;
    const h = tPuntos.moverHandle;
    tPuntos.arrastre = null;
    tPuntos.moverHandle = null;
    controles.enabled = true;
    if (h && tPuntos.onMover) tPuntos.onMover(tPuntos.senderoId, idx, h.position.x, h.position.z);
  });

  pintar();

  return {
    escena,
    raiz,
    pintar,
    /** Muestra solo la planta indicada y encuadra su cota. */
    verPlanta(id) {
      Object.keys(grupos).forEach((k) => { grupos[k].visible = String(k) === String(id); });
      const g = grupos[id];
      if (!g) return;
      const y = g.position.y || 0;
      controles.target.set(0, y + 1.0, 0);
      cam.position.set(tam * 0.7, y + tam * 0.8, tam * 0.8);
      controles.update();
      pintar();
    },
    /** Muestra todas las plantas apiladas. */
    verTodas() {
      Object.keys(grupos).forEach((k) => { grupos[k].visible = true; });
      controles.target.set(0, Math.min(2.4, maxY / 2), 0);
      cam.position.set(tam * 0.62, tam * 0.68, tam * 0.72);
      controles.update();
      pintar();
    },
    /* ---------------- Capa de líneas de vigilancia ---------------- */
    /** Redibuja la capa de líneas con los datos recibidos del endpoint. */
    fijarLineas(datos) {
      quitarEdicion();
      // Limpieza completa y correcta: retira meshes Y etiquetas DOM.
      [...capaLineas.children].forEach((c) => eliminarLineaGroup(c));
      lineasPorId.clear();
      datosLineas.clear();
      (datos || []).forEach((l) => {
        const pts = puntosDeLinea(l);
        if (pts.length < 2) return;
        const g = montarLineaVisual(l);
        capaLineas.add(g);
        lineasPorId.set(String(l.linea_id), g);
        datosLineas.set(String(l.linea_id), l);
      });
      pintar();
    },
    /** Muestra u oculta toda la capa (incluidas etiquetas). */
    mostrarLineas(visible) {
      capaLineas.visible = !!visible;
      if (!visible) quitarEdicion();
      pintar();
    },
    /** ¿Está visible la capa? */
    lineasVisibles() { return capaLineas.visible; },
    /** Actualiza el estado de una línea (el color de la geometría no cambia). */
    actualizarEstadoLinea(id, estado, confianza) {
      const g = lineasPorId.get(String(id));
      const dato = datosLineas.get(String(id));
      if (!g) return;
      g.userData.estado = estado;
      if (dato) { dato.estado = estado; if (confianza !== undefined) dato.confianza = confianza; }
      pintar();
    },
    /** Entra en modo edición cenital: dos tiradores en los extremos. */
    editarLinea(id) {
      const l = datosLineas.get(String(id));
      if (!l) return false;
      quitarEdicion();
      const pts = puntosDeLinea(l);
      if (pts.length < 2) return false;
      const cota = Number(l.cota) || 0;
      const alto = Number(l.alto) || 2;
      const plantaId = Number(l.planta_id) || 0;
      const a0 = pts[0];
      const b0 = pts[pts.length - 1];
      const grupoPlanta = grupos[plantaId];
      if (grupoPlanta) {
        Object.keys(grupos).forEach((k) => { grupos[k].visible = String(k) === String(plantaId); });
      }
      const yBase = grupoPlanta ? (grupoPlanta.position.y || 0) : cota;
      const mx = (a0[0] + b0[0]) / 2;
      const mz = (a0[1] + b0[1]) / 2;
      controles.target.set(mx - cx, yBase, mz - cz);
      cam.position.set(mx - cx, yBase + Math.max(10, tam * 0.9), mz - cz + 0.01);
      controles.update();

      const mkHandle = (x, z, handle) => {
        const m = new THREE.Mesh(
          new THREE.SphereGeometry(0.28, 16, 12),
          new THREE.MeshBasicMaterial({ color: 0xffffff })
        );
        m.position.set(x, cota + 0.12, z);
        m.userData.handle = handle;
        return m;
      };
      const a = mkHandle(a0[0], a0[1], 'a');
      const b = mkHandle(b0[0], b0[1], 'b');
      capaLineas.add(a);
      capaLineas.add(b);
      const g = montarLineaVisual({
        linea_id: l.linea_id, linea_nombre: l.linea_nombre, estado: 'verificada',
        ax: a0[0], az: a0[1], bx: b0[0], bz: b0[1], cota, alto,
      });
      capaLineas.add(g);
      edicion = { lineaId: l.linea_id, nombre: l.linea_nombre, cota, alto, plantaId, a, b, g };
      pintar();
      return true;
    },
    /** Coordenadas actuales de la línea en edición (o null). */
    lineaEnEdicion() { return coordsEdicion(); },

    /* ---------------- Calibración manual ---------------- */
    /** Entra en modo marcado: planta aislada, vista cenital y clics al suelo. */
    iniciarMarcado(plantaId, opciones) {
      const o = opciones || {};
      const p = (maqueta.plantas || []).find((x) => String(x.id) === String(plantaId))
        || (maqueta.plantas || [])[0] || {};
      const pid = p.id !== undefined ? p.id : plantaId;
      if (grupos[pid]) {
        Object.keys(grupos).forEach((k) => { grupos[k].visible = String(k) === String(pid); });
      }
      const cota = Number(p.cota) || 0;
      // Vista cenital sobre el centro de la planta.
      const c = p.contorno || [];
      let mx = cx, mz = cz;
      if (c.length) {
        mx = c.reduce((a, v) => a + v[0], 0) / c.length;
        mz = c.reduce((a, v) => a + v[1], 0) / c.length;
      }
      const altura = Math.max(9, tam * 0.85);
      controles.target.set(mx - cx, cota, mz - cz);
      cam.position.set(mx - cx, cota + altura, mz - cz + 0.01);
      controles.update();
      marcado = { plantaId: pid, cota, onPunto: o.onPunto || null, down: null };
      capaPines.visible = true;
      pintar();
      return true;
    },
    /** Pinta (o repinta) un pin numerado en el suelo de la planta. */
    ponerPin(n, x, z, color) {
      const viejo = pines.get(String(n));
      if (viejo) { quitarGrupo(viejo); pines.delete(String(n)); }
      const cota = marcado ? marcado.cota : 0;
      const g = crearPin(n, x, z, cota, color === undefined ? 0x00a2ff : color);
      capaPines.add(g);
      pines.set(String(n), g);
      pintar();
    },
    quitarPin(n) {
      const g = pines.get(String(n));
      if (g) { quitarGrupo(g); pines.delete(String(n)); pintar(); }
    },
    quitarPines() {
      [...pines.keys()].forEach((k) => this.quitarPin(k));
    },
    /** Líneas provisionales de la calibración (fantasma azul). */
    mostrarFantasma(lineas) {
      quitarFantasma();
      const cota = marcado ? marcado.cota : 0;
      (lineas || []).forEach((l) => {
        if (!l || !l.a || !l.b) return;
        const ax = Number(l.a[0]), az = Number(l.a[1]);
        const bx = Number(l.b[0]), bz = Number(l.b[1]);
        if (![ax, az, bx, bz].every(Number.isFinite)) return;
        const pts = [
          new THREE.Vector3(ax, cota + 0.05, az),
          new THREE.Vector3(bx, cota + 0.05, bz),
        ];
        const geo = new THREE.BufferGeometry().setFromPoints(pts);
        const mat = new THREE.LineBasicMaterial({ color: 0x00a2ff, transparent: true, opacity: 0.95 });
        capaFantasma.add(new THREE.Line(geo, mat));
        // Cortina vertical tenue en los extremos.
        [ [ax, az], [bx, bz] ].forEach(([x, z]) => {
          const g2 = new THREE.BufferGeometry().setFromPoints([
            new THREE.Vector3(x, cota + 0.05, z),
            new THREE.Vector3(x, cota + 2.0, z),
          ]);
          capaFantasma.add(new THREE.Line(g2,
            new THREE.LineBasicMaterial({ color: 0x00a2ff, transparent: true, opacity: 0.25 })));
        });
      });
      pintar();
    },
    /** Sale del modo marcado y limpia pines y fantasma. */
    finalizarMarcado() {
      marcado = null;
      this.quitarPines();
      quitarFantasma();
      capaPines.visible = false;
      capaFantasma.visible = true;
      Object.keys(grupos).forEach((k) => { grupos[k].visible = true; });
      pintar();
    },
    /** ¿Está activo el modo marcado? */
    marcando() { return marcado !== null; },
    /** Sale del modo edición sin guardar. */
    finalizarEdicion() { quitarEdicion(); pintar(); },

    /* ---------------- Trayectos (senderos en metros) ---------------- */
    /** Redibuja la capa de trayectos y sus nodos editables. */
    fijarTrayectos(senderos, nodos) {
      quitarPuntosEdit();
      [...capaTrayectos.children].forEach((c) => eliminarLineaGroup(c));
      [...capaNodosTra.children].forEach((c) => eliminarLineaGroup(c));
      trayectosPorId.clear();
      trayectosDatos = new Map((senderos || []).map((s) => [String(s.id), s]));
      nodosTraDatos = new Map((nodos || []).map((n) => [String(n.key), n]));
      (senderos || []).forEach((s) => {
        const g = montarTrayectoVisual(s);
        capaTrayectos.add(g);
        trayectosPorId.set(String(s.id), g);
      });
      (nodos || []).forEach((n) => {
        capaNodosTra.add(montarNodoVisual(String(n.key), n));
      });
      pintar();
    },
    /** Muestra u oculta la capa de trayectos (y sus nodos para poder dibujar). */
    mostrarTrayectos(visible) {
      const v = !!visible;
      capaTrayectos.visible = v;
      capaNodosTra.visible = v;
      if (!v) { tEdit = null; tSel = null; quitarPuntosEdit(); }
      pintar();
    },
    /** ¿Está visible la capa de trayectos? */
    trayectosVisibles() { return capaTrayectos.visible; },
    /** Entra en el editor cenital de trayectos: clic en dos nodos para unirlos. */
    iniciarEditorTrayectos(plantaId, opciones) {
      const o = opciones || {};
      const p = (maqueta.plantas || []).find((x) => String(x.id) === String(plantaId))
        || (maqueta.plantas || [])[0] || {};
      const pid = p.id !== undefined ? p.id : plantaId;
      if (grupos[pid]) {
        Object.keys(grupos).forEach((k) => { grupos[k].visible = String(k) === String(pid); });
      }
      const cota = Number(p.cota) || 0;
      const c = p.contorno || [];
      let mx = cx, mz = cz;
      if (c.length) {
        mx = c.reduce((a, v) => a + v[0], 0) / c.length;
        mz = c.reduce((a, v) => a + v[1], 0) / c.length;
      }
      const altura = Math.max(9, tam * 0.85);
      controles.target.set(mx - cx, cota, mz - cz);
      cam.position.set(mx - cx, cota + altura, mz - cz + 0.01);
      controles.update();
      capaTrayectos.visible = true;
      capaNodosTra.visible = true;
      tSel = null;
      tEdit = {
        plantaId: pid, cota,
        onCrear: o.onCrear || null,
        onNodo: o.onNodo || null,
        onPunto: o.onPunto || null,
        down: null,
      };
      pintar();
      return true;
    },
    /** Sale del editor de trayectos. */
    finalizarEditorTrayectos() {
      tEdit = null;
      tSel = null;
      capaNodosTra.visible = false;
      Object.keys(grupos).forEach((k) => { grupos[k].visible = true; });
      pintar();
    },
    /** Muestra tiradores arrastrables en los puntos intermedios de un sendero. */
    editarPuntosTrayecto(senderoId, callbacks) {
      quitarPuntosEdit();
      const s = trayectosDatos.get(String(senderoId));
      if (!s) return false;
      const pts = puntosMundoSendero(s);
      const handles = [];
      for (let i = 1; i < pts.length - 1; i++) {
        const P = pts[i];
        const m = new THREE.Mesh(
          new THREE.SphereGeometry(0.22, 14, 10),
          new THREE.MeshBasicMaterial({ color: 0xffffff })
        );
        m.position.set(P.x, P.cota + 0.14, P.z);
        m.userData.puntoIdx = i - 1;
        capaTrayectos.add(m);
        handles.push({ mesh: m, idx: i - 1 });
      }
      tPuntos = {
        senderoId: senderoId, handles,
        onMover: callbacks && callbacks.onMover,
        onBorrarPunto: callbacks && callbacks.onBorrarPunto,
        arrastre: null, moverHandle: null,
      };
      pintar();
      return true;
    },
    finalizarPuntosTrayecto() { quitarPuntosEdit(); },

    /** Vista actual del visor, serializable (posición, objetivo y zoom). */
    vistaActual() {      return {
        posicion: { x: cam.position.x, y: cam.position.y, z: cam.position.z },
        target: { x: controles.target.x, y: controles.target.y, z: controles.target.z },
        zoom: cam.zoom,
      };
    },
    /** Restaura una vista guardada con vistaActual(). Tolera null y valores inválidos. */
    fijarVista(v) {
      if (!v || typeof v !== 'object') return false;
      const esNum = (n) => typeof n === 'number' && isFinite(n);
      const p = v.posicion;
      if (p && esNum(p.x) && esNum(p.y) && esNum(p.z)) {
        cam.position.set(p.x, p.y, p.z);
      }
      const t = v.target;
      if (t && esNum(t.x) && esNum(t.y) && esNum(t.z)) {
        controles.target.set(t.x, t.y, t.z);
      }
      if (esNum(v.zoom) && v.zoom > 0) {
        cam.zoom = v.zoom;
        cam.updateProjectionMatrix();
      }
      controles.update();
      pintar();
      return true;
    },
    /** Encuadra una cámara concreta. */
    enfocarCamara(camId) {
      (maqueta.plantas || []).forEach((pl) => {
        (pl.camaras || []).forEach((c) => {
          if (String(c.id) !== String(camId)) return;
          const g = grupos[pl.id];
          const y = (g ? g.position.y : 0) + (c.alto || 2.4);
          controles.target.set(c.x - cx, y - 0.6, c.z - cz);
          cam.position.set(c.x - cx + 4, y + 3.5, c.z - cz + 4);
          controles.update();
          pintar();
        });
      });
    },
    dispose() {
      if (ro) ro.disconnect();
      window.removeEventListener('resize', redimensionar);
      controles.dispose();
      renderer.dispose();
      contenedor.innerHTML = '';
    },
  };
}

/** Textura del croquis sobre el forjado (opcional). */
export function aplicarTexturaPlano(visor, maqueta, url) {
  if (!url || !maqueta || !maqueta.plano2d) return;
  const p2 = maqueta.plano2d;
  const escala = Number(maqueta.escala_px_m || 0);
  if (!escala || !p2.ancho || !p2.alto) return;
  new THREE.TextureLoader().load(url, (tex) => {
    tex.colorSpace = THREE.SRGBColorSpace;
    const w = p2.ancho * escala;
    const h = p2.alto * escala;
    const geo = new THREE.PlaneGeometry(w, h);
    const mat = new THREE.MeshBasicMaterial({ map: tex, transparent: true, opacity: 0.5, depthWrite: false });
    const plano = new THREE.Mesh(geo, mat);
    plano.rotation.x = -Math.PI / 2;
    const prim = (maqueta.plantas || [])[0];
    plano.position.set(w / 2, (prim ? prim.cota : 0) + 0.04, h / 2);
    plano.userData.texturaPlano = true;
    (visor.raiz || visor.escena).add(plano);
    visor.pintar();
  });
}
