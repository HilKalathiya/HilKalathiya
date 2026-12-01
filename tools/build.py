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
MONO = {400: "JetBrainsMono-Regular.ttf", 700: "JetBrainsMono-Bold.ttf"}
CW = 0.6  # JetBrains Mono advance width, in em


def font_face(text):
    """@font-face rules with JetBrains Mono cut down to the characters used."""
    chars = set(text) | set(" ")
    out = ""
    for w, fn in MONO.items():
        f = ttLib.TTFont(os.path.join(FONTS, fn), recalcTimestamp=False)
        opt = subset.Options()
        opt.layout_features, opt.hinting, opt.name_IDs, opt.notdef_outline = [], False, [], True
        s = subset.Subsetter(opt)
        s.populate(text="".join(sorted(chars)))
        s.subset(f)
        f.flavor = "woff"
        buf = io.BytesIO()
        f.save(buf)
        b64 = base64.b64encode(buf.getvalue()).decode()
        out += f"@font-face{{font-family:'HMono';font-weight:{w};src:url(data:font/woff;base64,{b64}) format('woff')}}"
    return out


# ================================================================ palette
BG, CARD, LINE = "#0b0f14", "#0d1117", "#263040"
INK, BODY, DIM, FAINT = "#e6edf3", "#b1bac4", "#7d8590", "#30363d"
ACCENT = {"mint": "#3ddc97", "rose": "#f778ba", "teal": "#2dd4bf", "indigo": "#8b9cff",
          "amber": "#f0b45b", "green": "#7ee787", "slate": "#9fb3c8"}
STAR = "M0,-1 L0.294,-0.405 L0.951,-0.309 L0.476,0.155 L0.588,0.809 L0,0.5 L-0.588,0.809 L-0.476,0.155 L-0.951,-0.309 L-0.294,-0.405Z"


def T(x, y, s, size, fill=INK, bold=False, anchor="start", extra=""):
    w = ' font-weight="700"' if bold else ""
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{w}{a}{extra}>{esc(s)}</text>'


def wrap(s, n):
    return textwrap.wrap(" ".join(str(s).split()), n) or [""]


def write_svg(name, w, h, body, alt, attrs=""):
    texts = re.findall(r">([^<]+)</", body)
    style = (f"<style>{font_face(''.join(html.unescape(t) for t in texts))}"
             "text{font-family:'HMono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre}</style>")
    s = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
         f'aria-label="{esc(alt, {chr(34): "&quot;"})}"{attrs}><title>{esc(alt)}</title>{style}{body}</svg>\n')
    with open(os.path.join(OUT, name + ".svg"), "w", encoding="utf-8") as f:
        f.write(s)


# ================================================================ hero
def helix_frames(rows=14, cols=27, n=24, accent=ACCENT["mint"]):
    """ASCII double helix turning on its axis, one list of rows per frame."""
    frames = []
    mid, amp = cols // 2, 11
    for i in range(n):
        ph = 2 * math.pi * i / n
        out = []
        for r in range(rows):
            a = r * 0.52 + ph
            s, c = math.sin(a), math.cos(a)
            x1, x2 = round(mid + amp * s), round(mid - amp * s)
            line = [(" ", None)] * cols
            if r % 2 == 0 and abs(x1 - x2) > 2:
                for x in range(min(x1, x2) + 1, max(x1, x2)):
                    line[x] = ("-" if abs(c) < 0.75 else "=", FAINT)
            back, front = ((x2, "o"), (x1, "@")) if c > 0 else ((x1, "o"), (x2, "@"))
            line[back[0]] = (".", "#1f6f4f") if abs(c) > 0.4 else ("o", "#2a9a6b")
            line[front[0]] = ("@", accent) if abs(c) > 0.4 else ("O", accent)
            out.append(line)
        frames.append(out)
    return frames


