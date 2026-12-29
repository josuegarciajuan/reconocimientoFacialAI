/*
 * plano3d/reproductor_ruta.js — Reproductor 3D de una ruta sobre la maqueta.
 *
 * Recibe la `ruta3d` que calcula libs/rutas3d.php (camino denso en metros con
 * tiempos y eventos) y mueve un monigote negro/grafito por él. Dibuja además
 * los marcadores de eventos (estancias azules, cruces ámbar), la estela del
 * recorrido y los tramos directos (sin trayecto dibujado) discontinuos.
 *
 * La lógica de tiempo es pura (`posicionEnRuta`) y se testea en
 * tests/js/reproductor_ruta.test.mjs. El controlador se acopla a un visor de
 * viewer.js (crearVisor) y usa su grupo `raiz` y su `pintar()`.
 */

import * as THREE from 'three';
import { CSS2DObject } from 'three/addons/renderers/CSS2DRenderer.js';
import {
  posicionEnRuta,
  inicioEvento,
  tramosDirectos,
} from './ruta_tiempo.js';

export { posicionEnRuta };

/* Paleta sobria para que el monigote se lea sobre la maqueta oscura. */
const COLOR = {
  torso: 0x1d2026,
  cabeza: 0x0d0f12,
  miembro: 0x272b33,
  cuello: 0x3a404b,
  sombra: 0x000000,
  estela: 0x3ba9e6,
  estelaDirecta: 0x6fa8c9,
  estancia: 0x2f8fe0,
  estanciaAnillo: 0x6cc4ff,
  cruce: 0xf2a93b,
  estanciaSel: 0x9ad6ff,
  cruceSel: 0xffd166,
};

