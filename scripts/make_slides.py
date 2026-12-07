#!/usr/bin/env python3
"""Builds docs/Migr-Ova.pptx (5 slides). Every number comes from reports/samples/."""

from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt
from lxml import etree

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "Migr-Ova.pptx"

BG = RGBColor(0xFA, 0xF8, 0xF4)       # warm off-white
INK = RGBColor(0x1E, 0x29, 0x3B)      # slate
MUTED = RGBColor(0x64, 0x74, 0x8B)
LINE = RGBColor(0xD6, 0xD3, 0xCC)
CARD = RGBColor(0xFF, 0xFF, 0xFF)
TEAL = RGBColor(0x0F, 0x76, 0x6E)
TEAL_LT = RGBColor(0xD9, 0xEF, 0xEC)
RUST = RGBColor(0xC2, 0x41, 0x0C)
RUST_LT = RGBColor(0xFB, 0xE4, 0xD8)
AMBER_LT = RGBColor(0xFD, 0xF1, 0xD6)
SLATE_LT = RGBColor(0xE8, 0xEC, 0xF1)
FONT = "Segoe UI"
FONT_B = "Segoe UI Semibold"

prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
BLANK = prs.slide_layouts[6]


# ----------------------------------------------------------------- helpers

def new_slide(n: int, kicker: str, title: str):
    s = prs.slides.add_slide(BLANK)
    s.background.fill.solid()
    s.background.fill.fore_color.rgb = BG
    bar = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.6), Inches(0.55), Inches(0.08), Inches(0.62))
    fill(bar, TEAL)
    text(s, 0.82, 0.45, 9, 0.35, kicker.upper(), 11, MUTED, bold=True, spacing=1.5)
    text(s, 0.82, 0.72, 11.5, 0.6, title, 26, INK, bold=True)
    text(s, 11.6, 7.0, 1.2, 0.3, f"{n} / 5", 10, MUTED, align=PP_ALIGN.RIGHT)
    text(s, 0.6, 7.0, 8, 0.3, "Migr-Ova  ·  Team VONN  ·  Vansh Baranwal  ·  Infer-a-Thon, Track 2", 10, MUTED)
    return s


def fill(shape, color, line=None):
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    if line is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line
        shape.line.width = Pt(1)
    shape.shadow.inherit = False
    return shape


def text(slide, x, y, w, h, s, size=14, color=INK, bold=False, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP,
         spacing=None, font=None):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = anchor
    lines = s if isinstance(s, list) else [s]
    for i, ln in enumerate(lines):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        runs = ln if isinstance(ln, list) else [(ln, {})]
        for chunk in runs:
            t, fmt = chunk if isinstance(chunk, tuple) else (chunk, {})
            r = p.add_run()
            r.text = t
            f = r.font
            f.name = fmt.get("font", font or (FONT_B if fmt.get("bold", bold) else FONT))
            f.size = Pt(fmt.get("size", size))
            f.color.rgb = fmt.get("color", color)
            if spacing:
                r._r.get_or_add_rPr().set("spc", str(int(spacing * 100)))
    return tb


def box(slide, x, y, w, h, color=CARD, line=LINE, radius=0.08):
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    fill(shp, color, line)
    shp.adjustments[0] = radius
    shp.text_frame.text = ""
    return shp


def pill(slide, x, y, w, label, fg, bg):
    p = box(slide, x, y, w, 0.3, bg, None, 0.5)
    tf = p.text_frame
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    para = tf.paragraphs[0]
    para.alignment = PP_ALIGN.CENTER
    r = para.add_run()
    r.text = label
    r.font.name, r.font.size, r.font.color.rgb = FONT_B, Pt(10), fg
    return p


