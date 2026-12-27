"""Diário dos avisos: cada aviso vira um trade simulado com a MESMA regra do acompanhamento (trade.py):
espera o preço tocar a zona com confirmação numa vela fechada e depois segue TP1/TP2/TP3 ou SL.

- Se SL e alvo caem na mesma vela, vale o SL. O acompanhamento expira em 24h.
- Não inclui spread, comissão nem derrapagem, a não ser que você informe um custo (/custo).
"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import signals
import trade as T
from signals import fmtp

BRT = ZoneInfo("America/Sao_Paulo")
MAX_ENTRIES = 500
LTF = 900
NAO_EXEC = ("invalidado", "perdido", "expirou_sem_entrada")


def new_entry(sym, a, d, ts=None):
    ts = int(ts or time.time())
    e = T.new_trade(sym, a, d, ts)
    e.update({"id": ts, "kz": a["kz"], "bias": a["bias"], "filled": False})
    return e


def migrate(entries):
    """Entradas do formato antigo (entrada no meio da faixa) viram registros encerrados."""
    for e in entries:
        if "stage" in e:
            continue
        e["entry_price"] = e.get("mid")
        e["entry_ts"] = e["ts"] if e.get("filled") else None
        if not e.get("closed"):
            e["closed"] = "expirou" if e.get("filled") else "nao_exec"
        e["stage"] = "fim"
        e.setdefault("score", 0)
    return entries


def plan_r1(a, d):
    """Retorno do TP1 em múltiplos do risco (R), medido a partir do meio da faixa de entrada."""
    p = a["plans"][d]
    return abs(p["tps"][0][0] - p["mid"]) / p["risk"] if p["tps"] and p["risk"] else 0.0


def evaluate(e, candles, a=None, now=None, rmin=0.0, be=False):
    """Avança o aviso com as velas fechadas. Devolve os eventos novos (formato do diário)."""
    now = now or time.time()
    out = []
    if not e["closed"]:
        for ev in T.step(e, candles, a, now, rmin=rmin, be=be):
            k = ev["k"]
            if k == "entry":
                out.append({"k": "fill", "price": ev["price"], "why": ev["why"], "t": ev["t"]})
            elif k in ("tp", "sl", "expira"):
                out.append(ev)
            elif k in ("invalid", "perdido", "expira_sem"):
                why = {"invalid": "o preço tocou o SL antes da confirmação", "perdido": "o preço andou até o TP1 sem confirmação",
                       "expira_sem": "24h sem confirmação"}[k]
                out.append({"k": "nao_exec", "why": why, "t": ev.get("t")})
        if e["closed"] in NAO_EXEC:
            e["closed"] = "nao_exec"
    e["filled"] = e.get("entry_ts") is not None
    lvl = e.get("sweep")
    if lvl is not None and "sweep" not in e["warned"] and not e["closed"]:
        buy = e["dir"] == "alta"
        for x in candles:
            if x["t"] <= e.get("sw_ts", e["ts"] - e["ts"] % LTF) or x["t"] + LTF > now:
                continue
            e["sw_ts"] = x["t"]
            if (buy and x["c"] < lvl) or (not buy and x["c"] > lvl):
                e["warned"].append("sweep")
                out.append({"k": "sweep", "level": lvl, "t": x["t"] + LTF})
                break
    return out


def _hm(ts):
    return datetime.fromtimestamp(ts, BRT).strftime("%H:%M") if ts else ""


def essential(e, ev):
    """Eventos que merecem mensagem no modo 'essencial'."""
    k = ev["k"]
    return k in ("sl", "expira") or (k == "tp" and (ev["n"] == 1 or e["closed"] == "tp_final"))


def line(e, ev):
    """Uma linha curta por evento (vai para o resumo único)."""
    signals._DEC[0] = 4 if e["sl"] < 10 else 2
    op = "compra" if e["dir"] == "alta" else "venda"
    h = f"<b>{e['sym']}</b> {op}"
    k, hm = ev["k"], _hm(ev.get("t"))
    if k == "fill":
        return f"🟡 {h}: entrada confirmada ({ev['why']}) às {hm}"
    if k == "tp":
        return f"🎯 {h}: TP{ev['n']} {fmtp(ev['price'])} ({T._rtxt(T._r(e, ev['price']))}) às {hm}"
    if k == "sl":
        return f"🛑 {h}: SL {fmtp(ev['price'])}" + (f" depois de {e['tp']} TP" if e["tp"] else "") + f" às {hm}"
    if k == "sweep":
        lado = "abaixo" if e["dir"] == "alta" else "acima"
        return f"⚠️ {h}: varredura perdida (fechou {lado} de {fmtp(ev['level'])})"
    if k == "expira":
        return f"⌛ {h}: expirou (TPs atingidos: {e['tp']})"
    if k == "nao_exec":
        return f"⏹ {h}: não executado ({ev.get('why', '')})"
    return ""


def result_r(e, custo_pct=0.0):
    """Resultado saindo no TP1 ou no SL, em R (None = aberto ou não executado)."""
    if not e.get("entry_ts") or not e.get("entry_price"):
        return None
    risk = abs(e["entry_price"] - e["sl"])
    if not risk:
        return None
    if e["tp"] >= 1:
        r = abs(e["tps"][0] - e["entry_price"]) / risk
    elif e["closed"] == "sl":
        r = -1.0
    elif e["closed"] == "expirou":
        r = 0.0
    else:
        return None
    return r - (custo_pct / 100 * e["entry_price"] / risk if custo_pct else 0.0)


def status_text(e):
    if not e["closed"]:
        if not e.get("entry_ts"):
            return "aguardando confirmação"
        return f"em andamento (TP{e['tp']})" if e["tp"] else "em andamento"
    if e["closed"] == "nao_exec":
        return "não executado"
    if e["closed"] == "sl":
        return f"SL (após TP{e['tp']})" if e["tp"] else "SL"
    if e["closed"] == "tp_final":
        return f"TP{e['tp']} (todos)"
    return f"expirou (TP{e['tp']})" if e["tp"] else "expirou sem alvo"


def _pc(a, b):
    return f"{a / b * 100:.0f}%" if b else "—"


def _fmt_r(rs):
    return f"{sum(rs) / len(rs):+.2f}R".replace(".", ",") if rs else "—"


def _group(entries, keyf, custo, minimo=1):
    g = {}
    for e in entries:
        g.setdefault(keyf(e), []).append(e)
    out = []
    for k, es in sorted(g.items(), key=lambda kv: str(kv[0])):
        f = [e for e in es if e["entry_ts"] and e["closed"]]
        if len(f) < minimo:
            continue
        rs = [r for r in (result_r(e, custo) for e in f) if r is not None]
        out.append(f"• {k}: {len(f)} executados · TP1 {_pc(sum(1 for e in f if e['tp'] >= 1), len(f))}"
                   f" · SL {_pc(sum(1 for e in f if e['closed'] == 'sl' and e['tp'] == 0), len(f))} · médio {_fmt_r(rs)}")
    return out


def summary(entries, custo=0.0):
    """Números-chave (usados também pelo modo seletivo)."""
    f = [e for e in entries if e.get("entry_ts") and e["closed"]]
    rs = [r for r in (result_r(e, custo) for e in f) if r is not None]
    tp1 = sum(1 for e in f if e["tp"] >= 1)
    r1s = [abs(e["tps"][0] - e["entry_price"]) / abs(e["entry_price"] - e["sl"]) for e in f if abs(e["entry_price"] - e["sl"])]
    avg_r1 = sum(r1s) / len(r1s) if r1s else 0.0
    return {"n": len(f), "tp1": tp1 / len(f) if f else 0.0, "exp": sum(rs) / len(rs) if rs else 0.0,
            "be": 1 / (1 + avg_r1) if avg_r1 else 1.0, "avg_r1": avg_r1}


def stats_text(entries, titulo="Estatísticas dos avisos", custo=0.0):
    closed = [e for e in entries if e["closed"]]
    if not closed:
        return f"📒 <b>{titulo}</b>\nAinda não há avisos encerrados para medir."
    filled = [e for e in closed if e.get("entry_ts")]
    nf = len(filled)
    lines = [f"📒 <b>{titulo}</b>",
             f"Avisos encerrados: {len(closed)} (de {len(entries)}) · com entrada confirmada: {nf} · sem entrada: {len(closed) - nf}"]
    if nf:
        n_tp = max(len(e["tps"]) for e in filled)
        lines += ["", f"<b>Entre os que tiveram entrada (n={nf})</b>",
                  f"• TP1 atingido: {_pc(sum(1 for e in filled if e['tp'] >= 1), nf)}"
                  + "".join(f" · TP{k}: {_pc(sum(1 for e in filled if e['tp'] >= k), nf)}" for k in range(2, min(n_tp, 3) + 1)),
                  f"• SL antes de qualquer TP: {_pc(sum(1 for e in filled if e['closed'] == 'sl' and e['tp'] == 0), nf)}",
                  f"• TP1 e depois SL: {_pc(sum(1 for e in filled if e['closed'] == 'sl' and e['tp'] >= 1), nf)}",
                  f"• Expirou sem alvo: {_pc(sum(1 for e in filled if e['closed'] == 'expirou' and e['tp'] == 0), nf)}"]
        sm0, sm = summary(entries, 0.0), summary(entries, custo)
        lines.append("• Resultado médio saindo no TP1 ou no SL: " + f"{sm0['exp']:+.2f}R".replace(".", ",")
                     + (f" · líquido de custo ({str(custo).replace('.', ',')}%): " + f"{sm['exp']:+.2f}R".replace(".", ",") if custo else ""))
        lines.append("• Para empatar com esse R no TP1, a taxa de TP1 precisa ser " + f"{sm0['be'] * 100:.0f}%")
        lines.append("")
        for titulo2, f in (("Por score", lambda e: f"score {min(e['score'], 11)}{'+' if e['score'] >= 11 else ''}"),
                           ("Por lado", lambda e: "compra" if e["dir"] == "alta" else "venda"),
                           ("Por killzone", lambda e: e["kz"] or "fora de killzone")):
            g = _group(filled, f, custo)
            if g:
                lines += [f"<b>{titulo2}</b>"] + g + [""]
        g = _group(filled, lambda e: e["sym"], custo, minimo=3)
        if g:
            lines += ["<b>Por ativo (3+ com entrada)</b>"] + g + [""]
    aviso = "⚠️ Amostra pequena (menos de 30 com entrada): é indício, não conclusão. " if nf < 30 else ""
    lines.append(aviso + "Entrada na vela de confirmação (mesma regra do acompanhamento); sem spread, comissão ou derrapagem"
                 + ("" if not custo else f", exceto o custo informado ({str(custo).replace('.', ',')}%)") + ". Se SL e alvo caem na mesma vela, vale o SL.")
    return "\n".join(lines)


def diary_text(entries, n=10):
    if not entries:
        return "📒 O diário está vazio. Os avisos automáticos passam a ser registrados aqui."
    lines = ["📒 <b>Últimos avisos</b>", ""]
    for e in entries[-n:][::-1]:
        when = datetime.fromtimestamp(e["ts"], BRT).strftime("%d/%m %H:%M")
        op = "compra" if e["dir"] == "alta" else "venda"
        lines.append(f"{when} · <b>{e['sym']}</b> {op} {e['score']}/{signals.MAXSCORE} → {status_text(e)}")
    lines.append("\nEstatísticas: /estatisticas")
    return "\n".join(lines)
