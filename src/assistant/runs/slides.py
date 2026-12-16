"""Presentation building blocks: templates, brands, charts, images and the HTML file.

TEMPLATES build on one another ("extends"): a child keeps its parent's layouts, styles and
rules and adds or overrides some.

    base       title, bullets, chart, image, quote, two_column, closing
    talk       extends base: an agenda after the title, a closing slide, speaker notes
    workshop   extends talk: an "exercise" layout, an exercise at least every 4 slides
    report     extends base: at least one chart, sources on every slide that has numbers

BRANDS are rules about how slides may look and what they may say: colours, font, a footer,
at most N bullets of at most M words, words that must never appear. Built in: "default" and
"northwind" (a made-up company). Your own: <data>/flows/brands/<name>.json with the same fields.

Charts are drawn as SVG from the numbers in the slide; images are generated SVG pictures
(patterns in the brand's colours, seeded by the slide). So the file is self-contained: no
links to fonts, scripts or pictures elsewhere, and every piece of text is escaped.
"""
import hashlib
import html
import json
import math
import re

from assistant.repository import DataError

LAYOUTS = ("title", "agenda", "bullets", "chart", "image", "quote", "two_column", "exercise", "closing")

TEMPLATES = {
    "base": {"extends": None, "layouts": ["title", "bullets", "chart", "image", "quote", "two_column", "closing"],
             "rules": {"first": "title"},
             "css": ""},
    "talk": {"extends": "base", "layouts": ["agenda"],
             "rules": {"agenda": True, "last": "closing", "speaker_notes": True},
             "css": "section h2{font-size:2.6em} section li{font-size:1.45em;margin:.45em 0}"},
    "workshop": {"extends": "talk", "layouts": ["exercise"],
                 "rules": {"exercise_every": 4},
                 "css": "section.exercise{border-left:1.2em solid var(--accent)}"},
    "report": {"extends": "base", "layouts": [],
               "rules": {"min_charts": 1, "last": "closing"},
               "css": "section li{font-size:1.15em}"},
}

BRANDS = {
    "default": {"name": "Default", "primary": "#1f3a5f", "accent": "#f2a541", "text": "#1d1d1d",
                "background": "#ffffff", "font": "Segoe UI, Helvetica, Arial, sans-serif", "footer": "",
                "max_bullets": 6, "max_words_per_bullet": 16, "banned_words": [], "tone": "clear and friendly"},
    "northwind": {"name": "Northwind Labs", "primary": "#0b5d4b", "accent": "#e4572e", "text": "#14213d",
                  "background": "#fbfaf7", "font": "Georgia, 'Times New Roman', serif",
                  "footer": "Northwind Labs · internal", "max_bullets": 4, "max_words_per_bullet": 12,
                  "banned_words": ["synergy", "disrupt", "world-class", "guarantee"],
                  "tone": "plain, factual, no hype"},
}
BRAND_FIELDS = set(BRANDS["default"])
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


# ---- templates ---------------------------------------------------------------------------------

def resolve_template(name: str) -> dict:
    """The template with everything it inherits: layouts and css add up, rules are overridden."""
    if name not in TEMPLATES:
        raise DataError(f"no template '{name}'; choose from {', '.join(TEMPLATES)}")
    chain, current = [], name
    while current:
        chain.append(current)
        current = TEMPLATES[current]["extends"]
    merged = {"name": name, "chain": chain[::-1], "layouts": [], "rules": {}, "css": ""}
    for part in chain[::-1]:
        t = TEMPLATES[part]
        merged["layouts"] += [x for x in t["layouts"] if x not in merged["layouts"]]
        merged["rules"].update(t["rules"])
        merged["css"] += t["css"]
    return merged


def list_templates() -> list[dict]:
    out = []
    for name, template in TEMPLATES.items():
        full = resolve_template(name)
        out.append({"name": name, "extends": template["extends"], "builds_on": full["chain"],
                    "layouts": full["layouts"], "rules": full["rules"]})
    return out


