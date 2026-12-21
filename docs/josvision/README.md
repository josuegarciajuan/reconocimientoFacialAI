# JosVision — motor de percepción compartido

**Visión.** Un observador que entiende su entorno: qué ve, dónde está, cómo se mueve, qué cambió, con qué evidencia — y que sabe decir «no hay información suficiente».
JosVision es una biblioteca instalable, independiente de `reconocimientoFacial`, sobre la que aplicaciones distintas (Human Pong, Dance Freeze, FutbolLab, sistema facial, vehículo) programan **solo sus reglas**.

**Prueba decisiva:** un juego nuevo que use datos que el motor ya sabe medir debe necesitar únicamente sus reglas; cambiar de cámara o de modelo no rompe las aplicaciones compatibles.

## Alcance actual (LAB00)

Hecho y verificado **con datos sintéticos**: paquete aislado `packages/josvision/` (solo biblioteca estándar), fuente sintética, sesión síncrona con distribución compartida,
registro reproducible, dos consumidores (pala, quietud), tercer consumidor (diana) sin tocar el paquete, reproducción sin proveedor, informe HTML y verificador.
**No hay** vídeo real, cámara, latencia física, suelo calibrado, objetos ni integración con aplicaciones reales. Un resultado sintético es evidencia del *software*, nunca de la precisión de un modelo ni del rendimiento de una cámara.

## Primera demostración

```bash
python3 labs/josvision/verify_lab00.py --out /tmp/opencode/josvision-lab00-1   # un único punto de entrada
# abrir:  /tmp/opencode/josvision-lab00-1/runs/demo-T01/report.html
```
Detalle y valores esperados (T01: 1 150 / 15 000 / 31 200 ms) en [operacion.md](operacion.md). Resultados: `results.json` del directorio indicado; resumen versionado: [evidencia/lab00-resumen.json](evidencia/lab00-resumen.json).

## Navegación

| Documento | Contenido |
|---|---|
| [realtime/](realtime/README.md) | **JosVision Realtime Engine (RT-00…RT-12)**: motor autónomo, sincronización, transporte, perfiles y [informe de auditoría](realtime/INFORME-AUDITORIA.md) |
| [auditoria.md](auditoria.md) | Inventario verificado del motor facial, veredictos y la conclusión sobre el tiempo de origen |
| [arquitectura.md](arquitectura.md) | Límites, diagramas, perfiles |
| [contratos.md](contratos.md) | Tipos, unidades, relojes, errores, persistencia, ejemplos, recorrido de una muestra |
| [plan.md](plan.md) · [fases/](fases/) | Ruta crítica y fichas de las 15 fases / 56 subfases |
| [validacion.md](validacion.md) | Banco, oráculos, tolerancias, matriz JV-01…JV-10 |
| [operacion.md](operacion.md) | Instalación limpia, ejemplos, diagnóstico, reversión, privacidad |
| [guia-demo-en-vivo.md](guia-demo-en-vivo.md) | **Guía de prueba física** de `live-run` (cámara real / `--synthetic`) y LAB03–LAB05 |
| [aceptacion.md](aceptacion.md) | Página de aceptación para programador y propietario |
| [guia-autores.md](guia-autores.md) | Cómo conectar un consumidor nuevo (ejecutable) |
| [reanudar.md](reanudar.md) | Cómo retomar («continúa con LAB01.1») |
| [estado.json](estado.json) | **Registro canónico** (única fuente de estados) |
| [modelos/rtmpose.md](modelos/rtmpose.md) | Ficha del proveedor de pose (licencia/sha256 pendientes de la puerta 1) |
| [modelos/mediapipe-pose.md](modelos/mediapipe-pose.md) | Pose en el navegador para `/rf/lab` (MediaPipe Pose local, Apache-2.0, sha256 fijados) |
| ADR RT | [0016](../adr/0016-josvision-runtime-autonomo-y-transporte.md) · [0017](../adr/0017-josvision-proveedor-pose-servidor.md) · [0018](../adr/0018-josvision-validacion-servidor-de-lat01.md) · [0019](../adr/0019-josvision-revision-cargada-y-camaraip-sin-ffmpeg.md) · [0020](../adr/0020-josvision-revision-de-adr-0013-0014-0015.md) |
| ADR | [0005](../adr/0005-josvision-aislamiento-paquete-y-laboratorio.md) · [0006](../adr/0006-josvision-contratos-y-tiempos.md) · [0007](../adr/0007-josvision-politica-de-persistencia.md) · [0008](../adr/0008-josvision-transporte.md) · [0009](../adr/0009-josvision-perfiles-de-capacidad.md) · [0010](../adr/0010-josvision-proveedor-pose-fuera-del-nucleo.md) · [0011](../adr/0011-josvision-distribucion-por-buzones-en-el-laboratorio.md) · [0012](../adr/0012-josvision-ejecucion-en-vivo-backend-inyectable-y-hud-local.md) · [0013](../adr/0013-josvision-pose-en-el-navegador-para-el-banco-visual.md) · [0014](../adr/0014-josvision-camaras-del-proyecto-en-el-banco-visual.md) · [0015](../adr/0015-josvision-ultimo-fotograma-y-latencia-base.md) |

