"""Acompanhamento de UM trade por vez: espera o momento de entrada, confirma, e segue até TP ou SL.

Momento de entrada = preço tocando a zona do plano E uma confirmação numa vela de 15m já fechada
(pin bar/engolfo a favor, ou MSS/BOS a favor nas últimas 3 velas). É uma regra mecânica, não uma garantia.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import signals
from signals import candle_signal, fmtp, pct_from

BRT = ZoneInfo("America/Sao_Paulo")
EXPIRE_S = 24 * 3600
LTF = 900


def _dec(price):
    signals._DEC[0] = 4 if price < 10 else 2


def _hm(ts):
    return datetime.fromtimestamp(ts, BRT).strftime("%H:%M")


def new_trade(sym, a, d, now):
    p = a["plans"][d]
    sw = next((s for s in a["sweeps"] if s["dir"] == d and s["valid"]), None)
    return {"sym": sym, "dir": d, "ts": int(now), "score": a["scores"][d], "fonte": a.get("fonte"),
            "lo": p["entry_lo"], "hi": p["entry_hi"], "sl": p["sl"], "tps": [t for t, _ in p["tps"]],
            "sweep": sw["level"] if sw else None,
            "stage": "aguardando", "closed": None, "entry_ts": None, "entry_price": None, "entry_why": None,
            "tp": 0, "msg_id": None, "last_ts": int(now) - int(now) % LTF, "checked_ts": 0, "hits": []}


def step(tr, c, a, now):
    """Avança o trade com as velas fechadas. Devolve a lista de eventos novos."""
    ev, buy = [], tr["dir"] == "alta"
    done = [x for x in c if x["t"] + LTF <= now]
    if not done:
        return ev
    price = c[-1]["c"]
    atr = (a or {}).get("atr15") or sum(x["h"] - x["l"] for x in done[-14:]) / min(14, len(done))

    if tr["stage"] == "aguardando":
        for x in done:
            if x["t"] <= tr["last_ts"]:
                continue
            tr["last_ts"] = x["t"]
            if (buy and x["l"] <= tr["sl"]) or (not buy and x["h"] >= tr["sl"]):
                tr.update(stage="fim", closed="invalidado")
                return ev + [{"k": "invalid", "why": "o preço tocou o SL antes de a entrada ser confirmada", "t": x["t"] + LTF}]
        if (buy and price >= tr["tps"][0]) or (not buy and price <= tr["tps"][0]):
            tr.update(stage="fim", closed="perdido")
            return ev + [{"k": "perdido", "t": done[-1]["t"] + LTF}]
        if now - tr["ts"] >= EXPIRE_S:
            tr.update(stage="fim", closed="expirou_sem_entrada")
            return ev + [{"k": "expira_sem", "t": done[-1]["t"] + LTF}]
        last = done[-1]
        if last["t"] > tr["checked_ts"]:
            tr["checked_ts"] = last["t"]
            tol = 0.1 * atr
            toca = last["l"] <= tr["hi"] + tol and last["h"] >= tr["lo"] - tol
            perto = price <= tr["hi"] + 0.5 * atr if buy else price >= tr["lo"] - 0.5 * atr
            if toca and perto:
                why = None
                cs = candle_signal(done)
                if cs and cs[0] == tr["dir"]:
                    why = cs[1]
                elif a and a["recent"].get(tr["dir"]) and a["recent"][tr["dir"]]["j"] >= a["nc"] - 3:
                    e = a["recent"][tr["dir"]]
                    why = f"{e['tipo'] if e['tipo'] in ('MSS', 'BOS') else 'quebra de estrutura'} de {tr['dir']} no 15m"
                if why:
                    tr.update(stage="ativo", entry_ts=last["t"] + LTF, entry_price=last["c"], entry_why=why,
                              last_ts=last["t"])
                    ev.append({"k": "entry", "price": last["c"], "why": why, "t": last["t"] + LTF})
        return ev

    if tr["stage"] == "ativo":
        for x in done:
            if tr["closed"] or x["t"] <= tr["last_ts"]:
                continue
            tr["last_ts"] = x["t"]
            if (buy and x["l"] <= tr["sl"]) or (not buy and x["h"] >= tr["sl"]):
                tr.update(stage="fim", closed="sl")
                ev.append({"k": "sl", "price": tr["sl"], "t": x["t"] + LTF})
                break
            for i in range(tr["tp"], len(tr["tps"])):
                t = tr["tps"][i]
                if (buy and x["h"] >= t) or (not buy and x["l"] <= t):
                    tr["tp"] = i + 1
                    tr["hits"].append(x["t"] + LTF)
                    ev.append({"k": "tp", "n": i + 1, "price": t, "t": x["t"] + LTF})
                else:
                    break
            if tr["tp"] >= len(tr["tps"]):
                tr.update(stage="fim", closed="tp_final")
                break
            if x["t"] + LTF - tr["entry_ts"] >= EXPIRE_S:
                tr.update(stage="fim", closed="expirou")
                ev.append({"k": "expira", "t": x["t"] + LTF})
                break
    return ev


def _risk(tr):
    return abs((tr["entry_price"] or (tr["lo"] + tr["hi"]) / 2) - tr["sl"])


def _r(tr, t):
    base = tr["entry_price"] or (tr["lo"] + tr["hi"]) / 2
    r = _risk(tr)
    return abs(t - base) / r if r else 0.0


def _rtxt(x):
    return ">10R" if x > 10 else f"{x:.1f}".replace(".", ",") + "R"


def levels_line(tr):
    _dec(tr["sl"])
    base = tr["entry_price"] or (tr["lo"] + tr["hi"]) / 2
    tps = " · ".join(f"TP{i} {fmtp(t)} ({pct_from(base, t)} · {_rtxt(_r(tr, t))})" for i, t in enumerate(tr["tps"], 1))
    return f"SL {fmtp(tr['sl'])} ({pct_from(base, tr['sl'])}) · {tps}"


def event_text(tr, ev):
    _dec(tr["sl"])
    op = "COMPRA" if tr["dir"] == "alta" else "VENDA"
    h = f"<b>{tr['sym']}</b> {op}"
    k, hm = ev["k"], _hm(ev["t"]) if ev.get("t") else ""
    if k == "entry":
        return (f"🟢 <b>MOMENTO DE ENTRADA — {tr['sym']} {op}</b>\n"
                f"Preço na zona {fmtp(tr['lo'])}–{fmtp(tr['hi'])} com confirmação: {ev['why']} (vela fechada às {hm}).\n"
                f"Referência de entrada: {fmtp(ev['price'])}\n{levels_line(tr)}\n"
                + ("⚠️ TP1 abaixo de 1R: o risco até o SL é maior que o retorno do 1º alvo.\n" if _r(tr, tr["tps"][0]) < 1 else "")
                + "\n"
                "<i>Confirme no seu gráfico antes de entrar. Leitura mecânica de preço, não é recomendação.</i>")
    if k == "tp":
        return f"🎯 {h}: <b>TP{ev['n']}</b> atingido ({fmtp(ev['price'])}, {_rtxt(_r(tr, ev['price']))}) às {hm}."
    if k == "sl":
        return f"🛑 {h}: <b>SL tocado</b> ({fmtp(ev['price'])}) às {hm}" + (f", depois de {tr['tp']} TP(s)." if tr["tp"] else ".")
    if k == "invalid":
        return f"❌ {h}: setup invalidado, {ev['why']}. Acompanhamento encerrado."
    if k == "perdido":
        return f"⏩ {h}: o preço já passou do TP1 sem confirmação de entrada. Movimento perdido, acompanhamento encerrado."
    if k == "expira_sem":
        return f"⌛ {h}: 24h sem confirmação de entrada. Acompanhamento encerrado."
    if k == "expira":
        return f"⌛ {h}: 24h sem concluir (TPs atingidos: {tr['tp']}). Acompanhamento encerrado."
    return ""


def result_text(tr):
    c = tr["closed"]
    if c == "tp_final":
        return f"✅ Todos os {len(tr['tps'])} alvos atingidos"
    if c == "sl":
        return f"🛑 SL tocado" + (f" (depois de {tr['tp']} TP)" if tr["tp"] else " sem alvos")
    if c == "expirou":
        return f"⌛ Expirou (TPs atingidos: {tr['tp']})"
    return {"parado": "⏹ Acompanhamento encerrado por você", "invalidado": "❌ Invalidado antes da entrada", "perdido": "⏩ Movimento perdido (sem entrada)",
            "expirou_sem_entrada": "⌛ Expirou sem confirmação de entrada"}.get(c, "Encerrado")


def panel(tr, price, now):
    _dec(price)
    op = "COMPRA" if tr["dir"] == "alta" else "VENDA"
    buy = tr["dir"] == "alta"
    L = [f"📌 <b>{tr['sym']}</b> · {op} · score {tr['score']}/{signals.MAXSCORE}"]
    if tr["stage"] == "aguardando":
        L.append("🟡 <b>Aguardando o momento de entrada</b>")
        if buy and price > tr["hi"]:
            L.append(f"Preço {fmtp(price)} está {abs(price - tr['hi']) / price * 100:.2f}% acima da zona".replace(".", ","))
        elif not buy and price < tr["lo"]:
            L.append(f"Preço {fmtp(price)} está {abs(price - tr['lo']) / price * 100:.2f}% abaixo da zona".replace(".", ","))
        else:
            L.append(f"Preço {fmtp(price)} dentro da zona, esperando confirmação (pin bar, engolfo ou MSS/BOS)")
        L.append(f"Zona de entrada: {fmtp(tr['lo'])} – {fmtp(tr['hi'])}")
    elif tr["stage"] == "ativo":
        L.append(f"🟢 <b>Em andamento</b> desde {_hm(tr['entry_ts'])} · entrada {fmtp(tr['entry_price'])} ({tr['entry_why']})")
        L.append(f"Preço agora {fmtp(price)} ({pct_from(tr['entry_price'], price)} desde a entrada)")
    else:
        L.append(f"<b>{result_text(tr)}</b>")
        L.append(f"Preço {fmtp(price)}")
    L.append(levels_line(tr))
    marks = ["✅ Entrada" if tr["entry_ts"] else "⬜ Entrada"]
    marks += [f"{'✅' if i <= tr['tp'] else '⬜'} TP{i}" for i in range(1, len(tr["tps"]) + 1)]
    marks.append("🛑 SL" if tr["closed"] == "sl" else "⬜ SL")
    L.append(" · ".join(marks))
    L.append(f"<i>Atualizado às {_hm(now)} (Brasília)</i>")
    return "\n".join(L)
