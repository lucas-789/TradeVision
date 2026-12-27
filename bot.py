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
    st.setdefault("quiet", None)
    st.setdefault("held", [])
    st.setdefault("notif", "essencial")
    st.setdefault("custo", 0.0)
    st.setdefault("smt", False)
    st.setdefault("seletivo", False)
    st.setdefault("calib", {})
    st.setdefault("real", [])
    st.setdefault("weekly", [])
    st.setdefault("muted", {})
    st.setdefault("filters", {"vies": False, "killzone": False, "noticias": False})
    st.setdefault("min_scores", {})
    st.setdefault("health", {})
    st.setdefault("fail_count", {})
    st.setdefault("presession", [])
    st.setdefault("news", {"ts": 0, "events": []})
    st["news"]["manual"] = news.manual_events(cfg.get("noticias_manuais"))
    journal.migrate(st["journal"])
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


# ---------- silêncio noturno ----------
def quiet_now(st, now):
    q = st.get("quiet")
    if not q:
        return False
    h = datetime.fromtimestamp(now, news.BRT).hour
    a, z = q
    return (a <= h < z) if a < z else (h >= a or h < z)


def hold(st, text):
    st["held"] = (st["held"] + [text])[-40:]


def notify(st, text, now=None):
    """Mensagem automática: fica retida durante o silêncio noturno."""
    if quiet_now(st, now or time.time()):
        hold(st, text)
    else:
        send(text)


def flush_held(st):
    if st["held"] and not quiet_now(st, time.time()):
        send("🌙 <b>Enquanto você estava em silêncio</b>\n\n" + "\n\n".join(st["held"][-25:]))
        st["held"] = []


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
    failed, linhas = [], []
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
        linhas.append(f"{'▲' if delta > 0 else '▼'} <b>{sym}</b> {pct(delta)} · {money(old, cur)} → <b>{money(price, cur)}</b>"
                      + (f" · dia {pct(dia)}" if dia is not None else ""))
    if linhas:
        notify(st, "📊 <b>Variações de preço</b>\n" + "\n".join(linhas))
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
PAIRS = {"SP500": "NASDAQ", "NASDAQ": "SP500", "XAUUSD": "XAGUSD", "XAGUSD": "XAUUSD",
         "BTCUSD": "ETHUSD", "ETHUSD": "BTCUSD"}  # pares correlatos para a divergência SMT


def get_candles(sym, cache):
    if sym not in cache:
        cache[sym] = datasrc.candles_for(sym)
    return cache[sym]


def analyze_with_partner(sym, c, cache):
    p = PAIRS.get(sym.upper())
    partner = None
    if p:
        pc, _ = get_candles(p, cache)
        if pc:
            partner = (p, pc)
    return signals.analyze(c, partner=partner, name=sym)


def analyze_symbol(sym):
    cache = {}
    c, fonte = get_candles(sym, cache)
    if not c:
        return None
    a = analyze_with_partner(sym, c, cache)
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


APLUS = {"score": 9, "rmin": 1.0, "n_min": 12, "margem": 0.05}  # critérios do modo seletivo (A+)


def aplus_status(st, sym, a, d, now):
    """Modo seletivo: lista o que falta para o setup ser A+ (vazio = aprovado)."""
    falta = []
    if a["scores"][d] < max(APLUS["score"], st["min_scores"].get(sym, st["min_score"])):
        falta.append(f"score {a['scores'][d]} abaixo de {APLUS['score']}")
    if a["bias"] != d:
        falta.append("viés de 1h não está a favor")
    if not a["kz"]:
        falta.append("fora de killzone")
    if journal.plan_r1(a, d) < APLUS["rmin"]:
        falta.append(f"TP1 abaixo de {APLUS['rmin']:g}R")
    if news.near(st, now):
        falta.append("notícia de alto impacto por perto")
    cal = st["calib"].get(sym)
    if not cal or cal["n"] < APLUS["n_min"]:
        falta.append(f"histórico de 60 dias insuficiente (n={cal['n'] if cal else 0}, mínimo {APLUS['n_min']})")
    elif cal["exp"] <= 0 or cal["tp1"] < cal["be"] + APLUS["margem"]:
        falta.append("histórico de 60 dias desfavorável nesse ativo")
    return falta