## Fases

| Fase | Contenido | Ficha |
|---|---|---|
| LAB00 | Fundación y laboratorio sintético (8 subfases) | [LAB00](fases/LAB00.md) |
| LAB01 | Vídeo local y postura real (5) | [LAB01](fases/LAB01.md) |
| LAB02 | Cámara de laboratorio y respuesta local (4) | [LAB02](fases/LAB02.md) |
| LAB03 | Quietud corporal y Dance Freeze (3) | [LAB03](fases/LAB03.md) |
| LAB04 | Dos jugadores, suelo y 1, 2, 3, pared (4) | [LAB04](fases/LAB04.md) |
| LAB05 | Baile y evaluación de una secuencia (4) | [LAB05](fases/LAB05.md) |
| LAB06 | Dos aplicaciones independientes (5) | [LAB06](fases/LAB06.md) |
| LAB07 | Objetos, acciones y memoria reciente (5) | [LAB07](fases/LAB07.md) |
| LAB08 | Varias cámaras y espacio común (3) | [LAB08](fases/LAB08.md) |
| MOV01–MOV03 | Rama móvil: cámara móvil, coche, dron (2+2+2) | [MOV01](fases/MOV01.md) · [MOV02](fases/MOV02.md) · [MOV03](fases/MOV03.md) |
| EXT01–EXT02 | Memoria, consulta, descripción, predicción, acción nueva (2+3) | [EXT01](fases/EXT01.md) · [EXT02](fases/EXT02.md) |
| RT | JosVision Realtime Engine: motor autónomo, RT-00…RT-12 | [RT](fases/RT.md) |
| VAL01 | Prueba final de reutilización (4) | [VAL01](fases/VAL01.md) |

## Estado

Fuente única: [estado.json](estado.json). Resumen al cierre de esta ejecución:

```
DOCUMENTACION_DEL_PLAN = COMPLETA
LAB00 = VERIFICADA_CON_DATOS_SINTETICOS
LAB01 = PARCIAL_BLOQUEADA_POR_PUERTAS_1_3 (puerta 1 PENDIENTE -> live-run en --synthetic)
LAB02 = IMPLEMENTADO_SIN_VERIFICAR_SINTETICO (software + conexion con live-run; fisico pendiente)
LAB03 = IMPLEMENTADO_SIN_VERIFICAR_SINTETICO (body.motion, quietud y Dance Freeze)
LAB04 = IMPLEMENTADO_SIN_VERIFICAR_SINTETICO (carriles, suelo, sincronia y rondas)
LAB05 = IMPLEMENTADO_SIN_VERIFICAR_SINTETICO (coreografia, forma/amplitud, ritmo y validacion)
LIVE_DEMO = IMPLEMENTADO_SIN_VERIFICAR (live-run + HUD local + registro; prueba fisica pendiente)
VISION_SOBRE_VIDEO_REAL = SIN_VALIDAR
LATENCIA_FISICA = SIN_MEDIR
INTEGRACION_EN_APLICACIONES_REALES = NO_REALIZADA
RT_00_A_RT_12 = IMPLEMENTADO_SIN_VERIFICAR (latencia fisica SIN MEDIR; LAT-01 NO APROBADA; G2 bloqueado)
SIGUIENTE_SUBFASE_RECOMENDADA = LAB06.1 (bloqueada: falta prueba fisica de M1 y LAB03-05)
SIGUIENTE_SUBFASE_INICIADA = NO
ALCANCE_EJECUTABLE_RESTANTE = M1-M5 con datos sinteticos; nada fisico verificado
```
Revisión del operador: **no realizada**. LAB01 y LAB02 integrados en `main` (LAB02 en
9f2bd62); M1-M5 (live-run y LAB03–LAB05) en la rama
`work/20261220T211516Z-josvision-live-demo`, pendiente de integración.

**Siguiente paso:** prueba física de `live-run` según [guia-demo-en-vivo.md](guia-demo-en-vivo.md)
(cuando la puerta 1 esté aprobada) y fijar los umbrales de operador de LAB03.2/LAB04.
