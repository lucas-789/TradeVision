"""Acompanhamento de UM trade por vez: espera o momento de entrada, confirma, e segue até TP ou SL.

Momento de entrada = preço tocando a zona do plano E uma confirmação numa vela de 15m já fechada
(pin bar/engolfo a favor, ou MSS/BOS a favor nas últimas 3 velas), sem MSS contrário recente e com
relação risco/retorno mínima (rmin). É uma regra mecânica, não uma garantia.

Com o trade ativo, só avisa sinais sólidos: TP, SL, MSS contrário no 15m e fechamento fora da zona.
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
            "tp": 0, "msg_id": None, "last_ts": int(now) - int(now) % LTF, "checked_ts": int(now) - int(now) % LTF, "hits": [],
            "warned": [], "rmin_avisado": False}


def _sl(tr, be):
    return tr["entry_price"] if (be and tr["tp"] >= 1) else tr["sl"]


def _opp_mss(a, tr):
    """MSS contrário confirmado nas últimas 3 velas (sinal sólido de que a estrutura virou)."""
    if not a:
        return None
    opp = "baixa" if tr["dir"] == "alta" else "alta"
    e = a["recent"].get(opp)
    if e and e["tipo"] == "MSS" and e["j"] >= a["nc"] - 3:
        k = e["j"] - a["cstart"]
        t = a["candles"][k]["t"] if 0 <= k < len(a["candles"]) else None
        return e, t
    return None


def step(tr, c, a, now, rmin=0.0, be=False, live=False):
    """Avança o trade com as velas fechadas (todas as novas, em ordem). Devolve a lista de eventos novos.

    live=True (só no trade acompanhado): TP e SL também são detectados na vela ainda em formação, assim que o
    preço toca o nível. Se SL e alvo são tocados antes da checagem, vale o SL ("ordem incerta")."""
    ev, buy = [], tr["dir"] == "alta"
    done = [x for x in c if x["t"] + LTF <= now]
    if not done:
        return ev
    atr = (a or {}).get("atr15") or sum(x["h"] - x["l"] for x in done[-14:]) / min(14, len(done))
    tol = 0.1 * atr

    if tr["stage"] == "aguardando":
        for i, x in enumerate(done):
            if tr["stage"] != "aguardando" or x["t"] <= tr["checked_ts"]:
                continue
            tr["checked_ts"] = x["t"]
            fim = x["t"] + LTF
            if (buy and x["l"] <= tr["sl"]) or (not buy and x["h"] >= tr["sl"]):
                tr.update(stage="fim", closed="invalidado")
                return ev + [{"k": "invalid", "why": "o preço tocou o SL antes de a entrada ser confirmada", "t": fim}]
            toca = x["l"] <= tr["hi"] + tol and x["h"] >= tr["lo"] - tol
            perto = x["c"] <= tr["hi"] + 0.5 * atr if buy else x["c"] >= tr["lo"] - 0.5 * atr
            if toca and perto:
                why = None
                cs = candle_signal(done[:i + 1]) if i >= 1 else None
                if cs and cs[0] == tr["dir"]:
                    why = cs[1]
                elif x is done[-1] and a and a["recent"].get(tr["dir"]) and a["recent"][tr["dir"]]["j"] >= a["nc"] - 3:
                    e = a["recent"][tr["dir"]]
                    why = f"{e['tipo'] if e['tipo'] in ('MSS', 'BOS') else 'quebra de estrutura'} de {tr['dir']} no 15m"
                if why and x is done[-1] and _opp_mss(a, tr):
                    why = None  # estrutura contrária recente: confirmação não é sólida
                if why:
                    risk = abs(x["c"] - tr["sl"])
                    r1 = abs(tr["tps"][0] - x["c"]) / risk if risk else 0
                    if rmin and r1 < rmin:
                        if not tr["rmin_avisado"]:
                            tr["rmin_avisado"] = True
                            ev.append({"k": "rmin", "r1": r1, "rmin": rmin, "why": why, "t": fim})
                        why = None
                if why:
                    tr.update(stage="ativo", entry_ts=fim, entry_price=x["c"], entry_why=why, last_ts=x["t"])
                    ev.append({"k": "entry", "price": x["c"], "why": why, "t": fim, "age": int((now - fim) / 60)})
                    continue
            if (buy and x["h"] >= tr["tps"][0]) or (not buy and x["l"] <= tr["tps"][0]):
                tr.update(stage="fim", closed="perdido")
                return ev + [{"k": "perdido", "t": fim}]
        if tr["stage"] == "aguardando" and now - tr["ts"] >= EXPIRE_S:
            tr.update(stage="fim", closed="expirou_sem_entrada")
            return ev + [{"k": "expira_sem", "t": done[-1]["t"] + LTF}]

    if tr["stage"] == "ativo":
        for x in done:
            if tr["closed"] or x["t"] <= tr["last_ts"]:
                continue
            tr["last_ts"] = x["t"]
            sl = _sl(tr, be)
            if (buy and x["l"] <= sl) or (not buy and x["h"] >= sl):
                tr.update(stage="fim", closed="sl")
                ev.append({"k": "sl", "price": sl, "t": x["t"] + LTF, "be": sl != tr["sl"]})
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
            # sinal sólido: vela fechou fora da zona de entrada (no lado errado)
            fora = x["c"] < tr["lo"] - 0.1 * atr if buy else x["c"] > tr["hi"] + 0.1 * atr
            if fora and "zona" not in tr["warned"] and x["t"] >= tr["entry_ts"]:
                tr["warned"].append("zona")
                ev.append({"k": "zona", "t": x["t"] + LTF, "price": x["c"]})
        if tr["stage"] == "ativo" and live and c[-1]["t"] + LTF > now and c[-1]["t"] > tr["last_ts"]:
            x = c[-1]
            # vela que já estava em andamento quando a entrada foi marcada: só vale o preço atual
            hi_, lo_ = (x["h"], x["l"]) if x["t"] >= tr["entry_ts"] else (x["c"], x["c"])
            sl = _sl(tr, be)
            novos = [i for i in range(tr["tp"], len(tr["tps"])) if (hi_ >= tr["tps"][i] if buy else lo_ <= tr["tps"][i])]
            # só conta alvos em sequência (TP1 antes do TP2)
            seq = [i for k, i in enumerate(novos) if i == tr["tp"] + k]
            if (buy and lo_ <= sl) or (not buy and hi_ >= sl):
                tr.update(stage="fim", closed="sl")
                ev.append({"k": "sl", "price": sl, "t": now, "be": sl != tr["sl"], "intrabar": True, "incerto": bool(seq)})
            else:
                for i in seq:
                    tr["tp"] = i + 1
                    tr["hits"].append(int(now))
                    ev.append({"k": "tp", "n": i + 1, "price": tr["tps"][i], "t": now, "intrabar": True})
                if tr["tp"] >= len(tr["tps"]):
                    tr.update(stage="fim", closed="tp_final")
        if tr["stage"] == "ativo":
            m = _opp_mss(a, tr)
            if m and m[1] is not None and m[1] >= tr["entry_ts"] - LTF and f"mss{m[0]['j']}" not in tr["warned"]:
                tr["warned"].append(f"mss{m[0]['j']}")
                ev.append({"k": "mss_contra", "level": m[0]["level"], "t": m[1] + LTF})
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
    lado = "abaixo" if tr["dir"] == "alta" else "acima"
    if k == "entry":
        return (f"🟢 <b>MOMENTO DE ENTRADA — {tr['sym']} {op}</b>\n"
                f"Preço na zona {fmtp(tr['lo'])}–{fmtp(tr['hi'])} com confirmação: {ev['why']} (vela fechada às {hm}"
                + (f", há {ev['age']} min — confira onde o preço está agora" if ev.get("age", 0) >= 5 else "") + ").\n"
                f"Referência de entrada: {fmtp(ev['price'])}\n{levels_line(tr)}\n"
                + ("⚠️ TP1 abaixo de 1R: o risco até o SL é maior que o retorno do 1º alvo.\n" if _r(tr, tr["tps"][0]) < 1 else "")
                + "\n<i>Confirme no seu gráfico antes de entrar. Leitura mecânica de preço, não é recomendação.</i>")
    if k == "rmin":
        return (f"🟠 {h}: apareceu confirmação ({ev['why']}), mas o TP1 renderia só "
                f"{ev['r1']:.1f}R".replace(".", ",", 1) + f" (mínimo configurado: {ev['rmin']:g}R). "
                "Não marquei como entrada e sigo esperando.")
    if k == "tp":
        dica = ""
        if ev["n"] == 1 and len(tr["tps"]) > 1:
            dica = "\n💡 Ideia comum: levar o SL para a entrada (breakeven). Decisão sua."
        elif ev["n"] == 2 and len(tr["tps"]) > 2:
            dica = "\n💡 Ideia comum: levar o SL para o TP1. Decisão sua."
        if ev.get("intrabar"):
            return (f"🎯 {h}: preço <b>tocou o TP{ev['n']}</b> ({fmtp(ev['price'])}, {_rtxt(_r(tr, ev['price']))}) às {hm}, "
                    f"com a vela de 15m ainda em formação. Na corretora, confira se executou.{dica}")
        return f"🎯 {h}: <b>TP{ev['n']}</b> atingido ({fmtp(ev['price'])}, {_rtxt(_r(tr, ev['price']))}) às {hm}.{dica}"
    if k == "sl":
        if ev.get("intrabar"):
            nota = " Ordem incerta: o alvo também foi tocado nessa vela, e eu conto o SL primeiro por prudência." if ev.get("incerto") else ""
            nome = "stop no <b>breakeven</b>" if ev.get("be") else "<b>SL</b>"
            return (f"🛑 {h}: preço tocou o {nome} ({fmtp(ev['price'])}) às {hm}, com a vela de 15m ainda em formação"
                    + (f", depois de {tr['tp']} TP(s)" if tr["tp"] else "") + f".{nota} Na corretora, confira se executou.")
        if ev.get("be"):
            return f"🟰 {h}: stop no <b>breakeven</b> ({fmtp(ev['price'])}) às {hm}, depois de {tr['tp']} TP(s)."
        return f"🛑 {h}: <b>SL tocado</b> ({fmtp(ev['price'])}) às {hm}" + (f", depois de {tr['tp']} TP(s)." if tr["tp"] else ".")
    if k == "mss_contra":
        return (f"⚠️ {h}: <b>MSS contrário no 15m</b> (fechou {lado} de {fmtp(ev['level'])}) às {hm}. "
                f"A estrutura virou contra a operação; o SL segue em {fmtp(tr['sl'])}. Avalie a gestão, a decisão é sua.")
    if k == "zona":
        return (f"⚠️ {h}: vela de 15m fechou {lado} da zona de entrada ({fmtp(ev['price'])}) às {hm}. "
                f"O SL segue em {fmtp(tr['sl'])}.")
    if k == "invalid":
        return f"❌ {h}: setup invalidado, {ev['why']}. Acompanhamento encerrado."
    if k == "perdido":
        return f"⏩ {h}: o preço já passou do TP1 sem confirmação de entrada. Movimento perdido, acompanhamento encerrado."
    if k == "expira_sem":
        return f"⌛ {h}: 24h sem confirmação de entrada. Acompanhamento encerrado."
    if k == "expira":
        return f"⌛ {h}: 24h sem concluir (TPs atingidos: {tr['tp']}). Acompanhamento encerrado."
    return ""


def result_text(tr, be=False):
    c = tr["closed"]
    if c == "tp_final":
        return f"✅ Todos os {len(tr['tps'])} alvos atingidos"
    if c == "sl":
        if be and tr["tp"] >= 1:
            return f"🟰 Breakeven (depois de {tr['tp']} TP)"
        return "🛑 SL tocado" + (f" (depois de {tr['tp']} TP)" if tr["tp"] else " sem alvos")
    if c == "expirou":
        return f"⌛ Expirou (TPs atingidos: {tr['tp']})"
    return {"parado": "⏹ Acompanhamento encerrado por você", "saida_manual": "🏁 Saída manual registrada por você", "invalidado": "❌ Invalidado antes da entrada",
            "perdido": "⏩ Movimento perdido (sem entrada)",
            "expirou_sem_entrada": "⌛ Expirou sem confirmação de entrada"}.get(c, "Encerrado")


def panel(tr, price, now, be=False, foco=True, noticia=""):
    _dec(price)
    op = "COMPRA" if tr["dir"] == "alta" else "VENDA"
    buy = tr["dir"] == "alta"
    L = [f"📌 <b>{tr['sym']}</b> · {op} · score {tr['score']}/{signals.MAXSCORE}"
         + (" · 🔒 outros ativos bloqueados" if foco and tr["stage"] != "fim" else "")]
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
        e, risk = tr["entry_price"], _risk(tr)
        flut = ((price - e) if buy else (e - price)) / risk if risk else 0
        sl = _sl(tr, be)
        prox = tr["tps"][tr["tp"]] if tr["tp"] < len(tr["tps"]) else None
        L.append(f"🟢 <b>Em andamento</b> desde {_hm(tr['entry_ts'])} · entrada {fmtp(e)} ({tr['entry_why']})")
        L.append(f"Agora {fmtp(price)} · <b>{flut:+.1f}R</b>".replace(".", ",") + f" ({pct_from(e, price)})")
        alvo = f"próximo alvo TP{tr['tp'] + 1} a {abs(prox - price) / price * 100:.2f}%".replace(".", ",") if prox else "sem alvos pendentes"
        L.append(f"{alvo} · SL{' (breakeven)' if sl != tr['sl'] else ''} a {abs(price - sl) / price * 100:.2f}%".replace(".", ","))
    else:
        L.append(f"<b>{result_text(tr, be)}</b>")
        L.append(f"Preço {fmtp(price)}")
    L.append(levels_line(tr))
    if noticia and tr["stage"] != "fim":
        L.append(noticia)
    marks = ["✅ Entrada" if tr["entry_ts"] else "⬜ Entrada"]
    marks += [f"{'✅' if i <= tr['tp'] else '⬜'} TP{i}" for i in range(1, len(tr["tps"]) + 1)]
    marks.append("🛑 SL" if tr["closed"] == "sl" else "⬜ SL")
    L.append(" · ".join(marks))
    L.append(f"<i>Atualizado às {_hm(now)} (Brasília)</i>")
    return "\n".join(L)
