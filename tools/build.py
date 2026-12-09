#!/usr/bin/env python3
"""Rebuilds the profile from showcase.yml and the live state of each project repo.

For every project listed in showcase.yml it makes a light treeless clone of the
repository, reads the values the config points at (README numbers, commit
count, last-update date, test counts...), draws a terminal-style hero and one
tile per project as self-contained SVGs (font embedded) and writes README.md.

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
    for f in glob.glob(os.path.join(OUT, "tile-*.svg")):
        m = re.search(r'data-stars="(\d+)"', open(f, encoding="utf-8").read())
        if m:
            out[os.path.basename(f)[5:-4]] = int(m.group(1))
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


# ================================================================ palette (monochrome, like a terminal)
BG, PANEL, LINE = "#0e0e0e", "#0e0e0e", "#3a3a3a"
INK, GREY, DIM = "#ececec", "#a3a3a3", "#6e6e6e"
TILE = "#161616"
STAR = "M0,-1 L0.294,-0.405 L0.951,-0.309 L0.476,0.155 L0.588,0.809 L0,0.5 L-0.588,0.809 L-0.476,0.155 L-0.951,-0.309 L-0.294,-0.405Z"


def T(x, y, s, size, fill=INK, bold=False, anchor="start", fam="m", extra=""):
    w = ' font-weight="700"' if bold and fam == "m" else (' font-weight="600"' if bold else "")
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    c = ' class="s"' if fam == "s" else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{w}{a}{c}{extra}>{esc(str(s))}</text>'


def write_svg(name, w, h, body, alt, attrs="", rx=None):
    mono = re.findall(r'<text(?![^>]*class="s")[^>]*>([^<]*)<', body)
    sans = re.findall(r'<text[^>]*class="s"[^>]*>([^<]*)<', body)
    mono_t = "".join(html.unescape(t) for t in mono)
    sans_t = "".join(html.unescape(t) for t in sans)
    keys, text = [], ""
    if mono_t:
        keys += ["mono", "monob"]
    if sans_t:
        keys += ["sans", "sansb"]
    css = ""
    if mono_t:
        css += font_face(["mono", "monob"], mono_t)
    if sans_t:
        css += font_face(["sans", "sansb"], sans_t)
    style = (f"<style>{css}text{{font-family:'HMono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre}}"
             ".s{font-family:'HSans',-apple-system,'Segoe UI',Helvetica,Arial,sans-serif}</style>")
    s = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 {w} {h}" '
         f'width="{w}" height="{h}" role="img" aria-label="{esc(alt, {chr(34): "&quot;"})}"{attrs}>'
         f'<title>{esc(alt)}</title>{style}{body}</svg>\n')
    with open(os.path.join(OUT, name + ".svg"), "w", encoding="utf-8") as f:
        f.write(s)


# ================================================================ 3D ASCII double helix
RAMP = " .,-~:;=!*#$@"


def helix_points(turns=1.5, R=0.95, rt=0.24, rr=0.09, phase=2.3, rungs=10, H=3.4):
    """Surface points (with normals) of a DNA-like double helix with rungs."""
    pts, tmax = [], turns * 2 * math.pi
    k = H / tmax

    def c(t, ph):
        return (R * math.cos(t + ph), k * t - H / 2, R * math.sin(t + ph))

    for ph in (0.0, phase):
        n = 420
        for i in range(n):
            t = tmax * i / (n - 1)
            x, y, z = c(t, ph)
            tx, ty, tz = -R * math.sin(t + ph), k, R * math.cos(t + ph)
            tl = math.sqrt(tx * tx + ty * ty + tz * tz)
            tx, ty, tz = tx / tl, ty / tl, tz / tl
            nx, ny, nz = math.cos(t + ph), 0.0, math.sin(t + ph)
            bx, by, bz = ty * nz - tz * ny, tz * nx - tx * nz, tx * ny - ty * nx
            for j in range(28):
                u = 2 * math.pi * j / 28
                cu, su = math.cos(u), math.sin(u)
                mx, my, mz = nx * cu + bx * su, ny * cu + by * su, nz * cu + bz * su
                pts.append((x + rt * mx, y + rt * my, z + rt * mz, mx, my, mz))
    for i in range(rungs):
        t = tmax * (i + 0.5) / rungs
        a, b = c(t, 0.0), c(t, phase)
        d = [b[q] - a[q] for q in range(3)]
        L = math.sqrt(sum(v * v for v in d))
        d = [v / L for v in d]
        n1 = (d[1] * 0 - d[2] * 1, d[2] * 0 - d[0] * 0, d[0] * 1 - d[1] * 0)
        l1 = math.sqrt(sum(v * v for v in n1))
        n1 = [v / l1 for v in n1]
        n2 = (d[1] * n1[2] - d[2] * n1[1], d[2] * n1[0] - d[0] * n1[2], d[0] * n1[1] - d[1] * n1[0])
        for s in range(60):
            f = s / 59
            cc = [a[q] + (b[q] - a[q]) * f for q in range(3)]
            for j in range(14):
                u = 2 * math.pi * j / 14
                m = [n1[q] * math.cos(u) + n2[q] * math.sin(u) for q in range(3)]
                pts.append((cc[0] + rr * m[0], cc[1] + rr * m[1], cc[2] + rr * m[2], *m))
    return pts


_PTS = []


def helix_frame(theta, cols, rows, tilt=0.45, aspect=0.55, zoom=1.0):
    if not _PTS:
        _PTS.extend(helix_points())
    ct, st, cz, sz = math.cos(theta), math.sin(theta), math.cos(tilt), math.sin(tilt)
    lx, ly, lz = -0.5, 0.5, 0.75
    ll = math.sqrt(lx * lx + ly * ly + lz * lz)
    lx, ly, lz = lx / ll, ly / ll, lz / ll
    zb = [[-1e9] * cols for _ in range(rows)]
    out = [[" "] * cols for _ in range(rows)]
    sc = rows / 4.2 * zoom
    for x, y, z, nx, ny, nz in _PTS:
        x1, z1 = x * ct + z * st, -x * st + z * ct
        nx1, nz1 = nx * ct + nz * st, -nx * st + nz * ct
        x2, y2 = x1 * cz - y * sz, x1 * sz + y * cz
        nx2, ny2 = nx1 * cz - ny * sz, nx1 * sz + ny * cz
        col, row = int(cols / 2 + x2 * sc / aspect), int(rows / 2 - y2 * sc)
        if 0 <= col < cols and 0 <= row < rows and -z1 > zb[row][col]:
            zb[row][col] = -z1
            lum = max(0.0, nx2 * lx + ny2 * ly - nz1 * lz)
            out[row][col] = RAMP[1 + min(len(RAMP) - 2, int(lum * (len(RAMP) - 1)))]
    return ["".join(r).rstrip() for r in out]


def ascii_anim(cx, top, cols, rows, size, lh, n, dur, begin, loop, fill=INK, zoom=1.0):
    """Frames of the turning helix, each shown in its own time slot."""
    x0 = cx - cols * size * CW / 2
    g = ""
    for i in range(n):
        lines = helix_frame(2 * math.pi * i / n * (1 if loop else 0.75), cols, rows, zoom=zoom)
        body = "".join(f'<text x="{x0:.1f}" y="{top + r * lh:.1f}" font-size="{size}" xml:space="preserve">{esc(ln)}</text>'
                       for r, ln in enumerate(lines) if ln.strip())
        vals = ";".join("inline" if k == i else "none" for k in range(n)) + ("" if loop else ";none")
        rep = 'repeatCount="indefinite"' if loop else 'fill="freeze"'
        g += (f'<g display="none">{body}<animate attributeName="display" values="{vals}" calcMode="discrete" '
              f'begin="{begin}s" dur="{dur}s" {rep}/></g>')
    return f'<g fill="{fill}">{g}</g>'


def fade(begin, dur=0.4, to=1, frm=0):
    return f'<animate attributeName="opacity" from="{frm}" to="{to}" begin="{begin}s" dur="{dur}s" fill="freeze"/>'


# ================================================================ hero
def hero(cfg):
    W, H = 1000, 470
    b = f'<rect width="{W}" height="{H}" rx="14" fill="{BG}"/>'
    b += f'<clipPath id="win"><rect width="{W}" height="{H}" rx="14"/></clipPath>'

    # act 1: a warp through streaks of light, with a big turning helix
    rnd = random.Random(2027)
    cx, cy = W / 2, H / 2
    act1 = ""
    for _ in range(70):
        th = rnd.uniform(0, 2 * math.pi)
        r0, ln = rnd.uniform(60, 220), rnd.uniform(14, 34)
        r1 = r0 + rnd.uniform(380, 560)
        st, du = rnd.uniform(0, 2.6), rnd.uniform(0.7, 1.2)
        c, s = math.cos(th), math.sin(th) * 0.62
        col = rnd.choice(["#555", "#777", "#999", "#bbb"])
        p = lambda r: (cx + r * c, cy + r * s)
        a0, a1, e0, e1 = p(r0), p(r0 + ln), p(r1), p(r1 + ln * 1.8)
        act1 += (f'<line x1="{a0[0]:.0f}" y1="{a0[1]:.0f}" x2="{a1[0]:.0f}" y2="{a1[1]:.0f}" stroke="{col}" '
                 f'stroke-width="1.4" opacity="0">'
                 + "".join(f'<animate attributeName="{k}" from="{f:.0f}" to="{t:.0f}" begin="{st:.2f}s" dur="{du:.2f}s" '
                           f'fill="freeze" calcMode="spline" keySplines="0.6 0 1 1"/>'
                           for k, f, t in [("x1", a0[0], e0[0]), ("y1", a0[1], e0[1]), ("x2", a1[0], e1[0]), ("y2", a1[1], e1[1])])
                 + f'<animate attributeName="opacity" values="0;1;0" begin="{st:.2f}s" dur="{du:.2f}s" fill="freeze"/></line>')
    big_rows, big_lh = 32, 12.2
    act1 += ascii_anim(cx, cy - big_rows * big_lh / 2 + 9, 66, big_rows, 11.5, big_lh, 36, 3.4, 0.1, False)
    t2 = 3.4
    b += f'<g clip-path="url(#win)">{act1}{fade(t2 - 0.3, 0.4, 0, 1)}</g>'

    # act 2: the terminal
    act2 = ""
    for i in range(3):
        act2 += f'<circle cx="{26 + i * 18}" cy="22" r="5.5" fill="#3d3d3d"/>'
    act2 += T(W / 2, 27, f"~/{cfg['owner']}", 13, DIM, anchor="middle")
    px, py, pw, ph = 22, 54, W - 44, 296
    act2 += f'<rect x="{px}" y="{py}" width="{pw}" height="{ph}" rx="8" fill="none" stroke="{LINE}" stroke-width="1.2"/>'
    lab = cfg["owner"]
    act2 += f'<rect x="{px + 14}" y="{py - 8}" width="{(len(lab) + 2) * 14 * CW:.0f}" height="16" fill="{BG}"/>'
    act2 += T(px + 14 + 14 * CW, py + 5, lab, 14, GREY)

    lc = px + 166
    act2 += T(lc, py + 40, cfg["name"], 15, INK, True, "middle")
    act2 += ascii_anim(lc, py + 62, 46, 20, 9, 9.6, 36, 5.4, t2, True, fill=INK, zoom=1.25)
    act2 += T(lc, py + ph - 22, cfg["where"], 13, GREY, anchor="middle")
    act2 += f'<line x1="{px + 334}" y1="{py + 26}" x2="{px + 334}" y2="{py + ph - 22}" stroke="{LINE}"/>'

    rx_, y = px + 362, py + 40
    secs = [("About", cfg["about"]), ("Stack", [" · ".join(cfg["stack"])]), ("Wins", cfg["wins"])]
    for k, (head, lines) in enumerate(secs):
        if k == 1:
            act2 += f'<line x1="{rx_}" y1="{y - 12}" x2="{px + pw - 26}" y2="{y - 12}" stroke="{LINE}"/>'
            y += 12
        act2 += T(rx_, y, head, 14, INK, True)
        y += 25
        for ln in lines:
            act2 += T(rx_, y, ln, 14, GREY)
            y += 22
        y += 14

    q = cfg["prompt"]
    by = py + ph + 20
    act2 += f'<rect x="{px}" y="{by}" width="{pw}" height="42" rx="8" fill="none" stroke="#5a5a5a" stroke-width="1.2"/>'
    act2 += T(px + 18, by + 26, ">", 14, INK, True)
    act2 += T(px + 48, by + 26, f'Try "{q}"', 14, GREY)
    cur = px + 48 + (len(q) + 6) * 14 * CW + 4
    act2 += (f'<rect x="{cur:.0f}" y="{by + 13}" width="8" height="17" fill="{GREY}" opacity="0">'
             f'<animate attributeName="opacity" values="1;1;0;0" keyTimes="0;0.5;0.5;1" calcMode="discrete" '
             f'begin="{t2 + 0.6}s" dur="1.1s" repeatCount="indefinite"/></rect>')
    act2 += T(px + 18, by + 66, cfg["hint"], 12.5, DIM)
    b += f'<g opacity="0">{fade(t2, 0.5)}{act2}</g>'

    alt = (f"A terminal. A warp through streaks of light and a large turning ASCII DNA helix, then a welcome panel "
           f"for {cfg['name']}, {cfg['where']}. About: {' '.join(cfg['about'])} Stack: {', '.join(cfg['stack'])}. "
           f"Wins: {' '.join(cfg['wins'])}.")
    write_svg("hero", W, H, b, alt)
    return alt


# ================================================================ tile art
# Every tile picture is drawn here as animated ASCII in one palette, so the
# grid reads as one piece of work: dark panel, grey type, one accent.
ACC = "#ff6b35"
G = {0: "#262626", 1: "#3d3d3d", 2: "#5e5e5e", 3: "#8a8a8a", 4: "#bdbdbd", 5: "#ececec", "a": ACC}
FS, CWP, LH = 20, 12.0, 23.0


def set_font(fs, lh):
    global FS, CWP, LH
    FS, CWP, LH = fs, fs * 0.6, lh


class Canvas:
    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.g = [[None] * cols for _ in range(rows)]

    def put(self, x, y, text, col=3):
        if not 0 <= y < self.rows:
            return self
        for i, ch in enumerate(str(text)):
            if 0 <= x + i < self.cols:
                self.g[y][x + i] = None if ch == " " else (ch, col)
        return self

    def svg(self, x0, y0, bold_acc=True, fs=None, lh=None):
        fs, lh = fs or FS, lh or LH
        cw = fs * 0.6
        out = ""
        for r, row in enumerate(self.g):
            spans, c = "", 0
            while c < self.cols:
                if row[c] is None:
                    c += 1
                    continue
                col, run, j = row[c][1], "", c
                while j < self.cols and (row[j] is None or row[j][1] == col):
                    run += row[j][0] if row[j] else " "
                    j += 1
                run = run.rstrip()
                if not run:
                    c += 1
                    continue
                w = ' font-weight="700"' if col == "a" and bold_acc else ""
                spans += f'<tspan x="{x0 + c * cw:.1f}" fill="{G[col]}"{w}>{esc(run)}</tspan>'
                c += max(1, len(run))
            if spans:
                out += f'<text y="{y0 + r * lh:.1f}" font-size="{fs}">{spans}</text>'
        return out


def window(D, on, off, fade_s=0.25):
    """opacity animation: visible from `on` to `off` seconds of a D-second loop."""
    pts = [(0, 0)]
    for t, v in [(on - fade_s, 0), (on, 1), (off, 1), (off + fade_s, 0)]:
        t = min(max(t, 0), D)
        if t > pts[-1][0] or (t == pts[-1][0] and v != pts[-1][1] and t > 0):
            pts.append((t, v))
    if pts[-1][0] < D:
        pts.append((D, pts[-1][1]))
    if on <= 0:
        pts[0] = (0, 1)
    kt = ";".join(f"{t / D:.4f}" for t, _ in pts)
    vs = ";".join(str(v) for _, v in pts)
    return f'<animate attributeName="opacity" values="{vs}" keyTimes="{kt}" dur="{D}s" repeatCount="indefinite"/>'


def layer(canvas, x0, y0, anim=""):
    return f'<g opacity="{0 if anim else 1}">{anim}{canvas.svg(x0, y0)}</g>' if anim else canvas.svg(x0, y0)


def image_ascii(im, cols, rows, gamma=1.0):
    from PIL import ImageOps
    g = im.convert("L").resize((cols, rows), Image.LANCZOS)
    mask = g.point(lambda v: 255 if v > 18 else 0)
    g = ImageOps.equalize(g, mask=mask)
    ramp = " .:-=+*#%@"
    cv = Canvas(cols, rows)
    for y in range(rows):
        for x in range(cols):
            v = (g.getpixel((x, y)) / 255) ** gamma
            if v < 0.08:
                continue
            k = min(len(ramp) - 1, max(1, int(v * len(ramp))))
            cv.g[y][x] = (ramp[k], min(5, 1 + int(v * 5)))
    return cv


def plot(cv, ys, top, h, x0=0, ch="•", col=4, joins=True):
    """Plot a series (0..1, one value per column) into rows top..top+h-1."""
    prev = None
    for i, v in enumerate(ys):
        r = top + int(round((1 - v) * (h - 1)))
        if joins and prev is not None and abs(r - prev) > 1:
            for rr in range(min(r, prev) + 1, max(r, prev)):
                cv.put(x0 + i, rr, "│", 1 if col != "a" else "a")
        c = ch if not isinstance(col, str) else ch
        cv.put(x0 + i, r, c, col)
        prev = r


# ---------------------------------------------------------------- per project
def bar(cv, x, y, w, frac):
    n = max(0, min(w, round(frac * w)))
    cv.put(x, y, "█" * n, "a").put(x + n, y, "░" * (w - n), 0)


def art_crohn(t, cols, rows, x0, y0):
    """Real capsule frames from the repo, drawn as ASCII, with a scan line."""
    repo, a = t["_repo"], t["art"]
    gap = 2 * CWP
    fw = (cols * CWP - 2 * gap) / 3
    fh = min(fw, (rows - 4) * LH - 6)
    fw = fh
    span = 3 * fw + 2 * gap
    sx = x0 + (cols * CWP - span) / 2
    top = y0 - FS * 0.85
    ifs = max(4.0, fh / 26 / 1.05)
    ilh = ifs * 1.05
    fr, fc = int(fh / ilh), int(fw / (ifs * 0.6))
    b = ""
    for k, (path, label) in enumerate(a["frames"]):
        im = repo_image(repo, path)
        fx = sx + k * (fw + gap)
        if im is not None:
            b += image_ascii(im, fc, fr, gamma=1.5).svg(fx, top + ilh, fs=ifs, lh=ilh)
        lesion = label != "normal"
        b += Canvas(14, 1).put(0, 0, ("● " if lesion else "○ ") + label, "a" if lesion else 3).svg(fx, top + fh + LH)
    b += (f'<rect x="0" y="{top:.0f}" width="3" height="{fh:.0f}" fill="{ACC}">'
          f'<animate attributeName="x" values="{sx:.0f};{sx + span:.0f}" dur="3.6s" repeatCount="indefinite"/></rect>')
    b += (f'<rect x="0" y="{top:.0f}" width="70" height="{fh:.0f}" fill="{ACC}" opacity="0.12">'
          f'<animate attributeName="x" values="{sx - 70:.0f};{sx + span - 70:.0f}" dur="3.6s" repeatCount="indefinite"/></rect>')
    cw3 = cols // 3
    cv = Canvas(cols, 2)
    for k, r in enumerate(a["results"]):
        v = str(r["value"])
        x = k * cw3
        cv.put(x, 0, r["label"], 3).put(x + cw3 - 2 - len(v), 0, v, 5)
        bar(cv, x, 1, cw3 - 2, num(r.get("frac") or v))
    return b + cv.svg(x0, y0 + (rows - 2) * LH)


def art_ectd(t, cols, rows, x0, y0):
    """The draft's placeholders turn into numbers, each lit up in the fact store."""
    a = t["art"]
    D, b = 9.0, ""
    left = cols - 19
    head = Canvas(cols, 2).put(0, 0, a["section"], 5).put(left + 2, 0, "fact store", 5)
    b += head.svg(x0, y0)
    n = len(a["doc"])
    facts = Canvas(cols - left - 2, rows)
    for i, (draft, filled, fact) in enumerate(a["doc"]):
        on = 0.8 + i * (6.0 / n)
        y = 2 + i * 1.5
        dc, x = Canvas(left, 1), 0
        for part in re.split(r"(\{\{[^}]+\}\})", draft):
            dc.put(x, 0, part, 2 if part.startswith("{{") else 4)
            x += len(part)
        fc, x = Canvas(left, 1), 0
        for part in re.split(r"(\[[^\]]+\])", filled):
            s = part.strip("[]") if part.startswith("[") else part
            fc.put(x, 0, s, "a" if part.startswith("[") else 4)
            x += len(s)
        b += layer(dc, x0, y0 + y * LH, window(D, 0, on))
        b += layer(fc, x0, y0 + y * LH, window(D, on, D - 0.4))
        fl = Canvas(cols - left - 2, 1).put(0, 0, fact, 2)
        b += fl.svg(x0 + (left + 2) * CWP, y0 + y * LH)
        hl = Canvas(cols - left - 2, 1).put(0, 0, fact, "a")
        b += layer(hl, x0 + (left + 2) * CWP, y0 + y * LH, window(D, on - 0.1, on + 1.0, 0.2))
        # a link from the number to its fact
        lk = f'<line x1="{x0 + (left - 1) * CWP:.0f}" y1="{y0 + y * LH - 6:.0f}" x2="{x0 + (left + 1.6) * CWP:.0f}" y2="{y0 + y * LH - 6:.0f}" stroke="{ACC}" stroke-width="2"/>'
        b += f'<g opacity="0">{window(D, on, on + 1.0, 0.2)}{lk}</g>'
    b += f'<line x1="{x0 + (left + 0.8) * CWP:.0f}" y1="{y0 + 1.0 * LH:.0f}" x2="{x0 + (left + 0.8) * CWP:.0f}" y2="{y0 + (rows - 2.2) * LH:.0f}" stroke="#262626"/>'
    foot = Canvas(cols, 1).put(0, 0, a["footer"], 3)
    b += foot.svg(x0, y0 + (rows - 1) * LH)
    return b


