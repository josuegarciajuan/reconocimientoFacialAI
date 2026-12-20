# Guía para autores de aplicaciones

Objetivo: conectar una aplicación a JosVision **sin copiar código ni instalar reconocimientoFacial**.

## 1. Instalar

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install --no-index --no-deps /ruta/a/josvision-0.1.0-py3-none-any.whl     # biblioteca estándar; sin dependencias
```

## 2. Un consumidor en 25 líneas (API pública)

```python
from josvision import Consumer, RunReplaySource, Session, SessionConfig, VirtualClock

class MuñecaAlta(Consumer):
    name, needs = "muneca-alta", ("observations",)          # capacidades que necesito
    def __init__(self): self.alturas = []
    def on_sample(self, obs, ctx):                           # la MISMA muestra inmutable que ven los demás
        j = obs.joints().get("right_wrist")
        if obs.status == "ok" and j and j.visible and j.q >= 0.5:
            self.alturas.append((obs.t_origin_us, j.y))      # tiempo de ORIGEN, no de llegada
    def on_degraded(self, aviso):                            # caducidad, hueco, escala perdida…
        print("sin datos fiables:", aviso.reason)

src = RunReplaySource("/ruta/a/una/ejecucion")             # o cualquier fuente que emita Observation
s = Session(SessionConfig(session_id="mi-app", profile="lab.minimal", capabilities=("observations",)),
            VirtualClock(src.reader.manifest["clock"]))
res = s.add_consumer(c := MuñecaAlta())
assert res.available, res.reason                             # una capacidad ausente se dice, no se simula
s.run(src)                                                   # cierra consumidores y fuente aunque falle
```

Ejemplo completo y ejecutable (diana con 500 ms de permanencia): [`labs/josvision/examples/target_zone_consumer.py`](../../labs/josvision/examples/target_zone_consumer.py).
Ejecutarlo fuera del proyecto: `python -I target_zone_consumer.py --run-dir <ejecución T11>`.

## 3. Reglas que debes respetar

* Usa `obs.t_origin_us` y `obs.clock`; nunca la hora a la que tu código recibió algo. Si tu decisión depende del tiempo, comprueba `ctx.age_us` y abstente al caducar.
* Un punto no visible **no tiene coordenadas**: trátalo como desconocido, no como 0 ni como «brazo bajado».
* La política (pala, penalización, marcador, identidad, motores) es **tuya**. El núcleo no la conoce.
* Un fallo tuyo retira tu consumidor y se registra; no afecta a los demás.
* No importes módulos que no estén en `josvision.__all__` ni toques `sys.path`.

## 4. Cambiar de fuente o de proveedor

Implementa `Source`: un objeto con `source_id`, `__iter__` (emite `Observation`/`Tick` en orden de entrega) y `close()`. Tu aplicación no cambia; solo cambia quién emite.
Al sustituir un modelo, **las coordenadas no serán idénticas**: comprueba invariantes del contrato (rangos, nombres de articulación, calidad) y mide por separado calidad y coste (VAL01.2).

## 5. ¿Necesito una capacidad nueva?

Pregunta, por orden: (1) ¿puedo calcularlo desde `obs.data` y mi ventana? → hazlo en tu consumidor. (2) ¿lo necesitan varias aplicaciones y es caro? → pídelo como capacidad compartida (`arm.metrics` es el patrón). (3) ¿falta un *tipo* de observación? → extensión con contrato nuevo (VAL01.3).
Si tu consumidor necesita un dato que `Observation` no expone, **es un fallo de contrato**: abre una subfase, corrige la API, fija nueva línea base y repite la prueba de extensión con otra regla genuinamente nueva.