function horaLocal(epoch) {
  const t = +epoch;
  if (!isFinite(t)) return '';
  const d = new Date(t * 1000);
  return d.toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function crearMaterialMatiz(color, emisivo, colorSel, emisivoSel, opciones) {
  const mat = new THREE.MeshStandardMaterial(Object.assign({
    color,
    emissive: emisivo,
    emissiveIntensity: 0.45,
    roughness: 0.55,
    metalness: 0.25,
  }, opciones || {}));
  mat.userData = {
    color0: mat.color.clone(),
    emissive0: mat.emissive ? mat.emissive.clone() : null,
    emissiveInt0: mat.emissiveIntensity,
    colorSel: new THREE.Color(colorSel),
    emissiveSel: emisivoSel !== undefined ? new THREE.Color(emisivoSel) : null,
  };
  return mat;
}

function aplicarMatiz(mat, seleccionado) {
  if (!mat || !mat.userData || !mat.userData.color0) return;
  const u = mat.userData;
  if (seleccionado) {
    mat.color.copy(u.colorSel);
    if (mat.emissive && u.emissiveSel) {
      mat.emissive.copy(u.emissiveSel);
      mat.emissiveIntensity = 1.25;
    }
  } else {
    mat.color.copy(u.color0);
    if (mat.emissive && u.emissive0) {
      mat.emissive.copy(u.emissive0);
      mat.emissiveIntensity = u.emissiveInt0;
    }
  }
  mat.needsUpdate = true;
}

/** Figura sencilla de cápsulas, enteramente negra/grafito, sin cara ni avatar. */
function crearMonigote() {
  const g = new THREE.Group();
  g.name = 'monigote';

  const matTorso = crearMaterialMatiz(COLOR.torso, 0x050607, 0x2a2e36, 0x090b0e, { roughness: 0.5, metalness: 0.3 });
  const matCabeza = crearMaterialMatiz(COLOR.cabeza, 0x030405, 0x1b1e24, 0x060709, { roughness: 0.45, metalness: 0.35 });
  const matMiembro = crearMaterialMatiz(COLOR.miembro, 0x06070a, 0x323742, 0x0b0d11, { roughness: 0.5, metalness: 0.3 });
  const matCuello = crearMaterialMatiz(COLOR.cuello, 0x0a0b0d, 0x525a68, 0x14171c, { roughness: 0.4, metalness: 0.4 });

  const torso = new THREE.Mesh(new THREE.CapsuleGeometry(0.15, 0.44, 6, 12), matTorso);
  torso.position.y = 1.05;
  g.add(torso);

  // Pequeño cuello/arista grafito para separar cabeza y torso sin cara.
  const cuello = new THREE.Mesh(new THREE.TorusGeometry(0.1, 0.022, 8, 16), matCuello);
  cuello.rotation.x = Math.PI / 2;
  cuello.position.y = 1.4;
  g.add(cuello);

  const cabeza = new THREE.Mesh(new THREE.SphereGeometry(0.16, 20, 16), matCabeza);
  cabeza.position.y = 1.62;
  g.add(cabeza);

  // Miembros con pivote en hombro/cadera (geometría desplazada hacia abajo).
  const brazoGeo = new THREE.CapsuleGeometry(0.052, 0.48, 4, 8);
  brazoGeo.translate(0, -0.3, 0);
  const brazoIzq = new THREE.Mesh(brazoGeo, matMiembro);
  brazoIzq.position.set(-0.2, 1.32, 0);
  const brazoDer = new THREE.Mesh(brazoGeo.clone(), matMiembro);
  brazoDer.position.set(0.2, 1.32, 0);
  g.add(brazoIzq, brazoDer);

  const piernaGeo = new THREE.CapsuleGeometry(0.065, 0.54, 4, 8);
  piernaGeo.translate(0, -0.34, 0);
  const piernaIzq = new THREE.Mesh(piernaGeo, matMiembro);
  piernaIzq.position.set(-0.09, 0.8, 0);
  const piernaDer = new THREE.Mesh(piernaGeo.clone(), matMiembro);
  piernaDer.position.set(0.09, 0.8, 0);
  g.add(piernaIzq, piernaDer);

  const sombra = new THREE.Mesh(
    new THREE.CircleGeometry(0.3, 24),
    new THREE.MeshBasicMaterial({ color: COLOR.sombra, transparent: true, opacity: 0.32, depthWrite: false })
  );
  sombra.rotation.x = -Math.PI / 2;
  sombra.position.y = 0.02;
  g.add(sombra);

  g.userData = { brazoIzq, brazoDer, piernaIzq, piernaDer, cabeza, mats: [matTorso, matCabeza, matMiembro, matCuello] };
  return g;
}

function crearMarcador(tipo, etiqueta) {
  const g = new THREE.Group();
  g.name = tipo === 'cruce' ? 'marcadorCruce' : 'marcadorEstancia';
  const mats = [];
  const esCruce = tipo === 'cruce';

  if (esCruce) {
    const mat = crearMaterialMatiz(COLOR.cruce, 0x4a2c00, COLOR.cruceSel, 0x8a5200, { roughness: 0.4, metalness: 0.2 });
    mats.push(mat);
    const rombo = new THREE.Mesh(new THREE.OctahedronGeometry(0.24, 0), mat);
    rombo.scale.set(1, 0.82, 1);
    rombo.position.y = 0.3;
    g.add(rombo);
    g.userData.forma = rombo;
  } else {
    const mat = crearMaterialMatiz(COLOR.estancia, 0x0b2f4a, COLOR.estanciaSel, 0x1f6f9f, { roughness: 0.45, metalness: 0.2 });
    mats.push(mat);
    const disco = new THREE.Mesh(new THREE.CylinderGeometry(0.26, 0.26, 0.055, 24), mat);
    disco.position.y = 0.035;
    g.add(disco);
    const matAnillo = new THREE.MeshBasicMaterial({ color: COLOR.estanciaAnillo, transparent: true, opacity: 0.75, depthWrite: false });
    matAnillo.userData = {
      color0: matAnillo.color.clone(),
      emissive0: null,
      emissiveInt0: 0,
      colorSel: new THREE.Color(0xffffff),
      emissiveSel: null,
    };
    mats.push(matAnillo);
    const anillo = new THREE.Mesh(new THREE.TorusGeometry(0.31, 0.022, 8, 28), matAnillo);
    anillo.rotation.x = Math.PI / 2;
    anillo.position.y = 0.045;
    g.add(anillo);
    g.userData.forma = disco;
  }

  const labelEl = document.createElement('div');
  labelEl.className = 'camino-marker-label';
  labelEl.textContent = etiqueta || '';
  const label = new CSS2DObject(labelEl);
  label.position.set(0, esCruce ? 0.85 : 0.62, 0);
  g.add(label);

  g.userData.mats = mats;
  g.userData.label = label;
  g.userData.labelEl = labelEl;
  g.userData.etiqueta = etiqueta || '';
  g.userData.tipo = esCruce ? 'cruce' : 'estancia';
  return g;
}

/**
 * Crea un reproductor 3D acoplado a un visor (crearVisor).
 * @param {object} visor objeto devuelto por crearVisor()
 */
export function crearReproductorRuta(visor) {
  let camino = [];
  let eventos3d = [];
  let eventosRuta = null;
  let marcadoresDesdeRuta = false;
  let sinTrazar = 0;
  let grupo = null;      // grupo contenedor (monigote + estela + marcadores)
  let monigote = null;
  let marcadores = [];
  let marcadorSel = null;
  let indiceSel = -1;
  let lineaSolida = null;
  let lineaDiscontinua = null;
  let numDirectos = 0;
  let tActual = 0;
  let fase = 0;
  let ultimo = null;

  function limpiar() {
    if (grupo) {
      grupo.traverse((o) => {
        if (o.isCSS2DObject && o.element && o.element.parentNode) {
          o.element.parentNode.removeChild(o.element);
        }
        o.geometry?.dispose?.();
        if (o.material) {
          if (Array.isArray(o.material)) o.material.forEach((m) => m.dispose?.());
          else o.material.dispose?.();
        }
      });
      if (grupo.parent) grupo.parent.remove(grupo);
    }
    grupo = null;
    monigote = null;
    marcadores = [];
    marcadorSel = null;
    indiceSel = -1;
    lineaSolida = null;
    lineaDiscontinua = null;
    numDirectos = 0;
    ultimo = null;
    fase = 0;
  }

  function construirEstela() {
    if (!camino.length) return;
    // Solo señalamos como directos los tramos cuando el backend avisa de que
    // hay trayectos sin dibujar; así no marcamos aristas válidas en recta.
    const directos = (sinTrazar > 0) ? tramosDirectos(camino, eventos3d) : [];
    numDirectos = directos.length;
    const directSet = new Set();
    directos.forEach((d) => {
      for (let k = d.a; k < d.b; k++) directSet.add(k);
    });
    const solid = [];
    const dashed = [];
    for (let i = 0; i < camino.length - 1; i++) {
      const A = camino[i];
      const B = camino[i + 1];
      const ax = +A.x, az = +A.z, ay = (+A.cota || 0) + 0.055;
      const bx = +B.x, bz = +B.z, by = (+B.cota || 0) + 0.055;
      if (![ax, ay, az, bx, by, bz].every((n) => isFinite(n))) continue;
      const destino = directSet.has(i) ? dashed : solid;
      destino.push(ax, ay, az, bx, by, bz);
    }

    const hacerLineas = (arr, material, discontinuas) => {
      if (!arr.length) return null;
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.Float32BufferAttribute(arr, 3));
      const lineas = new THREE.LineSegments(geo, material);
      if (discontinuas && lineas.computeLineDistances) lineas.computeLineDistances();
      grupo.add(lineas);
      return lineas;
    };

    const matSolida = new THREE.LineBasicMaterial({ color: COLOR.estela, transparent: true, opacity: 0.85 });
    lineaSolida = hacerLineas(solid, matSolida, false);

    const matDiscontinua = new THREE.LineDashedMaterial({
      color: COLOR.estelaDirecta,
      transparent: true,
      opacity: 0.45,
      dashSize: 0.35,
      gapSize: 0.28,
    });
    lineaDiscontinua = hacerLineas(dashed, matDiscontinua, true);
  }

  function etiquetaEventoRuta(ev) {
    const tipo = String(ev && ev.tipo || '');
    if (tipo === 'estancia') {
      const nombre = (ev.camara && ev.camara.nombre) ? String(ev.camara.nombre) : 'Estancia';
      const ini = inicioEvento(ev);
      return ini !== null ? horaLocal(ini) + ' · ' + nombre : nombre;
    }
    const nombre = (ev.linea && ev.linea.nombre) ? String(ev.linea.nombre) : 'Cruce';
    const t = inicioEvento(ev);
    return t !== null ? horaLocal(t) + ' · ' + nombre : nombre;
  }

  function buscarEvento3D(ev) {
    if (!ev || typeof ev !== 'object') return null;
    const tipo = String(ev.tipo || '');
    const id = ev.id !== undefined && ev.id !== null ? Number(ev.id) : null;
    const tEv = inicioEvento(ev);
    let mejor = null;
    let mejorDist = Infinity;
    let primero = null;
    for (const e3 of eventos3d) {
      if (!e3 || String(e3.tipo || '') !== tipo) continue;
      if (!isFinite(+e3.x) || !isFinite(+e3.z)) continue;
      if (id !== null && e3.evidencia_id !== undefined && e3.evidencia_id !== null
        && Number(e3.evidencia_id) === id) {
        if (tipo === 'estancia') {
          if (!primero || +e3.t < +primero.t) primero = e3;
        } else {
          primero = e3;
          break;
        }
      }
      if (tEv !== null && isFinite(+e3.t)) {
        const d = Math.abs(+e3.t - tEv);
        if (tipo === 'estancia' && ev.camara && Number(ev.camara.id) === Number(e3.camara_id) && d < mejorDist) {
          mejor = e3;
          mejorDist = d;
        }
        if (tipo === 'cruce' && ev.linea && Number(ev.linea.id) === Number(e3.linea_id) && d < mejorDist) {
          mejor = e3;
          mejorDist = d;
        }
      }
    }
    if (primero) return primero;
    if (mejor) return mejor;
    // Último recurso para un cruce anidado sin nodo: la estancia de su cámara.
    if (tipo === 'cruce' && ev.camara && tEv !== null) {
      for (const e3 of eventos3d) {
        if (!e3 || e3.tipo !== 'estancia') continue;
        if (Number(e3.camara_id) !== Number(ev.camara.id)) continue;
        if (!isFinite(+e3.x) || !isFinite(+e3.z)) continue;
        const d = Math.abs(+e3.t - tEv);
        if (d < mejorDist) { mejor = e3; mejorDist = d; }
      }
    }
    return mejor;
  }

  function construirMarcadores() {
    marcadores = [];
    marcadoresDesdeRuta = Array.isArray(eventosRuta) && eventosRuta.length > 0;
    if (!grupo) return;
    const items = [];
    if (marcadoresDesdeRuta) {
      eventosRuta.forEach((ev, i) => {
        const pos = buscarEvento3D(ev);
        if (!pos) return;
        items.push({
          indiceEvento: i,
          indice3d: eventos3d.indexOf(pos),
          tipo: String(ev.tipo || '') === 'cruce' ? 'cruce' : 'estancia',
          x: +pos.x,
          z: +pos.z,
          cota: +pos.cota || 0,
          etiqueta: etiquetaEventoRuta(ev),
        });
      });
    } else {
      const vistos = new Set();
      eventos3d.forEach((ev, i) => {
        if (!ev || !isFinite(+ev.x) || !isFinite(+ev.z)) return;
        const tipo = String(ev.tipo || '') === 'cruce' ? 'cruce' : 'estancia';
        const clave = tipo + ':' + (ev.evidencia_id ?? ev.camara_id ?? ev.linea_id ?? i);
        if (vistos.has(clave)) return;
        vistos.add(clave);
        items.push({
          indiceEvento: items.length,
          indice3d: i,
          tipo,
          x: +ev.x,
          z: +ev.z,
          cota: +ev.cota || 0,
          etiqueta: (ev.desc ? String(ev.desc) : (tipo === 'cruce' ? 'Cruce de línea' : 'Estancia'))
            + (ev.t ? ' · ' + horaLocal(ev.t) : ''),
        });
      });
    }
    items.forEach((it) => {
      const m = crearMarcador(it.tipo, it.etiqueta);
      m.position.set(it.x, it.cota, it.z);
      m.userData.indiceEvento = it.indiceEvento;
      m.userData.indice3d = it.indice3d;
      grupo.add(m);
      marcadores.push(m);
    });
  }

  function resaltarMarcador(m, on) {
    if (!m) return;
    const mats = m.userData.mats || [];
    mats.forEach((mat) => aplicarMatiz(mat, on));
    const el = m.userData.labelEl;
    if (el) el.classList.toggle('is-visible', !!on);
    m.scale.setScalar(on ? 1.35 : 1);
  }

  function setT(t) {
    if (!camino.length || !monigote) return;
    const tt = +t;
    const p = posicionEnRuta(camino, tt);
    if (!p) return;
    if (isFinite(tt)) tActual = tt;
    monigote.position.set(p.x, p.cota, p.z);

    let moviendo = false;
    if (ultimo) {
      const dist = Math.hypot(p.x - ultimo.x, p.z - ultimo.z);
      const dt = tActual - ultimo.t;
      if (dist > 1e-6 && dt >= 0) {
        moviendo = true;
        // Fase ligada a la distancia recorrida: en una parada no avanza.
        fase += Math.min(2.4, Math.max(0.14, dist * 1.6));
      }
    }
    if (p.dx || p.dz) monigote.rotation.y = Math.atan2(p.dx, p.dz);
    ultimo = { x: p.x, z: p.z, t: tActual };

    const d = monigote.userData;
    if (d) {
      const sw = moviendo ? Math.sin(fase) : 0;
      d.piernaIzq.rotation.x = sw * 0.55;
      d.piernaDer.rotation.x = -sw * 0.55;
      d.brazoIzq.rotation.x = -sw * 0.45;
      d.brazoDer.rotation.x = sw * 0.45;
      if (!moviendo) {
        // Brazos/piernas rectos y fase congelada durante la parada.
        d.piernaIzq.rotation.x = 0;
        d.piernaDer.rotation.x = 0;
        d.brazoIzq.rotation.x = 0;
        d.brazoDer.rotation.x = 0;
      }
    }

    if (marcadorSel) {
      const ahora = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
      const pulso = 1 + Math.sin(ahora / 220) * 0.12;
      marcadorSel.scale.setScalar(1.35 * pulso);
    }
    visor.pintar();
  }

  function seleccionar(indiceEvento) {
    if (marcadorSel) {
      resaltarMarcador(marcadorSel, false);
      marcadorSel = null;
    }
    const idx = Number(indiceEvento);
    indiceSel = Number.isFinite(idx) ? idx : -1;
    let m = null;
    if (indiceSel >= 0) {
      m = marcadores.find((x) => x.userData.indiceEvento === indiceSel) || null;
      if (!m && !marcadoresDesdeRuta) {
        m = marcadores.find((x) => x.userData.indice3d === indiceSel) || null;
      }
    }
    if (m) {
      marcadorSel = m;
      resaltarMarcador(m, true);
    }
    visor.pintar();
    return !!m;
  }

  function cargar(ruta3d, opciones) {
    limpiar();
    let opts = opciones;
    if (typeof opts === 'string') opts = {}; // compatibilidad: cargar(ruta3d, avatarUrl)
    opts = (opts && typeof opts === 'object') ? opts : {};
    eventosRuta = Array.isArray(opts.eventos) ? opts.eventos : null;
    camino = (ruta3d && Array.isArray(ruta3d.camino))
      ? ruta3d.camino
        .filter((p) => p && isFinite(+p.x) && isFinite(+p.z) && isFinite(+p.t))
        .map((p) => ({ x: +p.x, z: +p.z, cota: +p.cota || 0, t: +p.t, planta_id: p.planta_id }))
      : [];
    eventos3d = (ruta3d && Array.isArray(ruta3d.eventos)) ? ruta3d.eventos : [];
    sinTrazar = Number(ruta3d && ruta3d.sin_trazar) || 0;
    if (!camino.length) return false;

    grupo = new THREE.Group();
    grupo.name = 'reproductorRuta';
    construirEstela();
    construirMarcadores();
    monigote = crearMonigote();
    grupo.add(monigote);
    (visor.raiz || visor.escena).add(grupo);

    tActual = +camino[0].t;
    ultimo = null;
    fase = 0;
    setT(tActual);
    if (opts.seleccionar !== undefined && opts.seleccionar !== null) {
      seleccionar(opts.seleccionar);
    }
    return true;
  }

  function marcarRecorridoSinTrazar(mostrar) {
    const visible = (mostrar === undefined) ? true : !!mostrar;
    if (lineaDiscontinua) {
      lineaDiscontinua.visible = visible;
      visor.pintar();
    }
    return { directos: numDirectos, sin_trazar: sinTrazar, visible };
  }

  return {
    /** Carga una ruta3d ({camino,eventos}) y opciones {eventos, seleccionar}. */
    cargar,
    /** Coloca el monigote en el instante t (epoch). */
    setT,
    get t() { return tActual; },
    /** Duración real de la ruta en segundos. */
    duracion() {
      if (camino.length < 2) return 1;
      return Math.max(1, +camino[camino.length - 1].t - +camino[0].t);
    },
    /** ¿Hay ruta cargada? */
    activo() { return camino.length > 0 && !!monigote; },
    /** Encuadra la maqueta completa. */
    enfocar() { if (visor.verTodas) visor.verTodas(); else visor.pintar(); },
    /** Resalta el marcador del evento de primer nivel indicado (-1 lo limpia). */
    seleccionar,
    /** Muestra u oculta los tramos directos (sin trayecto dibujado). */
    marcarRecorridoSinTrazar,
    /** Índice seleccionado actualmente. */
    get seleccionado() { return indiceSel; },
    /** Número de tramos directos detectados y contador del backend. */
    tramosSinTrazar() { return { directos: numDirectos, sin_trazar: sinTrazar }; },
    dispose() {
      limpiar();
      camino = [];
      eventos3d = [];
      eventosRuta = null;
      sinTrazar = 0;
      tActual = 0;
    },
  };
}
