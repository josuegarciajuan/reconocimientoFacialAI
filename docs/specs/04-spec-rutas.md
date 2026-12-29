# Spec 04 — Rutas como sesiones de actividad

> Fecha: 2026-12-29 · Estado: implementado · Sustituye el modelo antiguo (entrada→salida).
>
> Ámbito: `sql/2026-12-29-rutas-sesiones.sql`, `libs/rutas_sesiones.php`,
> `libs/rutas3d.php`, `tools/recalcular_rutas.php`,
> `admin/pages/rutas/{list,javascript,acciones_ajax}.php`,
> `admin/pages/visitantes/edit.php`, `admin/datatables.php`,
> `admin/pages/config/plano3d/reproductor_ruta.js`.
> Complemento 3D: **[45 · Trayectos y reproductor 3D](45-trayectos-3d.md)**.

## 1. Qué es una ruta (definición vigente)

Una **ruta** es una **sesión de actividad** de una persona dentro de un local.
Empieza con la primera evidencia fiable (una estancia o un cruce) y termina
cuando pasan **más de N minutos sin evidencias**; no exige cámara de entrada ni
de salida. Los datos de origen siguen siendo `estancias` y `cruces_lineas`; el
índice de rutas (`rutas_sesiones` + `rutas_eventos`) es **regenerable**.

## 2. Modelo antiguo (retirado para rutas)

El modelo anterior encadenaba estancias entre una cámara de entrada y una de
salida con `construye_ruta($entrada, $camaras_salida)` y `obtener_ruta()` /
`obtener_rutas()` en `libs/rutas.php`; `rutas/list.php` y `javascript.php`
dibujaban esa cadena en el croquis 2D.

- **Ya no se usa para calcular ni listar rutas**: las filas, el detalle y el
  reproductor salen de `libs/rutas_sesiones.php` (y del `ruta3d` de
  `rutas3d_desde_eventos()`).
- `libs/rutas.php` **se conserva como código heredado** (compatibilidad con
  utilidades antiguas); `a=2` (nodos entre cámaras) sigue disponible como
  legado. El antiguo `a=1` muerto se retiró.
- `a=3` (`?a=3&inicio_id=N`) se mantiene como **shim de compatibilidad**:
  localiza la sesión que contiene esa estancia y responde con el contrato nuevo
  (`legacy: true`).

## 3. Reglas de corte y configuración

| Regla | Detalle |
|---|---|
| Inactividad | `locales.ruta_inactividad_minutos`, entero **1..1440**, por defecto **30**. Se edita en la ficha del local (`admin/pages/locales`, configuración). |
| Inicio | Primera evidencia fiable de la persona en el local (estancia o cruce). No requiere entrada/salida. |
| Fin | Se cierra cuando el hueco supera **N minutos**; un hueco de **exactamente N minutos** sigue en la misma ruta. |
| Fin efectivo acumulado | El hueco se mide desde el máximo `fecha_fin` de las estancias y el instante de los cruces ya incluidos en la sesión. Con solapes, el máximo manda. |
| Estado | Derivado al leer: `en_curso` si `ahora - fin_efectivo ≤ N`, `cerrada` en caso contrario. No se persiste. |
| Aislamiento | Todo se calcula por `local_id` + `persona_id`. Una evidencia pertenece a una única ruta. |

## 4. Evidencias admitidas y orden

- **Estancias**: todas las de la persona en cámaras del local, tengan o no
  entrada/salida. Son **paradas** con duración (`fecha_ini..fecha_fin`).
- **Cruces**: solo los de `cruces_lineas` con
  `estado_asociacion IN ('identificado_auto','identificado_manual')` y persona
  efectiva de la persona (misma regla que `cruces_persona_efectiva_sql()`:
  `asociacion_bloqueada = 1` usa `cl.persona_id`; si no,
  `COALESCE(av.persona_id, cl.persona_id)`). Son **hitos instantáneos**
  (`capture_ts`, o `fecha` si falta).
- El resto de cruces (`pendiente`, `ambiguo`, `no_identificado`,
  `legacy_sin_verificar`, manuales de no identificado, etc.) **no altera la
  ruta**.
- **Anidamiento**: un cruce que cae dentro de una estancia de su **misma
  cámara** (`fecha_ini ≤ instante ≤ fecha_fin`) no se descarta ni crea
  movimiento extra: se guarda como `anidados` de esa parada y cuenta en
  `num_cruces`. Un cruce de otra cámara durante la estancia sigue siendo evento
  de primer nivel.
- **Orden estable**: por `(instante, tipo, id)`, con `estancia` antes que
  `cruce` en empate.

### Sin validación de distancias ni velocidades

No se validan distancias ni velocidades entre evidencias. **Todos** los eventos
fiables se muestran tal cual, en orden cronológico; no existe el estado
«ubicación desconocida». La geometría (maqueta, grafo de trayectos, cotas) sirve
**solo para dibujar e interpolar**, nunca para descartar evidencias.

