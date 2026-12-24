"""Meu Informei: alertas de investimentos no Telegram, 100% gratuito.

Roda a cada execução (GitHub Actions a cada ~5 min), faz tudo e termina.
O estado fica em state.json.
"""
import csv
import html
import io
import json
import os
import re
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests

import backtest
import datasrc
import journal
import news
import signals
import trade

try:
    import card  # cartão em imagem (precisa do matplotlib)
except Exception as _e:  # sem matplotlib o bot usa só texto
    print(f"[card] indisponível: {_e}")
    card = None

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
BRAPI_TOKEN = os.environ.get("BRAPI_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

STATE_FILE = "state.json"
CONFIG_FILE = "config.json"
BRT = timezone(timedelta(hours=-3))
CVM_INTERVAL_S = 30 * 60


# ---------- estado ----------
def load_state():
    cfg = json.load(open(CONFIG_FILE, encoding="utf-8"))
    try:
        st = json.load(open(STATE_FILE, encoding="utf-8"))
    except FileNotFoundError:
        st = {}
    st.setdefault("watchlist", cfg["watchlist"])
    st.setdefault("alert_pct", cfg["alert_pct"])
    st.setdefault("empresas_cvm", cfg.get("empresas_cvm", {}))
    st.setdefault("last_update_id", 0)
    st.setdefault("last_prices", {})
    st.setdefault("signals_on", True)
    st.setdefault("min_score", cfg.get("signals", {}).get("min_score", 8))
    st.setdefault("signal_cooldown_h", cfg.get("signals", {}).get("cooldown_h", 4))
    st.setdefault("last_signal_scan", 0)
    st.setdefault("signal_ts", {})
    st.setdefault("card_on", cfg.get("signals", {}).get("card", True))
    st.setdefault("n_tps", cfg.get("signals", {}).get("n_tps", 3))
    st.setdefault("last_alert_ts", {})
    st.setdefault("limits", cfg.get("limits", {}))
    st.setdefault("min_interval_min", cfg.get("min_interval_min", 15))
    st.setdefault("seen_divs", [])
    st.setdefault("seeded_divs", [])
    st.setdefault("seen_docs", [])
    st.setdefault("last_cvm_check", 0)
    st.setdefault("journal", [])
    st.setdefault("trade", None)
    st.setdefault("trades_done", [])
    st.setdefault("foco", True)
    st.setdefault("rmin", float(cfg.get("signals", {}).get("rmin", 0.0)))
    st.setdefault("be", False)
    st.setdefault("muted", {})
    st.setdefault("filters", {"vies": False, "killzone": False, "noticias": False})
    st.setdefault("min_scores", {})
    st.setdefault("health", {})
    st.setdefault("fail_count", {})
    st.setdefault("presession", [])
    st.setdefault("news", {"ts": 0, "events": []})
    st["news"]["manual"] = news.manual_events(cfg.get("noticias_manuais"))
    return st


def save_state(st):
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


# ---------- telegram ----------
def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=params, timeout=30)
    if not r.ok:
        raise RuntimeError(f"{method}: {r.text[:200]}")
    return r.json()


def send(text, markup=None):
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
    res = None
    for k, ch in enumerate(chunks):
        extra = {"reply_markup": markup} if markup and k == len(chunks) - 1 else {}
        res = tg("sendMessage", chat_id=CHAT_ID, text=ch, parse_mode="HTML", disable_web_page_preview=True, **extra)
    return res


def send_photo(png, caption="", markup=None):
    data = {"chat_id": CHAT_ID, "caption": caption[:1000], "parse_mode": "HTML"}
    if markup:
        data["reply_markup"] = json.dumps(markup)
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=data,
                      files={"photo": ("cartao.png", png, "image/png")}, timeout=60)
    r.raise_for_status()


def buttons(sym, d=None):
    return {"inline_keyboard": [
        [{"text": "🔎 Analisar", "callback_data": f"an|{sym}"},
         {"text": "📌 Acompanhar", "callback_data": f"track|{sym}|{d or ''}"}],
        [{"text": "🔇 Silenciar 4h", "callback_data": f"mute|{sym}|4"},
         {"text": "Score +1", "callback_data": f"score|{sym}|1"},
         {"text": "Score −1", "callback_data": f"score|{sym}|-1"}]]}