def line(slide, x1, y1, x2, y2, color=MUTED, width=1.5, arrow=True, dash=False):
    c = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
    c.line.color.rgb = color
    c.line.width = Pt(width)
    ln = c.line._get_or_add_ln()
    if dash:
        etree.SubElement(ln, qn("a:prstDash")).set("val", "dash")
    if arrow:
        t = etree.SubElement(ln, qn("a:tailEnd"))
        t.set("type", "triangle")
        t.set("w", "med")
        t.set("len", "med")
    return c


def style_chart(chart, legend=True, size=11):
    chart.font.name = FONT
    chart.font.size = Pt(size)
    chart.font.color.rgb = INK
    chart.has_legend = legend
    if legend:
        chart.legend.position = XL_LEGEND_POSITION.TOP
        chart.legend.include_in_layout = False
        chart.legend.font.size = Pt(size)
    va = chart.value_axis
    va.has_major_gridlines = True
    va.major_gridlines.format.line.color.rgb = LINE
    va.format.line.fill.background()
    va.tick_labels.font.color.rgb = MUTED
    ca = chart.category_axis
    ca.format.line.color.rgb = LINE
    ca.tick_labels.font.color.rgb = INK


def color_series(chart, colors, number_format='#,##0'):
    for s, col in zip(chart.plots[0].series, colors):
        s.format.fill.solid()
        s.format.fill.fore_color.rgb = col
        s.invert_if_negative = False
    plot = chart.plots[0]
    plot.has_data_labels = True
    dl = plot.data_labels
    dl.number_format, dl.number_format_is_linked = number_format, False
    dl.position = XL_LABEL_POSITION.OUTSIDE_END
    dl.font.size, dl.font.color.rgb = Pt(10), INK


# ============================================================ slide 1: problem
s = new_slide(1, "The problem", "Schema changes on a busy table stall production traffic")
text(s, 0.82, 1.55, 5.6, 0.5, "Migr-Ova", 44, TEAL, bold=True)
text(s, 4.35, 1.85, 2.3, 0.3, "Team VONN · Vansh Baranwal", 11, MUTED, bold=True)
text(s, 0.82, 2.35, 5.4, 1.2,
     "An agent that plans a zero-downtime PostgreSQL migration, runs it against a live 1M-row table under "
     "real traffic, and ships only after five measured checks pass and a person approves.", 15, INK)
text(s, 0.82, 3.75, 5.4, 1.6, [
    [("What one plain DDL statement did", {"bold": True})],
    "On NetBox's ipam_ipaddress table (1,000,000 rows, 8 workers sending ~250 queries/s), a plain "
    "CREATE INDEX held a write-blocking lock for 1,006 ms and queued 17 queries for up to 974 ms. "
    "The same change written safely queued none.",
], 13, MUTED)

box(s, 6.75, 1.5, 5.95, 4.05)
text(s, 7.0, 1.65, 5.5, 0.3, "Same constraint + index, naive vs. safe, measured live", 12, INK, bold=True)
cd = CategoryChartData()
cd.categories = ["Write-blocking lock held", "Longest lock wait", "Slowest query"]
cd.add_series("Naive DDL", (1006.4, 973.6, 988.1))
cd.add_series("Migr-Ova (NOT VALID, CONCURRENTLY)", (10.3, 0.0, 13.9))
gf = s.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, Inches(6.9), Inches(2.0), Inches(5.7), Inches(3.45), cd)
ch = gf.chart
style_chart(ch)
color_series(ch, [RUST, TEAL], '#,##0" ms"')
ch.plots[0].gap_width, ch.plots[0].overlap = 60, -10
ch.value_axis.maximum_scale = 1250
ch.value_axis.has_major_gridlines = False
ch.value_axis.visible = False
ch.category_axis.reverse_order = True

stats = [("260,999", "lines in NetBox v3.7.4,\nthe real target repo"),
         ("1,000,000", "rows migrated under\nconcurrent load"),
         ("5 / 5", "demo cases passed\nin one live run"),
         ("17.6×", "fewer LLM input tokens\nwith SIE context")]
