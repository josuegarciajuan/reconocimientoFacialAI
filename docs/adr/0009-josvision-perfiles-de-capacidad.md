# ADR-0009: Perfiles de capacidad y activación explícita

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** al añadir el primer perfil real (BodyArena en LAB02.3) o la primera capacidad con modelo.

## Contexto
No se deben instalar ni cargar todos los modelos en todos los dispositivos (JV-10). Aplicaciones distintas necesitan capacidades, frecuencias y referencias distintas.

## Decisión
Una `SessionConfig` lista las **capacidades solicitadas**; el **perfil** define las permitidas. Solo se ejecutan etapas solicitadas y permitidas (`arm.metrics`, `arm.episodes`); una capacidad ausente devuelve `CapabilityResult(available=False, reason=…)` y el consumidor **no se registra**. Perfiles previstos en [arquitectura §6](../josvision/arquitectura.md#6-perfiles-de-capacidad-previstos): `lab.arms` (existe), `bodyarena`, `reconocimientofacial`, `futbollab`, `objetos`, `vehiculos`.
Un fallo de un módulo opcional no contamina otras sesiones: el consumidor defectuoso se retira (`max_consumer_errors=1`) y la sesión sigue.

## Alternativas
Sistema de plugins dinámico: complejidad sin caso concreto; se pospone. Autodetección de capacidades por consumidor: oculta costes; descartada.

## Coste
Configuración explícita más verbosa; a cambio, el coste de una capacidad es visible (contadores `stage_calls`).
