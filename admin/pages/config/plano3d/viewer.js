/*
 * viewer.js — Visor 3D de la maqueta del local (Fase 2026-12-07).
 *
 * Lee `plano3d_<local>.json` (vía acciones_ajax.php?a=23) y dibuja:
 *   - plantas apiladas según su cota,
 *   - forjado, salas, muros, puertas, escaleras y mobiliario,
 *   - cámaras como conos rosas con su número, clicables (snapshot en vivo).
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

/** Polígono (x,z) -> ShapeGeometry tumbada en el plano XZ. */
function forjadoDePuntos(puntos, color, alturaRecorte) {
  const shape = new THREE.Shape();
  puntos.forEach((p, i) => {
    const x = p[0];
    const y = -p[1];
    if (i === 0) shape.moveTo(x, y);
    else shape.lineTo(x, y);
  });
  shape.closePath();
  const geo = new THREE.ShapeGeometry(shape);
  const mat = new THREE.MeshStandardMaterial({ color, roughness: 0.95, metalness: 0.0 });
  const mesh = new THREE.Mesh(geo, mat);
  mesh.rotation.x = -Math.PI / 2;
  mesh.position.y = alturaRecorte || 0;
  mesh.receiveShadow = true;
  return mesh;
}

function etiqueta(texto, clase, altura) {
  const el = document.createElement('div');
  el.className = clase || 'p3d-label';
  el.textContent = texto;
  const obj = new CSS2DObject(el);
  if (altura !== undefined) obj.position.y = altura;
  return obj;
}

function centroide(puntos) {
  let x = 0;
  let z = 0;
  puntos.forEach((p) => {
    x += p[0];
    z += p[1];
  });
  const n = Math.max(1, puntos.length);
  return [x / n, z / n];
}

