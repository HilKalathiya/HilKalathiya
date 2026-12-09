#!/usr/bin/env python3
"""Rebuilds the profile from showcase.yml and the live state of each project repo.

For every project listed in showcase.yml it makes a light treeless clone of the
repository, reads the values the config points at (README numbers, commit
count, last-update date, test counts...), draws an animated neural-network hero
and one card per project as self-contained SVGs (fonts embedded), and writes
README.md.

Run:  python3 tools/build.py              (clones into .cache/)
      python3 tools/build.py --offline    (reuse .cache/ without fetching)
"""
import argparse, base64, datetime as dt, fnmatch, glob, html, io, json, math, os, random, re, subprocess, sys, textwrap
import urllib.request
from xml.sax.saxutils import escape as esc

import yaml
from fontTools import subset, ttLib
from PIL import Image, ImageFont

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT = os.path.join(ROOT, "assets")
CACHE = os.path.join(ROOT, ".cache")
FONTS = os.path.join(ROOT, "tools", "fonts")
WARNINGS = []


def warn(msg):
    WARNINGS.append(msg)
    print("WARNING:", msg, file=sys.stderr)


# ================================================================ live repo data
class Repo:
    def __init__(self, owner, name, offline=False):
        self.name = name
        self.dir = os.path.join(CACHE, name + ".git")
        url = f"https://github.com/{owner}/{name}.git"
        if not offline:
            if os.path.isdir(self.dir):
                self._git("fetch", "-q", "--filter=blob:none", "origin", "+HEAD:HEAD", check=False)
            else:
                os.makedirs(CACHE, exist_ok=True)
                subprocess.run(["git", "clone", "-q", "--bare", "--filter=blob:none", url, self.dir], check=True)
        self.ok = os.path.isdir(self.dir)
        self._files = {}

    def _git(self, *args, check=True):
        r = subprocess.run(["git", "-C", self.dir, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and r.returncode:
            raise RuntimeError(r.stderr.strip())
        return r.stdout

    def file(self, path):
        if path not in self._files:
            try:
                self._files[path] = self._git("show", f"HEAD:{path}").lstrip("﻿")
            except RuntimeError:
                self._files[path] = None
        return self._files[path]

    def paths(self):
        return self._git("ls-tree", "-r", "--name-only", "HEAD").splitlines()

    def commits(self):
        return int(self._git("rev-list", "--count", "HEAD").strip())

    def updated(self):
        iso = self._git("log", "-1", "--format=%cI").strip()
        d = dt.datetime.fromisoformat(iso).astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
        return f"{d.day} {d.strftime('%b %Y')}"


def resolve(v, repo, where):
    """Replace every {$...} binding in v with the value read from the repo."""
    if isinstance(v, list):
        if all(isinstance(x, (str, dict)) for x in v) and any(isinstance(x, dict) and _is_binding(x) for x in v) \
                and any(isinstance(x, str) for x in v):
            return "".join(str(resolve(x, repo, where)) for x in v)  # text with live parts
        return [resolve(x, repo, where) for x in v]
    if isinstance(v, dict):
        if _is_binding(v):
            return _bind(v, repo, where)
        return {k: resolve(x, repo, f"{where}.{k}") for k, x in v.items()}
    return v


def _is_binding(d):
    return isinstance(d, dict) and any(k.startswith("$") for k in d)


def _fmt(val, b):
    f = b.get("format")
    if f:
        try:
            return f.format(int(val))
        except (ValueError, TypeError):
            pass
    return str(val)


def _bind(b, repo, where):
    fb = b.get("fallback")
    try:
        if "$git" in b:
            val = {"commits": repo.commits, "updated": repo.updated}[b["$git"]]()
        elif "$match" in b:
            text = repo.file(b.get("file", "README.md")) or ""
            m = re.search(b["$match"], text, re.M)
            if not m:
                raise LookupError(f"no match for {b['$match']!r} in {b.get('file', 'README.md')}")
            val = m.group(b.get("group", 1)).strip()
        elif "$count" in b:
            files = [b["file"]] if "file" in b else [p for p in repo.paths() if fnmatch.fnmatch(p, b["glob"])]
            rx = re.compile(b["$count"], re.M)
            val = sum(len(rx.findall(repo.file(p) or "")) for p in files)
            if val == 0:
                raise LookupError(f"count of {b['$count']!r} is 0")
        elif "$cell" in b:
            text = repo.file(b.get("file", "README.md")) or ""
            rx = re.compile(b["$cell"])
            val = None
            for line in text.splitlines():
                if not line.startswith("|"):
                    continue
                cells = [c.strip().replace("*", "") for c in line.strip().strip("|").split("|")]
                if cells and rx.search(cells[0]):
                    nums = re.findall(r"-?\d+(?:\.\d+)?", cells[b["col"]])
                    val = nums[b.get("pick", 0)]
                    break
            if val is None:
                raise LookupError(f"no table row for {b['$cell']!r}")
        else:
            raise LookupError(f"unknown binding {b}")
        return _fmt(val, b)
    except Exception as e:  # never break the profile: fall back and report
        warn(f"{repo.name} {where}: {e}; using fallback {fb!r}")
        if fb is None:
            return ""
        return str(fb)


def load_project(entry, owner, offline):
    repo = Repo(owner, entry["repo"], offline)
    own = repo.file(".github/showcase.yml")
    if own:  # the project repo can own its panel
        try:
            entry = {**entry, **(yaml.safe_load(own) or {})}
            print(f"{repo.name}: using its own .github/showcase.yml")
        except yaml.YAMLError as e:
            warn(f"{repo.name}: .github/showcase.yml is not valid YAML ({e}); ignored")
    p = resolve(entry, repo, entry["repo"])
    p["updated"] = repo.updated()
    p["commits"] = repo.commits()
    p["url"] = f"https://github.com/{owner}/{entry['repo']}"
    return p



# ================================================================ stars
def fetch_stars(owner, name, offline):
    """Live star count from the GitHub API, or None if it can't be read."""
    if offline:
        return None
    req = urllib.request.Request(f"https://api.github.com/repos/{owner}/{name}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "profile-build"})
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return int(json.load(r)["stargazers_count"])
    except Exception as e:
        warn(f"{name}: could not read stars ({e}); keeping the last known count")
        return None


def last_stars():
    """Star counts written into the previous build's tiles, used as fallback."""
    out = {}
    for f in glob.glob(os.path.join(OUT, "*-*.svg")):
        m = re.search(r'data-stars="(\d+)"', open(f, encoding="utf-8").read())
        if m:
            out[os.path.basename(f).split("-", 1)[1][:-4]] = int(m.group(1))
    return out


# ================================================================ fonts
FONTS_BY_KEY = {"mono": ("HMono", 400, "JetBrainsMono-Regular.ttf"), "monob": ("HMono", 700, "JetBrainsMono-Bold.ttf"),
                "sans": ("HSans", 400, "Inter-400.otf"), "sansb": ("HSans", 600, "Inter-600.otf")}
CW = 0.6  # JetBrains Mono advance width, in em
_SANS = {}


def font_face(keys, text):
    """@font-face rules, each font cut down to the characters used."""
    out = ""
    for k in keys:
        fam, w, fn = FONTS_BY_KEY[k]
        f = ttLib.TTFont(os.path.join(FONTS, fn), recalcTimestamp=False)
        opt = subset.Options()
        opt.layout_features, opt.hinting, opt.name_IDs, opt.notdef_outline = [], False, [], True
        s = subset.Subsetter(opt)
        s.populate(text="".join(sorted(set(text) | {" "})))
        s.subset(f)
        f.flavor = "woff"
        buf = io.BytesIO()
        f.save(buf)
        b64 = base64.b64encode(buf.getvalue()).decode()
        out += f"@font-face{{font-family:'{fam}';font-weight:{w};src:url(data:font/woff;base64,{b64}) format('woff')}}"
    return out


def sans_w(t, size, bold=False):
    if bold not in _SANS:
        _SANS[bold] = ImageFont.truetype(os.path.join(FONTS, "Inter-600.otf" if bold else "Inter-400.otf"), 100)
    return _SANS[bold].getlength(t) * size / 100


def wrap_sans(s, px, size, bold=False):
    words, lines, cur = str(s).split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if sans_w(t, size, bold) > px and cur:
            lines.append(cur)
            cur = w
        else:
            cur = t
    return lines + [cur] if cur else lines


# ================================================================ palette
BG0, BG1 = "#05070d", "#0b1122"
EDGE, NODE, NODE_RING = "#8da2c9", "#0c1326", "#33415f"
INK, BODY, MUTED = "#f1f5fb", "#a9b4cc", "#66728c"
STAR = "M0,-1 L0.294,-0.405 L0.951,-0.309 L0.476,0.155 L0.588,0.809 L0,0.5 L-0.588,0.809 L-0.476,0.155 L-0.951,-0.309 L-0.294,-0.405Z"
COLOURS = {"blue": "#60a5fa", "pink": "#f472b6", "teal": "#2dd4bf", "violet": "#a78bfa",
           "amber": "#fbbf24", "orange": "#fb923c", "green": "#4ade80", "white": "#e2e8f0"}


def S(x, y, s, size, fill=INK, bold=False, anchor="start", extra=""):
    w = ' font-weight="600"' if bold else ""
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    return (f'<text class="s" x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{w}{a}{extra}>'
            f'{esc(str(s))}</text>')


def M(x, y, s, size, fill=MUTED, bold=False, anchor="start", extra=""):
    w = ' font-weight="700"' if bold else ""
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{w}{a}{extra}>{esc(str(s))}</text>'


def write_svg(name, w, h, body, alt, attrs=""):
    mono = re.findall(r'<text(?![^>]*class="s")[^>]*>([^<]*)<', body)
    sans = re.findall(r'<text[^>]*class="s"[^>]*>([^<]*)<', body)
    css = ""
    if mono:
        css += font_face(["mono", "monob"], "".join(html.unescape(t) for t in mono))
    if sans:
        css += font_face(["sans", "sansb"], "".join(html.unescape(t) for t in sans))
    style = (f"<style>{css}text{{font-family:'HMono',ui-monospace,Menlo,Consolas,monospace}}"
             ".s{font-family:'HSans',-apple-system,'Segoe UI',Helvetica,Arial,sans-serif}</style>")
    s = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
         f'aria-label="{esc(alt, {chr(34): "&quot;"})}"{attrs}><title>{esc(alt)}</title>{style}{body}</svg>\n')
    with open(os.path.join(OUT, name + ".svg"), "w", encoding="utf-8") as f:
        f.write(s)


def defs_common(w, h, glow_colour="#3b5bdb"):
    return (f'<defs>'
            f'<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{BG1}"/>'
            f'<stop offset="1" stop-color="{BG0}"/></linearGradient>'
            f'<radialGradient id="halo" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="{glow_colour}" stop-opacity="0.35"/>'
            f'<stop offset="1" stop-color="{glow_colour}" stop-opacity="0"/></radialGradient>'
            f'<filter id="blur" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="3"/></filter>'
            f'<filter id="soft" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="22"/></filter>'
            f'<pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse">'
            f'<circle cx="1" cy="1" r="1" fill="#ffffff" opacity="0.05"/></pattern>'
            f'</defs>')


def pulse(path, colour, dur, begin, r=3.6):
    """A glowing signal travelling along a path, forever."""
    mp = f'<animateMotion dur="{dur}s" begin="{begin:.2f}s" repeatCount="indefinite" path="{path}" keyPoints="0;1" keyTimes="0;1" calcMode="linear"/>'
    fade = (f'<animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.08;0.9;1" dur="{dur}s" '
            f'begin="{begin:.2f}s" repeatCount="indefinite"/>')
    return (f'<g opacity="0">{fade}{mp}<circle r="{r * 2.6:.1f}" fill="{colour}" opacity="0.45" filter="url(#blur)"/>'
            f'<circle r="{r}" fill="{colour}"/><circle r="{r * 0.45:.1f}" fill="#ffffff"/></g>')


# ================================================================ hero: data in, projects out
def hero(cfg, projects):
    W, H = 1000, 600
    b = defs_common(W, H)
    b += f'<rect width="{W}" height="{H}" rx="20" fill="url(#bg)"/>'
    b += f'<rect width="{W}" height="{H}" rx="20" fill="url(#dots)"/>'
    b += f'<ellipse cx="180" cy="90" rx="320" ry="200" fill="url(#halo)"/>'
    b += f'<ellipse cx="860" cy="470" rx="300" ry="220" fill="url(#halo)" opacity="0.7"/>'

    # who
    b += M(56, 70, "HIL KALATHIYA  ·  ML ENGINEER IN TRAINING", 12.5, "#7c8db5", extra=' letter-spacing="2.5"')
    b += S(54, 128, cfg["headline"][0], 46, INK, True, extra=' letter-spacing="-1.2"')
    b += S(54, 180, cfg["headline"][1], 46, "url(#hl)", True, extra=' letter-spacing="-1.2"')
    b += ('<defs><linearGradient id="hl" x1="0" x2="1"><stop offset="0" stop-color="#60a5fa"/>'
          '<stop offset="0.5" stop-color="#a78bfa"/><stop offset="1" stop-color="#f472b6"/></linearGradient></defs>')
    b += S(56, 216, cfg["sub"], 17, BODY)

    # the network
    xs = [150, 312, 478, 644, 806]
    sizes = [len(projects), 5, 6, 5, len(projects)]
    top, bot = 262, 566
    layers = []
    for x, n in zip(xs, sizes):
        layers.append([(x, top + (bot - top) * (i + 0.5) / n) for i in range(n)])
    edges = ""
    for a, c in zip(layers, layers[1:]):
        for p in a:
            for q in c:
                edges += f'M{p[0]:.0f} {p[1]:.0f}L{q[0]:.0f} {q[1]:.0f}'
    b += f'<path d="{edges}" stroke="{EDGE}" stroke-opacity="0.09" stroke-width="1" fill="none"/>'

    routes = ""
    n = len(projects)
    for i, p in enumerate(projects):
        col = COLOURS[p["colour"]]
        pts = [layers[0][i]]
        for L in layers[1:4]:
            k = min(len(L) - 1, max(0, round((i + 0.5) / n * len(L) - 0.5 + (0.6 if i % 2 else -0.6))))
            pts.append(L[k])
        pts.append(layers[4][i])
        d = "M" + "L".join(f"{x:.0f} {y:.0f}" for x, y in pts)
        routes += f'<path d="{d}" stroke="{col}" stroke-opacity="0.28" stroke-width="1.4" fill="none"/>'
        dur, beg = 3.2, i * 3.2 / n
        b_pulse = pulse(d, col, dur, beg)
        routes += b_pulse
        # the output node lights up when its signal arrives
        ox, oy = layers[4][i]
        routes += (f'<circle cx="{ox}" cy="{oy}" r="16" fill="{col}" opacity="0" filter="url(#blur)">'
                   f'<animate attributeName="opacity" values="0;0;0.8;0" keyTimes="0;0.86;0.95;1" dur="{dur}s" '
                   f'begin="{beg:.2f}s" repeatCount="indefinite"/></circle>')
    b += routes

    for li, L in enumerate(layers):
        for k, (x, y) in enumerate(L):
            if li in (0, 4):
                col = COLOURS[projects[k]["colour"]]
                b += f'<circle cx="{x}" cy="{y:.0f}" r="7" fill="{NODE}" stroke="{col}" stroke-width="2"/>'
                b += f'<circle cx="{x}" cy="{y:.0f}" r="2.6" fill="{col}"/>'
            else:
                d = 2.4 + (li * 7 + k * 3) % 5 * 0.4
                b += (f'<circle cx="{x}" cy="{y:.0f}" r="5.5" fill="{NODE}" stroke="{NODE_RING}" stroke-width="1.5">'
                      f'<animate attributeName="stroke" values="{NODE_RING};#6b7fae;{NODE_RING}" dur="{d:.1f}s" repeatCount="indefinite"/></circle>')
    for i, p in enumerate(projects):
        y = layers[0][i][1]
        b += S(xs[0] - 18, y + 5, p["input"], 14, BODY, anchor="end")
        b += S(xs[4] + 18, y + 5, p["title"], 14.5, INK, True)
    b += M(xs[0] - 18, top - 16, "DATA IN", 11, MUTED, anchor="end", extra=' letter-spacing="2"')
    b += M(xs[4] + 18, top - 16, "WHAT I BUILT", 11, MUTED, extra=' letter-spacing="2"')

    alt = (f"{cfg['name']}. {' '.join(cfg['headline'])} {cfg['sub']}. An animated neural network carries signals "
           f"from raw data on the left to the projects built from it on the right: "
           + "; ".join(f"{p['input']} to {p['title']}" for p in projects) + ".")
    write_svg("hero", W, H, b, alt)
    return alt


# ================================================================ project cards
CW_, CH_ = 500, 310


def mini_net(x0, y0, w, h, col, seed):
    """A tiny 3-layer network with one signal looping through it."""
    rnd = random.Random(seed)
    L = [[(x0 + w * f, y0 + h * (i + 0.5) / n) for i in range(n)] for f, n in ((0, 3), (0.5, 4), (1, 3))]
    b = ""
    for a, c in zip(L, L[1:]):
        for p in a:
            for q in c:
                b += f'<line x1="{p[0]:.0f}" y1="{p[1]:.0f}" x2="{q[0]:.0f}" y2="{q[1]:.0f}" stroke="{col}" stroke-opacity="0.14"/>'
    pts = [L[0][rnd.randrange(3)], L[1][rnd.randrange(4)], L[2][rnd.randrange(3)]]
    d = "M" + "L".join(f"{x:.0f} {y:.0f}" for x, y in pts)
    b += f'<path d="{d}" stroke="{col}" stroke-opacity="0.5" stroke-width="1.4" fill="none"/>'
    for layer in L:
        for x, y in layer:
            b += f'<circle cx="{x:.0f}" cy="{y:.0f}" r="4" fill="{NODE}" stroke="{col}" stroke-opacity="0.7" stroke-width="1.4"/>'
    b += pulse(d, col, 2.2, rnd.uniform(0, 2), r=3)
    return b


def card(t, idx):
    W, H = CW_, CH_
    col = COLOURS[t["colour"]]
    b = defs_common(W, H, col)
    b += f'<rect x="6" y="6" width="{W - 12}" height="{H - 12}" rx="18" fill="url(#bg)" stroke="#1d2640" stroke-width="1.5"/>'
    b += f'<clipPath id="c"><rect x="6" y="6" width="{W - 12}" height="{H - 12}" rx="18"/></clipPath>'
    b += f'<g clip-path="url(#c)"><ellipse cx="{W - 40}" cy="30" rx="200" ry="140" fill="url(#halo)"/>'
    b += f'<rect x="6" y="6" width="{W - 12}" height="{H - 12}" fill="url(#dots)"/></g>'
    b += mini_net(W - 150, 34, 100, 74, col, idx)

    L = 34
    b += M(L, 50, f"{idx + 1:02d}  {t['kicker'].upper()}", 11.5, col, True, extra=' letter-spacing="1.8"')
    title_w = W - 190 - L
    ts = min(32, 32 * title_w / max(1, sans_w(t["title"], 32, True)))
    b += S(L, 92, t["title"], round(ts, 1), INK, True, extra=' letter-spacing="-0.6"')
    y = 124
    for ln in wrap_sans(t["tagline"], W - 2 * L, 15.5)[:3]:
        b += S(L, y, ln, 15.5, BODY)
        y += 22
    big = str(t["stat"]["value"])
    bs = min(46, 46 * 200 / max(1, sans_w(big, 46, True)))
    b += S(L - 1, H - 70, big, round(bs, 1), col, True, extra=' letter-spacing="-1"')
    lx = L + sans_w(big, bs, True) + 14
    for k, ln in enumerate(wrap_sans(t["stat"]["label"], W - L - lx, 13)[:2]):
        b += S(lx, H - 86 + k * 18 + (9 if len(wrap_sans(t["stat"]["label"], W - L - lx, 13)) == 1 else 0), ln, 13, BODY)
    b += f'<line x1="{L}" y1="{H - 50}" x2="{W - L}" y2="{H - 50}" stroke="#1d2640"/>'
    b += M(L, H - 26, t.get("where", ""), 11.5, MUTED)
    stars = t.get("stars")
    if stars is not None:
        s = str(stars)
        tx = W - L - len(s) * 13 * 0.6
        b += f'<path d="{STAR}" transform="translate({tx - 11:.1f} {H - 30.5:.1f}) scale(5.5)" fill="{col}"/>'
        b += M(W - L, H - 26, s, 13, INK, True, anchor="end")
    elif t.get("cta"):
        b += M(W - L, H - 26, t["cta"], 11.5, col, True, anchor="end")

    alt = (f"{t['title']}: {t['tagline']} {big} {t['stat']['label']}."
           + (f" {stars} star{'s' if stars != 1 else ''}." if stars is not None else ""))
    attrs = f' data-stars="{stars}"' if stars is not None else ""
    write_svg("card-" + t["key"], W, H, b, alt, attrs)
    return alt


# ================================================================ README
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="use .cache/ without fetching")
    args = ap.parse_args()
    cfg = yaml.safe_load(open(os.path.join(ROOT, "showcase.yml"), encoding="utf-8"))
    os.makedirs(OUT, exist_ok=True)
    prev = last_stars()
    for f in glob.glob(os.path.join(OUT, "*.svg")):
        os.remove(f)

    projects = []
    for e in cfg["projects"]:
        p = load_project(e, cfg["owner"], args.offline)
        p["key"] = p["repo"].lower()
        s = fetch_stars(cfg["owner"], p["repo"], args.offline)
        p["stars"] = s if s is not None else prev.get(p["key"], 0)
        projects.append(p)
    extras = [{**x, "key": x["id"], "stars": None} for x in cfg.get("extra", [])]

    hero_alt = hero(cfg, projects)

    def img(t, i):
        alt = esc(card(t, i), {'"': "&quot;"})
        return f'<a href="{t["url"]}"><img src="assets/card-{t["key"]}.svg" width="50%" alt="{alt}"></a>'

    cards = [img(t, i) for i, t in enumerate(projects + extras)]
    rows = ["".join(cards[i:i + 2]) for i in range(0, len(cards), 2)]
    links = " &nbsp;·&nbsp; ".join(f'<a href="{u}">{esc(n)}</a>' for n, u in cfg["links"])
    md = ["<!-- Generated by tools/build.py from showcase.yml. Edit showcase.yml, not this file. -->", "",
          f'<img src="assets/hero.svg" width="100%" alt="{esc(hero_alt, {chr(34): "&quot;"})}">', "",
          f'<p align="center">{links}</p>', "",
          f'<p align="center">{"<br>".join(rows)}</p>', ""]
    with open(os.path.join(ROOT, "README.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    print(f"built {len(os.listdir(OUT))} assets for {len(projects)} projects; {len(WARNINGS)} warning(s)")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Profile build\n\n")
            f.write("\n".join(f"- ⚠️ {w}" for w in WARNINGS) or "All live values found.")
            f.write("\n")


if __name__ == "__main__":
    main()
