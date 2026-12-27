"""Leitura mecânica de conceitos ICT / Smart Money / Price Action.

Tudo aqui é uma APROXIMAÇÃO objetiva de conceitos que, na prática, têm muita
subjetividade. O objetivo é servir de base para a SUA confirmação, não de
recomendação de compra ou venda.

Dados: candles de 15 min do Yahoo Finance (LTF). O gráfico de 1h (HTF) e o
diário (ADR, PDH/PDL) são montados a partir deles. Horários em Nova York.
"""
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

NY = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0"}
LTF = 900  # segundos de cada vela do LTF (15m)
MAXSCORE = 15
SMT_W = 0  # peso da divergência SMT no score (0 = só informativo); o bot liga com /smt on
N_TPS = 3  # quantidade de alvos no plano (1 a 9); o bot ajusta pelo /tps

# (nome, hora inicial, hora final) em horário de Nova York
KILLZONES = [
    ("Ásia", 20, 24),
    ("Londres", 2, 5),
    ("NY AM", 7, 10),
    ("Fecho de Londres", 10, 12),
    ("NY PM", 13.5, 16),
]


SILVER_BULLET = [("Silver Bullet Londres", 3, 4), ("Silver Bullet NY AM", 10, 11), ("Silver Bullet NY PM", 14, 15)]


def set_smt(on):
    global SMT_W, MAXSCORE
    SMT_W = 1 if on else 0
    MAXSCORE = 15 + SMT_W


def silver_bullet(ts):
    t = datetime.fromtimestamp(ts, NY)
    h = t.hour + t.minute / 60
    for name, a, b in SILVER_BULLET:
        if a <= h < b:
            return name
    return None


def smt_divergence(ca, cb, na, nb, now, recent=8, lookback=48):
    """SMT: ativos correlacionados divergem numa nova mínima/máxima (um rompe, o outro não)."""
    A = {x["t"]: x for x in ca if x["t"] + LTF <= now}
    B = {x["t"]: x for x in cb if x["t"] + LTF <= now}
    ts = sorted(set(A) & set(B))[-lookback:]
    if len(ts) < 30:
        return None
    rec, prior = ts[-recent:], ts[:-recent]
    out = []
    for kind, f, g in (("alta", "l", min), ("baixa", "h", max)):
        ra, rb = g(A[t][f] for t in rec), g(B[t][f] for t in rec)
        pa, pb = g(A[t][f] for t in prior), g(B[t][f] for t in prior)
        new = (lambda r, p: r < p) if kind == "alta" else (lambda r, p: r > p)
        na_, nb_ = new(ra, pa), new(rb, pb)
        if na_ != nb_:
            quem, outro = (na, nb) if na_ else (nb, na)
            tx = max(rec, key=lambda t: (A[t][f] if na_ else B[t][f]) * (-1 if kind == "alta" else 1))
            out.append({"dir": kind, "t": tx, "par": nb if na == quem else na,
                        "txt": f"{quem} fez nova {'mínima' if kind == 'alta' else 'máxima'} e {outro} não"})
    return max(out, key=lambda o: o["t"]) if out else None


# ---------------------------------------------------------------- utilidades
_DEC = [2]  # casas decimais do ativo em análise (definido em analyze)


def fmtp(p):
    d = _DEC[0]
    return f"{p:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def fetch_candles(ysym, interval="15m", rng="1mo"):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
                     params={"interval": interval, "range": rng}, headers=UA, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        out.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": q["volume"][i] or 0})
    return out


def resample(c, keyf):
    out, cur, key = [], None, None
    for x in c:
        k = keyf(x["t"])
        if cur is None or k != key:
            if cur:
                out.append(cur)
            cur, key = dict(x), k
        else:
            cur["h"] = max(cur["h"], x["h"])
            cur["l"] = min(cur["l"], x["l"])
            cur["c"] = x["c"]
            cur["v"] += x["v"]
    if cur:
        out.append(cur)
    return out


def atr(c, n=14):
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
           for i in range(1, len(c))][-n:]
    return sum(trs) / len(trs) if trs else 0