def art_hospital(t, cols, rows, x0, y0):
    rnd = random.Random(11)
    D, b = 6.0, ""
    base = Canvas(cols, rows)
    wards = [("ICU", 0.92), ("HDU", 0.81), ("Med", 0.74), ("Surg", 0.62), ("Paeds", 0.45)]
    nb, flips = cols - 11, []
    for i, (w, occ) in enumerate(wards):
        icu = i == 0
        base.put(0, i, w, 5 if icu else 3)
        cells = [k < round(occ * nb) for k in range(nb)]
        rnd.shuffle(cells)
        for k, c in enumerate(cells):
            base.put(6 + k, i, "█" if c else "░", ("a" if icu else 4) if c else 0)
        base.put(cols - 4, i, f"{round(occ * 100)}%".rjust(4), "a" if icu else 3)
        k = rnd.randrange(nb)
        flips.append((6 + k, i, not cells[k], icu))
    b += base.svg(x0, y0)
    for j, (x, y, c, icu) in enumerate(flips):
        cv = Canvas(cols, rows).put(x, y, "█" if c else "░", ("a" if icu else 4) if c else 0)
        on = 0.4 + j * (D - 1.2) / len(flips)
        cover = f'<rect x="{x0 + x * CWP:.1f}" y="{y0 + (y - 1) * LH + 6:.1f}" width="{CWP:.1f}" height="{LH}" fill="#0b0b0b"/>'
        b += f'<g opacity="0">{window(D, on, on + 1.4, 0.1)}{cover}{cv.svg(x0, y0)}</g>'
    sp = Canvas(cols, rows)
    sp.put(0, rows - 2, "ICU demand · next 48 h", 3)
    blocks = "▁▂▃▄▅▆▇"
    hist = [0.3 + 0.2 * math.sin(i / 3) + 0.06 * rnd.random() for i in range(18)]
    fc = [hist[-1] + 0.035 * i + 0.06 * math.sin(i / 2) for i in range(1, cols - 17)]
    for i, v in enumerate(hist + fc):
        sp.put(i, rows - 1, blocks[max(0, min(6, int(v * 7)))], 3 if i < len(hist) else "a")
    return b + sp.svg(x0, y0)


