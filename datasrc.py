"""Fonte dos candles de 15 min: Yahoo Finance e, se falhar, fontes reserva (Kraken para BTC/ETH,
Twelve Data para ouro, prata e dólar quando houver chave TWELVEDATA_KEY)."""
import os
import re
from datetime import datetime, timezone

import requests

import signals

TWELVE_KEY = os.environ.get("TWELVEDATA_KEY", "")

# nome no bot -> símbolos do Yahoo, em ordem de tentativa
YAHOO = {
    "SP500": ["^GSPC"], "NASDAQ": ["^IXIC"], "NAS100USD": ["^NDX"], "NYSE100": ["^NY"], "DXY": ["DX-Y.NYB"],
    "MNQ1": ["MNQ=F", "NQ=F"], "XAUUSD": ["XAUUSD=X", "GC=F"], "XAGUSD": ["XAGUSD=X", "SI=F"],
    "BTCUSD": ["BTC-USD"], "ETHUSD": ["ETH-USD"], "NVDA": ["NVDA"], "USDBRL": ["USDBRL=X"],
}
KRAKEN = {"BTCUSD": "XBTUSD", "ETHUSD": "ETHUSD"}
TWELVE = {"XAUUSD": "XAU/USD", "XAGUSD": "XAG/USD", "USDBRL": "USD/BRL"}


def yahoo_symbols(sym):
    k = sym.upper()
    if k in YAHOO:
        return YAHOO[k]
    if k.startswith("YF:"):
        return [sym[3:]]
    if re.fullmatch(r"[A-Z]{4}\d{1,2}", k):
        return [k + ".SA"]
    return [k]


def kraken_candles(pair):
    r = requests.get("https://api.kraken.com/0/public/OHLC", params={"pair": pair, "interval": 15}, timeout=30)
    r.raise_for_status()
    res = r.json()["result"]
    rows = next(v for k, v in res.items() if k != "last")
    return [{"t": int(x[0]), "o": float(x[1]), "h": float(x[2]), "l": float(x[3]), "c": float(x[4]),
             "v": float(x[6])} for x in rows]


def twelve_candles(symbol):
    r = requests.get("https://api.twelvedata.com/time_series",
                     params={"symbol": symbol, "interval": "15min", "outputsize": 1500, "timezone": "UTC",
                             "apikey": TWELVE_KEY}, timeout=30)
    r.raise_for_status()
    vals = r.json()["values"]
    out = []
    for v in reversed(vals):
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        out.append({"t": int(t), "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]),
                    "c": float(v["close"]), "v": float(v.get("volume") or 0)})
    return out


def candles_for(sym, rng="1mo", fallback=True):
    """Devolve (candles, fonte) ou (None, None). Tenta Yahoo, depois as fontes reserva."""
    for y in yahoo_symbols(sym):
        try:
            c = signals.fetch_candles(y, rng=rng)
            if len(c) >= 120:
                return c, f"Yahoo {y}"
        except Exception as e:
            print(f"[candles] {sym} (yahoo {y}): {e}")
    if not fallback:
        return None, None
    k = sym.upper()
    if k in KRAKEN:
        try:
            c = kraken_candles(KRAKEN[k])
            if len(c) >= 120:
                return c, f"Kraken {KRAKEN[k]}"
        except Exception as e:
            print(f"[candles] {sym} (kraken): {e}")
    if k in TWELVE and TWELVE_KEY:
        try:
            c = twelve_candles(TWELVE[k])
            if len(c) >= 120:
                return c, f"Twelve Data {TWELVE[k]}"
        except Exception as e:
            print(f"[candles] {sym} (twelvedata): {e}")
    return None, None
