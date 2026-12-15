# 48 · Acceso (entradas/salidas) por cámaras o por líneas

Sustituye `camaras.puerta` / `camaras.salida` por una configuración **por local**,
editable en Configuración → Locales → **Editar puertas** (solo administradores).

## Modos (`locales.modo_acceso`)
- **camaras** (por defecto): cada cámara tiene **un único sentido** (`entrada` | `salida`) en
  `acceso_camaras`; puede haber varias cámaras por sentido. Cada estancia nueva en ella es un evento.
- **lineas**: varias líneas activas en `acceso_lineas`; cada una guarda `direccion_entrada`
  (1 | 2) = la dirección de cruce que es ENTRADA; la contraria es SALIDA.

Al cambiar de modo se conservan ambas configuraciones (solo cambia el modo activo).

## Geometría de las flechas (motor/cruces.py)
`signed_distance = (dx·(py−y1) − dy·(px−x1)) / len`. Dirección 1 = el punto pasa de distancia
positiva a negativa → vector de movimiento `(dy, −dx)/len`; dirección 2 = el opuesto.
La previsualización dibuja ambas flechas perpendiculares; la elegida es ENTRADA (verde), la
opuesta SALIDA (roja). Coordenadas del lienzo 750×562.

## Datos (migración `sql/2026-12-15-acceso-modo-puertas.sql`, idempotente)
- `locales.modo_acceso`, `locales.acceso_recalc_pendiente`.
- `acceso_camaras(local_id, camara_id UNIQUE, sentido)`, `acceso_lineas(local_id, linea_id UNIQUE, direccion_entrada)`.
- `cruces_lineas.notificacion_vista`, `fichajes.entrada_cruce_id/salida_cruce_id`.
- Backfill: `puerta=1,salida=0`→entrada; `salida=1,puerta=0`→salida; ambas/ninguna→sin asignar.
  Las columnas `camaras.puerta/salida` **se conservan** (sin uso).
- Vista `v_acceso_eventos(local_id, fuente estancia|cruce, fuente_id, camara_id, linea_id, persona_id, instante, sentido, notificacion_vista)`.
  Persona efectiva del cruce: `CASE WHEN asociacion_bloqueada=1 THEN cl.persona_id ELSE COALESCE(av.persona_id, cl.persona_id) END`.

## Reglas
- **Aforo** (`locales.aforo_actual`): en modo líneas cuenta **todo** cruce válido (con o sin persona);
  en modo cámaras cada estancia nueva de una cámara configurada. Hook transaccional con `FOR UPDATE`
  sobre la fila del local (`libs/accesos.php`: `accesos_hook_estancia_nueva`, `accesos_hook_cruce_nuevo`;
  llamados desde `clasificadorV2.php`, `libs/avistamientos.php` y `ws.php`).
- **Fichajes, personas dentro, notificaciones nominales, KPIs de personas**: requieren persona asociada.
- **Cambio de configuración**: transacción que ajusta `aforo_actual` con
  `neto_hoy(config nueva) − neto_hoy(config anterior)`, reemplaza ambas tablas y marca
  `acceso_recalc_pendiente`. El histórico se recomputa con la configuración vigente (vista) y los
  fichajes se regeneran (`conciliador.php`, últimos `CONFIG_CONCILIADOR_BACKFILL_DIAS` días).
  También se marca recálculo cuando cambia la persona de un cruce (`cruces_historial`).
- **Avisos** (no bloquean): falta entrada o salida en el modo activo.
- **Rutas** (`camaras_puerta_salida`): modo cámaras → listas por sentido; modo líneas → las cámaras con
  alguna línea configurada (ambas listas). Las rutas siguen basándose en estancias.

## Panel
`admin/pages/config/puertas_ajax.php` (GET carga; POST JSON guarda con `csrf` en el cuerpo) y modal
`#puertasModal` en `tab_locales.php` + JS `puertas*()` en `config/javascript.php`.
Se elimina "Tipo de acceso" del alta/edición de cámara.

## Tests
`php tests/accesos_test.php` (mapeo de dirección, validaciones, neto/ajuste de aforo).