def art_openenv(t, cols, rows, x0, y0):
    a = t["art"]
    D, b = 7.0, ""
    base = Canvas(cols, rows)
    base.put(0, 0, "age", 2).put(5, 0, "city", 2).put(16, 0, "income", 2)
    data = [(("34", None), ("Surat", None), ("41,200", None)),
            (("NaN", "29"), ("Surat", None), ("38,900", None)),
            (("27", None), ("surat ", "Surat"), ("1e9", "52,300")),
            (("-1", "41"), ("Rajkot", None), ("45,100", None))]
    xs, fixes = [0, 5, 16], []
    for i, row in enumerate(data):
        y = 1 + i
        for (v, fix), x in zip(row, xs):
            base.put(x, y, v, "a" if fix else 4)
            if fix:
                fixes.append((x, y, v, fix))
    b += base.svg(x0, y0)
    for j, (x, y, old, new) in enumerate(fixes):
        on = 0.8 + j * 1.1
        cover = f'<rect x="{x0 + x * CWP - 1:.1f}" y="{y0 + (y - 1) * LH + 6:.1f}" width="{len(old) * CWP + 2:.1f}" height="{LH}" fill="#0b0b0b"/>'
        cv = Canvas(cols, rows).put(x, y, new, 5)
        b += f'<g opacity="0">{window(D, on, D - 0.3)}{cover}{cv.svg(x0, y0)}</g>'
        cur = Canvas(cols, rows).put(x + len(old) + (0 if x == 16 else 1), y, "←", "a")
        b += layer(cur, x0, y0, window(D, on - 0.5, on, 0.1))
    sc = str(a["score"])
    tail = Canvas(cols, rows)
    tail.put(0, rows - 2, "PPO agent · hardest task", 3)
    tail.put(0, rows - 1, "score", 3).put(cols - len(sc), rows - 1, sc, 5)
    bar(tail, 6, rows - 1, cols - len(sc) - 7, num(sc))
    return b + tail.svg(x0, y0)


