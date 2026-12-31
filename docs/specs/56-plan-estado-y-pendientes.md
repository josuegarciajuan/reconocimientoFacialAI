# 56 — Plan de recuperación del reconocimiento: estado y pendientes

Fecha: 2026-12-30/31. Documento vivo: se actualiza al cerrar cada bloque.
Objetivo del propietario: **capturar todas las caras que pasan por delante de una
cámara y clasificarlas correctamente** (el directo MJPEG no es prioritario).

## Hecho

### Fase 1 — Estabilidad del motor
- Interbloqueo (`_decision_lock`/`_publish_lock`): nunca se toman a la vez; la
  escritura al sink usa solo el de publicación.
- Parada forzada tras `RF_STREAM_STOP_GRACE_S` (20 s) y `os._exit` tras `main()`
  (el cuelgue del 29-dic fue al apagar el intérprete).
- Reservas del búfer comprimido con TTL (la fuga de 31 GB); `MemoryMax` de 12G en
  ambas units.
- Pureza/coherencia cacheadas por ficha; centroides globales por versión.
- Despliegue: diff desde el último marcador, solo se reinicia lo afectado,
  comprobaciones con margen de tiempo bajo carga.

### Fase 2 — Vigilancia real
- `rf-watchdog.timer` cada minuto: estado fresco, latido de inferencia, cámaras con
  fotogramas; reinicia la unidad si está habilitada (no reactiva standby) y respeta
  el calentamiento (120 s).
- `smoke_v44.sh` exige captura real (no basta `active`).

### Fase 3 — Que la cara del stream principal decida
- Muestreo de decodificación (`RF_HQ_HISTORY_SAMPLE_FPS`, 1 fps), ventana 30 s,
  retención máxima 45 s.
- Resolutores en paralelo (`RF_HQ_HISTORY_MAX_DECODE=4`), una ventana y una petición
  viva por cámara.
- Cola acotada (`RF_HQ_HISTORY_MAX_PENDING=48`, descarta la más vieja), prioridad 1
  del candidato HQ en el broker y sitio aunque el cupo por cámara esté lleno.
- Rechazo temprano de ventanas sin keyframe/caducadas; TTL del histórico 300 s.
- Incertidumbre del reloj corregida con fotogramas muestreados.

### Fase 4 — No perder caras / nacimiento solo con cara buena
- `RF_IDENTITY_BIRTH_MIN_STREAM_SIDE=24`: una cara pequeña REAL del substream no crea
  ficha (el lado equivalente ×2,7 engañaba). La cara HQ (`from_hq`) sí puede crearla.
- `RF_RECOVERY_SPOOL_ROOT` activado: recuperación multiframe durable (el worker ya
  escribía y consumía el spool).

### Fase 6 — Duplicados (parcial)
- Unidas en `mail` 5 fichas de los grupos indicados por el propietario (82 → 77
  personas vivas), por la vía oficial reversible (`tools/merge_cases.py`).

## Pendiente (hacer antes de dar el plan por cerrado)

1. **Simetría**: implementación corregida (lado visible, 45°) pero
   **RF_SYMMETRY=off**. Primera medida 31-dic en `mail`
   (`tools/symmetry_pairs_auto.py`, 42 personas, 64 pares de galería):
   **AUC crudo 1.0000 vs simétrico 0.9521 → no mejora; se mantiene OFF**.
   Falta el banco de pares de **perfil** (la galería es sobre todo frontal/oblicua);
   solo pasar a `aux` si mejora en perfiles sin subir impostores.
2. **Otras capas complementarias apagadas** y sin banco: silueta (fórmula degenerada),
   calibrador por pose (no filtra nada), ropa contextual (solo anota),
   proyección/selección por pose. Medir con datos reales antes de activar; las
   pruebas antiguas se hicieron con código roto, sin gente o con el governor saturado.
3. **Ficha fantasma `sin_rostro`** (id 408, 0 encodings, 0 avistamientos, 1 estancia
   huérfana): limpiar con copia previa.
4. **Duplicados probables** propuestos (rocCba↔taIYbi, zMtatd↔t1PLeX, huVc0f↔UIDmBd,
   XlTxz0↔hnq00G, Nu5TLg↔NcnCkU, ...): unir solo con visto bueno del propietario.
5. **Permiso para bajar el intervalo de keyframe de las cámaras a 1-2 s**: abarata
   cada ventana HQ y beneficia captura y clasificación. Pendiente de autorización.
6. **Validación en jornada real** (oficina, horario laboral): medir pases con cara
   frente a identificados, nacimientos con/sin HQ, duplicados nuevos y latencia
   (objetivo: decisión p95 < 2 s).
7. **Pruebas/regresión**: pasar la batería completa. (Hecho: actualizado
   `test_s08_retro_off_global_hasta_s09`, que esperaba el retro OFF y fallaba en
   `main` desde la activación del 29-dic.)
8. **Retirar el código del LLM** (descartado por el propietario) y la configuración
   duplicada en units frente a `.env`.
