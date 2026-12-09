import csv
import os
from datetime import datetime, timezone
import requests

HEADERS = {"User-Agent": "Mozilla/5.0 (FundingYieldRadar/1.0)"}
CSV_FILE = "paper_trades_funding.csv"

TOTAL_CAPITAL_USD = 1000.0
MAX_POSITIONS = 2
POSITION_SIZE_USD = TOTAL_CAPITAL_USD / MAX_POSITIONS  # $500 por estrategia
ROUND_TRIP_FEE_PCT = 0.0018  # 0.18% total (entrada + salida en spot y perp)

MIN_VOLUME_24H_USD = 10_000_000  # Liquidez mínima de $10M/24h
ENTRY_APR_THRESHOLD = 35.0       # Entrar solo si supera el 35% anualizado
EXIT_APR_THRESHOLD = 15.0        # Cerrar si cae por debajo del 15% anualizado

CSV_FIELDS = [
    "position_id", "coin", "opened_utc", "last_updated_utc", "status",
    "notional_usd", "entry_apr", "current_apr", "hours_held",
    "funding_earned_usd", "fees_usd", "net_pnl_usd"
]


def get_hyperliquid_funding():
    """Obtiene tasas horarias, volumen y precios de todos los perpetuos en Hyperliquid."""
    url = "https://api.hyperliquid.xyz/info"
    r = requests.post(url, json={"type": "metaAndAssetCtxs"}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    universe = data[0].get("universe", [])
    ctxs = data[1]

    markets = {}
    for meta, ctx in zip(universe, ctxs):
        coin = meta.get("name")
        if not coin or meta.get("isDelisted"):
            continue
        hourly_rate = float(ctx.get("funding") or 0.0)
        vol_24h = float(ctx.get("dayNtlVlm") or 0.0)
        mark_px = float(ctx.get("markPx") or 0.0)
        apr = hourly_rate * 24.0 * 365.0 * 100.0
        markets[coin] = {
            "coin": coin,
            "hourly_rate": hourly_rate,
            "apr": apr,
            "vol_24h": vol_24h,
            "mark_px": mark_px,
        }
    return markets


def get_bybit_funding():
    """Consulta Bybit para confirmar que el funding positivo existe en otros exchanges."""
    url = "https://api.bybit.com/v5/market/tickers?category=linear"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return {}
        bybit_rates = {}
        for item in r.json().get("result", {}).get("list", []):
            sym = item.get("symbol", "")
            if sym.endswith("USDT"):
                coin = sym[:-4]
                rate_8h = float(item.get("fundingRate") or 0.0)
                bybit_rates[coin] = rate_8h * 3.0 * 365.0 * 100.0
        return bybit_rates
    except Exception:
        return {}


def load_positions():
    if not os.path.exists(CSV_FILE):
        return []
    with open(CSV_FILE, mode="r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_positions(rows):
    with open(CSV_FILE, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def main():
    now = datetime.now(timezone.utc)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    rows = load_positions()

    hl_markets = get_hyperliquid_funding()
    bybit_aprs = get_bybit_funding()

    # 1. Actualizar posiciones abiertas (cobro horario de funding y cierre si baja la tasa)
    open_coins = set()
    for row in rows:
        if row["status"] != "OPEN":
            continue

        coin = row["coin"]
        mkt = hl_markets.get(coin)
        if not mkt:
            continue

        last_dt = datetime.strptime(row["last_updated_utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        elapsed_hours = max(0.0, (now - last_dt).total_seconds() / 3600.0)

        # Evitar doble cobro si se ejecuta manualmente varias veces en menos de 45 minutos
        if elapsed_hours >= 0.75:
            hours_to_credit = min(round(elapsed_hours), 6)  # Tope de seguridad por si falla un cron
            notional = float(row["notional_usd"])
            payout = notional * mkt["hourly_rate"] * hours_to_credit

            earned = float(row["funding_earned_usd"]) + payout
            fees = float(row["fees_usd"])
            net_pnl = earned - fees
            total_hours = int(row["hours_held"]) + hours_to_credit

            row["last_updated_utc"] = now_str
            row["current_apr"] = f"{mkt['apr']:.2f}"
            row["hours_held"] = str(total_hours)
            row["funding_earned_usd"] = f"{earned:.4f}"
            row["net_pnl_usd"] = f"{net_pnl:.4f}"

            print(
                f"[UPDATE] {coin} | +{hours_to_credit}h | APR actual: {mkt['apr']:.1f}% | "
                f"Cobrado: ${earned:.2f} | PnL neto (tras fees): ${net_pnl:+.2f}"
            )

        if mkt["apr"] < EXIT_APR_THRESHOLD:
            row["status"] = "CLOSED"
            print(f"[CIERRE] {coin} cerrado porque el APR cayó a {mkt['apr']:.1f}% (< {EXIT_APR_THRESHOLD}%)")
        else:
            open_coins.add(coin)

    # 2. Buscar nuevas oportunidades si tenemos huecos libres
    slots_free = MAX_POSITIONS - len(open_coins)
    candidates = []
    for coin, mkt in hl_markets.items():
        if coin in open_coins:
            continue
        if mkt["vol_24h"] < MIN_VOLUME_24H_USD or mkt["apr"] < ENTRY_APR_THRESHOLD:
            continue
        # Si Bybit lista la moneda, exigir que también tenga funding positivo (>10% APR)
        if coin in bybit_aprs and bybit_aprs[coin] < 10.0:
            continue
        candidates.append(mkt)

    candidates.sort(key=lambda x: x["apr"], reverse=True)

    print(f"\nTop mercados por Funding APR en Hyperliquid (Vol >= $10M):")
    top_all = sorted(
        [m for m in hl_markets.values() if m["vol_24h"] >= MIN_VOLUME_24H_USD],
        key=lambda x: x["apr"],
        reverse=True
    )[:5]
    for m in top_all:
        b_str = f" | Bybit APR: {bybit_aprs[m['coin']]:.1f}%" if m["coin"] in bybit_aprs else ""
        print(f"  {m['coin']:8s} | APR: {m['apr']:6.1f}% | Vol 24h: ${m['vol_24h']:12,.0f}{b_str}")

    for mkt in candidates[:slots_free]:
        fees = round(POSITION_SIZE_USD * ROUND_TRIP_FEE_PCT, 4)
        pos_id = f"{mkt['coin']}_{now.strftime('%Y%m%d_%H%M')}"
        rows.append({
            "position_id": pos_id,
            "coin": mkt["coin"],
            "opened_utc": now_str,
            "last_updated_utc": now_str,
            "status": "OPEN",
            "notional_usd": f"{POSITION_SIZE_USD:.2f}",
            "entry_apr": f"{mkt['apr']:.2f}",
            "current_apr": f"{mkt['apr']:.2f}",
            "hours_held": "0",
            "funding_earned_usd": "0.0000",
            "fees_usd": f"{fees:.4f}",
            "net_pnl_usd": f"{-fees:.4f}",
        })
        print(
            f"\n[NUEVA POSICIÓN DELTA-NEUTRAL] {mkt['coin']} | Nocional: ${POSITION_SIZE_USD:.0f} | "
            f"APR entrada: {mkt['apr']:.1f}% | Comisiones descontadas: -${fees:.2f}"
        )

    save_positions(rows)
    total_net = sum(float(r["net_pnl_usd"]) for r in rows)
    print(f"\nResumen: Posiciones abiertas: {len([r for r in rows if r['status'] == 'OPEN'])}/{MAX_POSITIONS} | PnL neto acumulado: ${total_net:+.2f}")


if __name__ == "__main__":
    main()
    