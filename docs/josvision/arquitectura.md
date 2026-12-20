# JosVision · Arquitectura

Estado: **existe** = verificado en LAB00 (datos sintéticos); **previsto** = diseño, sin código.

## 1. Límites

| Capa | Responsabilidad | Ruta | Estado |
|---|---|---|---|
| **Núcleo** | Tipos públicos, sesión, reloj, validación, distribución de muestras, estado, escritor/lector de ejecuciones. Sin entorno, SQL, red ni efectos al importar. | `packages/josvision/src/josvision/` (`types.py`, `timebase.py`, `session.py`, `store.py`, `sources.py`, `jsonio.py`, `errors.py`) | existe |
| **Análisis opcional** | Reglas de brazos (`arm.metrics`, `arm.episodes`) activables por capacidad. | `packages/josvision/src/josvision/arms.py` | existe |
| **Proveedores** | Transforman una entrada en observaciones. LAB00: fuente sintética y lector de muestras (`RunReplaySource`). Previstos: vídeo (LAB01), cámara (LAB02). | `labs/josvision/src/josvision_lab/synthetic.py`; `sources.py` | existe (sintético, grabación); previsto (vídeo, directo) |
| **Laboratorio** | Generadores, oráculos, consumidores de demostración, informe, comparador, CLI, verificador. Se puede quitar sin afectar al paquete. | `labs/josvision/` | existe |
| **Aplicaciones** | Pala, quietud, diana (LAB00); Human Pong, Dance Freeze, facial, vehículo (futuro). **Su política nunca entra en el núcleo.** | `labs/josvision/examples/`, aplicaciones externas | existe (3 ejemplos); previsto (reales) |
| **Transporte** | Llamada local (LAB00). Previsto: canal persistente local, WebSocket de cliente, HTTP de consulta. | — | previsto (ADR-0008) |

Regla de dependencia: `aplicación → josvision (API pública)`; `laboratorio → josvision`; `josvision → biblioteca estándar`.
Nada importa `motor.*`. El sistema facial no importa JosVision hasta LAB06.2 y, entonces, mediante un adaptador opcional y desactivado por defecto.

## 2. Componentes

```mermaid
flowchart LR
  subgraph Proveedores
    SYN[SyntheticArmSource<br/>lab]
    REP[RunReplaySource<br/>paquete]
    VID[Vídeo/RTMPose<br/>LAB01 previsto]
    CAM[Cámara local/RTSP<br/>LAB02 previsto]
  end
  subgraph Nucleo[Núcleo josvision]
    S[Session<br/>ingest · advance_clock · state]
    V[Validación y orden<br/>duplicados · vigencia]
    ARM[ArmAnalyzer<br/>arm.metrics · arm.episodes]
    W[RunWriter<br/>manifest + JSONL]
  end
  subgraph Consumidores
    P[Pala]
    Q[Quietud]
    T[Diana]
    X[Juego / sistema facial / vehículo<br/>previstos]
  end
  SYN --> S
  REP --> S
  VID -.-> S
  CAM -.-> S
  S --> V --> ARM
  V --> W
  ARM --> W
  V --> P
  V --> T
  ARM --> Q
  ARM -.-> X
  V -.-> X
```

## 3. Flujo de una muestra

```mermaid
sequenceDiagram
  participant F as Fuente
  participant S as Session
  participant A as ArmAnalyzer
  participant W as RunWriter
  participant C as Consumidores
  F->>S: Observation (inmutable)
  S->>S: validar · duplicado · orden · edad
  alt rechazada o caducada
    S-->>C: Degradation (stale_on_arrival)
    S->>S: contador de diagnóstico (no entra en la grabación)
  else admitida
    S->>W: samples.jsonl (+hash incremental)
    opt capacidad arm.* solicitada
      S->>A: feed(obs)  — UNA vez por muestra
      A-->>S: ArmMetrics + Events
    end
    S->>C: on_sample(obs, ctx)  — misma muestra a todos
    S->>W: events.jsonl
    S->>C: on_event(event)
  end
```

## 4. Datos inválidos y huecos