## 5. Estructura del índice (regenerable)

La fuente de verdad son `estancias` y `cruces_lineas`. El índice es una caché
derivada que se puede reconstruir de forma idempotente conservando ids.

### `locales.ruta_inactividad_minutos`
Columna `INT NOT NULL DEFAULT 30` (rango de uso 1..1440).

### `rutas_sesiones`
Una fila por sesión (`local_id`, `persona_id`).

| Campo | Uso |
|---|---|
| `fecha_ini`, `fecha_fin_evidencia` | Inicio y fin efectivo de la sesión (no incluye la espera de cierre). |
| `num_estancias`, `num_cruces`, `num_camaras` | Conteos (los cruces anidados suman en `num_cruces`). |
| `primer_tipo` / `primer_evidencia_id` | Primera evidencia de primer nivel. |
| `ultimo_tipo` / `ultimo_evidencia_id` | Última evidencia de primer nivel. |
| `version_calculo` | `RUTAS_SESION_VERSION` (1); cambiarla fuerza recálculo. |
| índices | `(local_id, persona_id, fecha_ini)`, `(local_id, fecha_fin_evidencia)`, `(local_id, fecha_ini)`. |

### `rutas_eventos`
Evidencias de cada ruta (`ruta_id`, `tipo`, `estancia_id`, `cruce_id`, `orden`),
con `evidencia_id` generada (`COALESCE(estancia_id, cruce_id)`), `UNIQUE`
`(ruta_id, tipo, evidencia_id)` e índices por ruta/orden/estancia/cruce. Incluye
los cruces anidados en el orden plano.

### `rutas_recalculo_pendiente`
Cola idempotente por `(local_id, persona_id)` (`UNIQUE`), con `desde`, `motivo`
y `solicitado_en`; al re-marcar conserva el **menor** `desde`.

## 6. Invalidación y recálculo

### Marcado desde hooks
`rutas_marcar_recalculo()`, `rutas_marcar_recalculo_persona()`,
`rutas_marcar_recalculo_estancia()` y `rutas_marcar_recalculo_cruce()` encolan
la persona (y las anteriores/nuevas implicadas) sin romper la ingesta
(`try/catch` + log si el índice aún no existe). Se invoca desde:

- creación/ampliación de estancias (`libs/avistamientos.php`),
  `clasificadorV2.php`, compactación (`tools/compactar_estancias.php`);
- cruces (`libs/cruces_personas.php`, `cruce_continuo`, reconciliación);
- fusiones, separaciones y deshacer (`libs/avistamientos.php`).

### Procesado en lectura
`rutas_procesar_pendientes($local_id, $limite)` reconstruye cada persona
pendiente y borra su fila solo si no cambió `solicitado_en` entretanto. Se
ejecuta antes de leer rutas en `admin/datatables.php` (tabla `rutas`),
`admin/pages/rutas/acciones_ajax.php` (`a=3/6/7`) y
`admin/pages/visitantes/edit.php`.

### Backfill / recálculo manual
`php tools/recalcular_rutas.php` recorre personas no fusionadas y reconstruye
`rutas_sesiones` + `rutas_eventos` **por persona** (transaccional e
idempotente; conserva ids emparejando sesiones por primera evidencia o
cualquier evidencia compartida).

```bash
php tools/recalcular_rutas.php                 # dry-run (por defecto), no escribe
php tools/recalcular_rutas.php --local=1       # limita a un local
php tools/recalcular_rutas.php --persona=<cod|id> --limite=20
php tools/recalcular_rutas.php --apply         # aplica por persona (todo o nada)
```

- `--dry-run` es el modo por defecto; sin `--apply` no escribe nada.
- Informa por persona de `creadas/actualizadas/retiradas`, evidencias y sesiones.
- Una segunda pasada con `--apply` no cambia nada (idempotencia).

## 7. Contrato HTTP (`a=6`, `a=7`, `a=3`)

Todos los endpoints se acotan a `$_SESSION["local_id"]`; una ruta de otro local
devuelve `404` con `{ok:false,error:"ruta no encontrada"}`. Antes de leer
procesan la cola con `rutas_procesar_pendientes($local_id, 50)`.

| Endpoint | Uso | Respuesta |
|---|---|---|
| `acciones_ajax.php?a=6&ruta_id=N` | Detalle por id de ruta | `rutas_detalle()` + `avatar` + `lineas_plano` |
| `acciones_ajax.php?a=7&estancia_id=N` | Detalle de la ruta que contiene la estancia | Igual + `evidencia` |
| `acciones_ajax.php?a=7&tipo=cruce&cruce_id=N` | Detalle de la ruta que contiene el cruce | Igual + `evidencia` |
| `acciones_ajax.php?a=3&inicio_id=N` | Legado: sesión que contiene la estancia | Contrato nuevo + `legacy:true`, `inicio_id`, `persona_id` |

