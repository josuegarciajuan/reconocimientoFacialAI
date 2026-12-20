# ADR-0006: Contratos de observación con tiempo explícito, dominio de reloj e incertidumbre

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** cuando exista el primer proveedor sobre vídeo real (LAB01.2) y al medir el error de origen (LAB02.1/LAB04.3).

## Contexto
Auditoría ([auditoria §3](../josvision/auditoria.md#3-conclusión-crítica-para-bodyarena-tiempo-de-origen)): la marca temporal del motor facial se sella tras decodificar con `time.time`; no representa el instante de origen. Los juegos necesitan decidir «antes o después de la señal».

## Decisión
* Tiempo en **enteros µs** con **dominio de reloj** (`clock`) en cada marca y **`t_err_us`** obligatorio. Solo se restan marcas del mismo dominio; si no, el consumidor se abstiene.
* Observación inmutable con `obs_id` estable (grabación), `track_id` por (sesión, fuente, generación) y separación entre calidad, confianza de asociación e incertidumbre de interpretación.
* Imagen normalizada con origen arriba-izquierda, lados anatómicos, `frame_size` obligatorio para distancias; **desconocido ≠ 0**.
* Edad = ahora − origen; caduca al **superar** el TTL (300 ms inclusive válido). Intervalos `[inicio, fin)`; confirmación distinta del primer instante compatible.
* Versionado `josvision.obs/1`: cambios aditivos con la misma mayor; mayor desconocida se rechaza.

## Alternativas
* `float` en segundos (como `FrameCandidate.frame_ts`): sin dominio y con redondeos; descartada.
* Reloj único global: oculta incompatibilidades reales entre audio, vídeo y sensores; descartada.
* Resolver el tiempo en el núcleo con compensación fija: inventaría una precisión que no existe.

## Coste y consecuencias
Más campos por muestra (~100 B) y disciplina en cada proveedor (declarar `t_err_us`). A cambio, cada decisión de tiempo es auditable y el sistema puede decir «no sé».