def check_signals(st):
    """Acompanha os avisos abertos (diário) e avisa novos gatilhos (ver should_scan para a cadência)."""
    now = time.time()
    if not st["signals_on"] or not should_scan(st, now):
        return
    st["last_signal_scan"] = int(now)
    news.refresh(st, now)
    open_syms = sorted({e["sym"] for e in st["journal"] if not e["closed"]})
    syms = list(dict.fromkeys(st["watchlist"] + open_syms))
    failed, linhas, cache = [], [], {}
    for sym in syms:
        try:
            c, fonte = get_candles(sym, cache)
            if not c:
                failed.append(sym)
                st["fail_count"][sym] = st["fail_count"].get(sym, 0) + 1
                if st["fail_count"][sym] == 8:
                    send(f"⚠️ <b>{sym}</b> está sem dados há 8 varreduras seguidas. O símbolo pode estar errado "
                         f"ou a fonte não cobre esse ativo. Se quiser tirar da lista: /remover {sym}")
                continue
            st["fail_count"][sym] = 0
            a = analyze_with_partner(sym, c, cache)
            for e in [e for e in st["journal"] if e["sym"] == sym and not e["closed"]]:
                for ev in journal.evaluate(e, c, a, now=now, rmin=st["rmin"], be=st["be"]):
                    if not focus_sym(st) and (st["notif"] == "completo" or journal.essential(e, ev)):
                        linhas.append(journal.line(e, ev))
            if sym not in st["watchlist"] or st["muted"].get(sym, 0) > now or focus_sym(st):
                continue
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
            aviso = news.warning(st, now)
            if st["seletivo"]:
                if aplus_status(st, sym, a, d, now):
                    continue
                cal = st["calib"][sym]
                aviso = (f"⭐ A+ · histórico 60d (n={cal['n']}): TP1 {cal['tp1'] * 100:.0f}% · médio "
                         + f"{cal['exp']:+.2f}R".replace(".", ",") + (aviso and f"\n{aviso}"))
            st["signal_ts"][k] = int(now)
            st["journal"].append(journal.new_entry(sym, a, d, ts=now))
            if quiet_now(st, now):
                p = a["plans"][d]
                hold(st, f"🎯 <b>{sym}</b> {'compra' if d == 'alta' else 'venda'} {a['scores'][d]}/{signals.MAXSCORE} "
                         f"às {datetime.fromtimestamp(now, news.BRT):%H:%M}: entrada {signals.fmtp(p['entry_lo'])}–{signals.fmtp(p['entry_hi'])} "
                         f"· SL {signals.fmtp(p['sl'])} · TP1 {signals.fmtp(p['tps'][0][0])} (use /analise {sym})")
            else:
                send_signal(st, sym, a, d, aviso=aviso)
        except Exception as e:
            print(f"[signals] {sym}: {e}")
    if linhas:
        notify(st, "📒 <b>Acompanhamento dos avisos</b>\n" + "\n".join(linhas), now)
    st["journal"] = st["journal"][-journal.MAX_ENTRIES:]
    report_health(st, "candles", failed, len(syms), "candles de 15 min")