# ---- brands -------------------------------------------------------------------------------------

def load_brand(name: str, folder) -> dict:
    path = folder / f"{name}.json" if folder else None
    if path is not None and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            raise DataError(f"brand file {path.name} is not valid JSON: {err}") from None
        brand = {**BRANDS["default"], **data}
    elif name in BRANDS:
        brand = dict(BRANDS[name])
    else:
        raise DataError(f"no brand '{name}'; built in: {', '.join(BRANDS)} (or add {name}.json to the brands folder)")
    unknown = set(brand) - BRAND_FIELDS
    if unknown:
        raise DataError(f"brand '{name}' has unknown fields {sorted(unknown)}; allowed: {sorted(BRAND_FIELDS)}")
    for key in ("primary", "accent", "text", "background"):
        if not _COLOR.match(str(brand[key])):
            raise DataError(f"brand '{name}': {key} must be a colour like #1f3a5f")
    if re.search(r"[;{}<>]", str(brand["font"])):
        raise DataError(f"brand '{name}': font must be a plain font list")
    brand["key"] = name
    return brand


def list_brands(folder) -> list[str]:
    own = sorted(p.stem for p in folder.glob("*.json")) if folder and folder.exists() else []
    return sorted(set(BRANDS) | set(own))


# ---- checking a deck against its template and brand ---------------------------------------------

def check_deck(deck: dict, template: dict, brand: dict) -> list[str]:
    """Rule problems, in words. Empty = the deck follows the template and the brand."""
    problems = []
    slides = deck.get("slides", [])
    rules = template["rules"]
    if not slides:
        return ["the deck has no slides"]
    if rules.get("first") and slides[0].get("layout") != rules["first"]:
        problems.append(f"the first slide must be a '{rules['first']}' slide")
    if rules.get("last") and slides[-1].get("layout") != rules["last"]:
        problems.append(f"the last slide must be a '{rules['last']}' slide")
    if rules.get("agenda") and not any(s.get("layout") == "agenda" for s in slides[:3]):
        problems.append("an agenda slide must follow the title")
    if rules.get("min_charts") and sum(s.get("layout") == "chart" for s in slides) < rules["min_charts"]:
        problems.append(f"at least {rules['min_charts']} chart slide(s) are needed")
    if rules.get("exercise_every"):
        gap = 0
        for s in slides:
            gap = 0 if s.get("layout") == "exercise" else gap + 1
            if gap > rules["exercise_every"] + 2:          # title/agenda don't count
                problems.append(f"an exercise is needed at least every {rules['exercise_every']} slides")
                break
    banned = [w.lower() for w in brand["banned_words"]]
    for n, s in enumerate(slides, 1):
        if s.get("layout") not in template["layouts"]:
            problems.append(f"slide {n}: layout '{s.get('layout')}' is not in the '{template['name']}' template")
        bullets = s.get("bullets") or []
        if len(bullets) > brand["max_bullets"]:
            problems.append(f"slide {n}: {len(bullets)} bullets (the brand allows {brand['max_bullets']})")
        for b in bullets:
            if len(str(b).split()) > brand["max_words_per_bullet"]:
                problems.append(f"slide {n}: a bullet has more than {brand['max_words_per_bullet']} words")
                break
        text = json.dumps(s, ensure_ascii=False).lower()
        for w in banned:
            if re.search(rf"\b{re.escape(w)}\b", text):
                problems.append(f"slide {n}: uses the word '{w}', which the brand does not allow")
        if s.get("layout") == "chart":
            chart = s.get("chart") or {}
            labels, values = chart.get("labels") or [], chart.get("values") or []
            if not labels or len(labels) != len(values) or not all(_number(v) is not None for v in values):
                problems.append(f"slide {n}: the chart needs labels and the same number of numeric values")
        if rules.get("speaker_notes") and s.get("layout") not in ("title", "closing") and not s.get("notes"):
            problems.append(f"slide {n}: speaker notes are missing")
    return problems


