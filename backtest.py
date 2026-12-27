"""Backtest: repete a análise vela a vela nos últimos ~60 dias (limite do Yahoo para 15m) e segue cada aviso
com a MESMA regra do acompanhamento (zona + confirmação, depois TP/SL), como no diário."""
import bisect
import time

import journal
import signals

WINDOW = 1500          # velas de 15m usadas em cada análise
WARMUP = 300           # velas iniciais só para aquecer os indicadores
COOLDOWN_S = 4 * 3600  # mesmo intervalo entre avisos do mesmo ativo e lado


def run(sym, candles, min_score, filters=None, budget_s=240, step=2, rmin=0.0, be=False, partner=None, pname=""):
    """Devolve (entries, info). step=2 procura avisos a cada 30 min (os avisos abertos são seguidos vela a vela)."""
    filters = filters or {}
    t0 = time.time()
    entries, last, pend, truncated = [], {}, [], False
    ptimes = [x["t"] for x in partner] if partner else []

    def pwin(a, b):
        return partner[bisect.bisect_left(ptimes, a): bisect.bisect_right(ptimes, b)] if partner else None

    def advance(jfrom, jto):
        for j in range(jfrom, jto + 1):
            nowj = candles[j]["t"] + 900
            for e in pend:
                if e["closed"]:
                    continue
                aj = None
                if e["stage"] == "aguardando":
                    x = candles[j]
                    if x["l"] <= e["hi"] * 1.001 and x["h"] >= e["lo"] * 0.999:
                        aj = signals.analyze(candles[max(0, j - WINDOW + 1): j + 1], now=nowj)
                journal.evaluate(e, candles[max(0, j - 300): j + 1], aj, now=nowj, rmin=rmin, be=be)

    i, prev = WARMUP, WARMUP - 1
    while i < len(candles) - 1:
        if time.time() - t0 > budget_s:
            truncated = True
            break
        advance(prev + 1, i)
        pend[:] = [e for e in pend if not e["closed"]]
        prev = i
        now = candles[i]["t"] + 900
        w = candles[max(0, i - WINDOW + 1): i + 1]
        a = signals.analyze(w, now=now, partner=(pname, pwin(w[0]["t"], now)) if partner else None, name=sym)
        if a:
            b = a["best"]
            d = b["dir"]
            ok = b["gate"] and b["score"] >= min_score
            if ok and filters.get("vies") and a["bias"] != d:
                ok = False
            if ok and filters.get("killzone") and not a["kz"]:
                ok = False
            if ok and rmin and journal.plan_r1(a, d) < rmin:
                ok = False
            if ok and not pend and now - last.get(d, 0) >= COOLDOWN_S:
                e = journal.new_entry(sym, a, d, ts=now)
                entries.append(e)
                pend.append(e)
                last[d] = now
        i += step
    advance(prev + 1, len(candles) - 1)
    for e in entries:
        e["filled"] = e.get("entry_ts") is not None
        if e["closed"] in journal.NAO_EXEC:
            e["closed"] = "nao_exec"
    info = {"candles": len(candles), "truncated": truncated, "segundos": time.time() - t0,
            "dias": (candles[-1]["t"] - candles[WARMUP]["t"]) / 86400 if len(candles) > WARMUP else 0}
    return entries, info


def report(sym, entries, info, min_score, filters, rmin=0.0, custo=0.0):
    ativos = ", ".join(k for k, v in (filters or {}).items() if v) or "nenhum"
    cab = (f"🧪 <b>Backtest {sym}</b> · ~{info['dias']:.0f} dias simulados · score ≥ {min_score} · R mín. {rmin:g} · filtros: {ativos}\n"
           f"Avisos gerados: {len(entries)}"
           + (" · ⚠️ tempo esgotado, resultado parcial" if info["truncated"] else ""))
    if not entries:
        return cab + "\nNenhum aviso nesse período com essas regras."
    em_aberto = sum(1 for e in entries if not e["closed"])
    corpo = journal.stats_text(entries, "Resultado simulado", custo)
    return cab + (f" · em aberto no fim: {em_aberto}" if em_aberto else "") + "\n\n" + corpo.split("\n", 1)[1]