def check_calib(st):
    """Modo seletivo: calibra UM ativo por execução, com um backtest de 60 dias nas regras A+."""
    if not st["seletivo"] or st.get("trade"):
        return
    now = time.time()
    due = [s for s in st["watchlist"] if now - st["calib"].get(s, {}).get("ts", 0) > 24 * 3600]
    if not due:
        return
    sym = due[0]
    c, _ = datasrc.candles_for(sym, rng="60d", fallback=False)
    if not c:
        st["calib"][sym] = {"ts": int(now) - 20 * 3600, "n": 0, "tp1": 0, "exp": 0, "be": 1, "avg_r1": 0}
        return
    p = PAIRS.get(sym.upper())
    pc = datasrc.candles_for(p, rng="60d", fallback=False)[0] if p else None
    ent, info = backtest.run(sym, c, max(APLUS["score"], st["min_scores"].get(sym, st["min_score"])),
                             {"vies": True, "killzone": True}, budget_s=100, rmin=APLUS["rmin"], be=st["be"],
                             partner=pc, pname=p or "")
    sm = journal.summary(ent, st["custo"])
    st["calib"][sym] = {"ts": int(now), "n": sm["n"], "tp1": sm["tp1"], "exp": sm["exp"], "be": sm["be"], "avg_r1": sm["avg_r1"]}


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
    prox = news.next_event(st, now)
    noticia = ""
    if prox:
        mins = int((prox["t"] - now) / 60)
        quando = f"em {mins} min" if mins < 90 else f"em {mins // 60}h{mins % 60:02d}"
        noticia = f"📰 Próxima notícia de alto impacto: {prox['title']} ({prox['cur']}) às {datetime.fromtimestamp(prox['t'], news.BRT):%H:%M}, {quando}"
    text = trade.panel(tr, price, now, be=st["be"], foco=st["foco"], noticia=noticia)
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


def trade_news(st, tr, now):
    """Notícias de alto impacto durante o acompanhamento: aviso antes e quando sai."""
    news.refresh(st, now)
    tr.setdefault("news_warned", [])
    for e in news._all(st):
        if e["cur"] != "USD":
            continue
        key = f"{e['t']}|{e['title']}"
        mins = (e["t"] - now) / 60
        hm = datetime.fromtimestamp(e["t"], news.BRT).strftime("%H:%M")
        if 0 < mins <= 45 and "pre|" + key not in tr["news_warned"]:
            tr["news_warned"].append("pre|" + key)
            send(f"📰 <b>Notícia de alto impacto em {int(mins)} min</b>: {e['title']} ({e['cur']}) às {hm} (Brasília). "
                 f"O preço de {tr['sym']} pode oscilar forte; revise o SL e a decisão de ficar posicionado.")
        elif -10 <= mins <= 0 and "out|" + key not in tr["news_warned"]:
            tr["news_warned"].append("out|" + key)
            send(f"📰 <b>Saiu agora</b>: {e['title']} ({e['cur']}) às {hm}. Movimento brusco possível nos próximos minutos em {tr['sym']}.")


def real_rec(st, tr, create=False):
    rec = next((r for r in st["real"] if r["id"] == tr["ts"]), None)
    if not rec and create:
        rec = {"id": tr["ts"], "sym": tr["sym"], "dir": tr["dir"], "entrada": tr["entry_price"], "ts_in": int(time.time()),
               "sl": tr["sl"], "tps": tr["tps"], "saida": None, "ts_out": None, "r": None, "motivo": None}
        st["real"] = (st["real"] + [rec])[-300:]
    return rec


def close_real(st, tr, price, motivo, now):
    rec = real_rec(st, tr)
    if rec and rec["saida"] is None and rec["entrada"]:
        risk = abs(rec["entrada"] - rec["sl"])
        rec["saida"], rec["ts_out"], rec["motivo"] = price, int(now), motivo
        rec["r"] = ((price - rec["entrada"]) if rec["dir"] == "alta" else (rec["entrada"] - price)) / risk if risk else 0.0
        return rec["r"]
    return None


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
    for ev in trade.step(tr, c, a, now, rmin=st["rmin"], be=st["be"], live=True):
        txt = trade.event_text(tr, ev)
        if ev["k"] == "entry":
            aviso = news.warning(st, now)
            txt += f"\n\n{aviso}" if aviso else ""
        send(txt)
    if tr["stage"] != "fim":
        trade_news(st, tr, now)
    elif tr["closed"] in ("sl", "tp_final"):
        preco = trade._sl(tr, st["be"]) if tr["closed"] == "sl" else tr["tps"][-1]
        r = close_real(st, tr, preco, "automática (SL/TP)", now)
        if r is not None:
            send(f"📓 Seu trade real em {tr['sym']} foi encerrado automaticamente: " + f"{r:+.2f}R".replace(".", ",") + ".")
    refresh_panel(st, tr, c[-1]["c"], now)
    if tr["stage"] == "fim":
        st["trades_done"] = (st["trades_done"] + [{"sym": tr["sym"], "dir": tr["dir"], "closed": tr["closed"],
                                                   "tp": tr["tp"], "ts": tr["ts"]}])[-50:]
        st["trade"] = None


