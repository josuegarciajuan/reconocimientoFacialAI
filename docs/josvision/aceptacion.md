# JosVision · Página de aceptación

Para leer juntos programador y propietario. Cada meta separa **previsto · implementado · demostrado · sin medir · experimento que despeja la duda**.
«Demostrado» significa *con datos sintéticos*, salvo que se indique otra cosa.

| Meta | Previsto | Implementado | Demostrado | Sin medir | Experimento que despeja la duda |
|---|---|---|---|---|---|
| **JV-01** Portabilidad | Usar la distribución sin PHP, BD, cámaras ni galería | Rueda instalable, solo stdlib | Instalación en venv limpio y uso con `python -I` desde otro directorio | Instalación en otra máquina | VAL01.1 con otra sesión |
| **JV-02** Reutilización | 3.er consumidor sin tocar el núcleo | Pala, quietud, diana | Diana añadida con huella del paquete idéntica antes/después | Mecánica de otro desarrollador | VAL01.1 |
| **JV-03** Procesamiento compartido | Una inferencia por fotograma seleccionado | Una etapa compartida por muestra | 641 muestras → 641 llamadas con 2 ó 3 consumidores; 0 con 1 que no la pide; 0 llamadas al proveedor al reproducir | Inferencia de modelo real | LAB02.2 |
| **JV-04** Sustitución | Cambiar fuente/proveedor/transporte | Fuente sintética ↔ grabación | Resultados idénticos con la grabación | Otro proveedor, otro transporte | VAL01.2, LAB06.4 |
| **JV-05** Continuidad y prudencia | Pistas, huecos, abstención | Huecos, oclusión, caducidad, hombro oculto | T04–T06, T12 y variantes | Oclusión real, ambigüedad real | LAB01.4, LAB04.4 |
| **JV-06** Respuesta interactiva | Presupuesto por perfil | Solo la política temporal de «pared» | Casos de tiempo y límites exactos | **Latencia física (SIN_MEDIR)** | LAB02.4 |
| **JV-07** Evidencia y repetibilidad | Explicar y reproducir cada evento | Manifiesto, huellas, referencias a observaciones, comparador | Reproducción en proceso nuevo = original; discrepancia deliberada detectada | Reproducción de un episodio real | LAB01.3 |
| **JV-08** Independencia del dominio | Ni pala, ni ronda, ni identidad en el núcleo | Consumidores fuera del paquete | Comprobación estática del paquete | Adaptadores reales | LAB06 |
| **JV-09** Entorno y contexto | Imagen, suelo, sala, trayectoria | Imagen normalizada con aspecto | Invariancia de escala/posición; desconocido ≠ 0 | Suelo calibrado, multicámara | LAB04.2, LAB08 |
| **JV-10** Aislamiento | Capacidades solo si se piden; fallos acotados | Perfiles, consumidor defectuoso retirado | Etapa no pedida = 0 llamadas; motor facial intacto (68 tests, diff acotado) | Efecto en producción | LAB06.5 |

## Preguntas de aceptación y dónde mirar

| Pregunta | Evidencia que Josué puede abrir o reproducir |
|---|---|
| ¿Qué ejecutamos sin depender de reconocimientoFacial? | `python3 labs/josvision/verify_lab00.py --out …` → pasos `install` e `import` (ruta de importación bajo el venv) y `examples/target_zone_consumer.py` |
| ¿Qué se ve en este instante? | `report.html` → inspector de muestra (coordenadas, `t` y reloj, validez, `obs_id`, visible y calidad por punto) |
| ¿Qué cambió y por qué? | `events.jsonl` → `refs` (`prev`, `start`, `confirm`, `end`, `close`) y `rule` |
| ¿Podemos debatir un resultado? | Reproducir con `josvision_lab replay` + `compare`; casos de abstención en T05/T06/T12 |
| ¿Se paga tres veces el coste? | Paso `counts`: generador 641 / etapa 0·641·641 con 1·2·3 consumidores; desglose por consumidor |
| ¿Podemos inventar un juego mañana? | [guia-autores.md](guia-autores.md) + `examples/target_zone_consumer.py` (solo API pública) |
| ¿Puede cambiar el equipo sin rehacer las aplicaciones? | Probado: fuente sintética → grabación. **Sin comprobar:** otro modelo, otra cámara, otro transporte |
| ¿Qué ocurre si falla algo? | `test_types` (dato corrupto), T05 (ocultación), T07/T12 (duplicado, retraso), T09 (consumidor defectuoso), T14 (archivo interrumpido) |
| ¿Funciona en el mundo físico? | **Todavía sin medir.** LAB02.4 lo medirá con cámara externa |
