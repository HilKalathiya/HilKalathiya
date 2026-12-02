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


def helix_frame(theta, cols, rows, tilt=0.45, aspect=0.55):
    if not _PTS:
        _PTS.extend(helix_points())
    ct, st, cz, sz = math.cos(theta), math.sin(theta), math.cos(tilt), math.sin(tilt)
    lx, ly, lz = -0.5, 0.5, 0.75
    ll = math.sqrt(lx * lx + ly * ly + lz * lz)
    lx, ly, lz = lx / ll, ly / ll, lz / ll
    zb = [[-1e9] * cols for _ in range(rows)]
    out = [[" "] * cols for _ in range(rows)]
    sc = rows / 4.2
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


def ascii_anim(cx, top, cols, rows, size, lh, n, dur, begin, loop, fill=INK):
    """Frames of the turning helix, each shown in its own time slot."""
    x0 = cx - cols * size * CW / 2
    g = ""
    for i in range(n):
        lines = helix_frame(2 * math.pi * i / n * (1 if loop else 0.75), cols, rows)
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
    act2 += ascii_anim(lc, py + 66, 34, 17, 7.6, 8.6, 36, 5.4, t2, True)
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


# ================================================================ tile pictures
def cover(img, w, h, crop=None):
    if crop:
        W0, H0 = img.size
        img = img.crop((int(crop[0] * W0), int(crop[1] * H0), int(crop[2] * W0), int(crop[3] * H0)))
    r = max(w / img.width, h / img.height)
    img = img.resize((max(w, round(img.width * r)), max(h, round(img.height * r))), Image.LANCZOS)
    l, t = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((l, t, l + w, t + h))


