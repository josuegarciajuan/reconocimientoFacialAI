# JosVision · Plan de desarrollo

Inventario canónico: [`estado.json`](estado.json) (16 fases, 69 subfases: 15 de percepción/aplicaciones + la fase RT del motor en tiempo real). Este documento explica el orden; las fichas están en [`fases/`](fases/).
Estados: `planificado` · `en_curso` · `bloqueado` · `implementado_sin_verificar` · `verificado`.

## 1. Camino mínimo a las primeras cosas

| Meta | Camino | Qué demuestra |
|---|---|---|
| **Primer vídeo** | LAB00 ✔ → LAB01.1 → LAB01.2 → LAB01.3 | Postura real de un voluntario → las reglas de brazos existentes con el proveedor en medio |
| **Primera cámara** | …LAB01.2 → LAB02.1 → LAB02.2 | Una captura compartida, una inferencia por fotograma seleccionado |
| **Primera aplicación independiente** | …LAB01.3 + LAB02.2 → LAB02.3 (pala) | Human Pong sin reconocimiento de identidad, con latencia medida en LAB02.4 |
| **Dos aplicaciones, un motor** | LAB00.7 → LAB06.1 (paralelo) → LAB06.2/6.3 → LAB06.5 | Sistema facial y JosPlay instalan la misma distribución y no se afectan |
| **Prueba decisiva** | LAB06.5 → VAL01.1 | Otro desarrollador crea una mecánica nueva sin tocar el paquete |

## 2. Ruta crítica

`LAB00.0 → … → LAB00.7 → LAB01.1 → LAB01.2 → LAB01.3 → LAB02.1 (requiere LAB01.2) → LAB02.2 → LAB02.3 → LAB02.4 → LAB04.3 → LAB04.4`
Esta cadena es la más larga hacia «1, 2, 3, pared» porque exige postura real, directo compartido, latencia medida y sincronía con el audio. Todo lo demás cuelga de ella.

## 3. Hitos paralelos (sin esperar a la ruta crítica)

* **LAB06.1** (contratos reales, solo lectura de documentos) tras LAB00.7.
* **LAB05.1** (referencia de coreografía en datos) tras LAB01.3.
* **LAB07.5** (FutbolLab con diana de laboratorio) tras LAB07.1; no necesita acciones humanas.
* **MOV02.1** (inventario del coche) tras LAB02.2; puede hacerse en paralelo a LAB03–LAB05.
* **LAB08.1** (geometría de dos vistas) tras LAB02.2.

## 4. Costes técnicos (cualitativos) y dependencias justificadas

| Fase | Coste | Riesgo principal | Por qué depende de lo que depende |
|---|---|---|---|
| LAB00 | bajo (hecho) | contrato mal fijado | Es el cimiento de todo; ya tiene la prueba de extensión |
| LAB01 | medio | licencia/pesos, dos tomas con etiqueta ciega | Sin postura real no hay dato sobre el que validar nada |
| LAB02 | alto | latencia oculta del decodificador | El directo exige LAB01.2 (hay que tener qué inferir); LAB02.4 necesita LAB02.3 (pantalla que fotografiar) |
| LAB03 | medio | falsos positivos de quietud (respiración, temblor del detector) | Requiere cuerpo completo (LAB03.1) y presupuesto de latencia (LAB02.4) |
| LAB04 | alto | calibración de suelo y sincronía de audio | LAB04.3 depende de LAB02.4 porque necesita un error de origen medido |
| LAB05 | medio | alinear forma conservando el error temporal | Ritmo (05.3) usa el reloj sincronizado de LAB04.3 |
| LAB06 | medio | no tocar el motor facial | LAB06.2/6.3 necesitan la distribución compartida (LAB02.2); transporte (6.4) necesita latencias (LAB02.4) |
| LAB07 | alto | objetos ocluidos, contacto 2D no es contacto | Relaciones usan cuerpo completo (LAB03.1) |
| LAB08 | alto | relojes y calibración de dos vistas | Asociación hereda pistas de LAB04.1 |
| MOV | alto | referencia móvil, seguridad | Sin cámara fija, nada de lo anterior vale; solo observaciones, nunca órdenes |
| EXT | exploratorio | afirmaciones sin respaldo | Aprovechan memoria (EXT01) de relaciones (LAB07.2) |
| VAL01 | medio | autoengaño | Exige independencia real (LAB06.5) |