def tidy_deck(deck: dict, template: dict, brand: dict) -> tuple[dict, list[str]]:
    """Fixes that need no judgement, used when the self-check rounds are used up."""
    fixed, done = json.loads(json.dumps(deck)), []
    banned = [w for w in brand["banned_words"]]
    for n, s in enumerate(fixed.get("slides", []), 1):
        if s.get("layout") not in template["layouts"]:
            s["layout"] = "bullets"
            done.append(f"slide {n}: layout changed to bullets")
        bullets = [" ".join(str(b).split()[:brand["max_words_per_bullet"]]) for b in s.get("bullets") or []]
        if bullets != (s.get("bullets") or []) or len(bullets) > brand["max_bullets"]:
            done.append(f"slide {n}: bullets shortened to the brand's limits")
        s["bullets"] = bullets[:brand["max_bullets"]]
        for w in banned:
            for key in ("title", "notes"):
                if s.get(key):
                    s[key] = re.sub(rf"(?i)\b{re.escape(w)}\b", "", s[key]).strip()
            s["bullets"] = [re.sub(rf"(?i)\b{re.escape(w)}\b", "", b).strip() for b in s["bullets"]]
        if s.get("layout") == "chart":
            chart = s.get("chart") or {}
            labels, values = chart.get("labels") or [], [_number(v) for v in chart.get("values") or []]
            if not labels or len(labels) != len(values) or None in values:
                s["layout"] = "bullets"
                s["bullets"] = s.get("bullets") or [f"{l}: {v}" for l, v in zip(labels, chart.get("values") or [])]
                done.append(f"slide {n}: chart with unusable numbers shown as bullets")
    slides = fixed.setdefault("slides", [])
    if template["rules"].get("last") and (not slides or slides[-1].get("layout") != template["rules"]["last"]):
        slides.append({"layout": "closing", "title": "Thank you", "bullets": []})
        done.append("a closing slide was added")
    return fixed, done


def _number(value):
    try:
        number = float(str(value).replace(",", "").rstrip("%"))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ---- charts and pictures (SVG) -------------------------------------------------------------------

def chart_svg(chart: dict, brand: dict) -> str:
    kind = chart.get("type", "bar")
    labels = [str(x) for x in chart.get("labels") or []]
    values = [_number(v) or 0.0 for v in chart.get("values") or []]
    unit = html.escape(str(chart.get("unit") or ""))
    colours = [brand["primary"], brand["accent"], "#6c8ead", "#9bc1bc", "#b56576", "#8d99ae"]
    w, h, pad = 640, 360, 48
    parts = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(chart.get("title") or "chart")}"'
             f' xmlns="http://www.w3.org/2000/svg" font-family="{html.escape(brand["font"])}">']
    if kind == "pie" and sum(values) > 0:
        total, angle, cx, cy, r = sum(values), -math.pi / 2, 200, h / 2, 140
        for n, (label, v) in enumerate(zip(labels, values)):
            sweep = 2 * math.pi * v / total
            x1, y1 = cx + r * math.cos(angle), cy + r * math.sin(angle)
            x2, y2 = cx + r * math.cos(angle + sweep), cy + r * math.sin(angle + sweep)
            large = 1 if sweep > math.pi else 0
            parts.append(f'<path d="M{cx},{cy} L{x1:.1f},{y1:.1f} A{r},{r} 0 {large} 1 {x2:.1f},{y2:.1f} Z" '
                         f'fill="{colours[n % len(colours)]}"/>')
            parts.append(f'<rect x="380" y="{40 + n * 30}" width="18" height="18" fill="{colours[n % len(colours)]}"/>'
                         f'<text x="406" y="{54 + n * 30}" font-size="16">{html.escape(label)} '
                         f'({v / total:.0%})</text>')
            angle += sweep
    else:
        top = max(values + [0]) or 1
        bottom = min(values + [0])
        span = (top - bottom) or 1
        step = (w - 2 * pad) / max(1, len(values))
        y0 = pad + (h - 2 * pad) * top / span
        parts.append(f'<line x1="{pad}" y1="{y0:.1f}" x2="{w - pad}" y2="{y0:.1f}" stroke="{brand["text"]}" stroke-width="1"/>')
        points = []
        for n, (label, v) in enumerate(zip(labels, values)):
            x = pad + step * n + step / 2
            y = pad + (h - 2 * pad) * (top - v) / span
            points.append((x, y))
            if kind == "bar":
                parts.append(f'<rect x="{x - step * 0.35:.1f}" y="{min(y, y0):.1f}" width="{step * 0.7:.1f}" '
                             f'height="{abs(y0 - y):.1f}" fill="{colours[0] if v >= 0 else colours[1]}"/>')
            parts.append(f'<text x="{x:.1f}" y="{h - 14}" font-size="14" text-anchor="middle">{html.escape(label[:14])}</text>')
            parts.append(f'<text x="{x:.1f}" y="{min(y, y0) - 6:.1f}" font-size="13" text-anchor="middle">'
                         f'{v:g}{unit}</text>')
        if kind == "line" and points:
            parts.append('<polyline fill="none" stroke="{}" stroke-width="3" points="{}"/>'.format(
                colours[1], " ".join(f"{x:.1f},{y:.1f}" for x, y in points)))
    parts.append("</svg>")
    return "".join(parts)