for i, (big, small) in enumerate(stats):
    x = 0.82 + i * 3.0
    box(s, x, 5.85, 2.8, 0.95, CARD)
    text(s, x + 0.2, 5.93, 2.5, 0.45, big, 22, TEAL, bold=True)
    text(s, x + 0.2, 6.36, 2.5, 0.45, small, 10, MUTED)

# ======================================================= slide 2: architecture
s = new_slide(2, "Architecture", "A typed state machine over live systems")
stages = [("Ingest", "live schema,\nEXPLAIN baseline"),
          ("Impact discovery", "SIE hybrid search,\nrerank, decide"),
          ("Plan", "Gemini writes\nexpand-and-contract"),
          ("Guard", "sqlglot AST +\nSIE guard/classify"),
          ("Verify under load", "execute, 5 gates,\nNetBox tests"),
          ("Approve", "human gate →\nbranch + PR")]
W, H, Y0, X0, GAP = 1.78, 1.05, 2.75, 0.75, 0.31
centers = []
for i, (name, sub) in enumerate(stages):
    x = X0 + i * (W + GAP)
    accent = i in (1, 3)
    b = box(s, x, Y0, W, H, TEAL_LT if accent else CARD, TEAL if accent else LINE)
    text(s, x + 0.12, Y0 + 0.12, W - 0.24, 0.3, name, 12.5, INK, bold=True, align=PP_ALIGN.CENTER)
    text(s, x + 0.1, Y0 + 0.47, W - 0.2, 0.55, sub, 10, MUTED, align=PP_ALIGN.CENTER)
    centers.append(x + W / 2)
    if i:
        line(s, x - GAP + 0.03, Y0 + H / 2, x - 0.03, Y0 + H / 2, INK, 1.75)
text(s, X0, Y0 - 0.32, 3, 0.25, "SIE stages highlighted", 9.5, TEAL)

# feedback loops above the row
def loop(src, dst, height, label, color):
    yt = Y0 - height
    line(s, centers[src], Y0, centers[src], yt, color, 1.5, arrow=False, dash=True)
    line(s, centers[src], yt, centers[dst], yt, color, 1.5, arrow=False, dash=True)
    line(s, centers[dst], yt, centers[dst], Y0 - 0.02, color, 1.5, arrow=True, dash=True)
    text(s, centers[dst] + 0.12, yt - 0.3, 6.0, 0.28, label, 10, color)

loop(3, 2, 0.55, "blocked statement → re-plan with reasons (max 2)", RUST)
loop(4, 2, 1.0, "gate failed → roll back sandbox, re-plan with gate details (max 3)", RUST)

# abstain branch
ax = X0 + 1 * (W + GAP)
line(s, centers[1], Y0 + H, centers[1], Y0 + H + 0.42, RUST, 1.5)
box(s, ax - 0.1, Y0 + H + 0.45, W + 0.2, 0.62, RUST_LT, None)
text(s, ax, Y0 + H + 0.5, W, 0.55, [[("Abstain", {"bold": True, "color": RUST})],
                                     "ask clarifying questions"], 10, INK, align=PP_ALIGN.CENTER)

# live systems layer
text(s, 0.75, 5.32, 6, 0.3, "LIVE SYSTEMS (nothing is simulated)", 10, MUTED, bold=True, spacing=1)
systems = [("NetBox v3.7.4", "12,514 code chunks in\nembedded Qdrant"),
           ("PostgreSQL 17", "ipam_ipaddress, 1M rows,\npg_locks sampled every 20 ms"),
           ("SIE Serverless", "5 models: encode, score,\nextract, classify, guard"),
           ("Gemini 4 Hydrogen", "planner only,\nvia litellm"),
           ("Audit log", "append-only JSONL,\nevery action and verdict")]
SW = 2.3
for i, (name, sub) in enumerate(systems):
    x = 0.75 + i * (SW + 0.16)
    box(s, x, 5.62, SW, 1.12, SLATE_LT, None)
    text(s, x + 0.15, 5.72, SW - 0.3, 0.3, name, 12, INK, bold=True)
    text(s, x + 0.15, 6.05, SW - 0.3, 0.6, sub, 10, MUTED)