def art_mdt(t, cols, rows, x0, y0):
    rnd = random.Random(5)
    D = 9.0
    head = Canvas(cols, 1).put(0, 0, "RSRP · cell 4821", 3).put(cols - 6, 0, "● live", "a")
    n, h = cols * 2, rows - 2
    ys, spikes = [], []
    for i in range(n):
        v = 0.62 + 0.16 * math.sin(i / 4.0) + rnd.uniform(-0.07, 0.07)
        if i % 21 == 14:
            v = 0.0
            spikes.append(i)
        ys.append(max(0.0, min(1.0, v)))
    wave = Canvas(n, h)
    plot(wave, ys, 0, h, ch="•", col=4)
    for i in spikes:
        wave.put(i, h - 1, "●", "a")
    W = cols * CWP
    clip = f'<clipPath id="wv"><rect x="{x0}" y="{y0 + 4:.0f}" width="{W:.0f}" height="{h * LH + 6:.0f}"/></clipPath>'
    scroll = (f'<g clip-path="url(#wv)"><g><animateTransform attributeName="transform" type="translate" '
              f'values="{x0:.1f} {y0 + LH:.1f};{x0 - W:.1f} {y0 + LH:.1f}" dur="{D}s" repeatCount="indefinite"/>'
              f'{wave.svg(0, 0)}</g></g>')
    foot = Canvas(cols, 1).put(0, 0, "●", "a").put(2, 0, "drop flagged · 0.4 s", 3)
    return clip + head.svg(x0, y0) + scroll + foot.svg(x0, y0 + (rows - 1) * LH)