def picture_svg(subject: str, brand: dict) -> str:
    """A generated illustration: shapes in the brand's colours, the same for the same subject."""
    seed = hashlib.sha256(subject.encode("utf-8")).digest()
    colours = [brand["primary"], brand["accent"], brand["text"]]
    parts = ['<svg class="picture" viewBox="0 0 400 300" xmlns="http://www.w3.org/2000/svg" role="img" '
             f'aria-label="{html.escape(subject)}"><rect width="400" height="300" fill="{brand["background"]}"/>']
    for n in range(9):
        a, b, c = seed[n * 3], seed[n * 3 + 1], seed[n * 3 + 2]
        colour = colours[a % 3]
        if c % 2:
            parts.append(f'<circle cx="{a * 400 // 255}" cy="{b * 300 // 255}" r="{20 + c % 70}" '
                         f'fill="{colour}" opacity="0.{3 + c % 5}"/>')
        else:
            parts.append(f'<rect x="{a * 400 // 255}" y="{b * 300 // 255}" width="{30 + c % 120}" '
                         f'height="{12 + a % 40}" fill="{colour}" opacity="0.{3 + b % 5}" '
                         f'transform="rotate({c % 90 - 45} 200 150)"/>')
    parts.append("</svg>")
    return "".join(parts)


# ---- the HTML file --------------------------------------------------------------------------------

BASE_CSS = """
:root{--primary:%(primary)s;--accent:%(accent)s;--text:%(text)s;--bg:%(background)s}
*{box-sizing:border-box}html,body{margin:0;height:100%%;background:#222;font-family:%(font)s;color:var(--text)}
section{display:none;position:relative;width:100vw;height:100vh;padding:6vh 8vw;background:var(--bg);overflow:hidden}
section.on{display:block}
section h1{font-size:3.4em;color:var(--primary);margin:18vh 0 .3em}section h2{font-size:2.2em;color:var(--primary);
border-bottom:.12em solid var(--accent);padding-bottom:.2em}section li{font-size:1.3em;margin:.35em 0}
section.title,section.closing{background:var(--primary);color:var(--bg)}section.title h1,section.closing h1{color:var(--bg)}
section .sub{font-size:1.4em;opacity:.85}section blockquote{font-size:2em;border-left:.25em solid var(--accent);padding-left:1em}
section .cols{display:flex;gap:4vw}section .cols>div{flex:1}svg.chart{width:70%%;max-height:55vh}svg.picture{width:45%%;float:right}
footer{position:absolute;bottom:2vh;left:8vw;right:8vw;font-size:.8em;opacity:.7;display:flex;justify-content:space-between}
aside.notes{display:none}body.shownotes aside.notes{display:block;position:absolute;bottom:6vh;right:4vw;width:40vw;
background:#fff8d6;color:#222;padding:1em;font-size:.9em;border:1px solid #ccb}
.cite{font-size:.75em;opacity:.7}.partial{color:#b00}
@media print{section{display:block;page-break-after:always;height:auto;min-height:100vh}body{background:#fff}}
"""