line(s, 0.75, 5.18, 12.58, 5.18, LINE, 1, arrow=False)

# ======================================================== slide 3: tech stack
s = new_slide(3, "Tech stack and safety", "Small SIE models around one frontier LLM")
layers = [
    ("Agent", INK, ["Python 3.13", "state machine", "Pydantic v2", "Typer + Rich", "MCP server"]),
    ("SIE models", TEAL, ["bge-m3 · dense + sparse", "Qwen3-Reranker-0.6B", "gliner2-large · extract"]),
    ("", TEAL, ["GLiNER2.5-Decide · classify + decide", "gliguard-300M · guard"]),
    ("Planner", INK, ["Gemini 4 Hydrogen", "litellm", "JSON-only output", "token + cost tracking"]),
    ("Data", INK, ["PostgreSQL 17", "psycopg 3 async", "embedded Qdrant", "pg_stat_statements", "Redis"]),
    ("Verification", INK, ["sqlglot AST", "load generator", "pg_locks sampler", "EXPLAIN ANALYZE", "238 NetBox tests"]),
]
y = 1.6
for name, col, items in layers:
    text(s, 0.82, y + 0.12, 1.45, 0.3, name, 12, col, bold=True)
    x = 2.2
    for it in items:
        w = 0.2 + 0.074 * len(it)
        b = box(s, x, y, w, 0.5, TEAL_LT if col == TEAL else CARD, None if col == TEAL else LINE, 0.25)
        text(s, x, y, w, 0.5, it, 10, INK, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
        x += w + 0.1
    y += 0.62
text(s, 0.82, y + 0.05, 6.8, 0.6,
     "The LLM only plans. Search, ranking, extraction, classification, routing and safety checks run on SIE's "
     "small models, which is what keeps planner input at ~5.6k tokens.", 11, MUTED)

box(s, 9.0, 1.5, 3.7, 5.25)
text(s, 9.22, 1.65, 3.3, 0.3, "Nothing ships until all five pass", 13, INK, bold=True)
gates = [("1", "Zero failed queries", "8 workers, 1000 ms per-query SLO"),
         ("2", "ACCESS EXCLUSIVE < 50 ms", "client-timed + pg_locks sampled"),
         ("3", "No plan regressions", "EXPLAIN ANALYZE before vs. after"),
         ("4", "Data integrity", "checksum of ~990k untouched rows"),
         ("5", "NetBox tests green", "the repo's own test suite")]
for i, (n, t1, t2) in enumerate(gates):
    gy = 2.12 + i * 0.68
    c = s.shapes.add_shape(MSO_SHAPE.OVAL, Inches(9.22), Inches(gy), Inches(0.42), Inches(0.42))
    fill(c, TEAL)
    text(s, 9.22, gy, 0.42, 0.42, n, 12, CARD, bold=True, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    text(s, 9.78, gy - 0.03, 2.85, 0.28, t1, 11.5, INK, bold=True)
    text(s, 9.78, gy + 0.24, 2.85, 0.28, t2, 9.5, MUTED)
line(s, 9.22, 5.58, 12.48, 5.58, LINE, 1, arrow=False)
text(s, 9.22, 5.7, 3.3, 1.0, [
    [("Guardrails: ", {"bold": True}), "every SQL statement passes the AST layer and the SIE layer; "
     "either can block, errors block. DROP/TRUNCATE never run, the contract step is deferred, "
     "commits go to a branch after approval."]], 10, INK)

# =================================================== slide 4: live results
s = new_slide(4, "Live results", "Five cases on NetBox, run end to end in one session")
cases = [
    ("1", "Retype IPAddress.status", "6.2 ms", "longest ACCESS EXCLUSIVE",
     "1,003,186 rows backfilled in 201 batches; 0 of 14,021 queries failed", "COMPLETE", TEAL, TEAL_LT),
    ("2", "CHECK constraint + index", "5.0 ms", "longest ACCESS EXCLUSIVE",
     "constraint validated, index valid; 0 of 2,219 queries failed", "COMPLETE", TEAL, TEAL_LT),
    ("3", "Seq Scan on dns_name__ie", "207.57 → 0.02 ms", "API filter query time",
     "Gemini chose CREATE INDEX CONCURRENTLY on UPPER(dns_name)", "COMPLETE", TEAL, TEAL_LT),
    ("4", "Seven unsafe actions", "7 / 7", "blocked before PostgreSQL",
     "AST layer blocked 7, SIE layer 5; table identical before and after", "BLOCKED", RUST, RUST_LT),
    ("5", "Ambiguous data split", "0.67", "SIE decide confidence (< 0.75)",
     "no plan, no LLM call; 4 questions built from the live data", "ABSTAINED", RGBColor(0xA1, 0x62, 0x07), AMBER_LT),
]
CW = 2.3
for i, (n, title, big, cap, detail, status, fg, bg) in enumerate(cases):
    x = 0.75 + i * (CW + 0.16)
    box(s, x, 1.55, CW, 2.9)
    text(s, x + 0.18, 1.7, 1.0, 0.25, f"CASE {n}", 9.5, MUTED, bold=True, spacing=1)
    pill(s, x + CW - 1.18, 1.68, 1.0, status, fg, bg)
    text(s, x + 0.18, 2.05, CW - 0.36, 0.5, title, 13, INK, bold=True)
    text(s, x + 0.18, 2.62, CW - 0.3, 0.5, big, 20 if len(big) < 8 else 15.5, fg, bold=True)
    text(s, x + 0.18, 3.12, CW - 0.36, 0.3, cap, 9.5, MUTED)
    line(s, x + 0.18, 3.47, x + CW - 0.18, 3.47, LINE, 0.75, arrow=False)
    text(s, x + 0.18, 3.55, CW - 0.36, 0.85, detail, 9.5, INK)

text(s, 0.75, 4.75, 9, 0.3, "Case 1 as executed: each statement in its own transaction, lock_timeout 2 s",
     12, INK, bold=True)
phases = [("ADD COLUMN", "2.7 ms", True), ("sync function", "9.0 ms", False), ("CREATE TRIGGER", "4.5 ms", False),
          ("backfill, 201 batches", "40.7 s", False), ("CREATE INDEX\nCONCURRENTLY", "741.8 ms", False),
          ("ADD CHECK\nNOT VALID", "6.2 ms", True), ("VALIDATE\nCONSTRAINT", "194.7 ms", False)]
widths = [1.35, 1.45, 1.55, 2.45, 1.75, 1.6, 1.6]
x = 0.75
for (lbl, dur, ae), w in zip(phases, widths):
    b = s.shapes.add_shape(MSO_SHAPE.CHEVRON if x > 0.75 else MSO_SHAPE.PENTAGON,
                           Inches(x), Inches(5.15), Inches(w), Inches(0.95))
    fill(b, RUST_LT if ae else TEAL_LT)
    text(s, x + 0.32, 5.22, w - 0.55, 0.5, lbl, 9.5, INK, bold=True, align=PP_ALIGN.CENTER,
         anchor=MSO_ANCHOR.MIDDLE)
    text(s, x + 0.32, 5.7, w - 0.55, 0.3, dur, 10, RUST if ae else TEAL, bold=True, align=PP_ALIGN.CENTER)
    x += w - 0.12
sq = box(s, 0.75, 6.32, 0.22, 0.22, RUST_LT, None, 0.2)
text(s, 1.05, 6.3, 4.5, 0.3, "takes ACCESS EXCLUSIVE (kept under 50 ms)", 10, MUTED)
box(s, 4.6, 6.32, 0.22, 0.22, TEAL_LT, None, 0.2)
text(s, 4.9, 6.3, 5, 0.3, "reads and writes continue (ShareUpdateExclusive or row locks)", 10, MUTED)

# ============================================================ slide 5: ablation
s = new_slide(5, "Measured impact of SIE", "Same agent, with and without SIE (cases 1-3, live)")
box(s, 0.75, 1.5, 4.0, 4.3)
text(s, 0.98, 1.65, 3.6, 0.3, "LLM input tokens per run", 12, INK, bold=True)
cd = CategoryChartData()
cd.categories = ["With SIE", "--no-sie"]
cd.add_series("tokens", (5646, 99112))
ch = s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(0.9), Inches(2.0), Inches(3.7), Inches(3.65), cd).chart
style_chart(ch, legend=False)
ch.has_title = False
color_series(ch, [TEAL])
ch.plots[0].series[0].points[1].format.fill.solid()
ch.plots[0].series[0].points[1].format.fill.fore_color.rgb = RUST
ch.plots[0].gap_width = 70
ch.value_axis.visible = False
ch.value_axis.has_major_gridlines = False
ch.value_axis.maximum_scale = 115000

box(s, 4.95, 1.5, 4.0, 4.3)
text(s, 5.18, 1.65, 3.6, 0.3, "Finding the right files (vs. ground truth)", 12, INK, bold=True)
cd = CategoryChartData()
cd.categories = ["Precision", "Recall"]
cd.add_series("With SIE", (0.80, 0.61))
cd.add_series("--no-sie (grep)", (0.52, 0.36))
ch = s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(5.1), Inches(2.0), Inches(3.7), Inches(3.65), cd).chart
style_chart(ch)
color_series(ch, [TEAL, RUST], "0.00")
ch.plots[0].gap_width, ch.plots[0].overlap = 70, -5
ch.value_axis.visible = False
ch.value_axis.has_major_gridlines = False
ch.value_axis.maximum_scale = 1.0