**Decisiones del operador (no son requisitos técnicos):** ubicación privada de las grabaciones (LAB01.1), qué voluntario y qué sala, qué cámara es «la de laboratorio» (LAB02.1), qué hacer si una validación falla por poco, quién fija cada objetivo pendiente (ver [validacion.md](validacion.md)).

## 5. Tabla de subfases

El **estado** vive solo en [`estado.json`](estado.json) (una sola fuente; no se repite aquí para no contradecirlo). Resumen legible: [README](README.md#estado).

| Subfase | Depende de | JV | Ficha |
|---|---|---|---|
| LAB00.0 · Línea base y plan vivo | — | JV-07, JV-10 | [ficha](fases/LAB00.md#lab000) |
| LAB00.1 · Paquete autónomo | LAB00.0 | JV-01, JV-10 | [ficha](fases/LAB00.md#lab001) |
| LAB00.2 · Tipos, reloj y serialización | LAB00.1 | JV-05, JV-07, JV-09 | [ficha](fases/LAB00.md#lab002) |
| LAB00.3 · Fuente y escenarios sintéticos | LAB00.2 | JV-04, JV-07 | [ficha](fases/LAB00.md#lab003) |
| LAB00.4 · Procesamiento compartido y acontecimientos | LAB00.3 | JV-03, JV-05, JV-08 | [ficha](fases/LAB00.md#lab004) |
| LAB00.5 · Dos consumidores diferentes y visibles | LAB00.4 | JV-02, JV-03, JV-08 | [ficha](fases/LAB00.md#lab005) |
| LAB00.6 · Reproducción y prueba de extensión | LAB00.5 | JV-02, JV-04, JV-07 | [ficha](fases/LAB00.md#lab006) |
| LAB00.7 · Verificación, manual y cierre local | LAB00.6 | JV-01, JV-02, JV-03, JV-05, JV-07, JV-10 | [ficha](fases/LAB00.md#lab007) |
| LAB01.1 · Proveedor y toma de referencia | LAB00.7 | JV-04, JV-05 | [ficha](fases/LAB01.md#lab011) |
| LAB01.2 · Extracción de pose | LAB01.1 | JV-03, JV-04, JV-09 | [ficha](fases/LAB01.md#lab012) |
| LAB01.3 · Reconocimiento temporal | LAB01.2 | JV-05, JV-07 | [ficha](fases/LAB01.md#lab013) |
| LAB01.4 · Validación ciega | LAB01.3 | JV-05, JV-07 | [ficha](fases/LAB01.md#lab014) |
| LAB01.5 · Reutilización con proveedor desactivado | LAB01.4 | JV-02, JV-03, JV-04 | [ficha](fases/LAB01.md#lab015) |
| LAB02.1 · Entrada en directo | LAB01.2 | JV-06, JV-09 | [ficha](fases/LAB02.md#lab021) |
| LAB02.2 · Distribución de muestras | LAB02.1 | JV-03, JV-05, JV-10 | [ficha](fases/LAB02.md#lab022) |
| LAB02.3 · Demostración Human Pong | LAB02.2, LAB01.3 | JV-02, JV-06, JV-08 | [ficha](fases/LAB02.md#lab023) |
| LAB02.4 · Medición física de latencia | LAB02.3 | JV-06 | [ficha](fases/LAB02.md#lab024) |
| LAB03.1 · Tronco, cadera, pies y movimiento relativo | LAB02.2, LAB01.3 | JV-09 | [ficha](fases/LAB03.md#lab031) |
| LAB03.2 · Calibración de la quietud | LAB03.1 | JV-05, JV-09 | [ficha](fases/LAB03.md#lab032) |
| LAB03.3 · Paradas musicales (Dance Freeze) | LAB03.2, LAB02.4 | JV-02, JV-06, JV-08 | [ficha](fases/LAB03.md#lab033) |
| LAB04.1 · Dos carriles y pistas de partida | LAB02.2 | JV-05, JV-09 | [ficha](fases/LAB04.md#lab041) |
| LAB04.2 · Calibración del suelo | LAB04.1 | JV-09 | [ficha](fases/LAB04.md#lab042) |
| LAB04.3 · Sincronía con la señal audible | LAB02.4, LAB04.1 | JV-06, JV-09 | [ficha](fases/LAB04.md#lab043) |
| LAB04.4 · Rondas conocidas con dos jugadores | LAB04.2, LAB04.3 | JV-02, JV-05, JV-08 | [ficha](fases/LAB04.md#lab044) |
| LAB05.1 · Referencia de coreografía | LAB01.3 | JV-08 | [ficha](fases/LAB05.md#lab051) |
| LAB05.2 · Forma y amplitud | LAB05.1, LAB03.1 | JV-05, JV-09 | [ficha](fases/LAB05.md#lab052) |
| LAB05.3 · Ritmo | LAB05.2, LAB04.3 | JV-06, JV-09 | [ficha](fases/LAB05.md#lab053) |
| LAB05.4 · Validación de la secuencia | LAB05.3 | JV-05, JV-08 | [ficha](fases/LAB05.md#lab054) |
| LAB06.1 · Contratos reales de las aplicaciones | LAB00.7 | JV-08 | [ficha](fases/LAB06.md#lab061) |
| LAB06.2 · Adaptador de reconocimientoFacial | LAB06.1, LAB02.2 | JV-08, JV-10 | [ficha](fases/LAB06.md#lab062) |
| LAB06.3 · Adaptador de JosPlay | LAB06.1, LAB02.2 | JV-04, JV-08 | [ficha](fases/LAB06.md#lab063) |
| LAB06.4 · Elección de transporte | LAB06.3, LAB02.4 | JV-04, JV-06 | [ficha](fases/LAB06.md#lab064) |
| LAB06.5 · Independencia entre aplicaciones | LAB06.2, LAB06.3, LAB06.4 | JV-01, JV-03, JV-10 | [ficha](fases/LAB06.md#lab065) |
| LAB07.1 · Objetos observables | LAB02.2 | JV-09 | [ficha](fases/LAB07.md#lab071) |
| LAB07.2 · Relaciones temporales | LAB07.1, LAB03.1 | JV-05, JV-09 | [ficha](fases/LAB07.md#lab072) |
| LAB07.3 · Acciones compuestas | LAB07.2 | JV-05, JV-07 | [ficha](fases/LAB07.md#lab073) |
| LAB07.4 · Conteo y contraste con tickets | LAB07.3 | JV-07, JV-08 | [ficha](fases/LAB07.md#lab074) |
| LAB07.5 · FutbolLab: balón y diana física | LAB07.1 | JV-06, JV-09 | [ficha](fases/LAB07.md#lab075) |
| LAB08.1 · Geometría y relojes de dos vistas | LAB02.2 | JV-09 | [ficha](fases/LAB08.md#lab081) |
| LAB08.2 · Asociación entre vistas | LAB08.1, LAB04.1 | JV-05, JV-09 | [ficha](fases/LAB08.md#lab082) |
| LAB08.3 · Fusión sin doble recuento | LAB08.2 | JV-07, JV-09 | [ficha](fases/LAB08.md#lab083) |
| MOV01.1 · Movimiento de cámara | LAB02.2 | JV-09 | [ficha](fases/MOV01.md#mov011) |
| MOV01.2 · Distancia y cobertura | MOV01.1 | JV-09 | [ficha](fases/MOV01.md#mov012) |
| MOV02.1 · Coche: inventario y reparto a bordo/auxiliar | LAB02.2 | JV-06, JV-10 | [ficha](fases/MOV02.md#mov021) |
| MOV02.2 · Coche: banco de pruebas con motores deshabilitados | MOV02.1 | JV-05, JV-06, JV-08 | [ficha](fases/MOV02.md#mov022) |
| MOV03.1 · Dron en simulador y registros | MOV01.2, MOV02.2 | JV-09 | [ficha](fases/MOV03.md#mov031) |
| MOV03.2 · Frontera con el controlador | MOV03.1 | JV-08, JV-10 | [ficha](fases/MOV03.md#mov032) |
| EXT01.1 · Estado y memoria de escena | LAB07.2 | JV-07, JV-09 | [ficha](fases/EXT01.md#ext011) |
| EXT01.2 · Consulta de evidencia y proyección | EXT01.1 | JV-07, JV-10 | [ficha](fases/EXT01.md#ext012) |
| EXT02.1 · Descripción abierta | EXT01.2 | JV-07, JV-08 | [ficha](fases/EXT02.md#ext021) |
| EXT02.2 · Predicción y atención | EXT01.1, LAB04.2 | JV-05, JV-06 | [ficha](fases/EXT02.md#ext022) |
| EXT02.3 · Acción nueva | EXT02.1, EXT02.2 | JV-05, JV-07 | [ficha](fases/EXT02.md#ext023) |
| VAL01.1 · Aplicación nueva con versión congelada | LAB06.5 | JV-01, JV-02 | [ficha](fases/VAL01.md#val011) |
| VAL01.2 · Sustitución real de fuente y proveedor | VAL01.1, LAB01.5 | JV-04 | [ficha](fases/VAL01.md#val012) |
| VAL01.3 · Capacidad realmente nueva | VAL01.2 | JV-02, JV-10 | [ficha](fases/VAL01.md#val013) |
| VAL01.4 · Dictamen por perfil | VAL01.3 | JV-06, JV-07 | [ficha](fases/VAL01.md#val014) |

## 5.bis Fase RT · JosVision Realtime Engine (RT-00 a RT-12)

Fase transversal de infraestructura de tiempo real (ficha [fases/RT.md](fases/RT.md),
informe [realtime/INFORME-AUDITORIA.md](realtime/INFORME-AUDITORIA.md)). No cambia las
subfases LAB/VAL; las dota de un motor autónomo reutilizable.

| Subfase | Depende de | JV | Ficha |
|---|---|---|---|
| RT-00 · Auditoría, diagnóstico y línea base | — | JV-07, JV-10 | [ficha](fases/RT.md#rt00) |
| RT-01 · Adaptadores universales de entrada | RT-00 | JV-01, JV-04, JV-09 | [ficha](fases/RT.md#rt01) |
| RT-02 · Captura continua de baja latencia | RT-01 | JV-03, JV-06, JV-10 | [ficha](fases/RT.md#rt02) |
| RT-03 · Memoria temporal y gestión de fotogramas | RT-02 | JV-05, JV-09 | [ficha](fases/RT.md#rt03) |
| RT-04 · Inferencia autónoma en servidor | RT-02 | JV-04, JV-08, JV-10 | [ficha](fases/RT.md#rt04) |
| RT-05 · Sincronización estricta imagen-percepción | RT-04 | JV-05, JV-07, JV-08 | [ficha](fases/RT.md#rt05) |
| RT-06 · Transporte persistente de baja latencia | RT-03, RT-05 | JV-03, JV-06, JV-10 | [ficha](fases/RT.md#rt06) |
| RT-07 · Planificador multicámara | RT-05, RT-06 | JV-03, JV-06, JV-10 | [ficha](fases/RT.md#rt07) |
| RT-08 · Perfiles de percepción | RT-07 | JV-05, JV-08, JV-10 | [ficha](fases/RT.md#rt08) |
| RT-09 · Medición temporal y latencia real | RT-00 | JV-05, JV-07 | [ficha](fases/RT.md#rt09) |
| RT-10 · Rediseño de LAT-01 | RT-05, RT-08, RT-09 | JV-06, JV-07, JV-08, JV-10 | [ficha](fases/RT.md#rt10) |
| RT-11 · Regresión, rendimiento y estabilidad | RT-00…RT-10 | JV-01, JV-02, JV-07 | [ficha](fases/RT.md#rt11) |
| RT-12 · Despliegue, compatibilidad y verificación | RT-11 | JV-08, JV-10 | [ficha](fases/RT.md#rt12) |

Ninguna subfase RT está en estado `verificado`: las físicas siguen pendientes
([realtime/pendientes.md](realtime/pendientes.md)).

## 6. Relación con identificadores de origen

Ninguna subfase se ha renombrado ni subdividido; si una tarea necesita dividirse, el hijo se registra en `estado.json` con `origen: "<ID>"` y la ficha del padre lo referencia.