def art_misinfo(t, cols, rows, x0, y0):
    D, b = 8.0, ""
    base = Canvas(cols, rows)
    base.put(0, 0, "“Hot water every hour", 5).put(0, 1, " cures the flu.”", 5)
    b += base.svg(x0, y0)
    claims = [("cures the flu", "FALSE", "a"), ("hourly dose works", "FALSE", "a"), ("flu is a virus", "TRUE", 4)]
    for i, (c, v, col) in enumerate(claims):
        y = 3 + i
        on = 1.0 + i * 1.6
        b += Canvas(cols, rows).put(0, y, c, 3).svg(x0, y0)
        b += layer(Canvas(cols, rows).put(cols - 3, y, "···", 2), x0, y0, window(D, 0, on))
        b += layer(Canvas(cols, rows).put(cols - len(v), y, v, col), x0, y0, window(D, on, D - 0.3))
    src = Canvas(cols, rows).put(0, rows - 1, "6 sources · who.int", 2)
    return b + layer(src, x0, y0, window(D, 5.8, D - 0.3))


def art_senso(t, cols, rows, x0, y0):
    D = 3.0
    beat = [0.45] * 3 + [0.55, 0.6, 0.5, 0.45, 0.35, 1.0, 0.0, 0.45, 0.45, 0.6, 0.66, 0.55, 0.45, 0.45]
    ys = (beat * 3)[:cols]
    h = rows - 3
    ecg = Canvas(cols, h)
    plot(ecg, ys, 0, h, ch="•", col="a")
    W = cols * CWP
    clip = (f'<clipPath id="ecg"><rect x="{x0 - 2}" y="{y0 + 4:.0f}" height="{h * LH + 6:.0f}" width="0">'
            f'<animate attributeName="width" values="0;{W + 4:.0f};{W + 4:.0f}" keyTimes="0;0.85;1" dur="{D}s" repeatCount="indefinite"/>'
            f'</rect></clipPath>')
    head = Canvas(cols, 1).put(0, 0, "bed 7 · gown 03", 3).put(cols - 6, 0, "● live", "a")
    vit = Canvas(cols, 1).put(0, 0, "HR", 2).put(3, 0, "78", 5).put(7, 0, "SpO2", 2).put(12, 0, "98%", 5).put(17, 0, "36.8°C", 5)
    alert = Canvas(cols, 1).put(0, 0, "fall → SMS to nurse", "a")
    return (clip + head.svg(x0, y0) + f'<g clip-path="url(#ecg)">{ecg.svg(x0, y0 + LH)}</g>'
            + vit.svg(x0, y0 + (rows - 2) * LH)
            + layer(alert, x0, y0 + (rows - 1) * LH, window(6.0, 2.5, 5.6, 0.15)))


