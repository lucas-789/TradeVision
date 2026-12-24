"""Diário dos avisos: registra cada gatilho e acompanha o que aconteceu depois.

Regras (simplificadas e conservadoras):
- Entrada considerada no MEIO da faixa de entrada; só conta como executada quando o preço toca esse nível.
- Se SL e alvo caem na mesma vela, vale o SL.
- O acompanhamento usa só velas de 15 min já fechadas e expira em 24h.
- Não inclui spread, comissão nem derrapagem.
"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from signals import fmtp

BRT = ZoneInfo("America/Sao_Paulo")
EXPIRE_S = 24 * 3600
MAX_ENTRIES = 500
LTF = 900


def new_entry(sym, a, d, ts=None):
    ts = int(ts or time.time())
    p = a["plans"][d]
    sw = next((s for s in a["sweeps"] if s["dir"] == d and s["valid"]), None)
    return {"id": ts, "sym": sym, "dir": d, "ts": ts, "score": a["scores"][d], "kz": a["kz"], "bias": a["bias"],
            "lo": p["entry_lo"], "hi": p["entry_hi"], "mid": p["mid"], "sl": p["sl"], "risk": p["risk"],
            "tps": [t for t, _ in p["tps"]], "sweep": sw["level"] if sw else None,
            "filled": False, "tp": 0, "closed": None, "warned": [], "last_ts": ts - ts % LTF}


def plan_r1(a, d):
    """Retorno do TP1 em múltiplos do risco (R), medido a partir do meio da faixa de entrada."""
    p = a["plans"][d]
    return abs(p["tps"][0][0] - p["mid"]) / p["risk"] if p["tps"] and p["risk"] else 0.0


def evaluate(e, candles, now=None):
    """Avança o estado de e com as velas fechadas depois do aviso. Devolve a lista de eventos novos."""
    now = now or time.time()
    ev, buy = [], e["dir"] == "alta"
    for x in candles:
        if e["closed"] or x["t"] <= e["last_ts"] or x["t"] + LTF > now:
            continue
        e["last_ts"] = x["t"]
        if not e["filled"]:
            if (buy and x["l"] <= e["mid"]) or (not buy and x["h"] >= e["mid"]):
                e["filled"] = True
                ev.append({"k": "fill", "price": e["mid"]})
            elif e["tps"] and ((buy and x["h"] >= e["tps"][0]) or (not buy and x["l"] <= e["tps"][0])):
                e["closed"] = "nao_exec"
                ev.append({"k": "nao_exec", "why": "o preço andou até o TP1 sem tocar a entrada"})
                continue
        if e["filled"]:
            if (buy and x["l"] <= e["sl"]) or (not buy and x["h"] >= e["sl"]):
                e["closed"] = "sl"
                ev.append({"k": "sl", "price": e["sl"]})
                continue
            for i in range(e["tp"], len(e["tps"])):
                t = e["tps"][i]
                if (buy and x["h"] >= t) or (not buy and x["l"] <= t):
                    e["tp"] = i + 1
                    ev.append({"k": "tp", "n": i + 1, "price": t})
                else:
                    break
            if e["tps"] and e["tp"] >= len(e["tps"]):
                e["closed"] = "tp_final"
                continue
        lvl = e.get("sweep")
        if lvl is not None and "sweep" not in e["warned"] and ((buy and x["c"] < lvl) or (not buy and x["c"] > lvl)):
            e["warned"].append("sweep")
            ev.append({"k": "sweep", "level": lvl})
        if x["t"] - e["ts"] >= EXPIRE_S:
            e["closed"] = "expirou" if e["filled"] else "nao_exec"
            ev.append({"k": "expira"} if e["filled"] else {"k": "nao_exec", "why": "expirou em 24h sem tocar a entrada"})
    return ev


def event_text(e, ev):
    op = "COMPRA" if e["dir"] == "alta" else "VENDA"
    h = f"<b>{e['sym']}</b> {op}"
    k = ev["k"]
    if k == "fill":
        return f"🟡 {h}: preço tocou o meio da faixa de entrada ({fmtp(ev['price'])})."
    if k == "tp":
        r = abs(ev["price"] - e["mid"]) / e["risk"] if e["risk"] else 0
        return f"🎯 {h}: <b>TP{ev['n']}</b> atingido ({fmtp(ev['price'])}, " + f"{r:.1f}".replace(".", ",") + "R)."
    if k == "sl":
        return f"🛑 {h}: <b>SL tocado</b> ({fmtp(ev['price'])})" + (f", depois de {e['tp']} TP(s)." if e["tp"] else ".")
    if k == "sweep":
        lado = "abaixo" if e["dir"] == "alta" else "acima"
        return f"⚠️ {h}: varredura perdida, o preço fechou {lado} de {fmtp(ev['level'])}."
    if k == "expira":
        return f"⌛ {h}: setup expirou (24h). TPs atingidos: {e['tp']}."
    if k == "nao_exec":
        return f"⏹ {h}: não executado ({ev.get('why', '')})."
    return ""


def result_r(e):
    """Resultado saindo no TP1 ou no SL (None = ainda em aberto ou não executado)."""
    if not e["filled"]:
        return None
    if e["tp"] >= 1:
        return abs(e["tps"][0] - e["mid"]) / e["risk"] if e["risk"] else 0.0
    if e["closed"] == "sl":
        return -1.0
    return 0.0 if e["closed"] == "expirou" else None


def status_text(e):
    if not e["closed"]:
        return "aguardando entrada" if not e["filled"] else f"em andamento (TP{e['tp']})" if e["tp"] else "em andamento"
    if e["closed"] == "nao_exec":
        return "não executado"
    if e["closed"] == "sl":
        return f"SL (após TP{e['tp']})" if e["tp"] else "SL"
    if e["closed"] == "tp_final":
        return f"TP{e['tp']} (todos)"
    return f"expirou (TP{e['tp']})" if e["tp"] else "expirou sem alvo"


def _pc(a, b):
    return f"{a / b * 100:.0f}%" if b else "—"


def _group(entries, keyf, minimo=1):
    g = {}
    for e in entries:
        g.setdefault(keyf(e), []).append(e)
    out = []
    for k, es in sorted(g.items(), key=lambda kv: str(kv[0])):
        f = [e for e in es if e["filled"] and e["closed"]]
        if len(f) < minimo:
            continue
        rs = [result_r(e) for e in f if result_r(e) is not None]
        r = f"{sum(rs) / len(rs):+.2f}R".replace(".", ",") if rs else "—"
        out.append(f"• {k}: {len(f)} executados · TP1 {_pc(sum(1 for e in f if e['tp'] >= 1), len(f))}"
                   f" · SL {_pc(sum(1 for e in f if e['closed'] == 'sl' and e['tp'] == 0), len(f))} · médio {r}")
    return out


def stats_text(entries, titulo="Estatísticas dos avisos"):
    closed = [e for e in entries if e["closed"]]
    if not closed:
        return f"📒 <b>{titulo}</b>\nAinda não há avisos encerrados para medir."
    filled = [e for e in closed if e["filled"]]
    nf = len(filled)
    lines = [f"📒 <b>{titulo}</b>",
             f"Avisos encerrados: {len(closed)} (de {len(entries)}) · executados: {nf} · não executados: "
             f"{sum(1 for e in closed if not e['filled'])}"]
    if nf:
        n_tp = max(len(e["tps"]) for e in filled)
        lines += ["", f"<b>Entre os executados (n={nf})</b>",
                  f"• TP1 atingido: {_pc(sum(1 for e in filled if e['tp'] >= 1), nf)}"
                  + "".join(f" · TP{k}: {_pc(sum(1 for e in filled if e['tp'] >= k), nf)}" for k in range(2, min(n_tp, 3) + 1)),
                  f"• SL antes de qualquer TP: {_pc(sum(1 for e in filled if e['closed'] == 'sl' and e['tp'] == 0), nf)}",
                  f"• Expirou sem alvo: {_pc(sum(1 for e in filled if e['closed'] == 'expirou' and e['tp'] == 0), nf)}"]
        rs = [result_r(e) for e in filled if result_r(e) is not None]
        if rs:
            lines.append("• Resultado médio saindo no TP1 ou no SL: " + f"{sum(rs) / len(rs):+.2f}R".replace(".", ","))
        lines.append("")
        for titulo2, f in (("Por score", lambda e: f"score {min(e['score'], 11)}{'+' if e['score'] >= 11 else ''}"),
                           ("Por lado", lambda e: "compra" if e["dir"] == "alta" else "venda"),
                           ("Por killzone", lambda e: e["kz"] or "fora de killzone")):
            g = _group(filled, f)
            if g:
                lines += [f"<b>{titulo2}</b>"] + g + [""]
        g = _group(filled, lambda e: e["sym"], minimo=3)
        if g:
            lines += ["<b>Por ativo (3+ executados)</b>"] + g + [""]
    aviso = "⚠️ Amostra pequena (menos de 30 executados): é indício, não conclusão. " if nf < 30 else ""
    lines.append(aviso + "Entrada no meio da faixa; sem spread, comissão ou derrapagem. Se SL e alvo caem na mesma vela, vale o SL.")
    return "\n".join(lines)


def diary_text(entries, n=10):
    if not entries:
        return "📒 O diário está vazio. Os avisos automáticos passam a ser registrados aqui."
    lines = ["📒 <b>Últimos avisos</b>", ""]
    for e in entries[-n:][::-1]:
        when = datetime.fromtimestamp(e["ts"], BRT).strftime("%d/%m %H:%M")
        op = "compra" if e["dir"] == "alta" else "venda"
        lines.append(f"{when} · <b>{e['sym']}</b> {op} {e['score']}/15 → {status_text(e)}")
    lines.append("\nEstatísticas: /estatisticas")
    return "\n".join(lines)
