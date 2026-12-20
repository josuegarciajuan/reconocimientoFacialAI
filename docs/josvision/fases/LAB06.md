# LAB06 · Dos aplicaciones independientes

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** Dos entornos de prueba **separados** (uno por aplicación), sin acceso a las instancias ni a la BD; datos sintéticos o de laboratorio. Cada integración vive en un adaptador opcional y **desactivado por defecto**. Ningún cambio de LAB06 modifica reconocimiento, umbrales, cruces ni BD del sistema facial. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Adaptadores desactivados por configuración; revertir = no activar o retirar el adaptador. Los dos entornos se pueden borrar sin afectar al otro. Reanudar desde `estado.json`.

<a id="lab061"></a>
### LAB06.1 · Contratos reales de las aplicaciones

**Finalidad.** Mapear sobre contratos vigentes, no supuestos. Pregunta: ¿qué eventos y versiones exponen hoy JosPlay Studio (`jp.event` v1 y simulación de cámaras como antecedentes) y reconocimientoFacial?
**Requisitos JV.** JV-08.
**Dependencias.** LAB00.7. Paralelo: puede hacerse ya. Decisión del operador: acceso de solo lectura a la documentación de JosPlay.
**Entradas y datos.** Documentación y versiones de ambas aplicaciones; ejemplos sin acceso a instancias.
**Alcance.** Tabla de mapeo observación↔evento, ejemplos válidos/ inválidos. Si solo hay doble de pruebas: etiquetarlo y dejar pendiente la integración efectiva.
**Integración.** Documento `docs/josvision/contratos-aplicaciones.md` (propuesto).
**Implementación.** Leer contratos en su momento; escribir mapeo y casos; revisar con ambos responsables.
**Comportamiento.** Contrato distinto del supuesto ⇒ se corrige el mapeo, no el sistema ajeno.
**Pruebas.** Validar ejemplos contra los esquemas publicados; negativo: versión desconocida rechazada.
**Métricas.** Campos mapeados / campos requeridos; ejemplos válidos.
**Entregables.** Documento de mapeo.
**Cierre.** Mapeo vigente. Siguiente: LAB06.2/6.3. Repetible: validar un ejemplo.

<a id="lab062"></a>
### LAB06.2 · Adaptador de reconocimientoFacial

**Finalidad.** Compartir captura sin alterar el algoritmo facial. Pregunta: ¿el adaptador cambia resultados faciales o cruces en un conjunto controlado?
**Requisitos JV.** JV-08, JV-10.
**Dependencias.** LAB06.1, LAB02.2.
**Entradas y datos.** Datos sintéticos primero; conjunto controlado después.
**Alcance.** Traducción de la captura compartida y hacia eventos corporales; evaluación **en paralelo, desactivada por defecto, sin escribir en BD**; fallo, sobrecarga y desconexión. Identidad la resuelve el anfitrión.
**Integración.** Puntos: `FrameCandidate` ↔ `Observation`; `body_tracks` ↔ `track_id`. Archivo nuevo, opcional; sin registro en el arranque existente.
**Implementación.** Adaptador pasivo (lee, no decide); flag `RF_JOSVISION=off`.
**Comportamiento.** Fallo del adaptador no afecta la captura facial.
**Pruebas.** Comparar cruces y caras con/sin adaptador; sobrecarga simulada; negativo: matar el adaptador.
**Métricas.** Diferencias de resultados = 0; coste CPU extra; caídas de captura = 0.
**Entregables.** `evidencia/lab06-2.json`.
**Cierre.** Sistema facial intacto. Siguiente: LAB06.4. Repetible: apagar y encender el flag.

<a id="lab063"></a>
### LAB06.3 · Adaptador de JosPlay

**Finalidad.** Entregar observaciones compactas a un cliente de juego. Pregunta: ¿el mismo contrato sirve para simulación y entrada física con procedencia distinta?
**Requisitos JV.** JV-04, JV-08.
**Dependencias.** LAB06.1, LAB02.2.
**Entradas y datos.** Una sala y jugadores con identificadores de partida; cliente de pruebas.
**Alcance.** Observaciones y eventos compactos; sin imágenes ni identificadores faciales por defecto; los datos simulados **no disparan operaciones reales**.
**Integración.** Adaptador fuera del paquete (repositorio de JosPlay no se modifica aquí).
**Implementación.** Serialización compacta del contrato, `origin` sintético/live en cada muestra.
**Comportamiento.** Dato simulado ⇒ marcado y filtrado por el receptor.
**Pruebas.** Cliente de pruebas ve ambos orígenes; negativo: un simulado no activa efectos.
**Métricas.** Bytes por muestra; ratio simulado filtrado.
**Entregables.** `evidencia/lab06-3.json`.
**Cierre.** Mismo contrato, procedencia diferenciada. Siguiente: LAB06.4. Repetible: enviar un simulado.

<a id="lab064"></a>
### LAB06.4 · Elección de transporte

**Finalidad.** Elegir el mecanismo mínimo que cumpla el presupuesto. Pregunta: ¿llamada directa, comunicación local entre procesos o suscripción persistente de navegador?
**Requisitos JV.** JV-04, JV-06.
**Dependencias.** LAB06.3, LAB02.4.
**Entradas y datos.** Carga representativa (30 Hz, 3 consumidores, 17 puntos).
**Alcance.** Ensayo de reconexión, receptor lento, peticiones duplicadas, versiones incompatibles; control de acceso, aislamiento de sesiones, descarte explícito. Exclusiones: servicio distribuido.
**Integración.** ADR-0008 se actualiza con mediciones.
**Implementación.** Tres implementaciones del mismo `Transport` simple; comparar.
**Comportamiento.** Sin Internet el juego sigue funcionando local.
**Pruebas.** Medición de latencia, bytes, pérdidas y recuperación; negativo: receptor que no lee.
**Métricas.** Latencia p95 (ms), bytes/s, pérdidas (%).
**Entregables.** ADR actualizado, `evidencia/lab06-4.json`.
**Cierre.** Mecanismo elegido con datos. Siguiente: LAB06.5. Repetible: repetir con carga doble.

<a id="lab065"></a>
### LAB06.5 · Independencia entre aplicaciones

**Finalidad.** Demostrar que no se estorban. Pregunta: ¿cada una sigue operativa si se desconecta la otra y se evita la inferencia doble?
**Requisitos JV.** JV-01, JV-03, JV-10.
**Dependencias.** LAB06.2, LAB06.3, LAB06.4.
**Entradas y datos.** La misma rueda instalada en dos entornos.
**Alcance.** Desconexión cruzada; petición doble de la misma capacidad compatible en sesión compartida; instalaciones aisladas se contabilizan por separado.
**Integración.** Ninguna nueva.
**Implementación.** Guion de pruebas; contadores de inferencia.
**Comportamiento.** Una aplicación caída no afecta a la otra.
**Pruebas.** Matar cada una y medir la otra; negativo: dos entornos aislados no comparten resultado.
**Métricas.** Inferencias/fotograma = 1 en sesión compartida; interrupciones cruzadas = 0.
**Entregables.** `evidencia/lab06-5.json`.
**Cierre.** Independencia demostrada. Siguiente: VAL01.1. Repetible: matar un proceso.