ARTS = {"crohn": art_crohn, "ectd": art_ectd, "hospital": art_hospital, "openenv": art_openenv,
        "mdt": art_mdt, "misinfo": art_misinfo, "senso": art_senso}


# ================================================================ tiles
SIZES = {"wide": (846, 400, 290), "small": (422, 340, 226)}


def star_badge(x, y, n, size):
    s = str(n)
    tx = x - sans_w(s, size, True)
    r = size * 0.36
    return (f'<path d="{STAR}" transform="translate({tx - r - 7:.1f} {y - size * 0.36:.1f}) scale({r:.1f})" fill="{INK}"/>'
            + T(x, y, s, size, INK, True, "end", "s"))


def repo_image(repo, path):
    try:
        raw = subprocess.run(["git", "-C", repo.dir, "show", f"HEAD:{path}"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(raw))
    except Exception as e:
        warn(f"{repo.name}: image {path} not found ({e})")
        return None


def tile(t):
    W, H, ih = SIZES[t["size"]]
    wide = t["size"] == "wide"
    b = f'<clipPath id="card"><rect x="4" y="4" width="{W - 8}" height="{H - 8}" rx="16"/></clipPath>'
    b += f'<g clip-path="url(#card)"><rect width="{W}" height="{H}" fill="{TILE}"/>'
    b += f'<rect width="{W}" height="{ih}" fill="#0b0b0b"/><line x1="0" y1="{ih}" x2="{W}" y2="{ih}" stroke="#232323"/>'
    set_font(20, 23.0)
    pad = 28 if wide else 22
    cols = int((W - 2 * pad) / CWP)
    rows = int((ih - 2 * pad + 8) / LH)
    b += ARTS[t["art"]["kind"]](t, cols, rows, pad, pad + 16)
    b += "</g>"
    b += f'<rect x="4.5" y="4.5" width="{W - 9}" height="{H - 9}" rx="16" fill="none" stroke="#262626"/>'
    L, R = 30, W - 30
    ts, ss = (34, 22) if wide else (27, 19)
    ty = ih + (52 if wide else 46)
    b += T(L, ty, t["title"], ts, INK, True, fam="s")
    stars = t.get("stars")
    if stars is not None:
        b += star_badge(R, ty, stars, ts * 0.8)
    right = t.get("where", "")
    sub_w = R - L - (sans_w(right, ss) + 24 if right else 0)
    lines = wrap_sans(t["tagline"], sub_w, ss)[:2]
    for k, ln in enumerate(lines):
        b += T(L, ty + (36 if wide else 32) + k * (ss + 6), ln, ss, GREY, fam="s")
    if right:
        b += T(R, ty + (36 if wide else 32), right, ss, DIM, anchor="end", fam="s")

    alt = f"{t['title']}: {t['tagline']}" + (f" {stars} star{'s' if stars != 1 else ''}." if stars is not None else "")
    attrs = f' data-stars="{stars}"' if stars is not None else ""
    write_svg("tile-" + t["key"], W, H, b, alt, attrs)
    return alt


def num(s, default=0.0):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s).replace(",", ""))
    return float(m.group()) if m else default