function rumboAVector(rumbo) {
  const r = (rumbo || 0) * Math.PI / 180;
  return new THREE.Vector3(Math.cos(r), 0, Math.sin(r));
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

/** Escalera ascendente dentro del rectángulo indicado. */
function montarEscalera(e) {
  const g = new THREE.Group();
  const dx = e.x1 - e.x0;
  const dz = e.z1 - e.z0;
  const largo = Math.hypot(dx, dz);
  const n = Math.max(3, Math.min(40, e.peldaños || 14));
  const ancho = Math.min(Math.abs(dx), Math.abs(dz)) || 1.0;
  const altoTotal = (e.cota_fin || 0) - (e.cota_ini || 0);
  const ang = -Math.atan2(dz, dx);
  for (let i = 0; i < n; i++) {
    const t = (i + 0.5) / n;
    const paso = caja(Math.max(0.12, largo / n), Math.max(0.08, altoTotal / n), ancho, COLORES.escalera);
    paso.position.set(
      e.x0 + dx * t,
      (e.cota_ini || 0) + altoTotal * ((i + 1) / n) - Math.max(0.08, altoTotal / n) / 2,
      e.z0 + dz * t
    );
    paso.rotation.y = ang;
    g.add(paso);
  }
  return g;
}

/** Cámara: cuerpo + haz (sector) de cobertura orientado según el rumbo. */
function montarCamara(cam, plantaAlto, onClic) {
  const g = new THREE.Group();
  const y = (cam.alto || 2.4);

  const cuerpo = new THREE.Mesh(
    new THREE.SphereGeometry(0.12, 16, 12),
    new THREE.MeshStandardMaterial({ color: COLORES.camara, emissive: 0x5a0f2c, emissiveIntensity: 0.6 })
  );
  cuerpo.position.y = y;
  g.add(cuerpo);

  // Lente: cono corto apuntando al rumbo.
  const fov = Math.max(20, Math.min(150, cam.fov || 68));
  const alcance = Math.max(1.5, Math.min(40, cam.alcance || 6.5));
  const lente = new THREE.Mesh(
    new THREE.ConeGeometry(0.1, 0.34, 12),
    new THREE.MeshStandardMaterial({ color: 0x2a1a22, metalness: 0.4, roughness: 0.4 })
  );
  lente.rotation.z = -Math.PI / 2; // apunta a +X
  lente.position.set(0.16, y, 0);
  const soporte = new THREE.Group();
  soporte.rotation.y = -((cam.rumbo || 0) * Math.PI / 180);
  soporte.add(lente);
  g.add(soporte);

  // Haz de cobertura: sector plano sobre el suelo.
  const rad = (cam.rumbo || 0) * Math.PI / 180;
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

  // Hilo del haz desde la cámara al suelo (para leer el volumen).
  const linea = new THREE.Line(
    new THREE.BufferGeometry().setFromPoints([
      new THREE.Vector3(0, y, 0),
      new THREE.Vector3(Math.cos(rad) * 0.6, y, Math.sin(rad) * 0.6),
    ]),
    new THREE.LineBasicMaterial({ color: COLORES.camaraCono, transparent: true, opacity: 0.8 })
  );
  g.add(linea);

  // Mástil hasta el suelo (deja claro de dónde cuelga la cámara).
  const mastil = caja(0.05, y, 0.05, 0x6e7681);
  mastil.position.y = y / 2;
  g.add(mastil);

  const et = etiqueta(cam.num ? String(cam.num) : (cam.nombre || ''), 'p3d-cam-label', y + 0.32);
  et.element.dataset.camaraId = String(cam.id);
  et.element.title = cam.nombre || '';
  g.add(et);

  const zona = new THREE.Mesh(
    new THREE.SphereGeometry(0.45, 10, 8),
    new THREE.MeshBasicMaterial({ visible: false })
  );
  zona.position.y = y;
  g.add(zona);

  [cuerpo, zona].forEach((m) => {
    m.userData.camaraId = cam.id;
    m.userData.onClic = onClic;
  });
  return g;
}

function montarMobiliario(item) {
  const g = new THREE.Group();
  const tipo = item.tipo || 'mesa';
  if (tipo === 'mesa') {
    g.add(montarMesa(item));
    (item.sillas || []).forEach((s) => g.add(montarSilla(s.x, s.z, s.giro)));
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

function montarPlanta(pl, onClic, recorte) {
  const corte = recorte === undefined ? 1.45 : recorte;
  const g = new THREE.Group();
  g.name = 'planta-' + pl.id;
  g.position.y = pl.cota || 0;

  const alto = pl.alto || 2.7;

  // Forjado exterior.
  if (Array.isArray(pl.contorno) && pl.contorno.length >= 3) {
    g.add(forjadoDePuntos(pl.contorno, COLORES.forjado, 0));
    g.add(forjadoDePuntos(pl.contorno, COLORES.forjadoArriba, -0.06));

    // Suelo de cada sala (ligeramente elevado para que se lea).
    (pl.salas || []).forEach((s) => {
      if (!Array.isArray(s.contorno) || s.contorno.length < 3) return;
      const col = aColor(s.color, COLORES.sala);
      const suelo = forjadoDePuntos(s.contorno, col, 0.02);
      suelo.material.opacity = 0.9;
      g.add(suelo);
      const [cx, cz] = centroide(s.contorno);
      const rotulo = etiqueta((s.codigo ? s.codigo + ' · ' : '') + (s.nombre || ''), 'p3d-sala-label', 0.6);
      rotulo.position.set(cx, 0.6, cz);
      g.add(rotulo);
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

  // Mobiliario.
  (pl.mobiliario || []).forEach((item) => g.add(montarMobiliario(item)));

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

  // Clic en cámara.
  const raycaster = new THREE.Raycaster();
  const raton = new THREE.Vector2();
  let down = null;
  renderer.domElement.addEventListener('pointerdown', (e) => { down = { x: e.clientX, y: e.clientY }; });
  renderer.domElement.addEventListener('pointerup', (e) => {
    if (!down) return;
    const movido = Math.hypot(e.clientX - down.x, e.clientY - down.y);
    down = null;
    if (movido > 6) return;
    const r = renderer.domElement.getBoundingClientRect();
    raton.x = ((e.clientX - r.left) / r.width) * 2 - 1;
    raton.y = -((e.clientY - r.top) / r.height) * 2 + 1;
    raycaster.setFromCamera(raton, cam);
    const hits = raycaster.intersectObjects(raiz.children, true);
    for (const h of hits) {
      const id = h.object.userData && h.object.userData.camaraId;
      if (id && onClic) { onClic(id); return; }
    }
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
