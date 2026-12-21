# 55 — Cruce continuo por persona y línea (misma regla que las caras)

Fecha: 2026-12-21 · Estado: implementado

## Problema

La misma mejora que se aplicó a las caras de una persona estancia prolongada
(spec 53: estancia continua + cuota de fotos; spec 54: compactar estancias) no
existía para los cruces de línea. Una persona parada/oscilando junto a una
línea, o un track que se pierde y se recrea, generaba **un cruce con foto cada
pocos segundos** de la misma persona en la misma línea.

El motor (`motor/cruces.py`) solo bloquea el mismo `track` durante 60 s
(`RF_CRUCE_TRACK_COOLDOWN`) y deduplica espacialmente unos segundos. Si el
tracker le asigna otra pista, no hay freno. Al emitir el evento aún no se sabe
quién es: la persona del cruce llega después en `cruces_reconciliar_fila`.

## Solución

### 1. Agrupación pura (`libs/cruces_continuo.php`)

Misma regla que `libs/estancias_compactacion.php`, por **persona + línea**:

- Se ordenan los cruces por instante (`capture_ts`; si no, `fecha`) y se
  encadenan mientras el hueco con el último instante acumulado sea
  ≤ `CONFIG_CRUCE_CONTINUO_S` (**120 s** por defecto).
- Un hueco mayor (se fue y volvió) cierra el bloque y abre otro.
- Nunca se mezclan líneas ni personas.
- Los cruces con `asociacion_bloqueada = 1` (decisión manual) quedan fuera.
- De cada bloque se elige un **cruce principal**: caja corporal válida, mayor
  área (cuerpo más visible), el más antiguo y, a igualdad, el id menor.
  El resto son **continuaciones** (`continuacion_de = <principal>`).

### 2. Aplicación (`libs/cruces_personas.php`)

- `cruces_continuo_aplicar($cruce_id)`: hook que se llama desde
  `cruces_aplicar_auto` tras asignar persona al cruce (cubre la reconciliación
  en vivo de `avistamientos.php` y la periódica de `vinculador.php`). Busca el
  bloque de esa persona+línea y aplica la regla. Nunca rompe la ingesta
  (try/catch).
- `cruces_continuo_aplicar_bloque(...)`:
  - marca `continuacion_de` del resto al principal (solo si
    `asociacion_bloqueada = 0`);
  - registra el cambio en `cruce_asignaciones_historial` (mismo estado/persona,
    motivo `Continuacion del cruce #<principal>`);
  - archiva la foto de las continuaciones que sobran respecto a
    `CONFIG_CRUCE_MAX_FOTOS` (**1** por defecto). La foto se **mueve** al
    backup (`CONFIG_CRUCE_CONTINUO_BACKUP_DIR`, por defecto
    `/root/onx-backups/cruces-continuos/<linea>/<fichero>.jpg`); nunca se borra.
- La fila del cruce **se conserva** (solo se marca): no cambia el aforo ni los
  fichajes (`accesos.php`). Es el equivalente a no borrar estancias en spec 54
  salvo que aquí se conserva la fila para no tocar contadores.

### 3. Migración (`sql/2026-12-21-cruces-continuos.sql`)

- Columna `cruces_lineas.continuacion_de INT DEFAULT NULL` (id del cruce
  principal; NULL = principal).
- Índices `idx_cruces_continuacion` y `idx_cruces_linea_persona_ts`.
- Aditiva e idempotente; `deploy_prod.sh` / `deploy_ojos.sh` la aplican al ser
  un `sql/` nuevo.

### 4. Config (`config/config.php`)

| Constante | `.env` | Defecto |
|---|---|---|
| `CONFIG_CRUCE_CONTINUO_S` | `RF_CRUCE_CONTINUO_S` | 120 |
| `CONFIG_CRUCE_MAX_FOTOS` | `RF_CRUCE_MAX_FOTOS` | 1 |
| `CONFIG_CRUCE_CONTINUO_BACKUP_DIR` | `RF_CRUCE_CONTINUO_BACKUP_DIR` | `/root/onx-backups/cruces-continuos` |

### 5. Hacia atrás (`tools/compactar_cruces.php`)

Recorre TODOS los cruces `identificado_auto` (sin bloqueo manual), agrupa por
persona+línea y aplica la misma regla al histórico:

- `--dry-run` por defecto (lista cuántos se marcarían y archivarían).
- `--apply` aplica; `--gap=`, `--max-fotos=`, `--local=`, `--linea=`,
  `--backup-dir=`.
- Una transacción por bloque; backup en
  `/root/onx-backups/compactar-cruces-<fecha>/` (`cruces_continuacion.jsonl`,
  `fotos_archivadas.jsonl` + JPG archivados).
- Idempotente: una segunda pasada no cambia nada.

```bash
php tools/compactar_cruces.php              # informe (dry-run)
php tools/compactar_cruces.php --apply      # aplica
php tools/compactar_cruces.php --apply --local=1
```

### 6. Motor (`motor/cruces.py`)

Sin cambios: en el motor no se conoce la persona, y el dedup existente (track +
espacial) ya cubre la misma pista. No se añade un pre-filtro por posición porque
suprimiría a OTRA persona cruzando el mismo punto en la ventana (pérdida de
recall). La regla "misma persona" se aplica donde se conoce la identidad.

## Resultado esperado

Persona oscilando junto a una línea o track que se recrea: **1 cruce principal
con foto por presencia continua** (huecos ≤ 120 s); el resto, marcados como
continuación sin foto. Aforo y fichajes sin cambios.

## Pruebas

- `tests/cruce_continuo_test.php` (agrupación, huecos, persona/línea, manual,
  principal por caja, fotos conservadas, idempotencia, config por defecto).
- `tests/cruces_personas_test.php` sigue verde.

## Despliegue

`bash deploy/ojos/deploy_all.sh` (ambas instancias). Después, en cada
instancia: `php tools/compactar_cruces.php` (dry-run) y `--apply`.