# ================================================================ hero: a giant ASCII name
def name_bitmap(text, cols):
    f = ImageFont.truetype(os.path.join(FONTS, "Inter-600.otf"), 400)
    l, t, r, btm = f.getbbox(text)
    im = Image.new("L", (r - l + 40, btm - t + 40), 0)
    from PIL import ImageDraw
    ImageDraw.Draw(im).text((20 - l, 20 - t), text, font=f, fill=255)
    rows = round(cols * im.height / im.width / 0.55)
    return im.resize((cols, rows), Image.LANCZOS), rows


def hero(cfg):
    W, H = 1000, 560
    b = f'<rect width="{W}" height="{H}" rx="16" fill="{BG}"/>'
    for i in range(3):
        b += f'<circle cx="{26 + i * 18}" cy="24" r="5.5" fill="#3d3d3d"/>'
    b += T(W / 2, 29, f"~/{cfg['owner']}", 13, DIM, anchor="middle")
    b += f'<line x1="0" y1="48" x2="{W}" y2="48" stroke="#202020"/>'
    b += T(40, 92, "$", 18, ACC, True) + T(62, 92, "whoami", 18, GREY)

    cols = 118
    bm, rows = name_bitmap(cfg["name"].upper(), cols)
    fs = (W - 80) / (cols * 0.6)
    lh = fs * 1.0
    ramp = " .:-=+*#%@"
    final = Canvas(cols, rows)
    for y in range(rows):
        for x in range(cols):
            v = bm.getpixel((x, y)) / 255
            if v > 0.12:
                ch = "█" if v > 0.75 else "▓" if v > 0.5 else "▒" if v > 0.3 else "░"
                final.g[y][x] = (ch, 5 if y < rows * 0.55 else 4)
    top = 128
    rnd = random.Random(7)
    junk = "!<>-_/[]{}=+*^?#%01"
    steps, D0 = 7, 1.6
    for k in range(steps):
        cv = Canvas(cols, rows)
        for y in range(rows):
            for x in range(cols):
                c = final.g[y][x]
                if c is None:
                    continue
                cv.g[y][x] = c if rnd.random() < k / steps else (rnd.choice(junk), 2 if rnd.random() < 0.8 else "a")
        on, off = k * D0 / steps, (k + 1) * D0 / steps
        vals = "inline;none"
        b += (f'<g display="none"><set attributeName="display" to="inline" begin="{on:.2f}s"/>'
              f'<set attributeName="display" to="none" begin="{off:.2f}s"/>{cv.svg(40, top, bold_acc=False, fs=fs, lh=lh)}</g>')
    b += (f'<g opacity="0"><set attributeName="opacity" to="1" begin="{D0:.2f}s"/>'
          f'{final.svg(40, top, fs=fs, lh=lh)}</g>')
    # an orange light sweeping across the name, forever
    glow = Canvas(cols, rows)
    for y in range(rows):
        for x in range(cols):
            if final.g[y][x]:
                glow.g[y][x] = (final.g[y][x][0], "a")
    bw = 140
    b += (f'<clipPath id="sweep"><rect x="{-bw}" y="{top - fs}" width="{bw}" height="{rows * lh + fs}">'
          f'<animate attributeName="x" values="{-bw};{W};{W}" keyTimes="0;0.55;1" begin="{D0 + 0.3:.1f}s" dur="5s" '
          f'repeatCount="indefinite"/></rect></clipPath>')
    b += f'<g clip-path="url(#sweep)">{glow.svg(40, top, bold_acc=False, fs=fs, lh=lh)}</g>'

    y = top + rows * lh + 34
    after = f'<g opacity="0">{fade(D0 + 0.1, 0.6)}'
    after += T(40, y, cfg["line"], 19, GREY)
    y += 40
    x = 40
    for i, (txt, hot) in enumerate(cfg["chips"]):
        w = len(txt) * 16 * 0.6 + 32
        after += (f'<rect x="{x:.0f}" y="{y}" width="{w:.0f}" height="42" rx="8" fill="{"#1d120d" if hot else "none"}" '
                  f'stroke="{ACC if hot else "#333"}" stroke-width="1.3"/>')
        after += T(x + 16, y + 27, txt, 16, ACC if hot else INK, hot)
        x += w + 12
    after += "</g>"
    b += after
    alt = (f"{cfg['name']}, written in large ASCII letters that decode into place. {cfg['line']}. "
           + " ".join(f"{c}." for c, _ in cfg["chips"]))
    write_svg("hero", W, H, b, alt)
    return alt


