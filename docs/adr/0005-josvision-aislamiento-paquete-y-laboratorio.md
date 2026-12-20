# ADR-0005: JosVision como paquete aislado, laboratorio separable y sin registro en el arranque

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** al llegar LAB06.2 (primer adaptador hacia el sistema facial) o si el paquete necesita una dependencia no estándar en el núcleo.

## Contexto
`reconocimientoFacial` tiene un motor de producción con contratos propios (`motor/core/pipeline_contracts.py`), un `conftest.py` raíz que inserta la raíz en `sys.path` y reglas R6 (instalar solo en `motor/venv`). Se quiere un motor de percepción reutilizable por BodyArena, FutbolLab, el sistema facial y un vehículo sin copiar código.

## Decisión
1. `packages/josvision/` (rueda `josvision`, solo biblioteca estándar) + `labs/josvision/` (rueda `josvision-lab`, depende de la primera). El laboratorio se puede eliminar sin afectar al núcleo.
2. El núcleo no lee entorno, `.env`, SQL ni red, no modifica `sys.path`, no importa `motor.*`, no abre hilos y **no tiene efectos al importarse**. Lo comprueba el paso `static` del verificador.
3. **Aislamiento por construcción:** nada del arranque existente lo registra; el sistema facial solo lo usará mediante un adaptador opcional y desactivado por defecto (LAB06.2).
4. La independencia se acredita instalando la rueda en un venv sin paquetes del sistema y usándola con `python -I` desde otro directorio. Una instalación editable o pytest con `sys.path` modificado no cuenta.

## Alternativas
* **Subpaquete `motor/josvision/`:** más barato, pero hereda `motor.*`, `numpy/cv2` y el venv; imposibilita JV-01. Descartada.
* **Repositorio separado:** más limpio, pero el encargo lo excluye y complica la trazabilidad con el motor. Reevaluar si la publicación se vuelve necesaria.
* **Una sola rueda con el laboratorio dentro:** menos ficheros; el laboratorio llevaría generadores y HTML a cada instalación. Descartada.

## Coste y consecuencias
Dos `pyproject`; las pruebas se ejecutan con `--confcutdir` para esquivar el `conftest.py` raíz; el equipo debe mantener un adaptador explícito para los contratos faciales.