# ---------- saúde: avisa quando os dados falham ----------
def report_health(st, key, failed, total, label):
    h = st["health"].setdefault(key, {"alerted": 0, "bad": False})
    bad = total > 0 and len(failed) >= max(1, (total + 1) // 2)
    now = time.time()
    if bad and (not h["bad"] or now - h["alerted"] > 3 * 3600):
        h["alerted"] = int(now)
        send(f"⚠️ <b>Falha de dados ({label})</b>\n{len(failed)} de {total} ativos sem dados: "
             + ", ".join(failed[:12]) + ("…" if len(failed) > 12 else "")
             + "\nOs avisos desses ativos ficam parados até a fonte voltar.")
    elif not bad and h["bad"]:
        send(f"✅ Dados de {label} normalizados.")
    h["bad"] = bad


def note_error(st, name, e):
    h = st["health"].setdefault("step:" + name, {"alerted": 0})
    if time.time() - h["alerted"] > 3 * 3600:
        h["alerted"] = int(time.time())
        try:
            send(f"⚠️ <b>Erro no passo {name}</b>: {html.escape(str(e)[:200])}")
        except Exception as e2:
            print(f"[saude] não consegui avisar: {e2}")


# ---------- cotações (brapi.dev) ----------
def brapi(path, **params):
    if BRAPI_TOKEN:
        params["token"] = BRAPI_TOKEN
    r = requests.get(f"https://brapi.dev/api/{path}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


# Ativos internacionais (Yahoo Finance, gratuito e não oficial).
# nome no bot -> (símbolos do Yahoo em ordem de tentativa, formato de exibição)
YAHOO = {
    "SP500": (["^GSPC"], "PTS"),
    "NASDAQ": (["^IXIC"], "PTS"),
    "NAS100USD": (["^NDX"], "PTS"),
    "NYSE100": (["^NY"], "PTS"),
    "DXY": (["DX-Y.NYB"], "PTS"),
    "MNQ1": (["MNQ=F", "NQ=F"], "PTS"),
    "XAUUSD": (["XAUUSD=X", "GC=F"], "USD"),
    "XAGUSD": (["XAGUSD=X", "SI=F"], "USD"),
    "BTCUSD": (["BTC-USD"], "USD"),
    "ETHUSD": (["ETH-USD"], "USD"),
    "NVDA": (["NVDA"], "USD"),
    "USDBRL": (["USDBRL=X"], "BRL4"),
}


def yahoo_quote(ysym, fmt=None):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
                     params={"interval": "1d", "range": "1d"},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    meta = r.json()["chart"]["result"][0]["meta"]
    price = meta["regularMarketPrice"]
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if fmt is None:  # símbolo livre (yf:XXXX): adivinha o formato
        cur = meta.get("currency")
        fmt = "PTS" if meta.get("instrumentType") == "INDEX" else \
              {"USD": "USD", "BRL": "BRL"}.get(cur, "PTS")
    return {"symbol": ysym, "regularMarketPrice": price, "currency": fmt,
            "regularMarketChangePercent": (price / prev - 1) * 100 if prev else None}


def is_yahoo(symbol):
    k = symbol.upper()
    return k in YAHOO or k.startswith("YF:")


def get_quote(symbol, dividends=False):
    key = symbol.upper()
    if is_yahoo(key):
        if key.startswith("YF:"):
            cands, fmt = [symbol[3:]], None
        else:
            cands, fmt = YAHOO[key]
        for ysym in cands:
            try:
                return yahoo_quote(ysym, fmt)
            except Exception as e:
                print(f"[yahoo] {symbol} ({ysym}): {e}")
        return None
    params = {"dividends": "true"} if dividends else {}
    try:
        res = brapi(f"quote/{symbol}", **params).get("results", [])
        return res[0] if res else None
    except Exception as e:
        print(f"[quote] {symbol}: {e}")
        return None


def money(v, cur="BRL"):
    dec = 4 if cur == "BRL4" else 2
    s = f"{v:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return {"USD": "US$ ", "BRL": "R$ ", "BRL4": "R$ ", "PTS": ""}.get(cur, "R$ ") + s


def pct(v):
    return f"{v:+.2f}".replace(".", ",") + "%"


def icon(v):
    return "🟢" if v >= 0 else "🔴"


def quotes_message(st):
    lines = [f"📊 <b>Cotações agora</b> · {datetime.now(BRT):%H:%M}", ""]
    lines.append("<b>Índices</b>")
    q = get_quote("^BVSP")
    if q:
        lines.append(f"{icon(q['regularMarketChangePercent'])} IBOV  {q['regularMarketPrice']:,.0f}".replace(",", ".")
                     + f"  ({pct(q['regularMarketChangePercent'])})")
    try:
        if "BTCUSD" in st["watchlist"]:
            raise StopIteration  # já aparece na lista abaixo
        c = brapi("v2/crypto", coin="BTC", currency="USD")["coins"][0]
        lines.append(f"{icon(c['regularMarketChangePercent'])} Bitcoin  ${c['regularMarketPrice']:,.0f}".replace(",", ".")
                     + f"  ({pct(c['regularMarketChangePercent'])})")
    except StopIteration:
        pass
    except Exception as e:
        print(f"[btc] {e}")
    lines += ["", "<b>Lista de acompanhamento</b>"]
    for sym in st["watchlist"]:
        q = get_quote(sym)
        if not q:
            lines.append(f"⚪ {sym}  indisponível")
            continue
        ch = q.get("regularMarketChangePercent") or 0
        lines.append(f"{icon(ch)} <b>{sym}</b>  {money(q['regularMarketPrice'], q.get('currency', 'BRL'))}  ({pct(ch)})")
    return "\n".join(lines)


# ---------- alertas de preço ----------
def check_prices(st):
    """Avisa a cada variação de preço desde o último aviso.

    Limite por ativo (st["limits"]) ou global (st["alert_pct"], padrão 0,5%).
    Intervalo mínimo entre avisos do mesmo ativo: st["min_interval_min"].
    A variação é sempre contada desde o último aviso, então nada se perde.
    """
    if focus_sym(st):
        return  # modo foco: só o trade acompanhado
    last = st["last_prices"]
    failed = []
    for sym in st["watchlist"]:
        q = get_quote(sym)
        if not q or q.get("regularMarketPrice") is None:
            failed.append(sym)
            continue
        price = q["regularMarketPrice"]
        cur = q.get("currency", "BRL")
        if sym not in last:
            last[sym] = price  # primeira leitura: só registra
            continue
        old = last[sym]
        if price == old or not old:
            continue
        delta = (price - old) / old * 100
        limite = st["limits"].get(sym, st["alert_pct"])
        if abs(delta) < limite:
            continue
        if time.time() - st["last_alert_ts"].get(sym, 0) < st["min_interval_min"] * 60:
            continue  # muito cedo: mantém o preço antigo e acumula a variação
        last[sym] = price
        st["last_alert_ts"][sym] = int(time.time())
        dia = q.get("regularMarketChangePercent")
        titulo = "📈 <b>Alerta de Alta!</b>" if delta > 0 else "📉 <b>Alerta de Baixa!</b>"
        verbo = "subiu" if delta > 0 else "caiu"
        msg = (f"{titulo}\nO ativo <b>{sym}</b> {verbo} {pct(delta)} desde o último aviso\n"
               f"💰 {money(old, cur)} → <b>{money(price, cur)}</b>")
        if dia is not None:
            msg += f"\n📊 No dia: {pct(dia)}"
        send(msg)
    report_health(st, "cotacoes", failed, len(st["watchlist"]), "cotações")


# ---------- dividendos ----------
def fmt_date(s):
    return s[:10][8:10] + "/" + s[:10][5:7] + "/" + s[:10][:4] if s else "—"


def check_dividends(st):
    for sym in st["watchlist"]:
        if is_yahoo(sym):
            continue
        q = get_quote(sym, dividends=True)
        if not q:
            continue
        divs = (q.get("dividendsData") or {}).get("cashDividends") or []
        price = q.get("regularMarketPrice") or 0
        first_time = sym not in st["seeded_divs"]
        for d in divs:
            key = f"{sym}|{d.get('lastDatePrior')}|{d.get('paymentDate')}|{d.get('rate')}"
            if key in st["seen_divs"]:
                continue
            st["seen_divs"].append(key)
            if first_time:
                continue  # primeira vez: só registra o histórico, sem avisar
            rate = d.get("rate") or 0
            y = f"\n📊 Yield: {pct(rate / price * 100).lstrip('+')}" if price else ""
            send(f"💰 <b>{sym} anunciou {html.escape(str(d.get('label') or 'proventos'))}</b>\n"
                 f"✅ Valor: {money(rate)}\n"
                 f"📅 Data com: {fmt_date(d.get('lastDatePrior'))}\n"
                 f"📅 Pagamento: {fmt_date(d.get('paymentDate'))}{y}")
        if first_time:
            st["seeded_divs"].append(sym)
    st["seen_divs"] = st["seen_divs"][-2000:]


# ---------- fatos relevantes (CVM) + resumo com IA ----------
def fetch_doc_text(url):
    r = requests.get(url, timeout=60, allow_redirects=True)
    r.raise_for_status()
    if r.content[:4] == b"%PDF":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in reader.pages)[:30000]
    txt = re.sub(r"<[^>]+>", " ", r.text)
    return re.sub(r"\s+", " ", txt)[:30000]


def summarize(text):
    if not GEMINI_KEY or not text.strip():
        return None
    prompt = ("Resuma este fato relevante de uma empresa/fundo brasileiro em 4 a 6 tópicos curtos em português, "
              "com os números e prazos importantes. Use '•' no início de cada tópico.\n\n" + text)
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            params={"key": GEMINI_KEY},
            json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=90)
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        print(f"[gemini] {e}")
        return None


