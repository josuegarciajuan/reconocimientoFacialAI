# 54 — Compactar estancias seguidas (unificación de instancias)

Fecha: 2026-12-21 · Estado: implementado

## Problema

Una persona sentada delante de su cámara todo el día queda con muchas estancias
de la misma cámara. En `ojos` la persona `BuMSMScQ3qSwcZr3ZWZY43L9m` (#46)
tenía **953 estancias** (869 solo en la cámara 4: 509 en un bloque continuo de
3 h) y 1.322 fotos. Lo continuo de unos minutos queda partido en decenas de
estancias de la misma persona.

## Solución

`tools/compactar_estancias.php` recorre TODAS las personas (`personas.estado <>
'fusionada'`, filtrable con `--local=` / `--persona=`) y, por persona + cámara:

1. Ordena las estancias por `fecha_ini` (desempate por id) y las agrupa mientras
   el hueco con el **fin máximo acumulado** del bloque sea ≤ `--gap` (120 s por
   defecto), la misma ventana `CONFIG_UMBRAL_ESTANCIA`.
2. Un hueco mayor (se levantó y volvió, o se perdió el foco) cierra el bloque.
3. La superviviente es la más antigua del bloque, con `fecha_ini` mínima y
   `fecha_fin` máxima; hereda `video_id` / `avistamiento_id` si le faltaban.
4. Mueve fotos y referencias de `fichajes` a la superviviente y borra las demás.
5. Aplica el tope de fotos de la estancia (`--max-fotos`, 6 por defecto): las
   peor valoradas (misma clave que la portada) se **archivan** (ficheros movidos
   a la carpeta de backup, nunca borrados) y se borra su fila de `fotos`.
6. Recalcula la portada.

La parte pura (agrupación y orden de fotos) vive en `libs/estancias_compactacion.php`.

## Garantías

- `--dry-run` por defecto (sin `--apply` no escribe nada).
- Una transacción por persona: o se aplica todo o nada.
- Antes de borrar: backup en `/root/onx-backups/compactar-estancias-<fecha>/`
  (`estancias_borradas.jsonl`, `fotos_archivadas.jsonl`, `fichajes_reapuntados.jsonl`
  + ficheros de fotos y frames originales).
- Nunca mezcla cámaras ni personas; nunca borra la foto de un avatar.
- Idempotente: una segunda pasada no cambia nada.

## Uso

```bash
php tools/compactar_estancias.php                 # informe (dry-run)
php tools/compactar_estancias.php --apply         # aplica
php tools/compactar_estancias.php --apply --persona=<cod_interno> --local=1
```

En `ojos` (2026-12-21): 953 → 14 estancias para #46, 1.322 → 65 fotos
(1.257 archivadas).

## Pruebas

`tests/compactar_estancias_test.php` (agrupación, huecos, cámaras, idempotencia,
orden de fotos).
