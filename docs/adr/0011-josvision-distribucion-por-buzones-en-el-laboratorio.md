# ADR-0011: Distribución por buzones acotados en el laboratorio, sin cambiar el núcleo

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** si LAB06.4 demuestra que el
transporte entre procesos exige colas dentro de `packages/josvision`.

## Contexto
La ficha LAB02.2 propone «extensión de `Session` (colas) sin cambiar la API pública». El
encargo de esta ejecución impone que `packages/josvision` sea **solo biblioteca estándar y
SIN cambios** (línea base verificada por `verify_lab00.py`, que además prohíbe en el núcleo
entorno, subprocesos e hilos). La API pública de `Session` ya entrega la misma `Observation`
a todos los consumidores registrados.

## Decisión
1. La distribución del directo de LAB02 vive en
   `labs/josvision/src/josvision_lab/lab02/distribution.py`:
   * buzones acotados por consumidor (`ConsumerMailbox`) con «reemplazar el más antiguo» para
     estado y «sin pérdida silenciosa» para episodios (rechazo explícito contado);
   * `SharedInferenceDistributor` garantiza **una inferencia por fotograma seleccionado** por
     clave `(fuente, generación, fotograma, modelo, configuración, ámbito)` y comparte el
     mismo resultado; dos instancias aisladas no comparten caché;
   * el reinicio de fuente (nueva `generation`) abre un ámbito nuevo sin reutilizar la caché
     anterior y sin reiniciar los contadores; la desconexión/reconexión de un consumidor se
     cuenta sin perder contadores.
2. `packages/josvision` no se modifica; no cambia la API pública ni la línea base.
3. Si en una fase posterior (LAB06.4) hiciera falta cambiar la API del núcleo, se declarará
   fallo de contrato, se fijará nueva línea base y se repetirá la prueba de extensión.

## Alternativas
* Añadir `SessionConfig.mailbox_size` y hilos al núcleo: habría roto «solo biblioteca
  estándar» y el verificador estático. Descartada.
* Dejar los consumidores sin cola acotada: un consumidor lento acumula latencia y memoria, lo
  que LAB02.2 quiere impedir. Descartada.

## Coste y consecuencias
La distribución de directo se prueba con el laboratorio (`labs/josvision/tests/test_lab02_distribution.py`);
el núcleo conserva su contrato y la reproducción sin proveedor sigue intacta.