# ================================================================ project cards: big stat, big art
CARD_W, CARD_H = 1000, 420
NATIVE = {"ectd": (52, 10), "crohn": (48, 13), "hospital": (31, 8), "openenv": (31, 8),
          "mdt": (31, 8), "misinfo": (31, 8), "senso": (31, 8)}


def card(t, idx):
    W, H = CARD_W, CARD_H
    flip = idx % 2 == 1
    b = f'<rect x="1" y="1" width="{W - 2}" height="{H - 2}" rx="18" fill="{TILE}" stroke="#262626"/>'
    ax, aw = (40, 520) if flip else (W - 560, 520)
    ay, ah = 40, H - 80
    b += f'<rect x="{ax}" y="{ay}" width="{aw}" height="{ah}" rx="12" fill="#0b0b0b" stroke="#1f1f1f"/>'
    kind = t["art"]["kind"]
    cols, rows = NATIVE[kind]
    pad = 26
    fs = min((aw - 2 * pad) / (cols * 0.6), (ah - 2 * pad) / (rows * 1.18))
    set_font(fs, fs * 1.18)
    ox = ax + (aw - cols * CWP) / 2
    oy = ay + (ah - rows * LH) / 2 + fs * 0.85
    b += f'<clipPath id="art"><rect x="{ax}" y="{ay}" width="{aw}" height="{ah}" rx="12"/></clipPath>'
    b += f'<g clip-path="url(#art)">{ARTS[kind](t, cols, rows, ox, oy)}</g>'

    lx = 560 + 40 if flip else 48
    lw = 360
    b += T(lx, 82, f"{idx + 1:02d}  ·  {t['kicker']}", 14, DIM)
    y = 132
    tsz = min(42, 42 * lw / sans_w(t["title"], 42, True))
    b += T(lx, y, t["title"], round(tsz, 1), INK, True, fam="s")
    y += 46
    y += 2
    for ln in wrap_sans(t["tagline"], lw, 18)[:3]:
        b += T(lx, y, ln, 18, GREY, fam="s")
        y += 26
    big = str(t["stat"]["value"])
    lab_lines = wrap_sans(t["stat"]["label"], lw, 16)[:2]
    room = (H - 52 - len(lab_lines) * 22) - (y + 4)
    bs = max(56, min(84, room, int(84 * lw / max(1, sans_w(big, 84, True)))))
    sy = H - 54 - len(lab_lines) * 22
    b += T(lx - 3, sy, big, bs, ACC, True, fam="s", extra=' letter-spacing="-2"')
    for k, ln in enumerate(lab_lines):
        b += T(lx, sy + 28 + k * 22, ln, 16, GREY, fam="s")
    stars = t.get("stars")
    foot = t.get("where", "")
    b += T(lx, H - 30, foot, 14, DIM)
    if stars is not None:
        b += star_badge(lx + lw, H - 30, stars, 18)
    alt = (f"{t['title']}: {t['tagline']} {big} {t['stat']['label']}."
           + (f" {stars} star{'s' if stars != 1 else ''}." if stars is not None else ""))
    attrs = f' data-stars="{stars}"' if stars is not None else ""
    write_svg("tile-" + t["key"], W, H, b, alt, attrs)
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

    tiles = []
    for e in cfg["projects"]:
        p = load_project(e, cfg["owner"], args.offline)
        p["_repo"] = Repo(cfg["owner"], p["repo"], offline=True)
        p["key"] = p["repo"].lower()
        s = fetch_stars(cfg["owner"], p["repo"], args.offline)
        p["stars"] = s if s is not None else prev.get(p["key"], 0)
        tiles.append(p)

    hero_alt = hero(cfg)

    def img(t, i):
        alt = esc(card(t, i), {'"': "&quot;"})
        return f'<a href="{t.get("url")}"><img src="assets/tile-{t["key"]}.svg" width="100%" alt="{alt}"></a>'

    links = " &nbsp;·&nbsp; ".join(f'<a href="{u}">{esc(n)}</a>' for n, u in cfg["links"])
    md = ["<!-- Generated by tools/build.py from showcase.yml. Edit showcase.yml, not this file. -->", "",
          f'<img src="assets/hero.svg" width="100%" alt="{esc(hero_alt, {chr(34): "&quot;"})}">', "",
          f'<p align="center">{links}</p>', "",
          *[x for i, t in enumerate(tiles) for x in (img(t, i), "")]]
    with open(os.path.join(ROOT, "README.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    print(f"built {len(os.listdir(OUT))} assets for {len(tiles)} projects; {len(WARNINGS)} warning(s)")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Profile build\n\n")
            f.write("\n".join(f"- ⚠️ {w}" for w in WARNINGS) or "All live values found.")
            f.write("\n")


if __name__ == "__main__":
    main()
