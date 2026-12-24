"""Backtest: repete a análise vela a vela nos últimos ~60 dias (limite do Yahoo para 15m)
e mede o que teria acontecido com cada aviso, usando as MESMAS regras do diário."""
import time

import journal
import signals

WINDOW = 1500          # velas de 15m usadas em cada análise
WARMUP = 300           # velas iniciais só para aquecer os indicadores
COOLDOWN_S = 4 * 3600  # mesmo intervalo entre avisos do mesmo ativo e lado


def run(sym, candles, min_score, filters=None, budget_s=240, step=2, rmin=0.0):
    """Devolve (entries, info). step=2 analisa a cada 30 min (mais rápido)."""
    filters = filters or {}
    t0 = time.time()
    entries, last, truncated = [], {}, False
    pend = []  # entradas ainda em aberto, avaliadas à medida que as velas passam
    i = WARMUP
    while i < len(candles) - 1:
        if time.time() - t0 > budget_s:
            truncated = True
            break
        now = candles[i]["t"] + 900
        for e in pend:
            journal.evaluate(e, candles[max(0, i - step - 1): i + 1], now=now)
        pend = [e for e in pend if not e["closed"]]
        w = candles[max(0, i - WINDOW + 1): i + 1]
        a = signals.analyze(w, now=now)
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
            if ok and not any(e["dir"] == d and not e["closed"] for e in pend) \
                    and now - last.get(d, 0) >= COOLDOWN_S:
                e = journal.new_entry(sym, a, d, ts=now)
                entries.append(e)
                pend.append(e)
                last[d] = now
        i += step
    # acompanha os que sobraram até o fim dos dados
    for e in pend:
        journal.evaluate(e, candles, now=candles[-1]["t"] + 900)
    info = {"candles": len(candles), "analisados": (i - WARMUP) // step, "truncated": truncated,
            "segundos": time.time() - t0, "dias": (candles[-1]["t"] - candles[WARMUP]["t"]) / 86400 if len(candles) > WARMUP else 0}
    return entries, info


def report(sym, entries, info, min_score, filters, rmin=0.0):
    ativos = ", ".join(k for k, v in (filters or {}).items() if v) or "nenhum"
    cab = (f"🧪 <b>Backtest {sym}</b> · ~{info['dias']:.0f} dias simulados · score ≥ {min_score} · R mín. {rmin:g} · filtros: {ativos}\n"
           f"Avisos gerados: {len(entries)}"
           + (" · ⚠️ tempo esgotado, resultado parcial" if info["truncated"] else ""))
    if not entries:
        return cab + "\nNenhum aviso nesse período com essas regras."
    em_aberto = sum(1 for e in entries if not e["closed"])
    corpo = journal.stats_text(entries, "Resultado simulado")
    return cab + (f" · em aberto no fim: {em_aberto}" if em_aberto else "") + "\n\n" + corpo.split("\n", 1)[1]