# ---------------------------------------------------------------- estrutura
def swings(c, n=3):
    """Topos (H) e fundos (L) confirmados por n velas de cada lado."""
    out = []
    for i in range(n, len(c) - n):
        hi, lo = c[i]["h"], c[i]["l"]
        if all(hi > c[j]["h"] for j in range(i - n, i)) and all(hi >= c[j]["h"] for j in range(i + 1, i + n + 1)):
            out.append((i, hi, "H"))
        if all(lo < c[j]["l"] for j in range(i - n, i)) and all(lo <= c[j]["l"] for j in range(i + 1, i + n + 1)):
            out.append((i, lo, "L"))
    return out


def trend_before(sw, idx):
    hs = [p for i, p, k in sw if k == "H" and i < idx][-2:]
    ls = [p for i, p, k in sw if k == "L" and i < idx][-2:]
    if len(hs) == 2 and len(ls) == 2:
        if hs[1] > hs[0] and ls[1] > ls[0]:
            return "alta"
        if hs[1] < hs[0] and ls[1] < ls[0]:
            return "baixa"
    return None


def structure_events(c, sw, n=3):
    """Rompimentos de estrutura por FECHAMENTO. MSS = rompe contra a tendência vigente; BOS = a favor."""
    ev = []
    for i, p, k in sw:
        for j in range(i + n + 1, len(c)):
            if k == "H" and c[j]["c"] > p:
                tr = trend_before(sw, i)
                ev.append({"dir": "alta", "j": j, "level": p, "i": i,
                           "tipo": "MSS" if tr == "baixa" else "BOS" if tr == "alta" else "quebra"})
                break
            if k == "L" and c[j]["c"] < p:
                tr = trend_before(sw, i)
                ev.append({"dir": "baixa", "j": j, "level": p, "i": i,
                           "tipo": "MSS" if tr == "alta" else "BOS" if tr == "baixa" else "quebra"})
                break
    seen, out = set(), []
    for e in sorted(ev, key=lambda e: -e["j"]):
        if (e["j"], e["dir"]) in seen:
            continue
        seen.add((e["j"], e["dir"]))
        out.append(e)
    return out  # mais recente primeiro


# ---------------------------------------------------------------- zonas
def find_fvgs(c, atr_v, lookback=120):
    """Fair Value Gaps (desequilíbrio de 3 velas) ainda não totalmente preenchidos."""
    out = []
    for i in range(max(2, len(c) - lookback), len(c)):
        a, d = c[i - 2], c[i]
        if a["h"] < d["l"] and 0.25 * atr_v <= d["l"] - a["h"] <= 4 * atr_v:
            lo, hi, dr = a["h"], d["l"], "alta"
        elif a["l"] > d["h"] and 0.25 * atr_v <= a["l"] - d["h"] <= 4 * atr_v:
            lo, hi, dr = d["h"], a["l"], "baixa"
        else:
            continue
        filled = any((dr == "alta" and c[k]["l"] <= lo) or (dr == "baixa" and c[k]["h"] >= hi)
                     for k in range(i + 1, len(c)))
        if not filled:
            out.append({"dir": dr, "lo": lo, "hi": hi, "idx": i - 1})
    return out[::-1][:8]


def order_block(c, e):
    """Última vela contrária antes do deslocamento que rompeu a estrutura."""
    i, j = e["i"], e["j"]
    if e["dir"] == "alta":
        k = min(range(i, j + 1), key=lambda x: c[x]["l"])
        for x in range(k, max(k - 4, -1), -1):
            if c[x]["c"] < c[x]["o"]:
                return {"idx": x, "lo": c[x]["l"], "hi": c[x]["h"], "dir": "alta"}
    else:
        k = max(range(i, j + 1), key=lambda x: c[x]["h"])
        for x in range(k, max(k - 4, -1), -1):
            if c[x]["c"] > c[x]["o"]:
                return {"idx": x, "lo": c[x]["l"], "hi": c[x]["h"], "dir": "baixa"}
    return None