def cmd_entrei(st, txt):
    tr = st.get("trade")
    if not tr:
        send("Não há trade em acompanhamento. Use /acompanhar SP500 (ou o botão 📌) e depois /entrei.")
        return
    now = time.time()
    c, _ = datasrc.candles_for(tr["sym"])
    try:
        price = float(txt.replace(",", ".")) if txt else (c[-1]["c"] if c else None)
    except ValueError:
        price = None
    if price is None:
        send("Use assim: /entrei 3625  (ou só /entrei para usar o preço atual)")
        return
    if tr["stage"] == "aguardando":
        tr.update(stage="ativo", entry_ts=int(now), entry_why="entrada marcada por você", last_ts=int(now) - int(now) % 900)
    tr["entry_price"] = price
    rec = real_rec(st, tr, create=True)
    rec["entrada"], rec["ts_in"] = price, int(now)
    send(f"✅ Entrada real registrada em <b>{tr['sym']}</b>: {signals.fmtp(price)}. "
         "Daqui em diante os alvos e o R do painel são contados a partir dela.")
    refresh_panel(st, tr, c[-1]["c"] if c else price, now)


def cmd_sai(st, txt):
    tr = st.get("trade")
    if not tr:
        send("Não há trade em acompanhamento.")
        return
    now = time.time()
    c, _ = datasrc.candles_for(tr["sym"])
    try:
        price = float(txt.replace(",", ".")) if txt else (c[-1]["c"] if c else None)
    except ValueError:
        price = None
    if price is None:
        send("Use assim: /sai 3640  (ou só /sai para usar o preço atual)")
        return
    if not tr["entry_price"]:
        send("Você ainda não registrou entrada. Use /entrei primeiro, ou /parar para só encerrar o acompanhamento.")
        return
    rec = real_rec(st, tr, create=True)
    r = close_real(st, tr, price, "manual", now)
    stop_tracking(st, "saida_manual")
    if r is not None:
        send("📓 Trade real registrado: " + f"{r:+.2f}R".replace(".", ",") + f" ({signals.fmtp(rec['entrada'])} → {signals.fmtp(price)}). Veja /relatorio.")


def relatorio_text(st, dias=7):
    now = time.time()
    corte = now - dias * 86400
    reais = [r for r in st["real"] if r["ts_in"] >= corte and r["r"] is not None]
    L = [f"📓 <b>Relatório dos últimos {dias} dias</b>", ""]
    if reais:
        rs = [r["r"] for r in reais]
        L += [f"<b>Seus trades reais</b>: {len(reais)} · ganhos {sum(1 for x in rs if x > 0)} · perdas {sum(1 for x in rs if x <= 0)}",
              "Total: " + f"{sum(rs):+.2f}R · médio {sum(rs) / len(rs):+.2f}R".replace(".", ",")]
        L += [f"• {r['sym']} {'compra' if r['dir'] == 'alta' else 'venda'}: " + f"{r['r']:+.2f}R".replace(".", ",") + f" ({r['motivo']})"
              for r in reais[-8:]]
    else:
        L.append("<b>Seus trades reais</b>: nenhum registrado (use /acompanhar, /entrei e /sai).")
    ent = [e for e in st["journal"] if e["ts"] >= corte]
    L.append("")
    if ent:
        fech = [e for e in ent if e["closed"]]
        sm = journal.summary(fech, st["custo"])
        L.append(f"<b>Avisos do bot</b>: {len(ent)} · com entrada confirmada {sm['n']}"
                 + (f" · TP1 {sm['tp1'] * 100:.0f}% · médio " + f"{sm['exp']:+.2f}R".replace(".", ",") if sm["n"] else ""))
    else:
        L.append("<b>Avisos do bot</b>: nenhum no período.")
    L.append("\n<i>Leitura dos seus próprios números, não é recomendação.</i>")
    return "\n".join(L)