def row_text(x0, y, line, cw, size):
    """One helix row as positioned tspans (each run of one colour)."""
    out, col = "", 0
    while col < len(line):
        ch, fill = line[col]
        if fill is None:
            col += 1
            continue
        run = ch
        j = col + 1
        while j < len(line) and line[j][1] == fill:
            run += line[j][0]
            j += 1
        out += f'<tspan x="{x0 + col * cw:.1f}" fill="{fill}">{esc(run)}</tspan>'
        col = j
    return f'<text y="{y}" font-size="{size}">{out}</text>' if out else ""


def typed(cid, x, y, h, text, size, begin, per=0.045):
    """A clip rectangle that uncovers text one character at a time."""
    cw = size * CW
    n = len(text)
    vals = ";".join(f"{k * cw:.1f}" for k in range(n + 1))
    keys = ";".join(f"{k / n:.4f}" for k in range(n + 1)) if n else "0"
    return (f'<clipPath id="{cid}"><rect x="{x}" y="{y - h}" height="{h + 8}" width="0">'
            f'<animate attributeName="width" values="{vals}" keyTimes="{keys}" calcMode="discrete" '
            f'begin="{begin}s" dur="{max(n * per, 0.05):.2f}s" fill="freeze"/></rect></clipPath>')


def fade(begin, dur=0.35):
    return f'<animate attributeName="opacity" from="0" to="1" begin="{begin}s" dur="{dur}s" fill="freeze"/>'