def check_cvm(st):
    if time.time() - st["last_cvm_check"] < CVM_INTERVAL_S:
        return
    st["last_cvm_check"] = int(time.time())
    year = datetime.now(BRT).year
    url = f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{year}.zip"
    try:
        r = requests.get(url, timeout=120)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        rows = csv.DictReader(io.TextIOWrapper(z.open(name), encoding="latin-1"), delimiter=";")
        rows = list(rows)
    except Exception as e:
        print(f"[cvm] {e}")
        return
    cutoff = (datetime.now(BRT) - timedelta(days=2)).strftime("%Y-%m-%d")
    for row in rows:
        if row.get("Categoria") != "Fato Relevante" or (row.get("Data_Entrega") or "")[:10] < cutoff:
            continue
        nome = (row.get("Nome_Companhia") or "").casefold()
        sym = next((s for s, n in st["empresas_cvm"].items()
                    if s in st["watchlist"] and n.casefold() in nome), None)
        pid = row.get("Protocolo_Entrega")
        if not sym or pid in st["seen_docs"]:
            continue
        st["seen_docs"].append(pid)
        link = row.get("Link_Download", "")
        resumo = None
        try:
            resumo = summarize(fetch_doc_text(link))
        except Exception as e:
            print(f"[doc] {e}")
        msg = (f"📄 <b>Fato Relevante — {sym}</b>\n{html.escape(row.get('Assunto') or '')}\n"
               f"{html.escape(row.get('Nome_Companhia', ''))}\n")
        msg += f"\n🤖 <b>Resumo da IA</b>\n{html.escape(resumo)}\n" if resumo else "\n(sem resumo automático)\n"
        send(msg + f"\n<a href=\"{html.escape(link)}\">Abrir documento</a>")
    st["seen_docs"] = st["seen_docs"][-500:]


# ---------- gatilhos ICT / Smart Money ----------
def analyze_symbol(sym):
    c, fonte = datasrc.candles_for(sym)
    if not c:
        return None
    a = signals.analyze(c)
    if a:
        a["fonte"], a["gerado"] = fonte, time.time()
    return a


INTENSIVE_KZ = {"Londres", "NY AM", "NY PM"}


def should_scan(st, now):
    """Nas killzones principais varre a cada execução (~5 min).
    Fora delas, varre uma vez por vela de 15 min, logo depois do fechamento."""
    last = st["last_signal_scan"]
    if signals.killzone(now) in INTENSIVE_KZ:
        return now - last >= 240
    quarter_start = now - now % 900
    return last < quarter_start and now >= quarter_start + 45


