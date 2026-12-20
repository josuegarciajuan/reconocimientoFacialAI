# VAL01 · Prueba final de reutilización

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** Versión **congelada** del paquete (hash de rueda registrado), guía y muestras de prueba entregadas a otro desarrollador o a una sesión limpia; sin acceso al repositorio de JosVision más allá de la rueda y la guía. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Nada se integra; revertir = descartar el entorno de la prueba. Reanudar desde `estado.json`.

<a id="val011"></a>
### VAL01.1 · Aplicación nueva con versión congelada

**Finalidad.** La prueba decisiva. Pregunta: ¿otro desarrollador implementa una mecánica inédita (p. ej. completar una secuencia de zonas con ambas manos en un tiempo dado) sin tocar el paquete?
**Requisitos JV.** JV-01, JV-02.
**Dependencias.** LAB06.5.
**Entradas y datos.** Rueda, guía [guia-autores.md](../guia-autores.md), muestras grabadas.
**Alcance.** Medir archivos modificados, dependencias, tiempo de integración, accesos a módulos internos. Aprobado solo con cero cambios en el paquete y cero código de percepción copiado.
**Integración.** Ninguna.
**Implementación.** Entrega, desarrollo, revisión del diff y de las importaciones.
**Comportamiento.** Falta de capacidad ⇒ se registra como fallo de contrato.
**Pruebas.** Escáner de importaciones (solo `josvision.__all__`), huella del paquete antes/después.
**Métricas.** Archivos del paquete modificados (=0), líneas de percepción copiadas (=0), horas de integración.
**Entregables.** `evidencia/val01-1.json`.
**Cierre.** JV-02 demostrado externamente. Siguiente: VAL01.2. Repetible: repetir con otra mecánica.

<a id="val012"></a>
### VAL01.2 · Sustitución real de fuente y proveedor

**Finalidad.** Cambiar fuente y proveedor. Pregunta: ¿las aplicaciones conservan sus reglas y cuánto cambian calidad y coste?
**Requisitos JV.** JV-04.
**Dependencias.** VAL01.1, LAB01.5.
**Entradas y datos.** Dos fuentes y, si hay, dos proveedores sobre el mismo conjunto anotado.
**Alcance.** El adaptador traduce formatos; invariantes de contrato; calidad y coste por separado. No se exigen coordenadas idénticas.
**Integración.** Perfiles distintos.
**Implementación.** Misma batería con cada combinación.
**Comportamiento.** Violación de invariantes ⇒ rechazo del adaptador.
**Pruebas.** Matriz fuente×proveedor; negativo: proveedor con nombres de articulación distintos.
**Métricas.** Discrepancias de invariantes (=0); diferencia de calidad y de CPU.
**Entregables.** `evidencia/val01-2.json`.
**Cierre.** Sustitución demostrada. Siguiente: VAL01.3. Repetible: otra combinación.

<a id="val013"></a>
### VAL01.3 · Capacidad realmente nueva

**Finalidad.** Extender sin romper. Pregunta: ¿un tipo de observación nuevo deja intactos los consumidores previos y su coste solo aparece al pedirlo?
**Requisitos JV.** JV-02, JV-10.
**Dependencias.** VAL01.2.
**Entradas y datos.** Nueva observación (p. ej. distancia de un sensor).
**Alcance.** Extensión mediante `kind` nuevo; si cambia el contrato se documenta la evolución y se prueba compatibilidad.
**Integración.** Versión aditiva del esquema.
**Implementación.** Añadir tipo y consumidor; comparar resultados previos.
**Comportamiento.** Consumidores antiguos idénticos.
**Pruebas.** Regresión completa; negativo: no pedir la capacidad ⇒ coste 0.
**Métricas.** Cambios en resultados previos (=0); coste cuando no se pide (=0).
**Entregables.** `evidencia/val01-3.json`.
**Cierre.** Extensibilidad demostrada. Siguiente: VAL01.4. Repetible: añadir otro tipo.

<a id="val014"></a>
### VAL01.4 · Dictamen por perfil

**Finalidad.** Declarar qué está validado y qué no. Pregunta: ¿qué se puede afirmar por perfil, equipo y condiciones?
**Requisitos JV.** JV-06, JV-07.
**Dependencias.** VAL01.3.
**Entradas y datos.** Toda la evidencia.
**Alcance.** Tabla de versiones, equipo, condiciones, pruebas, cobertura, latencia, precisión, límites y fallos conocidos, guardada en la documentación local. Se puede validar la pala de un jugador sin haber demostrado contactos, cámaras móviles o varias personas.
**Integración.** `docs/josvision/dictamen.md` (propuesto).
**Implementación.** Compilación y revisión cruzada.
**Comportamiento.** Lo no medido consta como no medido.
**Pruebas.** Revisión por el propietario y un programador.
**Métricas.** Capacidades con evidencia / capacidades declaradas.
**Entregables.** `dictamen.md`.
**Cierre.** Dictamen firmado por el operador (no marcado hasta que ocurra). Siguiente: ninguna. Repetible: reevaluar al cambiar de equipo.
