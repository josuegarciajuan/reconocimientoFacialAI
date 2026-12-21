# JosVision Realtime Engine (RT-00 a RT-12)

Punto de entrada de la evolución arquitectónica que convierte JosVision en un motor
de percepción visual **autónomo, multicámara y multiaplicación**: captura continua,
identidad de fotograma, planificador de inferencia, sincronización estricta
imagen-percepción, memoria temporal acotada, transporte persistente y medición honesta
de latencia.

> **Estado honesto:** la implementación está completa y verificada con fuentes
> sintéticas/codecs reales, un proveedor real en servidor (MediaPipe Pose Landmarker,
> modelo ya autorizado), transporte WebSocket local y navegador automatizado. **La
> latencia física y la webcam real NO se han medido**; LAT-01 **no** está aprobada y
> G2 (PER-04/PER-05) sigue bloqueado. Ver [pendientes.md](pendientes.md).

## Qué cambió

| Antes | Después |
|---|---|
| Un único `ffmpeg` por cámara y `GET /live/latest` por fotograma | Motor `josvision-runtime`: fuente persistente, último fotograma, planificador y asociación por identidad |
| Inferencia solo en el navegador (MediaPipe WASM) | Proveedor real en servidor (MediaPipe Pose Landmarker) + proveedor simulado marcado como tal + ONNX/RTMPose bloqueado por puerta 1 |
| `X-Frame-Replaced = sourceSeq - 1` (contaba todos los fotogramas) | `X-Frame-Skipped` por consumidor y `X-Frame-Generation` |
| `camaraip` en modo último fotograma lanzaba `ffmpeg` | Proxy directo del bridge (`camaraip/latest.jpg`), sin `ffmpeg` ni recode |
| Imagen (`<img>`) y overlay podían venir de bitmaps distintos | Un solo `ImageBitmap` dibujado en el canvas de imagen, el de trabajo y el overlay |
| Tracker de brazos JS no detectaba huecos > 250 ms | Paridad exacta con `josvision.arms` (prueba de paridad JS↔Python) |
| LAT-01 se podía aprobar con evidencia del cliente | Validación en servidor: fuente real, sesión de runtime del servidor, métricas suficientes, revisión vigente, sin diagnósticos bloqueantes y latencia física medida |
| Revisión «active» = desplegado | La revisión cargada al arrancar se compara con el checkout en el despliegue |

## Documentos

| Documento | Contenido |
|---|---|
| [arquitectura.md](arquitectura.md) | Diagrama, componentes, procesos/hilos, principios A–Z |
| [diagnostico-inicial.md](diagnostico-inicial.md) | RT-00: dónde se origina el retraso, causas confirmadas/probables/descartadas, 1,5 FPS |
| [implementacion.md](implementacion.md) | Qué se implementó en cada fase RT-00…RT-12 y dónde |
| [contratos.md](contratos.md) | `FrameIdentity`, contadores y reconciliación, cobertura, eventos, transporte |
| [perfiles.md](perfiles.md) | 8 perfiles versionados, umbrales y evaluación |
| [medicion-latencia.md](medicion-latencia.md) | T_SOURCE…T_PRESENT, dominios de reloj, ventanas, calibración con destellos |
| [matriz-pruebas.md](matriz-pruebas.md) | Matriz de trazabilidad requisito→prueba→evidencia→nivel→estado |
| [benchmarks.md](benchmarks.md) | Resultados reproducibles (escenarios, fuentes, retrasos, multicámara, navegador, modelo real) |
| [despliegue.md](despliegue.md) | Despliegue, activación controlada, health/readiness, revisión cargada |
| [reversion.md](reversion.md) | Reversión de código, servicios y datos |
| [pendientes.md](pendientes.md) | Bloqueos, limitaciones y siguiente prueba física |
| [INFORME-AUDITORIA.md](INFORME-AUDITORIA.md) | **Informe principal para la sesión auditora** |

Evidencia JSON: [../evidencia/realtime/](../evidencia/realtime/) (`rt00-baseline.json` …
`rt12-deployment.json`, `realtime-summary.json`).

## Verificación reproducible

```bash
# rápida (pruebas + estáticas, ~40 s)
python3 labs/josvision/verify_realtime.py --quick --out /tmp/opencode/jv-rt-quick
# completa (añade banco, transporte, estabilidad 60 s, modelos reales y navegador)
python3 labs/josvision/verify_realtime.py --full --out /tmp/opencode/jv-rt-full
# modos sueltos
python3 labs/josvision/verify_realtime.py --bench|--transport|--stability|--browser|--models
python3 labs/josvision/verify_realtime.py --validate-evidence
```

Código de salida ≠ 0 si falla una prueba obligatoria. Los modos no ejecutados quedan
como `NOT_RUN` en la evidencia (nunca como PASS implícito).

## Estado resumido (ver [estado.json](../estado.json))

```
RT-00 PASS_SYNTHETIC     RT-06 PASS_LOCAL          RT-12 PENDIENTE_WORKFLOW
RT-01 PASS_PARCIAL       RT-07 PASS_SIMULATED      LAT-01 = NO APROBADA
RT-02 PASS_PARCIAL       RT-08 PASS_UNIT           PER-04 = BLOQUEADA
RT-03 PASS_UNIT          RT-09 PASS_UNIT (física SIN MEDIR)
RT-04 PASS_REAL_MODEL_PARCIAL   RT-10 PASS_SERVIDOR_UI
RT-05 PASS_BROWSER_E2E   RT-11 PASS_PARCIAL
```