def hero(cfg, footer):
    W, H = 1000, 540
    acc = ACCENT["mint"]
    b = f'<rect x="1" y="1" width="{W - 2}" height="{H - 2}" rx="14" fill="{BG}" stroke="{LINE}" stroke-width="1.5"/>'
    b += f'<clipPath id="win"><rect x="1" y="1" width="{W - 2}" height="{H - 2}" rx="14"/></clipPath>'
    for i, col in enumerate(["#ff5f57", "#febc2e", "#28c840"]):
        b += f'<circle cx="{24 + i * 20}" cy="22" r="6" fill="{col}"/>'
    b += T(W / 2, 27, f"{cfg['host']}: ~", 13, DIM, anchor="middle")
    b += f'<line x1="1" y1="44" x2="{W - 1}" y2="44" stroke="{LINE}"/>'

    # 1. the command is typed
    cmd = f"{cfg['host'].split('@')[0]} --about"
    b += T(28, 78, "~ $", 16, acc, True)
    b += typed("c-cmd", 72, 78, 18, cmd, 16, 0.3, 0.06)
    b += f'<g clip-path="url(#c-cmd)">{T(72, 78, cmd, 16, INK)}</g>'

    # 2. a warp through ASCII stars
    rnd = random.Random(2027)
    cx, cy = W / 2, 270
    b += '<g clip-path="url(#win)">'
    for _ in range(90):
        th = rnd.uniform(0, 2 * math.pi)
        r0, r1 = rnd.uniform(4, 60), rnd.uniform(520, 760)
        st, du = 1.0 + rnd.uniform(0, 0.9), rnd.uniform(0.9, 1.4)
        ch = rnd.choice(".·*+.·")
        fill = rnd.choice([INK, BODY, DIM, acc])
        p0 = f"{cx + r0 * math.cos(th):.0f} {cy + r0 * math.sin(th) * 0.6:.0f}"
        p1 = f"{cx + r1 * math.cos(th):.0f} {cy + r1 * math.sin(th) * 0.6:.0f}"
        b += (f'<text font-size="{rnd.choice([12, 14, 16])}" fill="{fill}" opacity="0">{esc(ch)}'
              f'<animateTransform attributeName="transform" type="translate" values="{p0};{p1}" '
              f'keySplines="0.7 0 1 1" calcMode="spline" begin="{st:.2f}s" dur="{du:.2f}s" fill="freeze"/>'
              f'<animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.15;0.8;1" '
              f'begin="{st:.2f}s" dur="{du:.2f}s" fill="freeze"/></text>')
    b += "</g>"

    # 3. the welcome panel
    t0 = 2.6
    px, py, pw, ph = 24, 104, W - 48, 340
    p = f'<rect x="{px}" y="{py}" width="{pw}" height="{ph}" rx="10" fill="{BG}" stroke="{acc}" stroke-width="1.5"/>'
    label = f" {cfg['host']} · profile "
    p += f'<rect x="{px + 18}" y="{py - 9}" width="{len(label) * 13 * CW:.0f}" height="18" fill="{BG}"/>'
    p += T(px + 18, py + 5, label, 13, acc, True)

    # helix on the left, turning forever
    frames = helix_frames()
    n, dur = len(frames), 3.6
    hx, hy, hs = px + 30, py + (ph - 13 * 18.5) / 2 + 5, 15
    for i, fr in enumerate(frames):
        rows = "".join(row_text(hx, hy + r * 18.5, line, hs * CW, hs) for r, line in enumerate(fr))
        vals = ";".join("inline" if k == i else "none" for k in range(n))
        p += (f'<g display="none">{rows}<animate attributeName="display" values="{vals}" calcMode="discrete" '
              f'begin="{t0}s" dur="{dur}s" repeatCount="indefinite"/></g>')
    p += f'<line x1="{px + 300}" y1="{py + 24}" x2="{px + 300}" y2="{py + ph - 24}" stroke="{FAINT}"/>'

    # facts on the right
    rx_, y = px + 328, py + 56
    nm = cfg["name"]
    p += f'<g opacity="0">{fade(t0 + 0.2)}'
    p += T(rx_, y, "Welcome back, ", 22, BODY) + T(rx_ + 14 * 22 * CW, y, nm, 22, acc, True)
    p += T(rx_, y + 28, f"{cfg['title']} · {cfg['where']}", 14, DIM)
    p += "</g>"
    rows = [("about", cfg["about"], INK), ("wins", cfg["wins"], INK),
            ("stack", " · ".join(cfg["stack"]), INK), ("now", cfg["now"], acc)]
    y += 74
    per_line = int((px + pw - 24 - (rx_ + 9 * 15 * CW)) / (15 * CW))
    for k, (lab, val, fill) in enumerate(rows):
        lines = wrap(val, per_line)
        p += f'<g opacity="0">{fade(t0 + 0.45 + k * 0.18)}'
        p += T(rx_, y, lab, 15, DIM)
        for j, ln in enumerate(lines):
            p += T(rx_ + 9 * 15 * CW, y + j * 22, ln, 15, fill)
        p += "</g>"
        y += 22 * len(lines) + 12
    b += f'<g opacity="0">{fade(t0, 0.5)}{p}</g>'

    # 4. the prompt waits for you
    t1 = t0 + 1.4
    q = cfg["prompt"]
    b += f'<g opacity="0">{fade(t1, 0.2)}'
    b += f'<rect x="24" y="{py + ph + 18}" width="{W - 48}" height="42" rx="8" fill="none" stroke="{LINE}"/>'
    b += T(42, py + ph + 45, "❯", 16, acc, True)
    b += typed("c-q", 66, py + ph + 45, 18, q, 16, t1 + 0.3, 0.035)
    b += f'<g clip-path="url(#c-q)">{T(66, py + ph + 45, q, 16, DIM)}</g>'
    cur_x = 66 + len(q) * 16 * CW + 3
    b += (f'<rect x="{cur_x:.1f}" y="{py + ph + 30}" width="9" height="19" fill="{acc}" opacity="0">'
          f'<animate attributeName="opacity" values="1;1;0;0" keyTimes="0;0.5;0.5;1" calcMode="discrete" '
          f'begin="{t1 + 0.3 + len(q) * 0.035:.2f}s" dur="1.1s" repeatCount="indefinite"/></rect>')
    b += T(28, H - 18, footer[0], 13, DIM) + T(W - 28, H - 18, footer[1], 13, DIM, anchor="end")
    b += "</g>"

    alt = (f"A terminal. A command, {cmd}, is typed, the screen warps through ASCII stars, then a welcome panel "
           f"for {nm}, {cfg['title']}, {cfg['where']}, with a turning ASCII DNA helix. About: {cfg['about']} "
           f"Wins: {cfg['wins']}. Stack: {', '.join(cfg['stack'])}. Now: {cfg['now']}.")
    write_svg("hero", W, H, b, alt)
    return alt