def collect_obs(c, ev, lookback=80):
    """Order Blocks recentes. 'fail' = vela que fechou além dele (vira Breaker Block)."""
    obs, seen = [], set()
    for e in ev:
        if e["j"] < len(c) - lookback:
            continue
        ob = order_block(c, e)
        if not ob or ob["idx"] in seen:
            continue
        seen.add(ob["idx"])
        ob["j"], ob["tipo"], ob["fail"] = e["j"], e["tipo"], None
        for k in range(e["j"] + 1, len(c)):
            if (ob["dir"] == "alta" and c[k]["c"] < ob["lo"]) or (ob["dir"] == "baixa" and c[k]["c"] > ob["hi"]):
                ob["fail"] = k
                break
        obs.append(ob)
    return obs


# ---------------------------------------------------------------- liquidez / sessões
def killzone(ts):
    t = datetime.fromtimestamp(ts, NY)
    h = t.hour + t.minute / 60
    for name, a, b in KILLZONES:
        if a <= h < b:
            return name
    return None


def asia_range(c):
    """Range da Ásia (20h–00h NY) e abertura da meia-noite (NY)."""
    if not c:
        return None
    last = datetime.fromtimestamp(c[-1]["t"], NY)
    mid = last.replace(hour=0, minute=0, second=0, microsecond=0)
    if last.hour >= 20:
        start = last.replace(hour=20, minute=0, second=0, microsecond=0)
        end, complete, mid_ts = start + timedelta(hours=4), False, None
    else:
        start, end, complete, mid_ts = mid - timedelta(hours=4), mid, True, mid.timestamp()
    s, e = start.timestamp(), end.timestamp()
    w = [x for x in c if s <= x["t"] < e]
    if len(w) < 4:
        return None
    r = {"h": max(x["h"] for x in w), "l": min(x["l"] for x in w), "complete": complete,
         "mid_ts": mid_ts, "mid_open": None}
    if complete:
        mo = [x for x in c if x["t"] >= mid_ts]
        r["mid_open"] = mo[0]["o"] if mo else None
    return r


def liquidity(c, sw, days, asia, atr_v):
    """Níveis de liquidez: PDH/PDL, máx/mín da Ásia, topos/fundos iguais."""
    lv = []
    if len(days) >= 2:
        lv += [("PDH", days[-2]["h"], "H"), ("PDL", days[-2]["l"], "L")]
    if asia:
        lv += [("Máx. Ásia", asia["h"], "H"), ("Mín. Ásia", asia["l"], "L")]
    tol = 0.15 * atr_v
    recent = [(i, p, k) for i, p, k in sw if i >= len(c) - 150]
    for kind, name in (("H", "Topos iguais"), ("L", "Fundos iguais")):
        ps = [p for i, p, k in recent if k == kind]
        found = []
        for a in range(len(ps)):
            for b in range(a + 1, len(ps)):
                if abs(ps[a] - ps[b]) <= tol:
                    lvl = max(ps[a], ps[b]) if kind == "H" else min(ps[a], ps[b])
                    if all(abs(lvl - f) > tol for f in found):
                        found.append(lvl)
        lv += [(name, p, kind) for p in found[-3:]]
    return lv


def find_sweeps(c, levels, window=8):
    """Pavio passou do nível e a vela FECHOU de volta = captura de liquidez."""
    out = []
    for k in range(max(0, len(c) - window), len(c)):
        x = c[k]
        for nome, p, kind in levels:
            if kind == "H" and x["h"] > p > x["c"]:
                out.append({"nome": nome, "level": p, "dir": "baixa", "k": k, "ext": x["h"]})
            if kind == "L" and x["l"] < p < x["c"]:
                out.append({"nome": nome, "level": p, "dir": "alta", "k": k, "ext": x["l"]})
    return sorted(out, key=lambda s: -s["k"])