SCRIPT = """
(function(){var s=document.querySelectorAll('section'),i=0;function show(n){i=Math.max(0,Math.min(s.length-1,n));
s.forEach(function(x,k){x.classList.toggle('on',k===i)});location.hash=i+1}
document.addEventListener('keydown',function(e){if(['ArrowRight','PageDown',' '].indexOf(e.key)>=0)show(i+1);
if(['ArrowLeft','PageUp'].indexOf(e.key)>=0)show(i-1);if(e.key==='n')document.body.classList.toggle('shownotes')});
document.addEventListener('click',function(e){show(e.clientX>innerWidth/3?i+1:i-1)});
show((parseInt(location.hash.slice(1))||1)-1)})();
"""


def render(deck: dict, template: dict, brand: dict) -> str:
    e = html.escape
    sections = []
    total = len(deck["slides"])
    for n, s in enumerate(deck["slides"], 1):
        layout = s.get("layout", "bullets")
        body = []
        title = e(str(s.get("title") or ""))
        bullets = "".join(f"<li>{e(str(b))}</li>" for b in s.get("bullets") or [])
        if layout in ("title", "closing"):
            body.append(f"<h1>{title}</h1>")
            if s.get("subtitle") or bullets:
                body.append(f'<p class="sub">{e(str(s.get("subtitle") or ""))}</p><ul>{bullets}</ul>')
        elif layout == "quote":
            q = s.get("quote") or {}
            body.append(f"<h2>{title}</h2><blockquote>{e(str(q.get('text') or ''))}"
                        f"<br><small>{e(str(q.get('by') or ''))}</small></blockquote>")
        elif layout == "two_column":
            left = "".join(f"<li>{e(str(b))}</li>" for b in s.get("left") or [])
            right = "".join(f"<li>{e(str(b))}</li>" for b in s.get("right") or [])
            body.append(f'<h2>{title}</h2><div class="cols"><div><ul>{left or bullets}</ul></div>'
                        f'<div><ul>{right}</ul></div></div>')
        elif layout == "chart":
            chart = s.get("chart") or {}
            body.append(f"<h2>{title}</h2>{chart_svg(chart, brand)}<ul>{bullets}</ul>")
        elif layout == "image":
            subject = str((s.get("image") or {}).get("subject") or s.get("title") or "")
            body.append(f"<h2>{title}</h2>{picture_svg(subject, brand)}<ul>{bullets}</ul>")
        else:                                                  # bullets, agenda, exercise
            body.append(f"<h2>{title}</h2><ul>{bullets}</ul>")
        if s.get("sources"):
            body.append(f'<p class="cite">Sources: {e(", ".join(map(str, s["sources"])))}</p>')
        if s.get("degraded"):
            body.append('<p class="cite partial">This slide was not finished by the writer; it shows the outline.</p>')
        notes = f'<aside class="notes">{e(str(s.get("notes") or ""))}</aside>' if s.get("notes") else ""
        footer = f"<footer><span>{e(brand['footer'])}</span><span>{n} / {total}</span></footer>"
        sections.append(f'<section class="{e(layout)}">{"".join(body)}{notes}{footer}</section>')
    css = BASE_CSS % {k: brand[k] for k in ("primary", "accent", "text", "background", "font")} + template["css"]
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{e(str(deck.get("title") or "Presentation"))}</title>'
            f'<meta name="generator" content="desktop-assistant; template {e(template["name"])}; brand {e(brand["key"])}">'
            f"<style>{css}</style></head><body>{''.join(sections)}<script>{SCRIPT}</script></body></html>")
