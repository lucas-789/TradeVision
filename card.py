"""Cartão em imagem (PNG) do gatilho: gráfico de 15m com zonas, entrada, SL e TPs."""
import io
import textwrap
from datetime import datetime
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from signals import LABELS, MAXSCORE, fmtp, pct_from

BRT = ZoneInfo("America/Sao_Paulo")
BG, PANEL, TXT, DIM = "#0b0e14", "#131a26", "#e8ecf3", "#7d8798"
LIME, GREEN, RED, BLUE, GOLD, VIOLET = "#c6f26b", "#2dd4a0", "#ff5d73", "#5b9dff", "#f5b84b", "#b78bff"
KIND_COLOR = {"fvg": BLUE, "ob": GOLD, "breaker": VIOLET}
KIND_NAME = {"fvg": "FVG", "ob": "OB", "breaker": "BRK"}
SHOW_VOLUME_CHART = False  # True = barras de volume embaixo do gráfico (o volume segue nas confluências)


def _spread(ys, gap, lo, hi):
    """Afasta rótulos que se sobrepõem (mantém a ordem)."""
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    out = list(ys)
    for a, b in zip(order, order[1:]):
        if out[b] - out[a] < gap:
            out[b] = out[a] + gap
    return [min(max(v, lo), hi) for v in out]