# ================================================================ tiles
TILE_H = 360
TILE_W = {"wide": 846, "small": 422}


def star_badge(x, y, n, size=22):
    """Right-aligned star icon and count, ending at x."""
    s = str(n)
    tx = x - len(s) * size * CW
    return (f'<path d="{STAR}" transform="translate({tx - 16:.1f} {y - size * 0.35:.1f}) scale(10)" fill="{ACCENT["amber"]}"/>'
            + T(tx, y, s, size, INK, True))


def tile(t, stars):
    W, H = TILE_W[t["size"]], TILE_H
    acc = ACCENT[t.get("colour", "mint")]
    wide = t["size"] == "wide"
    L, R = 36, W - 36
    b = f'<rect x="6" y="6" width="{W - 12}" height="{H - 12}" rx="20" fill="{CARD}" stroke="{LINE}" stroke-width="2"/>'
    b += f'<rect x="6" y="6" width="{W - 12}" height="5" rx="2" fill="{acc}" opacity="0.9" clip-path="url(#top)"/>'
    b += f'<clipPath id="top"><rect x="6" y="6" width="{W - 12}" height="40" rx="20"/></clipPath>'

    path = "~/" + t.get("repo", t.get("id"))
    room = int((R - L - (90 if stars is not None else 0)) / (19 * CW))
    if len(path) > room:
        path = path[:room - 1] + "…"
    b += T(L, 56, path, 19, DIM)
    if stars is not None:
        b += star_badge(R, 57, stars)

    ts = 40 if wide else 34
    b += T(L, 116, "❯", ts, acc, True) + T(L + 2 * ts * CW, 116, t["title"], ts, INK, True)

    y = 166
    if t.get("tagline"):
        for ln in wrap(t["tagline"], int((R - L) / (21 * CW)))[:3]:
            b += T(L, y, ln, 21, BODY)
            y += 31

    if t.get("pipeline"):  # steps light up one after another
        steps, x, n = t["pipeline"], L, len(t["pipeline"])
        y = 256
        for i, s in enumerate(steps):
            vals = ";".join(acc if k == i else DIM for k in range(n + 2))
            b += (f'<text x="{x:.1f}" y="{y}" font-size="18" fill="{DIM}">{esc(s)}<animate attributeName="fill" '
                  f'values="{vals}" calcMode="discrete" dur="{(n + 2) * 0.6:.1f}s" repeatCount="indefinite"/></text>')
            x += len(s) * 18 * CW
            if i < n - 1:
                b += T(x, y, " → ", 18, FAINT)
                x += 3 * 18 * CW

    if t.get("bar"):  # one score as a filled bar out of 1.0
        v = num(t["bar"]["value"])
        lab = t["bar"]["label"]
        y = 256
        b += T(L, y, lab, 18, DIM)
        bx, bw = L + (len(lab) + 2) * 18 * CW, 380
        b += f'<rect x="{bx:.0f}" y="{y - 14}" width="{bw}" height="16" rx="3" fill="{FAINT}"/>'
        b += (f'<rect x="{bx:.0f}" y="{y - 14}" width="0" height="16" rx="3" fill="{acc}">'
              f'<animate attributeName="width" from="0" to="{bw * min(v, 1):.0f}" begin="0.3s" dur="1.2s" '
              f'calcMode="spline" keySplines="0.2 0.8 0.2 1" fill="freeze"/></rect>')
        b += T(bx + bw + 14, y, t["bar"]["value"], 18, INK, True)

    if t.get("lines"):  # recognition
        y = 170
        for big, text in t["lines"]:
            b += T(L, y, big, 26, acc, True) + T(L + 11 * 26 * CW, y, text, 20, BODY)
            y += 50

    # bottom row: live stats on the left, language or call to action on the right
    yb = H - 46
    x = L
    stats = t.get("stats") or []
    for s in stats[: 3 if wide else 1]:
        v, lab = str(s["value"]), s["label"]
        b += T(x, yb, v, 26, acc, True)
        x += (len(v) + 0.6) * 26 * CW
        b += T(x, yb, lab, 19, DIM)
        x += (len(lab) + 2.5) * 19 * CW
    if t.get("lang"):
        lx = R - len(t["lang"]) * 19 * CW
        b += f'<circle cx="{lx - 16:.1f}" cy="{yb - 6}" r="7" fill="{acc}"/>' + T(R, yb, t["lang"], 19, BODY, anchor="end")
    if t.get("cta"):
        b += T(R, yb, t["cta"], 22, acc, True, anchor="end")

    bits = [f"{t['title']}: {t.get('tagline', '')}".strip()]
    if t.get("lines"):
        bits.append(" ".join(f"{a}, {c}." for a, c in t["lines"]))
    if t.get("bar"):
        bits.append(f"{t['bar']['label']} {t['bar']['value']}.")
    bits += [f"{s['value']} {s['label']}." for s in stats]
    if stars is not None:
        bits.append(f"{stars} star{'s' if stars != 1 else ''}.")
    alt = " ".join(bits)
    attrs = f' data-stars="{stars}"' if stars is not None else ""
    write_svg("tile-" + t["key"], W, H, b, alt, attrs)
    return alt