def judas_po3(c, asia):
    """Power of Three / Judas Swing: Ásia (acumulação) -> varredura (manipulação) -> reversão (distribuição)."""
    if not asia or not asia["complete"]:
        return None
    day = [x for x in c if x["t"] >= asia["mid_ts"] and datetime.fromtimestamp(x["t"], NY).hour < 10]
    if not day:
        return None
    last_sw = None
    for k, x in enumerate(day):
        up, dn = x["h"] - asia["h"], asia["l"] - x["l"]
        if up > 0 or dn > 0:
            last_sw = ("H", k) if up >= dn else ("L", k)
            break  # a primeira varredura do dia é a manipulação
    if not last_sw:
        return {"dir": None, "estado": "Acumulação (range da Ásia ainda não varrido)", "sweep": None}
    kind, k = last_sw
    price = c[-1]["c"]
    mid_asia = (asia["h"] + asia["l"]) / 2
    if kind == "L":
        reclaimed = any(x["c"] > asia["l"] for x in day[k:])
        if reclaimed and price > asia["l"]:
            est = "distribuição avançada" if price > asia["h"] else "distribuição em andamento" if price > mid_asia else "reversão iniciando"
            return {"dir": "alta", "estado": est, "sweep": "Mín. Ásia"}
        return {"dir": None, "estado": "manipulação em andamento (abaixo da Mín. Ásia)", "sweep": "Mín. Ásia"}
    reclaimed = any(x["c"] < asia["h"] for x in day[k:])
    if reclaimed and price < asia["h"]:
        est = "distribuição avançada" if price < asia["l"] else "distribuição em andamento" if price < mid_asia else "reversão iniciando"
        return {"dir": "baixa", "estado": est, "sweep": "Máx. Ásia"}
    return {"dir": None, "estado": "manipulação em andamento (acima da Máx. Ásia)", "sweep": "Máx. Ásia"}


# ---------------------------------------------------------------- fibonacci / ADR / volume / price action
def fib_leg(sw, price, atr_v):
    """Retração da última perna relevante (>= 2 ATR). OTE = 0,618–0,786."""
    for idx in range(len(sw) - 1, 0, -1):
        b = sw[idx]
        a = next((s for s in reversed(sw[:idx]) if s[2] != b[2]), None)
        if not a or abs(b[1] - a[1]) < 2 * atr_v:
            continue
        r = abs(b[1] - a[1])
        if b[2] == "H":  # perna de alta -> retração é região de compra
            lv = lambda x: b[1] - x * r
            retr, dr = (b[1] - price) / r, "alta"
        else:            # perna de baixa -> retração é região de venda
            lv = lambda x: b[1] + x * r
            retr, dr = (price - b[1]) / r, "baixa"
        if retr > 1.0 or retr < -0.05:
            return None  # perna invalidada ou preço ainda não retraiu
        lo, hi = sorted((lv(0.618), lv(0.786)))
        return {"dir": dr, "retr": retr, "ote_lo": lo, "ote_hi": hi, "l705": lv(0.705),
                "l5": lv(0.5), "l382": lv(0.382), "in_ote": 0.618 <= retr <= 0.786,
                "a": a[1], "b": b[1]}
    return None


def candle_signal(c):
    """Price action na última vela fechada: pin bar ou engolfo."""
    x, p = c[-1], c[-2]
    rng = x["h"] - x["l"]
    if rng <= 0:
        return None
    body = abs(x["c"] - x["o"])
    lw, uw = min(x["o"], x["c"]) - x["l"], x["h"] - max(x["o"], x["c"])
    if lw >= 2 * body and lw >= 0.5 * rng and x["c"] > x["l"] + rng / 2:
        return ("alta", "pin bar de rejeição (pavio inferior)")
    if uw >= 2 * body and uw >= 0.5 * rng and x["c"] < x["h"] - rng / 2:
        return ("baixa", "pin bar de rejeição (pavio superior)")
    if x["c"] > x["o"] and p["c"] < p["o"] and x["c"] >= p["o"] and x["o"] <= p["c"]:
        return ("alta", "engolfo de alta")
    if x["c"] < x["o"] and p["c"] > p["o"] and x["c"] <= p["o"] and x["o"] >= p["c"]:
        return ("baixa", "engolfo de baixa")
    return None