def data_uri(img):
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=80, optimize=True, progressive=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def repo_image(repo, path):
    try:
        raw = subprocess.run(["git", "-C", repo.dir, "show", f"HEAD:{path}"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(raw))
    except Exception as e:
        warn(f"{repo.name}: image {path} not found ({e})")
        return None


def picture(t, w, h):
    """The top part of a tile: a picture from the repo, or one drawn here."""
    repo = t.get("_repo")
    pic = t.get("picture") or {}
    if pic.get("files"):  # several pictures side by side
        ims = [repo_image(repo, f) for f in pic["files"]]
        ims = [i for i in ims if i]
        if ims:
            canvas = Image.new("RGB", (w, h), "#000")
            cw = w // len(ims)
            for k, im in enumerate(ims):
                canvas.paste(cover(im.convert("RGB"), cw - 4, h), (k * cw + 2, 0))
            return f'<image x="0" y="0" width="{w}" height="{h}" href="{data_uri(canvas)}"/>'
    if pic.get("file"):
        im = repo_image(repo, pic["file"])
        if im:
            return f'<image x="0" y="0" width="{w}" height="{h}" href="{data_uri(cover(im.convert("RGB"), w, h, pic.get("crop")))}"/>'
    kind = pic.get("draw", "blank")
    return DRAW.get(kind, draw_blank)(w, h, t)


def draw_blank(w, h, t):
    return f'<rect width="{w}" height="{h}" fill="#202020"/>'


def draw_signal(w, h, t):
    """A 5G signal trace with flagged anomalies (MDT AI Copilot)."""
    rnd = random.Random(5)
    b = f'<rect width="{w}" height="{h}" fill="#1c1c1c"/>'
    b += f'<rect x="24" y="22" width="{w - 48}" height="{h - 44}" rx="10" fill="#111"/>'
    b += T(44, 52, "RSRP  dBm", 15, DIM)
    b += T(w - 44, 52, "3 anomalies", 15, "#ff7b72", anchor="end")
    pts, spikes = [], {23: -28, 41: 22, 52: -24}
    n = 64
    for i in range(n):
        v = math.sin(i / 6.0) * 10 + rnd.uniform(-4, 4) + spikes.get(i, 0)
        pts.append((44 + (w - 88) * i / (n - 1), h / 2 + 16 - v * 1.4))
    b += f'<polyline points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in pts)}" fill="none" stroke="#d0d0d0" stroke-width="2"/>'
    for i in spikes:
        x, y = pts[i]
        b += f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="none" stroke="#ff7b72" stroke-width="2.5"/>'
    return b


def draw_verdicts(w, h, t):
    """A post broken into claims, each with a sourced verdict (Misinformation AI)."""
    b = f'<rect width="{w}" height="{h}" fill="#f4f4f2"/>'
    rows = [("Claim 1", "False", "#d1242f", "#ffebe9"), ("Claim 2", "True", "#1a7f37", "#dafbe1"),
            ("Claim 3", "Unverified", "#9a6700", "#fff8c5")]
    y = 30
    for lab, v, fg, bg in rows:
        b += f'<rect x="28" y="{y}" width="{w - 56}" height="36" rx="8" fill="#fff" stroke="#e1e1e1"/>'
        b += f'<rect x="44" y="{y + 14}" width="{w * 0.36:.0f}" height="8" rx="4" fill="#d6d6d6"/>'
        cw = sans_w(v, 16, True) + 24
        b += f'<rect x="{w - 44 - cw:.0f}" y="{y + 7}" width="{cw:.0f}" height="22" rx="11" fill="{bg}"/>'
        b += T(w - 44 - cw / 2, y + 23, v, 16, fg, True, "middle", "s")
        y += 46
    return b


DRAW = {"signal": draw_signal, "verdicts": draw_verdicts, "blank": draw_blank}


# ================================================================ tiles
SIZES = {"wide": (846, 380, 270), "small": (422, 300, 180)}


def star_badge(x, y, n, size):
    s = str(n)
    tx = x - sans_w(s, size, True)
    r = size * 0.36
    return (f'<path d="{STAR}" transform="translate({tx - r - 7:.1f} {y - size * 0.36:.1f}) scale({r:.1f})" fill="{INK}"/>'
            + T(x, y, s, size, INK, True, "end", "s"))


def tile(t):
    W, H, ih = SIZES[t["size"]]
    wide = t["size"] == "wide"
    b = f'<clipPath id="card"><rect x="4" y="4" width="{W - 8}" height="{H - 8}" rx="16"/></clipPath>'
    b += f'<g clip-path="url(#card)"><rect width="{W}" height="{H}" fill="{TILE}"/>{picture(t, W, ih)}</g>'
    L, R = 34, W - 34
    ts, ss = (40, 26) if wide else (30, 21)
    ty = ih + (50 if wide else 44)
    b += T(L, ty, t["title"], ts, INK, True, fam="s")
    stars = t.get("stars")
    if stars is not None:
        b += star_badge(R, ty, stars, ts * 0.9)
    right = t.get("where", "")
    sub_w = R - L - (sans_w(right, ss) + 24 if right else 0)
    lines = wrap_sans(t["tagline"], sub_w, ss)[:2]
    for k, ln in enumerate(lines):
        b += T(L, ty + (40 if wide else 34) + k * (ss + 5), ln, ss, GREY, fam="s")
    if right:
        b += T(R, ty + (40 if wide else 34), right, ss, GREY, anchor="end", fam="s")

    alt = f"{t['title']}: {t['tagline']}" + (f" {stars} star{'s' if stars != 1 else ''}." if stars is not None else "")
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

    def img(t):
        alt = esc(tile(t), {'"': "&quot;"})
        w = 423 if t["size"] == "wide" else 211
        return f'<a href="{t.get("url")}"><img src="assets/tile-{t["key"]}.svg" width="{w}" alt="{alt}"></a>'

    links = " &nbsp;·&nbsp; ".join(f'<a href="{u}">{esc(n)}</a>' for n, u in cfg["links"])
    md = ["<!-- Generated by tools/build.py from showcase.yml. Edit showcase.yml, not this file. -->", "",
          f'<img src="assets/hero.svg" width="100%" alt="{esc(hero_alt, {chr(34): "&quot;"})}">', "",
          f'<p align="center">{links}</p>', "",
          f'<p align="center">{"".join(img(t) for t in tiles)}</p>', ""]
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