def num(s, default=0.0):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s).replace(",", ""))
    return float(m.group()) if m else default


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
        p["key"] = p["repo"].lower()
        s = fetch_stars(cfg["owner"], p["repo"], args.offline)
        p["stars"] = s if s is not None else prev.get(p["key"], 0)
        tiles.append(p)
    for x in cfg.get("extra", []):
        x = {**x, "key": x["id"], "stars": None}
        at = next((i for i, t in enumerate(tiles) if x["after"] in (t.get("repo"), t.get("id"))), len(tiles) - 1)
        tiles.insert(at + 1, x)

    repos = [t for t in tiles if t.get("repo")]
    total = sum(t["stars"] for t in repos)
    latest = max(repos, key=lambda t: dt.datetime.strptime(t["updated"], "%d %b %Y"))["updated"]
    footer = (f"● {len(repos)} projects · {total} stars", f"last push {latest}")
    hero_alt = hero(cfg, footer)

    def img(t):
        alt = esc(tile(t, t["stars"]), {'"': "&quot;"})
        w = 423 if t["size"] == "wide" else 211
        return f'<a href="{t.get("url")}"><img src="assets/tile-{t["key"]}.svg" width="{w}" alt="{alt}"></a>'

    links = " &nbsp;·&nbsp; ".join(f'<a href="{u}">{esc(n)}</a>' for n, u in cfg["links"])
    md = ["<!-- Generated by tools/build.py from showcase.yml. Edit showcase.yml, not this file. -->", "",
          f'<img src="assets/hero.svg" width="100%" alt="{esc(hero_alt, {chr(34): "&quot;"})}">', "",
          f'<p align="center">{links}</p>', "",
          f'<p align="center">{"".join(img(t) for t in tiles)}</p>', ""]
    with open(os.path.join(ROOT, "README.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    print(f"built {len(os.listdir(OUT))} assets for {len(repos)} projects; {len(WARNINGS)} warning(s)")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Profile build\n\n")
            f.write("\n".join(f"- ⚠️ {w}" for w in WARNINGS) or "All live values found.")
            f.write("\n")


if __name__ == "__main__":
    main()