def check_signals(st):
    """Acompanha os avisos abertos (diário) e avisa novos gatilhos (ver should_scan para a cadência)."""
    now = time.time()
    if not st["signals_on"] or not should_scan(st, now):
        return
    st["last_signal_scan"] = int(now)
    news.refresh(st, now)
    open_syms = sorted({e["sym"] for e in st["journal"] if not e["closed"]})
    syms = list(dict.fromkeys(st["watchlist"] + open_syms))
    failed = []
    for sym in syms:
        try:
            c, fonte = datasrc.candles_for(sym)
            if not c:
                failed.append(sym)
                st["fail_count"][sym] = st["fail_count"].get(sym, 0) + 1
                if st["fail_count"][sym] == 8:
                    send(f"⚠️ <b>{sym}</b> está sem dados há 8 varreduras seguidas. O símbolo pode estar errado "
                         f"ou a fonte não cobre esse ativo. Se quiser tirar da lista: /remover {sym}")
                continue
            st["fail_count"][sym] = 0
            for e in [e for e in st["journal"] if e["sym"] == sym and not e["closed"]]:
                for ev in journal.evaluate(e, c, now=now):
                    if not focus_sym(st):
                        send(journal.event_text(e, ev))
            if sym not in st["watchlist"] or st["muted"].get(sym, 0) > now or focus_sym(st):
                continue
            a = signals.analyze(c)
            if not a or a["stale"]:
                continue
            a["fonte"], a["gerado"] = fonte, now
            b = a["best"]
            d = b["dir"]
            if not b["gate"] or b["score"] < st["min_scores"].get(sym, st["min_score"]):
                continue
            f = st["filters"]
            if (f["vies"] and a["bias"] != d) or (f["killzone"] and not a["kz"]) or (f["noticias"] and news.near(st, now)):
                continue
            if st["rmin"] and journal.plan_r1(a, d) < st["rmin"]:
                continue  # TP1 rende menos que o R mínimo
            if any(e["sym"] == sym and not e["closed"] for e in st["journal"]):
                continue  # já existe um aviso aberto desse ativo (qualquer lado)
            k = f"{sym}|{d}"
            if now - st["signal_ts"].get(k, 0) < st["signal_cooldown_h"] * 3600:
                continue
            st["signal_ts"][k] = int(now)
            send_signal(st, sym, a, d, aviso=news.warning(st, now))
            st["journal"].append(journal.new_entry(sym, a, d, ts=now))
        except Exception as e:
            print(f"[signals] {sym}: {e}")
    st["journal"] = st["journal"][-journal.MAX_ENTRIES:]
    report_health(st, "candles", failed, len(syms), "candles de 15 min")


def send_signal(st, sym, a, d, detalhe=False, aviso="", buttons_on=True):
    """Manda o cartão em imagem; se falhar (ou estiver desligado), manda texto."""
    op = "COMPRA" if d == "alta" else "VENDA"
    mk = buttons(sym, d) if buttons_on else None
    if st["card_on"] and card:
        try:
            cap = f"{'🔎' if detalhe else '🎯'} <b>{sym}</b> — {op} · {a['scores'][d]}/{signals.MAXSCORE}" + (f"\n{aviso}" if aviso else "")
            send_photo(card.render(sym, a, d, aviso), cap, mk)
            if detalhe:
                send(signals.format_analysis(sym, a, "detalhe", d))
            return
        except Exception as e:
            print(f"[card] {sym}: {e}")
    send(signals.format_analysis(sym, a, "detalhe" if detalhe else "alerta", d) + (f"\n\n{aviso}" if aviso else ""), mk)


def focus_sym(st):
    tr = st.get("trade")
    return tr["sym"] if tr and st["foco"] else None


def panel_markup(tr):
    if tr["stage"] == "fim":
        return {"inline_keyboard": []}
    return {"inline_keyboard": [[{"text": "🔎 Analisar", "callback_data": f"an|{tr['sym']}"},
                                 {"text": "⏹ Parar", "callback_data": "untrack"}]]}


def refresh_panel(st, tr, price, now):
    text = trade.panel(tr, price, now, be=st["be"], foco=st["foco"])
    if tr.get("msg_id"):
        try:
            tg("editMessageText", chat_id=CHAT_ID, message_id=tr["msg_id"], text=text, parse_mode="HTML",
               disable_web_page_preview=True, reply_markup=panel_markup(tr))
            return
        except Exception as e:
            if "not modified" in str(e):
                return
            print(f"[painel] {e}")
            if "not found" not in str(e) and "can't be edited" not in str(e):
                return
    r = send(text, panel_markup(tr))
    tr["msg_id"] = r["result"]["message_id"]


def start_tracking(st, sym, d=None):
    if st.get("trade"):
        send(f"Já estou acompanhando <b>{st['trade']['sym']}</b>. Use /parar antes de começar outro.")
        return
    a = analyze_symbol(sym)
    if not a:
        send(f"Sem dados suficientes para {html.escape(sym)}.")
        return
    d = d or a["best"]["dir"]
    tr = trade.new_trade(sym, a, d, time.time())
    st["trade"] = tr
    try:
        send_signal(st, sym, a, d, buttons_on=False)
    except Exception as e:
        print(f"[trade] cartão: {e}")
    refresh_panel(st, tr, a["price"], time.time())
    send("📌 Acompanhamento iniciado. Aviso quando surgir o <b>momento de entrada</b> e depois a cada TP ou SL"
         + ("; os demais ativos ficam em pausa (/foco off muda isso)." if st["foco"] else "."))


def stop_tracking(st, why="parado"):
    tr = st.get("trade")
    if not tr:
        send("Não há trade em acompanhamento.")
        return
    tr.update(stage="fim", closed=why)
    refresh_panel(st, tr, tr["entry_price"] or (tr["lo"] + tr["hi"]) / 2, time.time())
    st["trades_done"] = (st["trades_done"] + [{"sym": tr["sym"], "dir": tr["dir"], "closed": why, "tp": tr["tp"], "ts": tr["ts"]}])[-50:]
    st["trade"] = None
    send(f"⏹ Acompanhamento de <b>{tr['sym']}</b> encerrado.")