def check_weekly(st):
    ny = datetime.fromtimestamp(time.time(), news.BRT)
    key = f"{ny.isocalendar()[0]}-{ny.isocalendar()[1]}"
    if ny.weekday() == 6 and ny.hour >= 12 and key not in st["weekly"]:
        st["weekly"] = (st["weekly"] + [key])[-6:]
        send(relatorio_text(st, 7))


def risco_text(st, valor, sym=None):
    tr = st.get("trade")
    if tr and (not sym or tr["sym"] == sym):
        ref, sl, nome, d = tr["entry_price"] or (tr["lo"] + tr["hi"]) / 2, tr["sl"], tr["sym"], tr["dir"]
    else:
        es = [e for e in st["journal"] if not sym or e["sym"] == sym]
        if not es:
            return "Não achei um aviso para calcular. Use /risco 100 SP500 depois de um aviso, ou com um trade em acompanhamento."
        e = es[-1]
        ref, sl, nome, d = e["entry_price"] or (e["lo"] + e["hi"]) / 2, e["sl"], e["sym"], e["dir"]
    dist = abs(ref - sl)
    if not dist:
        return "A distância até o SL é zero, não dá para calcular."
    signals._DEC[0] = 4 if ref < 10 else 2
    qtd = valor / dist
    return (f"🧮 <b>{nome} {'compra' if d == 'alta' else 'venda'}</b>: entrada de referência {signals.fmtp(ref)}, SL {signals.fmtp(sl)} "
            f"(distância {signals.fmtp(dist)}).\nPara arriscar {valor:g}: tamanho ≈ <b>{f"{qtd:.4g}".replace(".", ",")}</b> unidades do ativo "
            f"(valor / distância). Confira o valor do ponto ou do contrato e a moeda na sua corretora; o cálculo não converte moedas.")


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
        "/entrei [preço] · /sai [preço] — registra sua entrada e saída reais · /risco 100 — tamanho da posição\n\n"
        "<b>Qualidade e conforto</b>\n"
        "/seletivo on|off — só avisos A+ (histórico favorável) · /seletivo mostra a calibração\n"
        "/silencio 22-6 — retém os avisos nesse horário (Brasília) · /silencio off\n"
        "/notificacoes essencial|completo · /custo 0.03 — custo por operação · /smt on|off — SMT conta no score\n\n"
        "<b>Resultados</b>\n"
        "/relatorio [dias] — seus trades reais e os avisos do bot\n"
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
        elif low.startswith("/entrei"):
            cmd_entrei(st, text.split(maxsplit=1)[1] if len(text.split()) > 1 else "")
        elif low.startswith("/sai"):
            cmd_sai(st, text.split(maxsplit=1)[1] if len(text.split()) > 1 else "")
        elif low.startswith("/risco") and arg:
            ps = text.split()[1:]
            try:
                send(risco_text(st, float(ps[0].replace(",", ".")), ps[1].upper() if len(ps) > 1 else None))
            except ValueError:
                send("Use assim: /risco 100  ou  /risco 100 XAUUSD")
        elif low.startswith("/relatorio") or low.startswith("/relatório"):
            send(relatorio_text(st, int(arg) if arg.isdigit() else 7))
        elif low.startswith("/silencio") or low.startswith("/silêncio"):
            if arg == "OFF":
                st["quiet"] = None
                send("🔔 Silêncio noturno desligado.")
            else:
                try:
                    h1, h2 = (int(x) for x in arg.replace("H", "").split("-"))
                    assert 0 <= h1 <= 23 and 0 <= h2 <= 23 and h1 != h2
                    st["quiet"] = [h1, h2]
                    send(f"🌙 Silêncio das {h1}h às {h2}h (Brasília). Os avisos automáticos ficam retidos e chegam num resumo só quando acabar. "
                         "Mensagens do trade acompanhado e respostas aos seus comandos continuam normais.")
                except Exception:
                    send("Use assim: /silencio 22-6   (ou /silencio off)")
        elif low.startswith("/notificacoes") or low.startswith("/notificações"):
            if arg.lower() in ("essencial", "completo"):
                st["notif"] = arg.lower()
                send(f"✅ Acompanhamento dos avisos: {st['notif']}"
                     + (" (só TP1, TP final, SL e expiração)." if st["notif"] == "essencial" else " (inclui entrada confirmada, varredura perdida e não executados)."))
            else:
                send(f"Modo atual: {st['notif']}. Use /notificacoes essencial ou /notificacoes completo.")
        elif low.startswith("/custo") and arg:
            try:
                st["custo"] = max(0.0, float(arg.replace(",", ".")))
                send(f"✅ Custo por operação (ida e volta): {str(st['custo']).replace('.', ',')}% do preço. Entra nas estatísticas e no backtest como 'líquido'.")
            except ValueError:
                send("Use assim: /custo 0.03   (0 desliga)")
        elif low.startswith("/smt") and arg in ("ON", "OFF"):
            st["smt"] = arg == "ON"
            signals.set_smt(st["smt"])
            send("✅ SMT " + ("conta 1 ponto no score (máximo agora " + str(signals.MAXSCORE) + ")." if st["smt"]
                              else "volta a ser só informativo (0 ponto)."))
        elif low.startswith("/seletivo"):
            if arg in ("ON", "OFF"):
                st["seletivo"] = arg == "ON"
                send("⭐ Modo seletivo " + ("ligado: só chegam avisos A+ (score alto, viés e killzone a favor, TP1 ≥ 1R, sem notícia, e "
                                             "ativo com histórico de 60 dias favorável). A calibração leva alguns minutos por ativo."
                                             if st["seletivo"] else "desligado."))
            else:
                L = [f"⭐ Modo seletivo: {'ligado' if st['seletivo'] else 'desligado'}", ""]
                for s_ in st["watchlist"]:
                    cal = st["calib"].get(s_)
                    if not cal:
                        L.append(f"⏳ {s_}: ainda não calibrado")
                    elif cal["n"] < APLUS["n_min"]:
                        L.append(f"⚪ {s_}: histórico insuficiente (n={cal['n']})")
                    elif cal["exp"] > 0 and cal["tp1"] >= cal["be"] + APLUS["margem"]:
                        L.append(f"✅ {s_}: n={cal['n']} · TP1 {cal['tp1'] * 100:.0f}% (empate {cal['be'] * 100:.0f}%) · médio " + f"{cal['exp']:+.2f}R".replace(".", ","))
                    else:
                        L.append(f"⛔ {s_}: n={cal['n']} · TP1 {cal['tp1'] * 100:.0f}% (empate {cal['be'] * 100:.0f}%) · médio " + f"{cal['exp']:+.2f}R".replace(".", ","))
                send("\n".join(L) + "\n\nHistórico = backtest de 60 dias com as regras A+; não garante o futuro.")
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
                    p_ = PAIRS.get(sym)
                    pc = datasrc.candles_for(p_, rng="60d", fallback=False)[0] if p_ else None
                    ent, info = backtest.run(sym, c, thr, st["filters"], rmin=rm, be=st["be"], partner=pc, pname=p_ or "")
                    send(backtest.report(sym, ent, info, thr, st["filters"], rmin=rm, custo=st["custo"]))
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
    signals.set_smt(st["smt"])
    for step in (handle_commands, flush_held, check_trade, check_prices, check_dividends, check_cvm, check_signals, check_presession,
                 check_weekly, check_calib):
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
