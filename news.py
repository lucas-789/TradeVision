"""Calendário de notícias de alto impacto (feed gratuito do Forex Factory via faireconomy).
Se o feed falhar, o bot segue sem o aviso. Também aceita eventos manuais no config.json."""
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
BRT = ZoneInfo("America/Sao_Paulo")
REFRESH_S = 6 * 3600


def manual_events(cfg_list):
    out = []
    for m in cfg_list or []:
        try:
            t = datetime.strptime(m["quando"], "%Y-%m-%d %H:%M").replace(tzinfo=BRT).timestamp()
            out.append({"t": int(t), "title": m.get("titulo", "Notícia"), "cur": m.get("moeda", "USD")})
        except Exception as e:
            print(f"[news] evento manual inválido {m}: {e}")
    return out


def refresh(st, now):
    n = st["news"]
    if now - n["ts"] < REFRESH_S:
        return
    n["ts"] = int(now)  # não insiste a cada execução se falhar
    try:
        r = requests.get(FEED, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.raise_for_status()
        ev = []
        for x in r.json():
            if x.get("impact") != "High":
                continue
            try:
                ev.append({"t": int(datetime.fromisoformat(x["date"]).timestamp()),
                           "title": x.get("title", ""), "cur": x.get("country", "")})
            except Exception:
                continue
        n["events"] = ev
        print(f"[news] {len(ev)} eventos de alto impacto")
    except Exception as e:
        print(f"[news] {e}")


def _all(st):
    return st["news"]["events"] + st["news"].get("manual", [])


def near(st, now, before_min=45, after_min=20):
    return [e for e in _all(st) if e["cur"] == "USD" and e["t"] - before_min * 60 <= now <= e["t"] + after_min * 60]


def warning(st, now):
    evs = near(st, now)
    if not evs:
        return ""
    e = min(evs, key=lambda x: abs(x["t"] - now))
    mins = int((e["t"] - now) / 60)
    quando = f"em {mins} min" if mins >= 0 else f"há {-mins} min"
    return f"⚠️ Notícia de alto impacto: {e['title']} ({e['cur']}) às {datetime.fromtimestamp(e['t'], BRT):%H:%M} (Brasília), {quando}."


def today_list(st, now):
    d = datetime.fromtimestamp(now, BRT).date()
    ev = [e for e in _all(st) if e["cur"] == "USD" and datetime.fromtimestamp(e["t"], BRT).date() == d]
    return sorted(ev, key=lambda e: e["t"])


def next_event(st, now, horizon_h=8):
    evs = [e for e in _all(st) if e["cur"] == "USD" and 0 <= e["t"] - now <= horizon_h * 3600]
    return min(evs, key=lambda e: e["t"]) if evs else None