def check_trade(st):
    tr = st.get("trade")
    if not tr:
        return
    now = time.time()
    c, fonte = datasrc.candles_for(tr["sym"])
    if not c:
        print(f"[trade] sem candles de {tr['sym']}")
        return
    a = signals.analyze(c)
    for ev in trade.step(tr, c, a, now, rmin=st["rmin"], be=st["be"]):
        send(trade.event_text(tr, ev))
    refresh_panel(st, tr, c[-1]["c"], now)
    if tr["stage"] == "fim":
        st["trades_done"] = (st["trades_done"] + [{"sym": tr["sym"], "dir": tr["dir"], "closed": tr["closed"],
                                                   "tp": tr["tp"], "ts": tr["ts"]}])[-50:]
        st["trade"] = None


PRESESSIONS = [("Londres", 1.5), ("NY AM", 6.5)]  # envio 30 min antes (hora de Nova York)


def presession_text(st, nome, now):
    rows, forming = [], []
    for sym in st["watchlist"]:
        try:
            a = analyze_symbol(sym)
        except Exception as e:
            print(f"[resumo] {sym}: {e}")
            a = None
        if not a:
            rows.append(f"⚪ <b>{sym}</b> sem dados")
            continue
        lv = {n: p for n, p, k in a["levels"] if n in ("PDH", "PDL", "Máx. Ásia", "Mín. Ásia")}
        info = [f"viés 1h {a['bias'] or 'indefinido'}"]
        if a.get("adr"):
            info.append(f"ADR {a['adr'] / a['price'] * 100:.1f}%".replace(".", ","))
        rows.append(f"<b>{sym}</b> · " + " · ".join(info))
        niv = [f"{n} {signals.fmtp(lv[n])}" for n in ("PDH", "PDL") if n in lv]
        if "Máx. Ásia" in lv and "Mín. Ásia" in lv:
            niv.append(f"Ásia {signals.fmtp(lv['Mín. Ásia'])}–{signals.fmtp(lv['Máx. Ásia'])}")
        if niv:
            rows.append("   " + " · ".join(niv))
        bb = a["best"]
        if bb["gate"] and bb["score"] >= st["min_scores"].get(sym, st["min_score"]) - 2 and not a["stale"]:
            forming.append((bb["score"], sym, "compra" if bb["dir"] == "alta" else "venda"))
    quando = "agora" if nome == "agora" else f"abre em ~30 min"
    out = [f"🌅 <b>Resumo pré-sessão</b>" + ("" if nome == "agora" else f": {nome} ({quando})"), ""] + rows
    if forming:
        forming.sort(reverse=True)
        out += ["", "<b>Em formação</b> (perto do score mínimo): " + " · ".join(f"{s} {d} {sc}/15" for sc, s, d in forming[:5])]
    evs = news.today_list(st, now)
    if evs:
        out += ["", "📅 <b>Notícias de alto impacto hoje (Brasília)</b>: "
                + " · ".join(f"{datetime.fromtimestamp(e['t'], news.BRT):%H:%M} {e['title']}" for e in evs[:5])]
    return "\n".join(out)


def check_presession(st):
    now = time.time()
    ny = datetime.fromtimestamp(now, signals.NY)
    if ny.weekday() >= 5:
        return
    h = ny.hour + ny.minute / 60
    for nome, t0 in PRESESSIONS:
        key = f"{ny.date()}|{nome}"
        if t0 <= h < t0 + 0.5 and key not in st["presession"]:
            st["presession"] = (st["presession"] + [key])[-10:]
            news.refresh(st, now)
            send(presession_text(st, nome, now))


def signals_overview(st):
    rows = []
    for sym in st["watchlist"]:
        try:
            a = analyze_symbol(sym)
        except Exception as e:
            print(f"[signals] {sym}: {e}")
            a = None
        if not a:
            rows.append((-1, f"⚪ {sym}  sem dados"))
            continue
        b = a["best"]
        op = "compra" if b["dir"] == "alta" else "venda"
        star = "⭐" if b["gate"] and b["score"] >= st["min_score"] else "▫️"
        extra = " (mercado fechado)" if a["stale"] else ""
        rows.append((b["score"], f"{star} <b>{sym}</b>  {op} {b['score']}/{signals.MAXSCORE}{extra}"))
    rows.sort(key=lambda r: -r[0])
    return ("🎯 <b>Leitura de gatilhos</b>  (⭐ = confluência ≥ " + str(st["min_score"]) + ")\n\n"
            + "\n".join(r[1] for r in rows) + "\n\nDetalhe de um ativo: /analise SP500")


