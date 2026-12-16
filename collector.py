#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Recolector de precios de Albion Online → Supabase (v2: servidores, calidad, fuente).

Baja de Albion Online Data Project (AODP) los precios actuales y el
historial diario de todos los ítems activos en `tracked_items`, calcula los promedios de
7 días (market_stats, sin guardar el historial) y los guarda
en Supabase. Lo corre GitHub Actions cada 2 horas; también se puede correr
a mano:

    python collector.py                # corrida completa
    python collector.py --limit 50     # prueba rápida con 50 IDs
    python collector.py --dry-run      # baja de AODP pero no escribe en Supabase

Variables de entorno (o archivo .env en esta carpeta o en la de arriba):
    SUPABASE_URL           https://xxxx.supabase.co
    SUPABASE_SERVICE_KEY   clave secreta (service_role / sb_secret_...)
    AODP_SERVERS           opcional: west,europe,east (por defecto lo que diga app_config.servers, o west)

v2: cada fila guarda servidor, calidad y fuente. El Black Market se guarda por calidad
(1-4) y se suma recién en las vistas; las ciudades guardan calidad 1. Requiere haber
corrido migracion_precios_v2.sql.
"""

import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

AODP_HOSTS = {
    "west": "https://west.albion-online-data.com/api/v2/stats",
    "europe": "https://europe.albion-online-data.com/api/v2/stats",
    "east": "https://east.albion-online-data.com/api/v2/stats",
}
SOURCE = "aodp"
LOCATIONS = [
    "Thetford", "Lymhurst", "Martlock", "Fort Sterling", "Bridgewatch",
    "Caerleon", "Brecilien", "Black Market",
]
AODP_BATCH = 100          # IDs por request a AODP
AODP_PAUSE = 1.1          # segundos entre requests (límite AODP: 300 cada 5 min)
UPSERT_CHUNK = 1000       # filas por request a Supabase
USER_AGENT = "smogg-wujucraft-collector/2.0"


def log(msg):
    print(msg, flush=True)


def load_env():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, ".env"), os.path.join(here, "..", ".env")):
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8-sig"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------------------
# Supabase (PostgREST)
# ---------------------------------------------------------------------------
class Supabase:
    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/rest/v1"
        self.session = requests.Session()
        self.session.headers.update({
            "apikey": key,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        })
        # Claves clásicas (JWT "eyJ...") van también como Bearer; las nuevas
        # (sb_secret_... / sb_publishable_...) solo en el header apikey.
        if not key.startswith("sb_"):
            self.session.headers["Authorization"] = f"Bearer {key}"

    def _check(self, response):
        if response.status_code >= 300:
            raise RuntimeError(
                f"Supabase HTTP {response.status_code}: {response.text[:300]}"
            )
        return response

    def select_all(self, table, params, page=1000):
        rows = []
        offset = 0
        while True:
            query = dict(params, limit=page, offset=offset)
            response = self._check(self.session.get(f"{self.base}/{table}", params=query))
            chunk = response.json()
            rows.extend(chunk)
            if len(chunk) < page:
                return rows
            offset += page

    def has_rows(self, table, filters=None):
        response = self._check(self.session.get(
            f"{self.base}/{table}", params=dict(filters or {}, select="*", limit=1)
        ))
        return bool(response.json())

    def upsert(self, table, rows, on_conflict):
        for n in range(0, len(rows), UPSERT_CHUNK):
            chunk = rows[n:n + UPSERT_CHUNK]
            for attempt in range(5):
                response = self.session.post(
                    f"{self.base}/{table}",
                    params={"on_conflict": on_conflict},
                    headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                    json=chunk,
                )
                if response.status_code < 300:
                    break
                if response.status_code >= 500 and attempt < 4:
                    time.sleep(3 * (attempt + 1))
                    continue
                self._check(response)

    def insert_returning(self, table, row):
        response = self._check(self.session.post(
            f"{self.base}/{table}",
            headers={"Prefer": "return=representation"},
            json=row,
        ))
        return response.json()[0]

    def update(self, table, match, values):
        self._check(self.session.patch(
            f"{self.base}/{table}",
            params={k: f"eq.{v}" for k, v in match.items()},
            headers={"Prefer": "return=minimal"},
            json=values,
        ))

    def delete(self, table, filters):
        self._check(self.session.delete(
            f"{self.base}/{table}",
            params=filters,
            headers={"Prefer": "return=minimal"},
        ))


# ---------------------------------------------------------------------------
# AODP
# ---------------------------------------------------------------------------
def aodp_get(session, url, params, tries=8):
    for attempt in range(tries):
        try:
            response = session.get(url, params=params, timeout=90)
        except Exception as exc:
            log(f"    error de red ({exc}); reintento {attempt + 1}/{tries}")
            time.sleep(5)
            continue
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError:
                log("    respuesta no-JSON; reintento")
                time.sleep(3)
                continue
        text = (response.text or "")[:200]
        if response.status_code == 429 or "Throttled" in text:
            log("    AODP limitó las consultas; espero 60 s...")
            time.sleep(60)
            continue
        log(f"    HTTP {response.status_code}: {text}")
        time.sleep(5)
    raise RuntimeError(f"No se pudo descargar de AODP: {url}")


def to_ts(value):
    """AODP usa '0001-01-01T00:00:00' cuando no hay dato."""
    if not value or value.startswith("0001"):
        return None
    return value if value.endswith("Z") or "+" in value[10:] else value + "Z"


def price_rows(data, fetched_at, server="west", qset=frozenset()):
    rows = []
    for row in data:
        quality = int(row.get("quality", 1) or 1)
        if quality != 1 and not (row.get("city") != BM_LOCATION and row["item_id"] in qset and 2 <= quality <= 5):
            continue
        smin = int(row.get("sell_price_min") or 0)
        bmax = int(row.get("buy_price_max") or 0)
        if smin <= 0 and bmax <= 0:
            continue
        rows.append({
            "server": server,
            "item_id": row["item_id"],
            "city": row["city"],
            "quality": quality,
            "source": SOURCE,
            "sell_min": smin,
            "sell_max": int(row.get("sell_price_max") or 0),
            "buy_max": bmax,
            "sell_min_date": to_ts(row.get("sell_price_min_date")),
            "buy_max_date": to_ts(row.get("buy_price_max_date")),
            "fetched_at": fetched_at,
        })
    return rows


# Black Market: se guardan las calidades 1-4 por separado (Masterpiece afuera);
# las vistas las suman por día. Ciudades: calidad 1 para todo y, desde la v3,
# calidades 2-5 solo para equipo (armas, armaduras, capas, bolsos), que es lo
# único que tiene calidad. No hay más llamadas a AODP: el historial ya trae
# todas las calidades en la misma respuesta y los precios aceptan varias
# calidades en el mismo pedido. Las filas 2-5 se guardan pocos días
# (app_config.quality_history_days, 9 por defecto) para no inflar la base.
import re as _re
EQUIP_RE = _re.compile(r"^T\d+_(MAIN|2H|OFF|HEAD|ARMOR|SHOES|CAPE|BAG)(_|$)")


def quality_ids(ids, config):
    """IDs que llevan calidades 2-5. quality_mode: 'equipment' (todo el equipo seguido, por defecto),
    'list' (solo app_config.quality_item_ids: el cofre y lo que se craftea) u 'off'."""
    mode = str(config.get("quality_mode") or "equipment").strip('"').lower()
    if mode == "off":
        return set()
    if mode == "list":
        wanted = set(config.get("quality_item_ids") or [])
        return {i for i in ids if i in wanted}
    return {i for i in ids if EQUIP_RE.match(i) and "ARTEFACT" not in i}
BM_LOCATION = "Black Market"
BM_QUALITIES = (1, 2, 3, 4)


def _round(x):
    """Redondeo como Postgres (mitades hacia afuera), para dar lo mismo que las vistas viejas."""
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def _median(values):
    v = sorted(values)
    n = len(v)
    return (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2) if n else 0


def stats_rows(data, today, server="west", qset=frozenset(), ratio=3.0, updated_at=None):
    """Promedios de 7 días completos (de hoy-7 a ayer, UTC) por ítem + ciudad + calidad, con las mismas reglas que tenía la
    vista price_stats_7d: ponderado por cantidad sin los días atípicos (precio > mediana × ratio o < mediana / ratio).
    Black Market: calidades 1-4 sumadas por día (calidad 0). Ciudades: calidad 1 y, para el equipo (qset), 2-5.
    Reemplaza a market_history: no se guarda ningún día suelto."""
    start = today - timedelta(days=7)
    series = {}
    bm = {}
    for row in data:
        quality = int(row.get("quality", 1) or 1)
        location = row.get("location")
        if location == BM_LOCATION:
            if quality not in BM_QUALITIES:
                continue
        elif quality != 1 and not (row["item_id"] in qset and 2 <= quality <= 5):
            continue
        for point in row.get("data", []):
            try:
                day = datetime.fromisoformat(point["timestamp"].replace("Z", "")).date()
            except Exception:
                continue
            if not (start <= day < today):
                continue
            price = int(round(point.get("avg_price") or 0))
            count = int(point.get("item_count") or 0)
            if price <= 0:
                continue
            if location == BM_LOCATION:
                if count <= 0:
                    continue
                acc = bm.setdefault((row["item_id"], day), [0, 0])
                acc[0] += price * count
                acc[1] += count
            else:
                series.setdefault((row["item_id"], location, quality), {})[day] = (float(price), count)
    for (item_id, day), (silver, units) in bm.items():
        series.setdefault((item_id, BM_LOCATION, 0), {})[day] = (silver / units, units)
    rows = []
    for (item_id, city, quality), days in series.items():
        pts = list(days.items())
        med = _median([p for _d, (p, _c) in pts])
        ok = [(d, p, c) for d, (p, c) in pts if not (p > med * ratio or p < med / ratio)]
        units = sum(c for _d, _p, c in ok if c > 0)
        prices = [p for _d, p, _c in ok]
        rows.append({
            "server": server, "item_id": item_id, "city": city, "quality": quality,
            "days_with_data": len(pts), "outlier_days": len(pts) - len(ok),
            "volume_7d": int(sum(c for _d, _p, c in ok)),
            "avg_7d_weighted": _round(sum(p * c for _d, p, c in ok if c > 0) / units) if units else None,
            "avg_7d_simple": _round(sum(prices) / len(prices)) if prices else None,
            "min_7d": _round(min(prices)) if prices else None,
            "max_7d": _round(max(prices)) if prices else None,
            "median_7d": _round(med),
            "last_day": max(days).isoformat(),
            "updated_at": updated_at,
        })
    return rows


def read_config(db):
    """app_config como dict (vacío si la tabla no existe)."""
    try:
        return {r["key"]: r["value"] for r in db.select_all("app_config", {"select": "key,value"})}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Corrida
# ---------------------------------------------------------------------------
def main():
    load_env()
    dry_run = "--dry-run" in sys.argv
    limit = None
    if "--limit" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--limit") + 1])

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise SystemExit("Faltan SUPABASE_URL y/o SUPABASE_SERVICE_KEY.")
    db = Supabase(url, key)
    config = read_config(db)
    servers = [s.strip().lower() for s in (os.environ.get("AODP_SERVERS") or ",".join(config.get("servers") or ["west"])).split(",") if s.strip()]
    servers = [s for s in servers if s in AODP_HOSTS] or ["west"]
    ids = sorted(r["id"] for r in db.select_all(
        "tracked_items", {"select": "id", "active": "eq.true"}
    ))
    if limit:
        ids = ids[:limit]
    if not ids:
        raise SystemExit("tracked_items está vacía. Corré seed_items.py primero.")
    log(f"{len(ids)} IDs · servidores: {', '.join(servers)}")
    failed = []
    for server in servers:
        try:
            collect(db, ids, server, AODP_HOSTS[server], dry_run, config)
        except Exception as exc:
            log(f"ERROR en {server}: {exc}")
            failed.append(server)
    if failed:
        raise SystemExit(f"Fallaron: {', '.join(failed)}")


def collect(db, ids, server, host, dry_run, config=None):
    config = config or {}
    qset = quality_ids(ids, config)
    qdays = int(os.environ.get("QUALITY_HISTORY_DAYS") or config.get("quality_history_days") or 9)
    log(f"=== Servidor {server} ({host}) ===")
    run = None
    if not dry_run:
        run = db.insert_returning("collector_runs", {"ids_requested": len(ids), "server": server})

    try:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        fetched_at = datetime.now(timezone.utc).isoformat()
        today = datetime.now(timezone.utc).date()
        ratio = float(config.get("outlier_ratio") or 3)
        log(f"Calidades 2-5: {len(qset)} ítems de equipo")
        prices, stats = [], []
        batches = range(0, len(ids), AODP_BATCH)

        log("Bajando precios actuales...")
        # mismo número de pedidos que antes: el equipo pide las 5 calidades en el mismo pedido
        groups = [(sorted(qset), "1,2,3,4,5"), ([i for i in ids if i not in qset], "1")]
        done = 0
        for gids, quals in groups:
            for i in range(0, len(gids), AODP_BATCH):
                batch = gids[i:i + AODP_BATCH]
                data = aodp_get(session, f"{host}/prices/{','.join(batch)}.json",
                                {"locations": ",".join(LOCATIONS), "qualities": quals})
                prices.extend(price_rows(data, fetched_at, server, qset))
                done += len(batch)
                if (i // AODP_BATCH) % 10 == 0:
                    log(f"  {done}/{len(ids)}")
                time.sleep(AODP_PAUSE)

        log("Bajando historial diario (solo para calcular los promedios de 7 días; no se guarda)...")
        for i, n in enumerate(batches):
            batch = ids[n:n + AODP_BATCH]
            data = aodp_get(session, f"{host}/history/{','.join(batch)}.json",
                            {"locations": ",".join(LOCATIONS), "time-scale": 24})
            stats.extend(stats_rows(data, today, server, qset, ratio, fetched_at))
            if i % 10 == 0:
                log(f"  {min(n + AODP_BATCH, len(ids))}/{len(ids)}")
            time.sleep(AODP_PAUSE)

        log(f"{len(prices)} filas de precios · {len(stats)} filas de promedios de 7 días")
        if dry_run:
            log("DRY-RUN: no se escribió nada en Supabase.")
            return

        log("Guardando en Supabase...")
        db.upsert("market_prices", prices, "server,item_id,city,quality")
        db.upsert("market_stats", stats, "server,item_id,city,quality")
        # lo que esta corrida no actualizó ya no tiene ventas en los últimos 7 días
        db.delete("market_stats", {"server": f"eq.{server}", "updated_at": f"lt.{fetched_at}"})
        db.delete("market_prices", {"server": f"eq.{server}", "quality": "gte.2", "city": f"neq.{BM_LOCATION}",
                                    "fetched_at": f"lt.{(datetime.now(timezone.utc) - timedelta(days=qdays)).isoformat()}"})

        db.update("collector_runs", {"id": run["id"]}, {
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "price_rows": len(prices),
            "history_rows": len(stats),
            "status": "ok",
        })
        log("LISTO.")
    except Exception as exc:
        if run:
            try:
                db.update("collector_runs", {"id": run["id"]}, {
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "status": "error",
                    "error": str(exc)[:1000],
                })
            except Exception:
                pass
        raise


if __name__ == "__main__":
    main()