def render(sym, a, d):
    cs, off = a["candles"], a["cstart"]
    n = len(cs)
    p = a["plans"][d]
    buy = d == "alta"
    accent = GREEN if buy else RED

    fig = plt.figure(figsize=(10.8, 11.6), dpi=100, facecolor=BG)
    has_vol = SHOW_VOLUME_CHART and sum(x["v"] for x in cs) > 0  # ouro, câmbio e vários índices vêm sem volume
    rows = [0.85, 4.5, 1.15, 3.9] if has_vol else [0.85, 5.6, 3.9]
    gs = fig.add_gridspec(len(rows), 1, height_ratios=rows, hspace=0.08,
                          left=0.045, right=0.955, top=0.975, bottom=0.02)
    axh, ax = fig.add_subplot(gs[0]), fig.add_subplot(gs[1])
    axv = fig.add_subplot(gs[2], sharex=ax) if has_vol else None
    axp = fig.add_subplot(gs[-1])

    # ---------------- cabeçalho
    axh.axis("off"); axh.set_xlim(0, 1); axh.set_ylim(0, 1)
    axh.text(0.0, 0.60, sym, color=TXT, fontsize=30, fontweight="bold", va="center")
    axh.text(0.0 + 0.012 * (len(sym) + 2) + 0.17, 0.60, "COMPRA" if buy else "VENDA", color=BG, fontsize=15,
             fontweight="bold", va="center",
             bbox=dict(boxstyle="round,pad=0.45", fc=accent, ec="none"))
    axh.text(1.0, 0.66, fmtp(a["price"]), color=TXT, fontsize=24, fontweight="bold", ha="right", va="center")
    axh.text(1.0, 0.22, f"score {a['scores'][d]}/{MAXSCORE}", color=LIME, fontsize=14, fontweight="bold",
             ha="right", va="center")
    when = datetime.fromtimestamp(cs[-1]["t"], BRT).strftime("%d/%m %H:%M")
    axh.text(0.0, 0.14, f"Gatilho ICT · 15m / 1h · {when} (Brasília)"
             + (f" · killzone {a['kz']}" if a["kz"] else ""), color=DIM, fontsize=11, va="center")

    # ---------------- gráfico
    ax.set_facecolor(BG)
    lo, hi = min(x["l"] for x in cs), max(x["h"] for x in cs)
    must = [p["sl"], p["entry_lo"], p["entry_hi"]] + [t for t, _ in p["tps"][:1]]
    ymin, ymax = min(lo, *must), max(hi, *must)
    pad = (ymax - ymin) * 0.09
    ymin, ymax = ymin - pad, ymax + pad
    ax.set_xlim(-1, n + 23)
    ax.set_ylim(ymin, ymax)

    # níveis de liquidez (linhas pontilhadas)
    last_lab = None
    for nome, price, kind in sorted(a["levels"], key=lambda l: l[1]):
        if ymin < price < ymax:
            ax.axhline(price, color=DIM, lw=0.8, ls=(0, (2, 3)), alpha=0.7, zorder=1)
            if last_lab is None or price - last_lab > (ymax - ymin) * 0.03:
                ax.text(0.2, price, f" {nome} {fmtp(price)}", color=DIM, fontsize=8, va="bottom", zorder=2)
                last_lab = price

    # zonas (FVG / OB / Breaker) do lado do trade
    for kind, zs in a["zones"].items():
        for z in zs:
            if z["dir"] != d:
                continue
            x0 = max(0, z.get("idx", 0) - off)
            ax.add_patch(Rectangle((x0, z["lo"]), n - x0 + 1, z["hi"] - z["lo"], fc=KIND_COLOR[kind],
                                   ec=KIND_COLOR[kind], lw=0.8, alpha=0.20, zorder=1))
            ax.text(x0 + 0.3, z["hi"], KIND_NAME[kind], color=KIND_COLOR[kind], fontsize=9,
                    fontweight="bold", va="bottom", zorder=3)
    ote = a.get("ote")
    if ote and ote["dir"] == d and ote["in_ote"]:
        ax.add_patch(Rectangle((0, ote["ote_lo"]), n + 1, ote["ote_hi"] - ote["ote_lo"], fc="none",
                               ec=LIME, lw=0.9, ls=(0, (4, 3)), alpha=0.8, zorder=1))
        ax.text(n + 0.5, ote["ote_hi"], "OTE", color=LIME, fontsize=8, va="bottom")

    # velas
    for i, x in enumerate(cs):
        col = GREEN if x["c"] >= x["o"] else RED
        ax.plot([i, i], [x["l"], x["h"]], color=col, lw=1.1, zorder=3)
        ax.add_patch(Rectangle((i - 0.33, min(x["o"], x["c"])), 0.66, max(abs(x["c"] - x["o"]), (ymax - ymin) * 0.0015),
                               fc=col, ec=col, zorder=4))

    # varreduras de liquidez válidas
    for s in a["sweeps"]:
        k = s["k"] - off
        if s["dir"] == d and s["valid"] and 0 <= k < n:
            ax.scatter([k], [s["ext"]], marker="x", s=70, color=LIME, zorder=6, lw=2)
            ax.annotate("sweep", (k, s["ext"]), xytext=(0, -12 if buy else 12), textcoords="offset points",
                        color=LIME, fontsize=8, ha="center", va="top" if buy else "bottom")

    # plano de referência (entrada, SL, TPs)
    xe = n + 21
    ax.add_patch(Rectangle((n - 1, p["entry_lo"]), 1.8, max(p["entry_hi"] - p["entry_lo"], (ymax - ymin) * 0.004),
                           fc=LIME, ec=LIME, alpha=0.22, lw=1, zorder=2))
    labels = [("Entrada " + (fmtp(p["entry_lo"]) if abs(p["entry_hi"] - p["entry_lo"]) < 1e-12
                             else f"{fmtp(p['entry_lo'])}–{fmtp(p['entry_hi'])}"), (p["entry_lo"] + p["entry_hi"]) / 2, LIME)]
    ax.hlines(p["sl"], n - 1, n + 0.6, color=RED, lw=2, zorder=2)
    labels.append((f"SL {fmtp(p['sl'])} ({pct_from(a['price'], p['sl'])})", p["sl"], RED))
    for i, (t, src) in enumerate(p["tps"], 1):
        r = abs(t - p["mid"]) / p["risk"] if p["risk"] else 0
        rtxt = ">10R" if r > 10 else f"{r:.1f}R".replace(".", ",")
        if ymin < t < ymax:
            ax.hlines(t, n - 1, n + 0.6, color=GREEN, lw=2, zorder=2)
        labels.append((f"TP{i} {fmtp(t)} ({rtxt})", t, GREEN))
    shown = [(txt, y, c) for txt, y, c in labels if ymin < y < ymax]
    ys = _spread([y for _, y, _ in shown], (ymax - ymin) * 0.034, ymin + pad * 0.3, ymax - pad * 0.3)
    for (txt, y0, col), y in zip(shown, ys):
        ax.text(n + 1.1, y, txt, color=col, fontsize=9.5, fontweight="bold", va="center", zorder=7)
    off_screen = [txt for txt, y, _ in labels if not (ymin < y < ymax)]
    if off_screen:
        ax.text(n + 1.1, ymax - pad * 0.15, "▲ " + " · ".join(t.split(" (")[0] for t in off_screen) if buy else
                "▼ " + " · ".join(t.split(" (")[0] for t in off_screen),
                color=GREEN, fontsize=8.5, va="top")

    # ---------------- volume (barras; destaque nas velas >= 1,3x a média das 20 anteriores)
    if axv is not None:
        axv.set_facecolor(BG)
        means = []
        for i in range(n):
            prev = [x["v"] for x in cs[max(0, i - 20):i]]
            means.append(sum(prev) / len(prev) if prev else 0)
        for i, x in enumerate(cs):
            hot = i >= 5 and means[i] > 0 and x["v"] >= 1.3 * means[i]
            col = GREEN if x["c"] >= x["o"] else RED
            axv.bar(i, x["v"], width=0.66, color=col, alpha=1.0 if hot else 0.38,
                    edgecolor=LIME if hot else "none", linewidth=1.2 if hot else 0, zorder=3)
        axv.plot(range(n), means, color=DIM, lw=1, ls=(0, (2, 2)), zorder=4)
        axv.set_ylim(0, max(x["v"] for x in cs) * 1.18)
        axv.set_yticks([])
        axv.text(0.2, axv.get_ylim()[1] * 0.93, "VOLUME", color=DIM, fontsize=8.5, fontweight="bold", va="top")
        rv = a.get("rvol")
        if rv:
            axv.text(n + 1.1, axv.get_ylim()[1] * 0.60, "vol. relativo " + f"{rv:.1f}".replace(".", ",") + "x",
                     color=LIME if rv >= 1.3 else DIM, fontsize=9.5, fontweight="bold", va="center")
        axv.grid(color="#1b2331", lw=0.6, alpha=0.9, axis="x")
        for sp in axv.spines.values():
            sp.set_color("#1b2331")
        axv.tick_params(axis="x", length=0)
        ax.tick_params(labelbottom=False)

    ticks = list(range(0, n, 12))
    axt = axv if axv is not None else ax
    axt.set_xticks(ticks)
    axt.set_xticklabels([datetime.fromtimestamp(cs[i]["t"], BRT).strftime("%H:%M") for i in ticks],
                        color=DIM, fontsize=9)
    axt.tick_params(axis="x", colors=DIM)
    ax.yaxis.tick_left()
    ax.tick_params(axis="y", colors=DIM, labelsize=9)
    ax.tick_params(axis="x", length=0)
    ax.grid(color="#1b2331", lw=0.6, alpha=0.9)
    for sp in ax.spines.values():
        sp.set_color("#1b2331")

    # ---------------- painel inferior
    axp.set_facecolor(PANEL); axp.set_xlim(0, 1); axp.set_ylim(0, 1)
    axp.set_xticks([]); axp.set_yticks([])
    for sp in axp.spines.values():
        sp.set_color("#1b2331")
    axp.text(0.03, 0.93, "CONFLUÊNCIAS", color=DIM, fontsize=10, fontweight="bold", va="center")
    checks = a["checks"][d]
    for i, t in enumerate(checks):
        y = 0.83 - i * 0.0715
        ok = t[1]
        axp.text(0.03, y, "✔" if ok else "–", color=GREEN if ok else "#46506a", fontsize=11, va="center",
                 fontweight="bold")
        txt = textwrap.shorten(t[2], 58, placeholder="…")
        axp.text(0.065, y, txt, color=TXT if ok else "#5d677d", fontsize=10, va="center")

    axp.plot([0.585, 0.585], [0.06, 0.96], color="#1b2331", lw=1)
    axp.text(0.61, 0.93, "PLANO DE REFERÊNCIA", color=DIM, fontsize=10, fontweight="bold", va="center")
    ent = fmtp(p["entry_lo"]) if abs(p["entry_hi"] - p["entry_lo"]) < 1e-12 else f"{fmtp(p['entry_lo'])} – {fmtp(p['entry_hi'])}"
    rows = [("Entrada", ent, LIME), ("SL", f"{fmtp(p['sl'])}  ({pct_from(a['price'], p['sl'])})", RED)]
    for i, (t, src) in enumerate(p["tps"], 1):
        r = abs(t - p["mid"]) / p["risk"] if p["risk"] else 0
        rtxt = ">10R" if r > 10 else f"{r:.1f}R".replace(".", ",")
        rows.append((f"TP{i}", f"{fmtp(t)}  ({pct_from(a['price'], t)} · {rtxt})", GREEN))
    for i, (k, v, col) in enumerate(rows[:10]):
        y = 0.83 - i * 0.0715
        axp.text(0.61, y, k, color=col, fontsize=10.5, fontweight="bold", va="center")
        axp.text(0.70, y, v, color=TXT, fontsize=10.5, va="center")
    y = 0.83 - min(len(rows), 10) * 0.0715
    if p["tps"] and p["risk"] and abs(p["tps"][0][0] - p["mid"]) < p["risk"]:
        axp.text(0.61, y, "⚠ TP1 abaixo de 1R", color=GOLD, fontsize=10, va="center")
    axp.text(0.5, 0.025, "Leitura mecânica de preço · não é recomendação · confirme com a sua análise",
             color=DIM, fontsize=9, ha="center", va="center")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()