# ---------- comandos do Telegram ----------
def run_diagnostic(st):
    """Testa cada peça com dados reais e diz o que está funcionando."""
    L, ok_n, bad_n = ["🩺 <b>Diagnóstico</b>", ""], 0, 0

    def chk(nome, fn):
        nonlocal ok_n, bad_n
        t0 = time.time()
        try:
            msg = fn()
            ok_n += 1
            L.append(f"✅ {nome}: {msg} ({time.time() - t0:.1f}s)")
        except Exception as e:
            bad_n += 1
            L.append(f"❌ {nome}: {html.escape(str(e)[:110])}")

    def candles_info(c):
        age = int((time.time() - c[-1]["t"]) / 60)
        return f"{len(c)} velas, última há {age} min"

    chk("Telegram", lambda: "bot @" + tg("getMe")["result"]["username"])
    chk("Yahoo · BTC-USD", lambda: candles_info(signals.fetch_candles("BTC-USD")))
    chk("Yahoo · S&P 500", lambda: candles_info(signals.fetch_candles("^GSPC")))
    chk("Kraken (reserva cripto)", lambda: candles_info(datasrc.kraken_candles("XBTUSD")))
    if datasrc.TWELVE_KEY:
        chk("Twelve Data (reserva ouro/câmbio)", lambda: candles_info(datasrc.twelve_candles("XAU/USD")))
    else:
        L.append("⚪ Twelve Data: sem chave (opcional)")
    chk("brapi (IBOV)", lambda: f"IBOV {brapi('quote/^BVSP')['results'][0]['regularMarketPrice']:,.0f}".replace(",", "."))

    def feed():
        r = requests.get(news.FEED, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.raise_for_status()
        return f"{sum(1 for x in r.json() if x.get('impact') == 'High')} eventos de alto impacto na semana"
    chk("Notícias (calendário)", feed)

    def cartao():
        sym = st["watchlist"][0] if st["watchlist"] else "BTCUSD"
        a = analyze_symbol(sym)
        if not a:
            raise RuntimeError(f"sem dados de {sym}")
        if not card:
            raise RuntimeError("matplotlib não instalado")
        d = a["best"]["dir"]
        send_photo(card.render(sym, a, d), f"🩺 cartão de teste com dados reais de {sym} (não é um aviso)")
        return f"imagem de {sym} enviada"
    chk("Cartão em imagem", cartao)

    idade = int((time.time() - st["last_signal_scan"]) / 60) if st["last_signal_scan"] else None
    L += ["", f"Lista: {len(st['watchlist'])} ativos · diário: {len(st['journal'])} avisos · gatilhos "
          + ("ligados" if st["signals_on"] else "desligados")
          + (f" · última varredura há {idade} min" if idade is not None else " · ainda sem varredura"),
          f"Trade acompanhado: {st['trade']['sym'] if st.get('trade') else 'nenhum'} · R mín.: {st['rmin']:g} · breakeven: "
          + ("on" if st["be"] else "off"),
          "", f"Resultado: {ok_n} ok, {bad_n} com falha."]
    return "\n".join(L)


LIVE_INTERVAL = 60       # segundos entre atualizações com um trade ativo
LIVE_MAX_S = 45 * 60     # tempo máximo de cada execução "ao vivo"


def push_state():
    """Salva o state.json no GitHub no meio da execução longa (só rodando no GitHub Actions)."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    import subprocess
    try:
        def run(*a):
            return subprocess.run(a, capture_output=True, text=True, timeout=90)
        run("git", "config", "user.name", "bot")
        run("git", "config", "user.email", "bot@users.noreply.github.com")
        run("git", "add", "state.json")
        if run("git", "diff", "--cached", "--quiet").returncode != 0:
            run("git", "commit", "-m", "estado (acompanhamento ao vivo)")
            run("git", "pull", "--rebase", "--autostash", "-q")
            run("git", "push", "-q")
    except Exception as e:
        print(f"[git] {e}")


def live_loop(st):
    """Com um trade ativo, mantém a execução viva e atualiza a cada ~1 min (comandos e painel)."""
    t0 = last_push = time.time()
    while st.get("trade") and time.time() - t0 < LIVE_MAX_S:
        time.sleep(LIVE_INTERVAL)
        for step in (handle_commands, check_trade):
            try:
                step(st)
            except Exception as e:
                print(f"[{step.__name__}] erro: {e}")
                note_error(st, step.__name__, e)
        save_state(st)
        if time.time() - last_push > 600:
            push_state()
            last_push = time.time()


HELP = ("Comandos:\n"
        "<b>atualização</b> — cotações agora\n"
        "/lista — sua lista e limites\n"
        "/add PETR4 — adicionar ativo (ou yf:SIMBOLO do Yahoo)\n"
        "/remover PETR4 — remover ativo\n"
        "/limite 0.5 — limite geral de variação (0 = qualquer)\n"
        "/limite PETR4 1 — limite só desse ativo\n"
        "/intervalo 15 — minutos entre avisos do mesmo ativo\n\n"
        "<b>Gatilhos ICT</b>\n"
        "/sinais — ranking de confluência\n"
        "/analise SP500 — checklist completo de um ativo\n"
        "/gatilho 8 — score mínimo geral\n"
        "/gatilho SP500 9 — score mínimo só desse ativo\n"
        "/gatilhos on|off — liga/desliga os avisos\n"
        "/filtro vies on — só a favor do viés 1h (também: killzone, noticias)\n"
        "/silenciar BTCUSD 4 — silencia por 4 h · /ativar BTCUSD\n"
        "/tps 3 — quantidade de alvos · /card on|off — imagem ou texto\n"
        "/rmin 1 — só avisa se o TP1 render pelo menos 1R (0 desliga)\n"
        "/diagnostico — testa as fontes de dados, o envio e o cartão\n\n"
        "<b>Acompanhar um trade</b>\n"
        "/acompanhar XAUUSD — acompanha só esse ativo: avisa o momento de entrada e cada TP/SL (ou o botão 📌)\n"
        "/trade — mostra o painel · /parar — encerra · /foco on|off — bloqueia (ou não) os outros ativos\n"
        "/be on|off — breakeven: depois do TP1 o SL passa para a entrada\n\n"
        "<b>Resultados</b>\n"
        "/diario — últimos avisos e o que aconteceu\n"
        "/estatisticas — taxa de TP/SL por score, lado, killzone e ativo\n"
        "/backtest SP500 — simula as regras nos últimos ~60 dias (opcional: score=9 rmin=1)\n"
        "/resumo — resumo pré-sessão agora")


def handle_callback(st, cq):
    msg = cq.get("message") or {}
    if str(msg.get("chat", {}).get("id")) != CHAT_ID:
        return
    try:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
    except Exception as e:
        print(f"[callback] {e}")
    p = (cq.get("data") or "").split("|")
    sym = p[1] if len(p) > 1 else ""
    if p[0] == "an" and sym:
        a = analyze_symbol(sym)
        if a:
            send_signal(st, sym, a, a["best"]["dir"], detalhe=True, buttons_on=False)
        else:
            send(f"Sem dados suficientes para {html.escape(sym)}.")
    elif p[0] == "track" and sym:
        start_tracking(st, sym, p[2] if len(p) > 2 and p[2] in ("alta", "baixa") else None)
    elif p[0] == "untrack":
        stop_tracking(st)
    elif p[0] == "mute" and sym:
        h = float(p[2]) if len(p) > 2 else 4
        st["muted"][sym] = int(time.time() + h * 3600)
        send(f"🔇 {sym} silenciado por {h:g} h. Para voltar antes: /ativar {sym}")
    elif p[0] == "score" and sym:
        novo = max(1, min(signals.MAXSCORE, st["min_scores"].get(sym, st["min_score"]) + int(p[2])))
        st["min_scores"][sym] = novo
        send(f"✅ {sym}: score mínimo agora {novo}/{signals.MAXSCORE}.")


def handle_commands(st):
    ups = tg("getUpdates", offset=st["last_update_id"] + 1, timeout=0).get("result", [])
    for u in ups:
        st["last_update_id"] = u["update_id"]
        if u.get("callback_query"):
            try:
                handle_callback(st, u["callback_query"])
            except Exception as e:
                print(f"[callback] {e}")
            continue
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != CHAT_ID:
            continue  # ignora estranhos
        text = (m.get("text") or "").strip()
        low = text.lower()
        arg = text.split(maxsplit=1)[1].strip().upper() if len(text.split()) > 1 else ""
        if low in ("atualização", "atualizacao", "/atualizar"):
            send(quotes_message(st))
        elif low.startswith("/lista"):
            send("📋 <b>Sua lista</b>\n"
                 + "\n".join(f"{x}  (±{st['limits'].get(x, st['alert_pct'])}%)" for x in st["watchlist"])
                 + f"\n\nLimite geral: ±{st['alert_pct']}% · intervalo mínimo: {st['min_interval_min']} min")
        elif low.startswith("/add") and arg:
            if get_quote(arg):
                if arg not in st["watchlist"]:
                    st["watchlist"].append(arg)
                send(f"✅ {arg} adicionado.")
            else:
                send(f"Não encontrei o ativo {html.escape(arg)}.")
        elif low.startswith("/remover") and arg:
            if arg in st["watchlist"]:
                st["watchlist"].remove(arg)
                st["last_prices"].pop(arg, None)
                st["limits"].pop(arg, None)
            send(f"🗑️ {html.escape(arg)} removido.")
        elif low.startswith("/limite") and arg:
            parts = text.split()[1:]
            try:
                if len(parts) == 1:
                    st["alert_pct"] = float(parts[0].replace(",", "."))
                    send(f"✅ Limite geral: ±{st['alert_pct']}% desde o último aviso.")
                else:
                    sym = parts[0].upper()
                    if parts[1].lower() in ("padrao", "padrão"):
                        st["limits"].pop(sym, None)
                        send(f"✅ {sym} volta ao limite geral.")
                    else:
                        st["limits"][sym] = float(parts[1].replace(",", "."))
                        send(f"✅ {sym}: avisar a cada ±{st['limits'][sym]}%.")
            except ValueError:
                send("Use assim: /limite 0.5  ou  /limite PETR4 1")
        elif low.startswith("/intervalo") and arg:
            try:
                st["min_interval_min"] = max(0, int(arg))
                send(f"✅ Intervalo mínimo entre avisos: {st['min_interval_min']} min.")
            except ValueError:
                send("Use assim: /intervalo 15")
        elif low.startswith("/sinais"):
            send(signals_overview(st))
        elif low.startswith("/analise") or low.startswith("/análise"):
            if not arg:
                send("Use assim: /analise SP500")
            else:
                a = analyze_symbol(arg)
                if a:
                    send_signal(st, arg, a, a["best"]["dir"], detalhe=True)
                else:
                    send(f"Sem dados suficientes para {html.escape(arg)}.")
        elif low.startswith("/card") and arg in ("ON", "OFF"):
            st["card_on"] = arg == "ON"
            send("✅ Cartão em imagem " + ("ligado." if st["card_on"] else "desligado (só texto)."))
        elif low.startswith("/tps") and arg:
            try:
                st["n_tps"] = max(1, min(9, int(arg)))
                signals.N_TPS = st["n_tps"]
                send(f"✅ Plano com {st['n_tps']} alvo(s).")
            except ValueError:
                send("Use assim: /tps 3")
        elif low.startswith("/gatilhos"):
            if arg in ("ON", "OFF"):
                st["signals_on"] = arg == "ON"
            send("✅ Avisos de gatilho " + ("ligados." if st["signals_on"] else "desligados."))
        elif low.startswith("/gatilho") and arg:
            parts = text.split()[1:]
            try:
                if len(parts) == 1:
                    st["min_score"] = max(1, min(signals.MAXSCORE, int(parts[0])))
                    send(f"✅ Aviso automático quando o score for ≥ {st['min_score']}/{signals.MAXSCORE}.")
                elif parts[1].lower() in ("padrao", "padrão"):
                    st["min_scores"].pop(parts[0].upper(), None)
                    send(f"✅ {parts[0].upper()} volta ao score mínimo geral.")
                else:
                    st["min_scores"][parts[0].upper()] = max(1, min(signals.MAXSCORE, int(parts[1])))
                    send(f"✅ {parts[0].upper()}: score mínimo {st['min_scores'][parts[0].upper()]}/{signals.MAXSCORE}.")
            except ValueError:
                send("Use assim: /gatilho 8  ou  /gatilho SP500 9")
        elif low.startswith("/filtro"):
            ps = low.split()[1:]
            nomes = {"vies": "vies", "viés": "vies", "killzone": "killzone", "noticias": "noticias", "notícias": "noticias"}
            if len(ps) == 2 and ps[0] in nomes and ps[1] in ("on", "off"):
                st["filters"][nomes[ps[0]]] = ps[1] == "on"
                send(f"✅ Filtro {nomes[ps[0]]}: " + ("ligado." if ps[1] == "on" else "desligado."))
            else:
                f = st["filters"]
                send("Filtros dos avisos automáticos:\n"
                     f"• viés: {'ligado' if f['vies'] else 'desligado'} (só a favor do viés de 1h)\n"
                     f"• killzone: {'ligado' if f['killzone'] else 'desligado'} (só dentro de killzone)\n"
                     f"• noticias: {'ligado' if f['noticias'] else 'desligado'} (não avisa perto de notícia de alto impacto)\n"
                     "Use: /filtro vies on")
        elif low.startswith("/silenciar") and arg:
            ps = text.split()[1:]
            try:
                h = float(ps[1].replace(",", ".")) if len(ps) > 1 else 4.0
                st["muted"][ps[0].upper()] = int(time.time() + h * 3600)
                send(f"🔇 {ps[0].upper()} silenciado por {h:g} h.")
            except ValueError:
                send("Use assim: /silenciar BTCUSD 4")
        elif low.startswith("/ativar") and arg:
            st["muted"].pop(arg, None)
            send(f"🔔 {arg} voltou a avisar.")
        elif low.startswith("/acompanhar") and arg:
            ps = text.lower().split()[1:]
            lado = {"compra": "alta", "venda": "baixa"}.get(ps[1]) if len(ps) > 1 else None
            start_tracking(st, text.split()[1].upper(), lado)
        elif low.startswith("/parar"):
            stop_tracking(st)
        elif low.startswith("/foco") and arg in ("ON", "OFF"):
            st["foco"] = arg == "ON"
            send("✅ Modo foco " + ("ligado: enquanto houver trade acompanhado, os outros avisos ficam em pausa."
                                    if st["foco"] else "desligado: os outros avisos continuam normalmente."))
        elif low.startswith("/trade"):
            if st.get("trade"):
                st["trade"]["msg_id"] = None
                refresh_panel(st, st["trade"], st["trade"]["entry_price"] or (st["trade"]["lo"] + st["trade"]["hi"]) / 2, time.time())
            else:
                send("Não há trade em acompanhamento. Use /acompanhar SP500 ou o botão 📌 do aviso.")
        elif low.startswith("/diario") or low.startswith("/diário"):
            send(journal.diary_text(st["journal"]))
        elif low.startswith("/estat"):
            send(journal.stats_text(st["journal"]))
        elif low.startswith("/resumo"):
            send(presession_text(st, "agora", time.time()))
        elif low.startswith("/backtest"):
            ps = text.split()
            if len(ps) < 2:
                send("Use assim: /backtest SP500   (opcional: score=9 rmin=1)")
            else:
                sym = ps[1].upper()
                kw = {k.lower(): v for k, v in (p.split("=", 1) for p in ps[2:] if "=" in p)}
                try:
                    thr = int(kw.get("score", st["min_scores"].get(sym, st["min_score"])))
                    rm = float(str(kw.get("rmin", st["rmin"])).replace(",", "."))
                except ValueError:
                    send("Use assim: /backtest SP500 score=9 rmin=1")
                    continue
                send(f"🧪 Rodando o backtest de {sym}. Leva alguns minutos, o resultado chega aqui.")
                c, fonte = datasrc.candles_for(sym, rng="60d", fallback=False)
                if not c:
                    send(f"Sem dados de 60 dias para {html.escape(sym)} (o backtest usa só o Yahoo).")
                else:
                    ent, info = backtest.run(sym, c, thr, st["filters"], rmin=rm)
                    send(backtest.report(sym, ent, info, thr, st["filters"], rmin=rm))
        elif low.startswith("/rmin") and arg:
            try:
                st["rmin"] = max(0.0, float(arg.replace(",", ".")))
                send("✅ Sem filtro de R mínimo." if not st["rmin"] else
                     f"✅ Só aviso (e só marco entrada) quando o TP1 render pelo menos {st['rmin']:g}R.")
            except ValueError:
                send("Use assim: /rmin 1   (0 desliga)")
        elif low.startswith("/be") and arg in ("ON", "OFF"):
            st["be"] = arg == "ON"
            send("✅ Breakeven " + ("ligado: depois do TP1, o acompanhamento passa a tratar o SL na entrada."
                                    if st["be"] else "desligado: o SL do plano vale até o fim."))
        elif low.startswith("/diagnostico") or low.startswith("/diagnóstico"):
            send(run_diagnostic(st))
        elif low in ("/start", "/ajuda", "ajuda"):
            send("👋 Olá! Eu sou o seu Informei pessoal.\n\n" + HELP)


def main():
    st = load_state()
    signals.N_TPS = st["n_tps"]
    for step in (handle_commands, check_trade, check_prices, check_dividends, check_cvm, check_signals, check_presession):
        try:
            step(st)
        except Exception as e:
            print(f"[{step.__name__}] erro: {e}")
            note_error(st, step.__name__, e)
    save_state(st)
    if st.get("trade"):
        live_loop(st)
        save_state(st)


if __name__ == "__main__":
    main()