Forma común:

```json
{
  "ok": true,
  "ruta": {
    "id": 123,
    "local_id": 1,
    "persona": {"id": 7, "nombre": "…", "cod_interno": "…"},
    "inicio": "2026-12-29 08:10:00",
    "fin": "2026-12-29 09:45:12",
    "estado": "cerrada",
    "duracion_s": 5712,
    "resumen": {"t_ini": 0, "t_fin": 0, "num_estancias": 3, "num_cruces": 4,
                "num_camaras": 2, "primer_tipo": "estancia", "ultimo_tipo": "cruce"},
    "eventos": [ /* estancias y cruces de primer nivel */ ],
    "ruta3d": { "unidades": "m", "eventos": [], "camino": [], "sin_trazar": 0 },
    "avatar": ""
  },
  "avatar": "",
  "lineas_plano": []
}
```

- `eventos[]` estancia: `tipo, id, inicio, fin, duracion_s, camara{id,nombre},
  fotos[]{id,captured_at,url,original_url}, cruces_anidados[]`.
- `eventos[]` cruce: `tipo, id, instante, linea{id,nombre}, camara{id,nombre},
  direccion`.
- `evidencia` (solo `a=7`): `{tipo, id, instante, indice}`; `indice` es la
  posición del evento de **primer nivel** en `ruta.eventos` (para un cruce
  anidado, la estancia que lo contiene); `-1` si no se encuentra.
- `ruta3d` es `null` si el local no tiene maqueta 3D; si no, lo construye
  `rutas3d_desde_eventos()` (ver spec 45).

## 8. Deep-links y enlaces a la captura

- Abrir una ruta por id: `?page=rutas&ruta_id=N` (también desde la ficha de la
  persona, bloque «Rutas recientes → Reproducir en 3D»).
- Abrir la ruta de una estancia: `?page=rutas&estancia_id=N` (enlace «Ruta» de
  la tabla de estancias en `admin/datatables.php`).
- Abrir la ruta de un cruce: `?page=rutas&cruce_id=N` (resuelto vía `a=7`).
- `persona_id` en la URL solo filtra el listado.
- Cada foto de la cronología enlaza a la captura de la persona:
  `?page=visitantes&mode=editar&id=<persona>&foto_id=<foto>#foto-<foto>`.

## 9. Despliegue y operación

- La migración `sql/2026-12-29-rutas-sesiones.sql` es **aditiva e idempotente**
  y, al ser un fichero `sql/` nuevo, la aplican solos `deploy_prod.sh`
  (laboral) y `deploy_ojos.sh` (ojos) durante el despliegue (`deploy_all.sh`
  cubre ambas instancias).
- **Tras desplegar hay que ejecutar el backfill en cada instancia** (primero en
  seco y después aplicando):

```bash
php tools/recalcular_rutas.php              # dry-run: revisar contadores
php tools/recalcular_rutas.php --apply      # materializar el índice
```

- Sin backfill, las rutas aparecen vacías hasta que cada persona encola su
  recálculo por hooks o se procesa `rutas_recalculo_pendiente`.
- Ajustar `locales.ruta_inactividad_minutos` por local si no se quiere el
  umbral por defecto de 30 minutos.

## 10. Criterios de éxito verificables

- [ ] Una persona con solo estancias (sin entrada/salida) obtiene rutas y una
      persona con solo cruces fiables también.
- [ ] Un hueco de 30:00 min con umbral 30 mantiene la misma ruta; 30:01 crea una
      nueva. El hueco se cuenta desde el fin efectivo máximo de la sesión.
- [ ] Un cruce `identificado_auto`/`identificado_manual` aparece en la ruta; los
      cruces `pendiente`/`ambiguo`/`no_identificado` no la alteran.
- [ ] Un cruce dentro de una estancia de su misma cámara se muestra anidado en la
      parada y no genera movimiento extra.
- [ ] Cambiar una estancia/cruce, fusionar/separar/deshacer o compactar encola
      la persona; abrir el listado o el detalle refleja el cambio.
- [ ] `php tools/recalcular_rutas.php --apply` es idempotente (segunda pasada sin
      cambios) y conserva los ids de ruta existentes.
- [ ] `a=6`/`a=7`/`a=3` devuelven el contrato y `404` para rutas de otro local.
- [ ] Deep-links `ruta_id`, `estancia_id` y `cruce_id` abren el reproductor en la
      evidencia correcta; las fotos enlazan a la captura.
- [ ] Tests: `tests/rutas_sesiones_test.php`, `tests/rutas3d_test.php` y
      `tests/js/reproductor_ruta.test.mjs` en verde.

---

> Referencia histórica del diseño anterior: se conserva en el historial de git
> de este documento; `libs/rutas.php` mantiene `construye_ruta()` /
> `obtener_ruta()` como código heredado.
