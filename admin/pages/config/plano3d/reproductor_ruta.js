/*
 * plano3d/reproductor_ruta.js — Reproductor 3D de una ruta sobre la maqueta.
 *
 * Recibe la `ruta3d` que calcula libs/rutas3d.php (camino denso en metros con
 * tiempos) y mueve un monigote simple (cápsulas + cara del avatar) por él.
 *
 * La lógica de tiempo es pura (`posicionEnRuta`) y se testea en
 * tests/js/reproductor_ruta.test.mjs. El controlador se acopla a un visor de
 * viewer.js (crearVisor) y usa su grupo `raiz` y su `pintar()`.
 */

import * as THREE from 'three';
import { posicionEnRuta } from './ruta_tiempo.js';

export { posicionEnRuta };

function crearMonigote(avatarUrl) {
  const g = new THREE.Group();
  const piel = new THREE.MeshStandardMaterial({ color: 0x252729, roughness: 0.8 });
  const miembro = new THREE.MeshStandardMaterial({ color: 0x1c1f24, roughness: 0.85 });

  const torso = new THREE.Mesh(new THREE.CapsuleGeometry(0.15, 0.46, 6, 12), piel);
  torso.position.y = 0.98;
  g.add(torso);

  const cabezaMat = new THREE.MeshStandardMaterial({ color: 0xe8c39e, roughness: 0.6 });
  const cabeza = new THREE.Mesh(new THREE.SphereGeometry(0.16, 20, 16), cabezaMat);
  cabeza.position.y = 1.45;
  g.add(cabeza);

  const brazoGeo = new THREE.CapsuleGeometry(0.05, 0.34, 4, 8);
  const brazoIzq = new THREE.Mesh(brazoGeo, miembro);
  brazoIzq.position.set(-0.2, 1.05, 0);
  const brazoDer = new THREE.Mesh(brazoGeo, miembro);
  brazoDer.position.set(0.2, 1.05, 0);
  g.add(brazoIzq, brazoDer);

  const piernaGeo = new THREE.CapsuleGeometry(0.06, 0.42, 4, 8);
  const piernaIzq = new THREE.Mesh(piernaGeo, miembro);
  piernaIzq.position.set(-0.09, 0.45, 0);
  const piernaDer = new THREE.Mesh(piernaGeo, miembro);
  piernaDer.position.set(0.09, 0.45, 0);
  g.add(piernaIzq, piernaDer);

  const sombra = new THREE.Mesh(
    new THREE.CircleGeometry(0.28, 20),
    new THREE.MeshBasicMaterial({ color: 0x000000, transparent: true, opacity: 0.25, depthWrite: false })
  );
  sombra.rotation.x = -Math.PI / 2;
  sombra.position.y = 0.02;
  g.add(sombra);

  if (avatarUrl) {
    new THREE.TextureLoader().load(avatarUrl, (tex) => {
      tex.colorSpace = THREE.SRGBColorSpace;
      cabezaMat.map = tex;
      cabezaMat.color = new THREE.Color(0xffffff);
      cabezaMat.needsUpdate = true;
    });
  }

  g.userData = { brazoIzq, brazoDer, piernaIzq, piernaDer, cabeza };
  return g;
}

/**
 * Crea un reproductor 3D acoplado a un visor (crearVisor).
 * @param {object} visor objeto devuelto por crearVisor()
 */
export function crearReproductorRuta(visor) {
  let camino = [];
  let grupo = null;      // grupo contenedor (monigote + estela)
  let monigote = null;
  let tActual = 0;
  let fase = 0;
  let ultimo = null;

  function limpiar() {
    if (!grupo) return;
    grupo.traverse((o) => {
      o.geometry?.dispose?.();
      if (o.material) {
        if (Array.isArray(o.material)) o.material.forEach((m) => m.dispose?.());
        else o.material.dispose?.();
      }
    });
    if (grupo.parent) grupo.parent.remove(grupo);
    grupo = null;
    monigote = null;
  }

  function construirEstela() {
    if (!camino.length) return;
    const pts = camino.map((p) => new THREE.Vector3(+p.x, (+p.cota || 0) + 0.06, +p.z));
    const geo = new THREE.BufferGeometry().setFromPoints(pts);
    const mat = new THREE.LineBasicMaterial({ color: 0x9a6bff, transparent: true, opacity: 0.9 });
    grupo.add(new THREE.Line(geo, mat));
    // Puntos de los eventos (pasos) como pequeñas esferas.
    // (se derivan del camino; los eventos exactos los da el 2D con horas)
  }

  return {
    /** Carga una ruta3d ({camino,eventos}) y (opcional) el avatar. */
    cargar(ruta3d, avatarUrl) {
      limpiar();
      camino = (ruta3d && Array.isArray(ruta3d.camino)) ? ruta3d.camino : [];
      if (!camino.length) return false;
      grupo = new THREE.Group();
      grupo.name = 'reproductorRuta';
      construirEstela();
      monigote = crearMonigote(avatarUrl);
      grupo.add(monigote);
      (visor.raiz || visor.escena).add(grupo);
      tActual = +camino[0].t;
      ultimo = null;
      this.setT(tActual);
      return true;
    },
    /** Coloca el monigote en el instante t (epoch). */
    setT(t) {
      if (!camino.length || !monigote) return;
      const p = posicionEnRuta(camino, t);
      if (!p) return;
      tActual = +t;
      monigote.position.set(p.x, p.cota, p.z);
      if (p.dx || p.dz) monigote.rotation.y = Math.atan2(p.dx, p.dz);
      // Balanceo simple al avanzar.
      const moviendo = !ultimo || Math.abs(p.x - ultimo.x) + Math.abs(p.z - ultimo.z) > 1e-4;
      if (moviendo) fase += 0.55;
      ultimo = { x: p.x, z: p.z };
      const d = monigote.userData;
      if (d) {
        const sw = moviendo ? Math.sin(fase) : 0;
        d.piernaIzq.rotation.x = sw * 0.5;
        d.piernaDer.rotation.x = -sw * 0.5;
        d.brazoIzq.rotation.x = -sw * 0.4;
        d.brazoDer.rotation.x = sw * 0.4;
      }
      visor.pintar();
    },
    get t() { return tActual; },
    /** Duración real de la ruta en segundos. */
    duracion() {
      if (camino.length < 2) return 1;
      return Math.max(1, +camino[camino.length - 1].t - +camino[0].t);
    },
    /** ¿Hay ruta cargada? */
    activo() { return camino.length > 0 && !!monigote; },
    /** Encuadra la maqueta completa. */
    enfocar() { if (visor.verTodas) visor.verTodas(); },
    dispose() { limpiar(); camino = []; },
  };
}
