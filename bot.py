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

import signals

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
    return st


def save_state(st):
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


# ---------- telegram ----------
def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=params, timeout=30)
    r.raise_for_status()
    return r.json()


def send(text):
    for i in range(0, len(text), 4000):
        tg("sendMessage", chat_id=CHAT_ID, text=text[i:i + 4000],
           parse_mode="HTML", disable_web_page_preview=True)


def send_photo(png, caption=""):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                      data={"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
                      files={"photo": ("cartao.png", png, "image/png")}, timeout=60)
    r.raise_for_status()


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
    last = st["last_prices"]
    for sym in st["watchlist"]:
        q = get_quote(sym)
        if not q or q.get("regularMarketPrice") is None:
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
def candles_for(sym):
    key = sym.upper()
    if key in YAHOO:
        cands = YAHOO[key][0]
    elif key.startswith("YF:"):
        cands = [sym[3:]]
    elif re.fullmatch(r"[A-Z]{4}\d{1,2}", key):
        cands = [key + ".SA"]
    else:
        cands = [key]
    for y in cands:
        try:
            c = signals.fetch_candles(y)
            if len(c) >= 120:
                return c
        except Exception as e:
            print(f"[candles] {sym} ({y}): {e}")
    return None


def analyze_symbol(sym):
    c = candles_for(sym)
    return signals.analyze(c) if c else None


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
    """Avisa quando há confluência suficiente (ver should_scan para a cadência)."""
    now = time.time()
    if not st["signals_on"] or not should_scan(st, now):
        return
    st["last_signal_scan"] = int(now)
    for sym in st["watchlist"]:
        try:
            a = analyze_symbol(sym)
            if not a or a["stale"]:
                continue
            b = a["best"]
            if not b["gate"] or b["score"] < st["min_score"]:
                continue
            k = f"{sym}|{b['dir']}"
            if time.time() - st["signal_ts"].get(k, 0) < st["signal_cooldown_h"] * 3600:
                continue
            st["signal_ts"][k] = int(time.time())
            send_signal(st, sym, a, b["dir"])
        except Exception as e:
            print(f"[signals] {sym}: {e}")


def send_signal(st, sym, a, d, detalhe=False):
    """Manda o cartão em imagem; se falhar (ou estiver desligado), manda texto."""
    op = "COMPRA" if d == "alta" else "VENDA"
    if st["card_on"] and card:
        try:
            send_photo(card.render(sym, a, d), f"{'🔎' if detalhe else '🎯'} <b>{sym}</b> — {op} · {a['scores'][d]}/{signals.MAXSCORE}")
            if detalhe:
                send(signals.format_analysis(sym, a, "detalhe", d))
            return
        except Exception as e:
            print(f"[card] {sym}: {e}")
    send(signals.format_analysis(sym, a, "detalhe" if detalhe else "alerta", d))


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
HELP = ("Comandos:\n"
        "<b>atualização</b> — cotações agora\n"
        "/lista — sua lista e limites\n"
        "/add PETR4 — adicionar ativo (ou yf:SIMBOLO do Yahoo)\n"
        "/remover PETR4 — remover ativo\n"
        "/limite 0.5 — limite geral (0 = qualquer variação)\n"
        "/limite PETR4 1 — limite só desse ativo\n"
        "/limite PETR4 padrao — volta ao limite geral\n"
        "/intervalo 15 — minutos mínimos entre avisos do mesmo ativo\n\n"
        "<b>Gatilhos ICT</b>\n"
        "/sinais — ranking de confluência de toda a lista\n"
        "/analise SP500 — checklist completo de um ativo\n"
        "/gatilho 8 — score mínimo para o aviso automático\n"
        "/gatilhos on|off — liga/desliga os avisos automáticos\n"
        "/tps 3 — quantidade de alvos (TP) no plano, de 1 a 9\n"
        "/card on|off — cartão em imagem ou só texto")


def handle_commands(st):
    ups = tg("getUpdates", offset=st["last_update_id"] + 1, timeout=0).get("result", [])
    for u in ups:
        st["last_update_id"] = u["update_id"]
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
            try:
                st["min_score"] = max(1, min(signals.MAXSCORE, int(arg)))
                send(f"✅ Aviso automático quando o score for ≥ {st['min_score']}/{signals.MAXSCORE}.")
            except ValueError:
                send("Use assim: /gatilho 8")
        elif low in ("/start", "/ajuda", "ajuda"):
            send("👋 Olá! Eu sou o seu Informei pessoal.\n\n" + HELP)


def main():
    st = load_state()
    signals.N_TPS = st["n_tps"]
    for step in (handle_commands, check_prices, check_dividends, check_cvm, check_signals):
        try:
            step(st)
        except Exception as e:
            print(f"[{step.__name__}] erro: {e}")
    save_state(st)


if __name__ == "__main__":
    main()