# ---------------------------------------------------------------- análise completa
def analyze(c_all, now=None, partner=None, name=""):
    now = now or time.time()
    c = [x for x in c_all if x["t"] + LTF <= now]
    if len(c) < 120:
        return None
    last, price = c_all[-1], c_all[-1]["c"]
    _DEC[0] = 4 if price < 10 else 2
    h1 = resample(c, lambda t: t // 3600)
    days = resample(c_all, lambda t: datetime.fromtimestamp(t, NY).date())
    a15, a1h = atr(c), atr(h1)
    if not a15 or not a1h:
        return None

    sw = swings(c, 3)
    ev = structure_events(c, sw, 3)
    sw1 = swings(h1, 3)
    ev1 = structure_events(h1, sw1, 3)
    bias = ev1[0]["dir"] if ev1 else None
    recent = {d: next((e for e in ev if e["dir"] == d and e["j"] >= len(c) - 16), None) for d in ("alta", "baixa")}

    tol = 0.1 * a15
    touch = lambda z: last["l"] <= z["hi"] + tol and last["h"] >= z["lo"] - tol
    fvgs = find_fvgs(c, a15)
    obs = collect_obs(c, ev)
    zones = {
        "fvg": [z for z in fvgs if touch(z)],
        "ob": [o for o in obs if o["fail"] is None and touch(o)],
        "breaker": [{"dir": "baixa" if o["dir"] == "alta" else "alta", "lo": o["lo"], "hi": o["hi"], "idx": o["idx"]}
                    for o in obs if o["fail"] is not None and touch(o)],
    }

    asia = asia_range(c)
    levels = liquidity(c, sw, days, asia, a15)
    sweeps = find_sweeps(c, levels)
    for sw_ in sweeps:  # varredura "vale" só enquanto o preço segue do lado certo do nível
        sw_["valid"] = price > sw_["level"] if sw_["dir"] == "alta" else price < sw_["level"]
    judas = judas_po3(c, asia)
    fib = fib_leg(sw1, price, a1h)

    done = days[:-1][-14:]
    adr = sum(d["h"] - d["l"] for d in done) / len(done) if len(done) >= 5 else None
    adr_pct = (days[-1]["h"] - days[-1]["l"]) / adr * 100 if adr else None
    vols = [x["v"] for x in c[-21:-1]]
    rvol = c[-1]["v"] / (sum(vols) / len(vols)) if vols and sum(vols) > 0 else None
    rng5 = days[-5:]
    eq = (max(d["h"] for d in rng5) + min(d["l"] for d in rng5)) / 2
    pd_zone = "premium" if price > eq else "desconto"
    kz = killzone(last["t"])
    sb = silver_bullet(last["t"])
    smt = smt_divergence(c_all, partner[1], name, partner[0], now) if partner and partner[1] else None
    cs = candle_signal(c)

    ctx = dict(bias=bias, sweeps=sweeps, recent=recent, zones=zones, fib=fib, pd=pd_zone, kz=kz,
               adr=adr, adr_pct=adr_pct, rvol=rvol, judas=judas, cs=cs, sb=sb, smt=smt,
               partner=partner[0] if partner else None)
    checks = {d: build_checks(d, ctx) for d in ("alta", "baixa")}
    scores = {d: sum(t[0] for t in checks[d] if t[1]) for d in checks}

    def gate(d):
        has_trigger = bool(any(s["dir"] == d and s["valid"] for s in sweeps) or recent[d])
        has_zone = bool(any(z["dir"] == d for k in zones for z in zones[k]) or
                        (fib and fib["dir"] == d and fib["in_ote"]))
        return has_trigger and has_zone

    gates = {d: gate(d) for d in checks}
    cands = [d for d in checks if gates[d]] or list(checks)
    best = max(cands, key=lambda d: scores[d])

    def far(vals, d):
        out = []
        n = max(1, min(9, N_TPS))
        for v in sorted(vals, reverse=(d == "baixa")):
            if abs(v - price) < a1h:  # colado no preço não serve de alvo
                continue
            if out and abs(v - out[-1]) < 0.5 * a1h:
                continue
            out.append(v)
        return out[:n]

    def refs(d):
        if d == "alta":
            tg = far([p for n, p, k in levels if k == "H" and p > price] +
                     [p for i, p, k in sw1 if k == "H" and p > price], d)
            ex = [s["ext"] for s in sweeps if s["dir"] == "alta"] + \
                 [z["lo"] for k in zones for z in zones[k] if z["dir"] == "alta"]
            return (min(ex) if ex else None), tg
        tg = far([p for n, p, k in levels if k == "L" and p < price] +
                 [p for i, p, k in sw1 if k == "L" and p < price], d)
        ex = [s["ext"] for s in sweeps if s["dir"] == "baixa"] + \
             [z["hi"] for k in zones for z in zones[k] if z["dir"] == "baixa"]
        return (max(ex) if ex else None), tg

    def make_plan(d):
        inv, tg = refs(d)
        zs = [z for k in zones for z in zones[k] if z["dir"] == d]
        if fib and fib["dir"] == d and fib["in_ote"]:
            zs.append({"lo": fib["ote_lo"], "hi": fib["ote_hi"]})
        if d == "alta":
            zlo = min([z["lo"] for z in zs], default=price - 0.5 * a15)
            e_hi, e_lo = price, min(price, max(zlo, price - a15))
            if inv is not None and inv < e_lo:
                sl, src = inv - 0.25 * a15, "abaixo da varredura/zona + 0,25 ATR"
            else:
                sl, src = e_lo - 1.5 * a15, "por ATR (sem varredura/zona de referência)"
        else:
            zhi = max([z["hi"] for z in zs], default=price + 0.5 * a15)
            e_lo, e_hi = price, max(price, min(zhi, price + a15))
            if inv is not None and inv > e_hi:
                sl, src = inv + 0.25 * a15, "acima da varredura/zona + 0,25 ATR"
            else:
                sl, src = e_hi + 1.5 * a15, "por ATR (sem varredura/zona de referência)"
        mid = (e_lo + e_hi) / 2
        risk = abs(mid - sl)
        tps = [(t, "liquidez") for t in tg]
        sign, k = (1 if d == "alta" else -1), 1
        n = max(1, min(9, N_TPS))
        while len(tps) < n and k <= 12:
            t = mid + sign * k * risk
            if not tps or (t - tps[-1][0]) * sign > 0.5 * a1h:
                tps.append((t, f"{k}R"))
            k += 1
        return {"entry_lo": e_lo, "entry_hi": e_hi, "sl": sl, "sl_src": src, "mid": mid, "risk": risk,
                "tps": tps[:n]}

    return {"smt": smt, "candles": c_all[-96:], "cstart": max(0, len(c_all) - 96), "zones": zones, "sweeps": sweeps,
            "ote": fib, "rvol": rvol, "atr15": a15, "nc": len(c), "recent": recent, "adr": adr, "adr_pct": adr_pct, "h1": h1[-60:], "pd": pd_zone, "plans": {d: make_plan(d) for d in ("alta", "baixa")}, "price": price, "bias": bias, "kz": kz, "asia": asia, "checks": checks, "scores": scores,
            "gates": gates, "best": {"dir": best, "score": scores[best], "gate": gates[best]},
            "refs": {d: refs(d) for d in checks}, "stale": now - last["t"] > 2 * 3600,
            "levels": levels}


def build_checks(d, x):
    """Cada item: (peso, ok, texto completo, categoria, texto curto)."""
    out = []
    b = x["bias"]
    out.append((2, b == d, f"Viés HTF (1h) de {d}" if b == d else f"Viés HTF (1h): {b or 'indefinido'}",
                "contexto", f"viés 1h {d}"))

    sw_all = [s for s in x["sweeps"] if s["dir"] == d]
    sw = [s for s in sw_all if s["valid"]]
    if sw:
        txt = f"Varredura de liquidez: {sw[0]['nome']} {fmtp(sw[0]['level'])} (fechou de volta)"
    elif sw_all:
        lado = "abaixo" if d == "alta" else "acima"
        txt = f"Varredura de {sw_all[0]['nome']} perdida: preço voltou {lado} de {fmtp(sw_all[0]['level'])}"
    else:
        txt = "Sem varredura de liquidez recente (8 velas de 15m)"
    out.append((2, bool(sw), txt, "gatilho", ""))

    e = x["recent"].get(d)
    if e:
        nome = {"MSS": "MSS", "BOS": "BOS"}.get(e["tipo"], "Quebra de estrutura")
        out.append((2 if e["tipo"] == "MSS" else 1, True,
                    f"{nome} de {d} no 15m (rompeu {fmtp(e['level'])})", "gatilho", ""))
    else:
        out.append((2, False, "Sem MSS/BOS recente no 15m", "gatilho", ""))

    cs = x["cs"]
    out.append((1, bool(cs and cs[0] == d), f"Price action: {cs[1]}" if cs and cs[0] == d
                else "Price action: sem rejeição/engolfo", "gatilho", ""))
    sm = x["smt"]
    if sm and sm["dir"] == d:
        smt_item = (SMT_W, True, f"SMT: {sm['txt']}", "gatilho", "")
    else:
        smt_item = (SMT_W, False, f"SMT: sem divergência com {x['partner']}" if x["partner"] else "SMT: sem ativo correlato na lista",
                    "gatilho", "")

    parts = []
    for z in x["zones"]["fvg"]:
        if z["dir"] == d:
            parts.append(f"FVG {fmtp(z['lo'])}–{fmtp(z['hi'])}")
    for z in x["zones"]["ob"]:
        if z["dir"] == d:
            parts.append(f"Order Block {fmtp(z['lo'])}–{fmtp(z['hi'])}")
    for z in x["zones"]["breaker"]:
        if z["dir"] == d:
            parts.append(f"Breaker Block {fmtp(z['lo'])}–{fmtp(z['hi'])}")
    out.append((2, bool(parts), f"Preço em zona de {d}: " + "; ".join(parts) if parts
                else "Preço fora de FVG/Order Block/Breaker", "zona", ""))

    f = x["fib"]
    if f and f["dir"] == d and f["in_ote"]:
        out.append((1, True, f"Fibonacci 1h: na OTE {fmtp(f['ote_lo'])}–{fmtp(f['ote_hi'])} (0,705 = {fmtp(f['l705'])})",
                    "zona", ""))
    elif f and f["dir"] == d:
        out.append((1, False, f"Fibonacci 1h: retraiu {f['retr'] * 100:.0f}% (OTE em {fmtp(f['ote_lo'])}–{fmtp(f['ote_hi'])})",
                    "zona", ""))
    else:
        out.append((1, False, "Fibonacci 1h: sem perna de " + d + " em retração", "zona", ""))

    ok = (d == "alta" and x["pd"] == "desconto") or (d == "baixa" and x["pd"] == "premium")
    out.append((1, ok, f"Preço em {x['pd']} do range de 5 dias", "contexto", f"em {x['pd']}"))

    j = x["judas"]
    out.append((1, bool(j and j["dir"] == d),
                f"Judas/PO3 de {d} (varreu {j['sweep']}): {j['estado']}" if j and j["dir"] == d
                else f"Judas/PO3: {j['estado']}" if j else "Judas/PO3: sem range da Ásia (ativo sem sessão 24h)",
                "contexto", f"Judas Swing de {d} ({j['estado']})" if j and j["dir"] == d else ""))

    kzt = f"Killzone ativa: {x['kz']}" + (f" · {x['sb']}" if x["sb"] else "") if x["kz"] else "Fora de killzone"
    out.append((1, x["kz"] is not None, kzt, "contexto", f"killzone {x['kz']}" + (f" ({x['sb']})" if x["sb"] else "")))

    p = x["adr_pct"]
    if p is None:
        out.append((1, False, "ADR indisponível", "contexto", ""))
    else:
        out.append((1, p < 100, f"ADR: {p:.0f}% consumido (ADR {fmtp(x['adr'])})" + ("" if p < 100 else " — esgotado"),
                    "contexto", f"ADR {p:.0f}%"))

    rv = x["rvol"]
    out.append((1, bool(rv and rv >= 1.3), f"Volume relativo {rv:.1f}x".replace(".", ",") if rv else "Volume indisponível",
                "contexto", f"volume {rv:.1f}x".replace(".", ",") if rv else ""))
    out.append(smt_item)
    return out


LABELS = ["viés 1h", "varredura de liquidez", "MSS/BOS", "price action", "zona (FVG/OB/Breaker)",
          "Fibonacci na OTE", "premium/desconto", "Judas/PO3", "killzone", "ADR", "volume", "SMT"]


# ---------------------------------------------------------------- texto
def pct_from(price, v):
    return f"{(v - price) / price * 100:+.1f}".replace(".", ",") + "%"


def format_analysis(sym, a, mode="alerta", d=None):
    d = d or a["best"]["dir"]
    op = "COMPRA" if d == "alta" else "VENDA"
    sc, price = a["scores"][d], a["price"]
    titulo = "🎯" if mode == "alerta" else "🔎"
    lines = [f"{titulo} <b>{sym}</b> — {op} · {sc}/{MAXSCORE}"]
    l1 = f"Preço {fmtp(price)}"
    asia = a["asia"]
    if asia and asia.get("mid_open"):
        pos = "acima" if price > asia["mid_open"] else "abaixo"
        l1 += f" · abertura NY {fmtp(asia['mid_open'])} (preço {pos})"
    lines += [l1, ""]

    for cat, nome in (("gatilho", "Gatilho"), ("zona", "Zona"), ("contexto", "Contexto")):
        items = [t for t in a["checks"][d] if t[3] == cat]
        if mode == "alerta":
            okk = [t for t in items if t[1]]
            if not okk:
                continue
            lines.append(f"<b>{nome}</b>")
            if cat == "contexto":
                lines.append(" · ".join(t[4] for t in okk if t[4]))
            else:
                lines += [f"✅ {t[2]}" for t in okk]
        else:
            lines.append(f"<b>{nome}</b>")
            lines += [f"{'✅' if t[1] else '▫️'} {t[2]}" for t in items]
        lines.append("")

    if mode == "alerta":
        faltou = [LABELS[i] for i, t in enumerate(a["checks"][d]) if not t[1]]
        if faltou:
            lines.append("Faltou: " + ", ".join(faltou))
            lines.append("")

    p = a["plans"][d]
    lines.append(f"<b>Plano de referência</b> ({op.lower()})")
    if abs(p["entry_hi"] - p["entry_lo"]) > 1e-12:
        lines.append(f"Entrada: {fmtp(p['entry_lo'])} – {fmtp(p['entry_hi'])}")
    else:
        lines.append(f"Entrada: {fmtp(p['entry_hi'])}")
    lines.append(f"SL: {fmtp(p['sl'])} ({pct_from(price, p['sl'])}) — {p['sl_src']}")
    for i, (t, src) in enumerate(p["tps"], 1):
        r = abs(t - p["mid"]) / p["risk"] if p["risk"] else 0
        rtxt = ">10R" if r > 10 else f"{r:.1f}R".replace(".", ",")
        lines.append(f"TP{i}: {fmtp(t)} ({pct_from(price, t)} · {rtxt}) {src}")
    if p["tps"] and p["risk"] and abs(p["tps"][0][0] - p["mid"]) < p["risk"]:
        lines.append("⚠️ TP1 abaixo de 1R: o risco é maior que o retorno do 1º alvo.")

    if mode != "alerta":
        o = "baixa" if d == "alta" else "alta"
        lines.append(f"\nLado oposto ({'VENDA' if o == 'baixa' else 'COMPRA'}): {a['scores'][o]}/{MAXSCORE}")
        if a["stale"]:
            lines.append("⚠️ Mercado fechado ou dados atrasados: leitura do último pregão.")
    lines.append("\n<i>Leitura mecânica de preço, não é recomendação. Confirme com a sua análise.</i>")
    return "\n".join(lines)
