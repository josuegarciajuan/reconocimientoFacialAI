# ADR-0008: Transporte — llamada local ahora; canal persistente local y WebSocket después, decidido por medición

**Estado:** Aceptado (parcial: solo LAB00) · **Fecha:** 2026-12-20 · **Revisar:** en LAB06.4 con latencias reales.

## Contexto
En LAB00 todo ocurre en un proceso síncrono. El motor facial ya validó memoria compartida de dos ranuras para imágenes entre procesos (`motor/stream_capture_isolated.py`).

## Decisión
1. **Mismo proceso:** llamadas locales (existe).
2. **Entre procesos del mismo equipo:** canal persistente para datos compactos (observaciones, no imágenes). Memoria compartida para imágenes **solo si** una medición lo justifica.
3. **Cliente web de juego:** suscripción local persistente (WebSocket); HTTP para configuración y consulta histórica. El juego funciona sin Internet.
4. Datos continuos: último estado reemplazable; episodios: entrega trazable (nunca pérdida silenciosa); consultas lentas: fuera del circuito inmediato. Se registran saltos, descartes, saturación y vencimientos. Un consumidor lento no acumula latencia (cola acotada).
5. La aplicación no cambia al cambiar el transporte (interfaz `Consumer`/`Source`).

## Alternativas
Broker (MQTT/Redis), gRPC o servicio completo: más infraestructura de la que exige un solo equipo; se reevalúan si LAB06.4 muestra que no se cumple el presupuesto.

## Coste
No hay transporte entre procesos hoy; cualquier cifra de latencia de red es **pendiente**.
