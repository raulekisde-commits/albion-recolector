# Recolector de precios (AODP → Supabase) — instrucciones para Claude

- Qué hace: `collector.py` baja precios actuales e historial de Albion Online Data Project y guarda en Supabase
  `market_prices` y los promedios de 7 días en `market_stats`; registra cada corrida en `collector_runs`.
  Lo corre GitHub Actions (`.github/workflows/recolector.yml`, cron `17 */2 * * *`, Python 3.11).
- Usa la **clave secreta** de Supabase (secretos de GitHub `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`). Nunca escribirla en
  archivos, logs ni mensajes. El repo es **público**.
- Borra a propósito filas viejas en cada corrida (`collector.py:403-404`). Cualquier cambio en esa parte es destructivo
  sobre producción: pedir autorización y probar con `--dry-run`.
- `collector.py` es idéntico a `smogg-web-stock/recolector_v2/collector.py`. Si se cambia uno, cambiar el otro en el mismo
  momento (o, mejor, decidir cuál queda).
- El esquema base (`schema.sql`, `schema_permisos.sql`) está acá; las migraciones posteriores, en
  `smogg-web-stock/recolector_v2/`. La web depende de `price_stats`, `price_stats_7d`, `market_data` y `market_stats`.
- El README tiene variables viejas (`AODP_HOST`, `HISTORY_RETENTION_DAYS`, `FULL_HISTORY`); las reales son
  `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` y `AODP_SERVERS` (o `app_config.servers`).
- Prueba: `python collector.py --dry-run --limit 50` (baja de AODP, no escribe; necesita las variables para leer la config).