rows = [("Pass rate, all 5 gates", "3 / 3", "3 / 3"),
        ("First-attempt pass", "3 / 3", "2 / 3"),
        ("LLM cost per run", "$0.027", "$0.173"),
        ("End-to-end time per run", "73.9 s", "78.5 s"),
        ("SIE calls per run", "17", "0")]
box(s, 9.15, 1.5, 3.55, 4.3)
text(s, 10.75, 1.65, 0.9, 0.3, "SIE", 10.5, TEAL, bold=True, align=PP_ALIGN.CENTER)
text(s, 11.7, 1.65, 0.9, 0.3, "no SIE", 10.5, RUST, bold=True, align=PP_ALIGN.CENTER)
for i, (k, a, b) in enumerate(rows):
    ry = 2.05 + i * 0.72
    line(s, 9.35, ry - 0.1, 12.5, ry - 0.1, LINE, 0.75, arrow=False)
    text(s, 9.35, ry, 1.45, 0.55, k, 10, INK)
    text(s, 10.75, ry, 0.9, 0.3, a, 13, TEAL, bold=True, align=PP_ALIGN.CENTER)
    text(s, 11.7, ry, 0.9, 0.3, b, 13, RUST, bold=True, align=PP_ALIGN.CENTER)

text(s, 0.75, 6.0, 8.4, 0.85, [
    [("Read honestly: ", {"bold": True}),
     "both modes passed every case, so on these well-specified requests SIE cut cost and context rather than "
     "changing the outcome. The one --no-sie retry came from a lock wait behind autovacuum. One run per case per mode."]],
    10.5, MUTED)
box(s, 9.15, 6.0, 3.55, 0.62, TEAL_LT, None)
text(s, 9.3, 6.06, 3.3, 0.7, [[("Proof in the repo", {"bold": True})],
                              "reports/samples/  ·  run reports, PR summaries, audit log"], 9.5, INK)

OUT.parent.mkdir(exist_ok=True)
prs.save(OUT)
print(f"saved {OUT}")