```mermaid
flowchart TD
  I[Llega item] --> J{¿Es Observation válida?}
  J -- no --> R1[rechazo con code<br/>missing_field · bad_type · non_finite_number ...]
  J -- sí --> D{¿obs_id ya visto?}
  D -- idéntico --> R2[duplicate_identical<br/>contador, sin entrega]
  D -- contenido distinto --> R3[conflicting_duplicate: rechazo]
  D -- nuevo --> O{¿seq y tiempo crecen?}
  O -- no --> R4[out_of_order / time_regression: rechazo]
  O -- sí --> E{¿edad ≤ TTL?}
  E -- no --> R5[stale_on_arrival: no admitida, aviso]
  E -- sí --> G{¿salto de seq?}
  G -- sí --> N[seq_gap: se admite, continuidad=gap, aviso;<br/>NO se inventa continuidad]
  G -- no --> OK[admitida]
  N --> OK
  OK --> H{¿hueco de señal > max_gap<br/>o sujeto perdido?}
  H -- sí --> Z[episodio abierto cierra como interrumpido:<br/>end_us=None, last_observed_us, razón]
```

## 5. Reproducción

```mermaid
flowchart LR
  RUN[(ejecución<br/>manifest.json<br/>samples.jsonl<br/>events.jsonl)] -->|RunReader.verify<br/>sha256 + recuentos| R[RunReplaySource]
  R -->|misma cronología: t_recv_us y ticks| S2[Session nueva<br/>config del manifiesto]
  S2 --> O2[(nueva ejecución<br/>mode=replay)]
  O2 --> CMP{compare_runs}
  RUN --> CMP
  CMP -->|vacío| EQ[equivalentes]
  CMP -->|diferencias| BAD[discrepancia con ruta de campo]
  X[Proveedor original] -. prohibido: JOSVISION_FORBID_PROVIDER .-> S2
```

## 6. Perfiles de capacidad (previstos)

| Perfil | Capacidades mínimas | Frecuencia | Calidad exigida | Referencia espacial | Sale del proceso | Si falta |
|---|---|---|---|---|---|---|
| `lab.arms` (existe) | observaciones, `arm.metrics`, `arm.episodes` | 10–30 Hz sintético | q ≥ 0,5 por punto | imagen normalizada | nada | resultado explícito `not_in_profile` |
| `bodyarena` | pose 2D de ≥1 jugador, muñecas, hombros, caducidad ≤ 300 ms | ≥ 20 Hz efectivos (a medir) | q ≥ 0,5; `t_err_us` declarado | imagen / suelo (LAB04.2) | observaciones compactas, **sin imágenes ni identidad** | pala suspendida; ronda «sin evaluar» |
| `reconocimientofacial` | región corporal, pista; cara **opcional** | la del stream actual | la actual | imagen | pistas (no identidad) hacia el anfitrión | el sistema facial sigue como hoy |
| `futbollab` | objeto esférico, trayectoria, instante de impacto | ≥ 60 Hz (a medir) | `t_err_us` ≤ 10 ms (objetivo) | suelo/diana | impactos con intervalo | «sin impacto atribuible» |
| `objetos` | `object.detection`, regiones manuales separadas, relaciones | 5–10 Hz | q por objeto | imagen/suelo | hechos con referencias | hipótesis marcada como tal |
| `vehiculos` | observaciones con unidad física, caducidad corta, sin órdenes | según presupuesto de frenado (MOV02.2) | `t_err_us` medido | dispositivo | observaciones, **nunca órdenes** | salida degradada; el controlador conserva sus protecciones |

Los valores marcados «a medir» son parámetros pendientes de calibración, no contratos (ver [validacion.md](validacion.md#5-límites-contractuales-objetivos-piloto-y-pendientes-de-calibración)).
No se cargan modelos que el perfil no pida (JV-10).

## 7. Qué existe y qué falta

Existe: sesión síncrona, distribución en memoria, ventana acotada, escritor incremental, lector con verificación, reproducción,
comparador, tres consumidores, informe HTML, instalación aislada. No existe: ningún proveedor sobre vídeo real, cámara,
transporte entre procesos, suelo/calibración, objetos, memoria de escena, interpretación.
