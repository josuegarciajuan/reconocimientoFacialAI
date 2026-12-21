# Pendientes y siguientes pasos

## Para poder recomendar la prueba fisica del usuario

1. Ejecutar el despliegue (`workflow_finish` -> `deploy_all.sh`) y verificar con
   `verify_realtime_corrections.py --deployment` (servicios active, `/readyz` 200, labui
   `realtime.ready=true`, revision cargada == disco).
2. Configurar en `.env` del servidor la fuente RF laboral si se va a probar esa instancia
   (`JOSVISION_CAMERA_SOURCES` o `JOSVISION_RF_LIVE_BASE` + token).
3. Renovar tecnicamente GL a la revision desplegada (`tools/renew_gate.py`), manteniendo G1 y G2
   bloqueado.
4. Prueba fisica del usuario en LAT-01 (sin aprobar la tarjeta automaticamente).
5. Calibracion fisica (destellos + camara externa) para completar `physical_latency`.

## Tecnicos pendientes

* Video humano autorizado + oraculo independiente (COR-05, T-COR05-02..08, T-COR05-14).
* Oraculo geometrico de desplazamiento de esqueleto y prueba negativa (T-COR06-03..05).
* Pruebas prolongadas 600/900/900/3600 s (T-COR07-01..04).
* Servidor RTSP aislado H.264/H.265 (T-COR03-13).
* Multicamara real con >3 camaras y con personas reales.
* Instrumentacion de timestamps en el emisor de la webcam (para `source_timing_known`).

## Comandos

```bash
python3 labs/josvision/verify_realtime_corrections.py --full --out /tmp/opencode/jv-cor/full
python3 labs/josvision/verify_realtime_corrections.py --stability --seconds 3600 --out /tmp/opencode/jv-cor/stab1h
python3 labs/josvision/verify_realtime.py --transport --seconds 600 --out /tmp/opencode/jv-cor/t600
python3 labs/josvision/verify_realtime_corrections.py --validate-evidence
```
