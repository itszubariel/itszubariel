#!/usr/bin/env python3

import base64
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

OWNER = "itszubariel"

LINES_REPO_LIMIT = 4
LINES_COMMIT_CAP = 150
LINES_HISTORY_DAYS = 365
TOP_REPOS_LIMIT = 5


def gh(args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def search_count(q):
    n = gh(["api", f"search/issues?q={urllib.parse.quote(q)}&per_page=1",
            "--jq", ".total_count"])
    return n if isinstance(n, int) else None


def contributions_by_year():
    years = {}
    for year in range(2021, date.today().year + 1):
        q = (f'{{user(login:"{OWNER}"){{contributionsCollection('
             f'from:"{year}-01-01T00:00:00Z",to:"{year}-12-31T23:59:59Z")'
             f'{{contributionCalendar{{totalContributions}}}}}}}}')
        d = gh(["api", "graphql", "-f", f"query={q}"])
        try:
            years[year] = d["data"]["user"]["contributionsCollection"]["contributionCalendar"]["totalContributions"]
        except (TypeError, KeyError):
            return None
    return years


def profile_extra():
    q = (f'{{user(login:"{OWNER}"){{name bio avatarUrl createdAt '
         f'followers{{totalCount}} following{{totalCount}} organizations{{totalCount}} '
         f'starredRepositories{{totalCount}} watching{{totalCount}} '
         f'sponsorshipsAsSponsor{{totalCount}}}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    return (d or {}).get("data", {}).get("user", {}) or {}


def notable_orgs(limit=6):
    q = (f'{{user(login:"{OWNER}"){{repositoriesContributedTo(first:50, '
         f'contributionTypes:[COMMIT], includeUserRepositories:false)'
         f'{{nodes{{owner{{login __typename}}}}}}}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    try:
        nodes = d["data"]["user"]["repositoriesContributedTo"]["nodes"]
    except (TypeError, KeyError):
        return None
    seen, orgs = set(), []
    for node in nodes:
        owner = node.get("owner") or {}
        if owner.get("__typename") == "Organization" and owner["login"] not in seen:
            seen.add(owner["login"])
            orgs.append(owner["login"])
        if len(orgs) >= limit:
            break
    return orgs


def contribution_days():
    q = (f'{{user(login:"{OWNER}"){{contributionsCollection{{contributionCalendar'
         f'{{weeks{{contributionDays{{date contributionCount}}}}}}}}}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    try:
        weeks = d["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
        return [[(date.fromisoformat(x["date"]), x["contributionCount"])
                 for x in w["contributionDays"]] for w in weeks] or None
    except (TypeError, KeyError, ValueError):
        return None


def lines_changed(repos, repo_limit=LINES_REPO_LIMIT, commit_cap=LINES_COMMIT_CAP,
                   history_days=LINES_HISTORY_DAYS):
    since = (date.today() - timedelta(days=history_days)).isoformat()
    candidates = sorted(
        (r for r in repos if not r["isPrivate"]),
        key=lambda r: r.get("pushedAt") or "", reverse=True
    )[:repo_limit]

    added = removed = 0
    got_any = False
    for r in candidates:
        shas = gh(["api", f"repos/{r['nameWithOwner']}/commits",
                   "-X", "GET",
                   "-f", f"author={OWNER}",
                   "-f", f"since={since}",
                   "-f", f"per_page={min(commit_cap, 100)}",
                   "--jq", "[.[].sha]"])
        if not isinstance(shas, list):
            continue
        for sha in shas[:commit_cap]:
            stats = gh(["api", f"repos/{r['nameWithOwner']}/commits/{sha}",
                       "--jq", "{a: .stats.additions, d: .stats.deletions}"])
            if isinstance(stats, dict) and stats.get("a") is not None:
                added += stats["a"]
                removed += stats["d"]
                got_any = True
    return (added, removed) if got_any else (None, None)


def get_all_repos():
    q = (f'{{user(login:"{OWNER}"){{'
         f'repositories(first:100){{nodes{{name nameWithOwner stargazerCount forkCount isPrivate primaryLanguage{{name}} licenseInfo{{name}} diskUsage pushedAt owner{{login}}}}}} '
         f'organizations(first:20){{nodes{{repositories(first:100){{nodes{{name nameWithOwner stargazerCount forkCount isPrivate primaryLanguage{{name}} licenseInfo{{name}} diskUsage pushedAt owner{{login}}}}}}}}}} '
         f'}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    if not d or "data" not in d:
        return []

    user = d["data"]["user"]
    repos = user["repositories"]["nodes"]
    for org in user["organizations"]["nodes"]:
        repos += org["repositories"]["nodes"]

    seen = set()
    unique_repos = []
    for r in repos:
        if r["nameWithOwner"] not in seen:
            seen.add(r["nameWithOwner"])
            unique_repos.append(r)
    return unique_repos

def truncate_name(name, max_len=18):
    return name if len(name) <= max_len else name[:max_len-3] + "..."

def collect():
    by_year = contributions_by_year()
    repos = get_all_repos()
    u = profile_extra()

    public = [r for r in repos if not r["isPrivate"]]

    releases = 0
    got_release = False
    for r in repos:
        cnt = gh(["api", f"repos/{r['owner']['login']}/{r['name']}/releases", "--jq", "length"])
        if isinstance(cnt, int):
            releases += cnt
            got_release = True

    pkgs = gh(["api", "/user/packages?package_type=npm", "--jq", "length"])
    EXCLUDED_LANGS = {"HTML", "CSS"}

    langs = Counter(
    r["primaryLanguage"]["name"] for r in repos
    if r.get("primaryLanguage") and r["primaryLanguage"]["name"] not in EXCLUDED_LANGS
    )

    def format_name(r):
        return r["nameWithOwner"] if r["owner"]["login"] != OWNER else r["name"]

    top_repos = sorted(
        (r for r in repos if r["name"] != OWNER),
        key=lambda r: r["stargazerCount"], reverse=True
    )[:TOP_REPOS_LIMIT]
    top_repos = [{"name": truncate_name(format_name(r)), "stars": r["stargazerCount"],
                  "language": (r.get("primaryLanguage") or {}).get("name")}
                 for r in top_repos]

    recent_repos = sorted(
        (r for r in repos if r["name"] != OWNER),
        key=lambda r: r["pushedAt"], reverse=True
    )[:TOP_REPOS_LIMIT]
    recent_repos = [{"name": truncate_name(format_name(r)), "language": (r.get("primaryLanguage") or {}).get("name")}
                    for r in recent_repos]

    joined = u.get("createdAt")
    years = None
    if joined:
        years = round((datetime.now().date() - datetime.fromisoformat(
            joined.replace("Z", "+00:00")).date()).days / 365.25, 1)

    avatar_b64 = None
    if u.get("avatarUrl"):
        try:
            url = u["avatarUrl"] + ("&" if "?" in u["avatarUrl"] else "?") + "s=160"
            with urllib.request.urlopen(url, timeout=10) as resp:
                avatar_b64 = base64.b64encode(resp.read()).decode("ascii")
        except Exception:
            avatar_b64 = None

    added, removed = lines_changed(repos)

    CUSTOM_BIO = "I've been writing code for about five years, building web apps, Discord bots, developer tools, and a fair bit more. I'm currently studying Computer Science at Western Sydney University."

    return {
        "name": u.get("name") or OWNER,
        "bio": CUSTOM_BIO or u.get("bio"),
        "avatar_b64": avatar_b64,
        "years": years,
        "followers": (u.get("followers") or {}).get("totalCount"),
        "following": (u.get("following") or {}).get("totalCount"),
        "orgs": (u.get("organizations") or {}).get("totalCount"),
        "starred": (u.get("starredRepositories") or {}).get("totalCount"),
        "watching": (u.get("watching") or {}).get("totalCount"),
        "sponsoring": (u.get("sponsorshipsAsSponsor") or {}).get("totalCount"),
        "commits": sum(by_year.values()) if by_year else None,
        "by_year": by_year,
        "prs": search_count(f"is:pr author:{OWNER}"),
        "prs_merged": search_count(f"is:pr author:{OWNER} is:merged"),
        "reviews": search_count(f"is:pr reviewed-by:{OWNER}"),
        "issues": search_count(f"is:issue author:{OWNER}"),
        "repos": len(repos) or None,
        "repos_public": len(public),
        "stars": sum(r["stargazerCount"] for r in repos if r["name"] != OWNER) if repos else None,
        "forks": sum(r["forkCount"] for r in repos) if repos else None,
        "licensed": sum(1 for r in repos if r.get("licenseInfo")) if repos else None,
        "releases": releases if got_release else None,
        "packages": pkgs,
        "disk": round(sum(r.get("diskUsage") or 0 for r in repos) / 1024) if repos else None,
        "languages": langs.most_common(5),
        "notable": notable_orgs(),
        "top_repos": top_repos,
        "recent_repos": recent_repos,
        "calendar": contribution_days(),
        "lines_added": added,
        "lines_removed": removed,
    }


def n(v):
    if v is None:
        return "–"
    return f"{v:,}" if isinstance(v, int) and v >= 1000 else str(v)


def n_years(v):
    if v is None:
        return "–"
    return str(int(v)) if v == int(v) else f"{v:.1f}"


def n_compact(v):
    if v is None:
        return "–"
    if v >= 1_000_000:
        return f"{v/1_000_000:.2f}m"
    if v >= 1_000:
        return f"{round(v/1000)}k"
    return str(v)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


THEMES = {
    "light": {
        "bg": "#ffffff", "card": "#ffffff", "ink": "#050505", "fg": "#050505",
        "muted": "#666666", "edge": "#dedede", "faint": "#efefef", "glow": 0.07,
        "levels": ["#ececec", "#c4c4c4", "#8f8f8f", "#525252", "#111111"],
    },
    "dark": {
        "bg": "#050505", "card": "#050505", "ink": "#ffffff", "fg": "#ffffff",
        "muted": "#8a8a8a", "edge": "#222222", "faint": "#141414", "glow": 0.10,
        "levels": ["#161616", "#4a4a4a", "#7d7d7d", "#bcbcbc", "#ffffff"],
    },
}

LANG_COLOURS = {
    "Python": "#3572A5", "TypeScript": "#3178c6", "HTML": "#e34c26",
    "JavaScript": "#f1e05a", "Swift": "#F05138", "Astro": "#ff5a03",
    "Shell": "#89e051", "CSS": "#663399", "Go": "#00ADD8", "Ruby": "#701516",
    "Rust": "#dea584", "Java": "#b07219",
}
FALLBACK_COLOUR = "#8b949e"
STAR = "#e3b341"
ADDED = "#2da44e"
REMOVED = "#e5534b"

FONTS = {"Unbounded": "unbounded", "Space Grotesk": "space-grotesk",
         "JetBrains Mono": "jetbrains-mono"}
DISPLAY = '"Unbounded", sans-serif'
SANS = '"Space Grotesk", -apple-system, "Segoe UI", Helvetica, Arial, sans-serif'
MONO = '"JetBrains Mono", ui-monospace, Menlo, Consolas, monospace'


def font_faces():
    out = []
    for family, stem in FONTS.items():
        data = (Path(__file__).parent / "fonts" / f"{stem}.woff2").read_bytes()
        out.append(f'@font-face {{ font-family: "{family}"; font-weight: 400 800; '
                   f'src: url(data:font/woff2;base64,{base64.b64encode(data).decode("ascii")}) format("woff2"); }}')
    return "\n".join(out)

W = 840
GAP = 14


def text(x, y, s, cls, anchor=None, extra=""):
    a = f' text-anchor="{anchor}"' if anchor else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" class="{cls}"{a}{extra}>{esc(s)}</text>'


def card(x, y, w, h, title=None, note=None):
    out = f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h}" rx="14" class="card"/>'
    out += f'<rect x="{x + 24:.1f}" y="{y + 0.5:.1f}" width="{w - 48:.1f}" height="1" fill="url(#hairline)"/>'
    if title:
        out += text(x + 20, y + 28, title.upper(), "title")
    if note:
        out += text(x + w - 20, y + 28, note, "small", "end")
    return out


def beam(y, h, seconds, offset):
    shape = (f'<rect x="0" y="{y}" width="{W}" height="{h}" rx="14" fill="none" stroke="{{ink}}" '
             f'pathLength="1" stroke-dasharray=".06 .94" stroke-linecap="round" class="beam" '
             f'style="animation-duration:{seconds}s;animation-delay:-{offset}s"')
    return (shape.replace("{ink}", "currentColor") + ' stroke-width="1.5"/>'
            + shape.replace("{ink}", "currentColor") + ' stroke-width="6" opacity=".16"/>')


def delay(seconds):
    return f' style="animation-delay:{seconds:.2f}s"'


def wrap(s, width):
    lines = [""]
    for word in s.split():
        if lines[-1] and len(lines[-1]) + 1 + len(word) > width:
            lines.append(word)
        else:
            lines[-1] = f"{lines[-1]} {word}".strip()
    return lines


def hero(d, c, y):
    h = 200
    out = [card(0, y, W, h)]
    out.append(f'<clipPath id="heroclip"><rect x="0" y="{y}" width="{W}" height="{h}" rx="14"/></clipPath>')
    out.append(f'<g clip-path="url(#heroclip)"><rect x="0" y="{y}" width="{W}" height="{h}" fill="none"/>')
    out.append(f'<circle cx="420" cy="{y-60}" r="330" fill="url(#light)" class="drift"/>')
    out.append('</g>')

    cx, cy = 84, y + 100
    out.append(f'<circle cx="{cx}" cy="{cy}" r="58" fill="none" stroke="{c["ink"]}" '
               f'stroke-width="2" stroke-linecap="round" stroke-dasharray="120 40 60 30 80 34" class="spin"/>')
    out.append(f'<circle cx="{cx}" cy="{cy}" r="66" fill="none" stroke="{c["muted"]}" stroke-opacity=".5" '
               f'stroke-width="1.5" stroke-dasharray="1 9" stroke-linecap="round" class="spinr"/>')
    out.append(f'<circle cx="{cx}" cy="{cy}" r="50" fill="{c["faint"]}"/>')
    if d["avatar_b64"]:
        mime = "jpeg" if d["avatar_b64"].startswith("/9j/") else "png"
        out.append(f'<clipPath id="avatarclip"><circle cx="{cx}" cy="{cy}" r="50"/></clipPath>')
        out.append(f'<image x="{cx-50}" y="{cy-50}" width="100" height="100" '
                   f'href="data:image/{mime};base64,{d["avatar_b64"]}" clip-path="url(#avatarclip)" style="filter:grayscale(1)"/>')

    out.append(text(166, y + 62, d["name"], "name"))
    out.append(text(168, y + 86, f"@{OWNER}", "handle"))
    out.append(f'<rect x="{168 + (len(OWNER) + 1) * 7.8 + 3:.1f}" y="{y+75}" width="7" height="13" fill="{c["ink"]}" class="cursor"/>')
    for i, line in enumerate(wrap(d["bio"] or "", 68)[:3]):
        out.append(text(168, y + 114 + i * 19, line, "body"))
    joined = f'{n_years(d["years"])} years on GitHub'
    out.append(text(168, y + 178, f'{joined}  ·  {n(d["followers"])} followers  ·  '
                                  f'{n(d["following"])} following', "small"))

    out.append(text(W - 32, y + 104, n(d["commits"]), "hero", "end"))
    out.append(text(W - 32, y + 128, "CONTRIBUTIONS", "title", "end"))
    out.append(text(W - 32, y + 145, "all time", "small", "end"))
    stamp = date.today().strftime("%-d %b %Y").upper()
    out.append(f'<circle cx="{W - 32 - 166}" cy="{y + 36}" r="3.5" fill="{ADDED}"/>'
               f'<circle cx="{W - 32 - 166}" cy="{y + 36}" r="3.5" fill="none" stroke="{ADDED}" class="ping"/>')
    out.append(f'<text x="{W - 32}" y="{y + 40}" class="title" text-anchor="end" textLength="154" '
               f'lengthAdjust="spacing">UPDATED {stamp}</text>')
    out.append(f'<g style="color:{c["ink"]}">{beam(y, h, 9, 0)}</g>')
    return "".join(out), h


def ticker(d, c, y):
    items = []
    if d["commits"] is not None:
        items.append(f'{n(d["commits"])} contributions')
    total = sum(cnt for _, cnt in d["languages"]) or 1
    items += [f'{lang} {100 * cnt / total:.0f}%' for lang, cnt in d["languages"][:3]]
    if d["stars"] is not None:
        items.append(f'{n(d["stars"])} stars earned')
    if d["releases"] is not None:
        items.append(f'{n(d["releases"])} releases shipped')
    if d["calendar"]:
        longest, current = streaks([day for w in d["calendar"] for day in w])
        items.append(f'{longest} day best streak')
    if d["years"] is not None:
        items.append(f'{n_years(d["years"])} years on github')
    if len(items) < 3:
        return "", 0
    h = 36
    unit = " / ".join(items).upper() + " / "
    step = 7.6
    length = len(unit) * step
    row = lambda x: (f'<text x="{x:.1f}" y="{y+22}" class="tick" textLength="{length:.1f}" '
                     f'lengthAdjust="spacing" xml:space="preserve">{esc(unit)}</text>')
    out = [card(0, y, W, h)]
    out.append(f'<g mask="url(#edge)"><g class="marquee" style="--shift:-{length:.1f}px">{row(0)}{row(length)}{row(2 * length)}</g></g>')
    return "".join(out), h


def tiles(d, c, y):
    h = 92
    items = [
        ("Stars earned", n(d["stars"]), f'{n(d["forks"])} forks'),
        ("PRs merged", n(d["prs_merged"]), f'of {n(d["prs"])} opened'),
        ("Repositories", n(d["repos"]), f'{n(d["repos_public"]) if d["repos"] else "–"} public'),
        ("Releases", n(d["releases"]), f'{n(d["packages"])} packages'),
    ]
    w = (W - GAP * (len(items) - 1)) / len(items)
    out = []
    for i, (label, value, sub) in enumerate(items):
        x = i * (w + GAP)
        out.append(f'<g class="rise"{delay(0.1 + i * 0.1)}>' + card(x, y, w, h))
        out.append(f'<rect x="{x+20:.1f}" y="{y}" width="36" height="3" rx="1.5" fill="{c["ink"]}"/>')
        out.append(text(x + 20, y + 28, label.upper(), "title"))
        out.append(text(x + 20, y + 62, value, "big"))
        out.append(text(x + 20, y + 79, sub, "small"))
        out.append('</g>')
    return "".join(out), h


def streaks(days):
    longest = run = 0
    for _, v in days:
        run = run + 1 if v else 0
        longest = max(longest, run)
    tail = days[:-1] if days and not days[-1][1] else days
    current = 0
    for _, v in reversed(tail):
        if not v:
            break
        current += 1
    return longest, current


def shade(hex_colour, factor):
    rgb = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{int(v * factor):02x}" for v in rgb)


def skyline(d, c, y):
    weeks = d["calendar"]
    if not weeks:
        return "", 0
    h = 474
    days = [day for w in weeks for day in w]
    values = [v for _, v in days]
    peak_day, vmax = max(days, key=lambda x: x[1])
    busy = sorted(v for v in values if v)
    ref = busy[int(len(busy) * 0.9)] if busy else 1
    ref = max(1, min(ref, vmax))
    longest, current = streaks(days)

    dx, dy = 13.0, 6.2
    top_room = 96
    ox = (W - (len(weeks) + 7) * dx) / 2 + 7 * dx
    oy = y + top_room

    out = [card(0, y, W, h, "Contribution skyline", "last 12 months")]
    for i, week in enumerate(weeks):
        out.append(f'<g class="rise"{delay(0.3 + i * 0.025)}><g class="wave" style="animation-delay:{3.2 + i * 0.09:.2f}s">')
        for day, v in week:
            j = (day.weekday() + 1) % 7
            px, py = ox + (i - j) * dx, oy + (i + j) * dy
            r = v / ref
            if not v:
                z, level = 2, 0
            elif r <= 1:
                z, level = 2 + 52 * r ** 0.6, 1 + int(2.999 * r)
            else:
                z, level = 54 + 18 * min(1, (v - ref) / max(1, vmax - ref)), 4
            col = c["levels"][level]
            a, b = dx * 0.88, dy * 0.88
            t = py - z
            out.append(
                f'<path d="M{px-a:.1f} {t:.1f}l{a:.1f} {b:.1f}v{z:.1f}l{-a:.1f} {-b:.1f}z" fill="{shade(col, 0.72)}"/>'
                f'<path d="M{px:.1f} {t+b:.1f}l{a:.1f} {-b:.1f}v{z:.1f}l{-a:.1f} {b:.1f}z" fill="{shade(col, 0.55)}"/>'
                f'<path d="M{px:.1f} {t-b:.1f}l{a:.1f} {b:.1f}l{-a:.1f} {b:.1f}l{-a:.1f} {-b:.1f}z" fill="{col}"/>')
        out.append('</g></g>')

    def figure(x, fy, value, label, anchor):
        out.append(text(x, fy, value, "big", anchor))
        out.append(text(x, fy + 17, label, "small", anchor))

    figure(W - 24, y + 76, n(sum(values)), "contributions this year", "end")
    figure(W - 24, y + 132, n(vmax), f'best day, {peak_day.strftime("%d %b")}', "end")
    figure(24, y + h - 88, f"{longest} days", "longest streak this year", None)
    figure(24, y + h - 36, f"{current} days", "current streak", None)
    out.append(f'<g style="color:{c["ink"]}">{beam(y, h, 12, 4)}</g>')
    return "".join(out), h


def pulse(d, c, y):
    weeks = d["calendar"]
    if not weeks:
        return "", 0
    days = [day for wk in weeks for day in wk]
    if len(days) < 30:
        return "", 0
    h = 252
    settled = days[:-1] if days[-1][0] >= date.today() else days
    window, size = 7, 3
    rolling = [sum(v for _, v in settled[max(0, i - window + 1):i + 1]) / min(window, i + 1)
               for i in range(len(settled))]
    picks = list(range(len(settled) - 1, window - 2, -size))[::-1]
    bins = [(settled[i][0], rolling[i]) for i in picks]
    vals = [v for _, v in bins]
    vmax = max(vals) or 1
    peak_i = vals.index(vmax)
    daily = [v for _, v in days]
    best_day, best = max(days, key=lambda x: x[1])
    last30, prev30 = sum(daily[-30:]), sum(daily[-60:-30])
    trend = f"{100 * (last30 - prev30) / prev30:+.0f}%" if prev30 else "–"
    ease = lambda v: (v / vmax) ** 0.6
    x0, x1, top, base = 20, W - 20, y + 136, y + 212
    step = (x1 - x0) / (len(vals) - 1)
    pts = [(x0 + i * step, base - (base - top) * ease(v)) for i, v in enumerate(vals)]
    line = f"M{pts[0][0]:.1f} {pts[0][1]:.1f}"
    for (ax, ay_), (bx, by) in zip(pts, pts[1:]):
        mx = (ax + bx) / 2
        line += f"C{mx:.1f} {ay_:.1f} {mx:.1f} {by:.1f} {bx:.1f} {by:.1f}"

    out = [card(0, y, W, h, "Contribution pulse", "all repos  ·  7 day rolling average")]

    stats = [
        ("Last 7 days", n(sum(daily[-7:])), "contributions"),
        ("Best day", n(best), best_day.strftime("%-d %b %Y")),
        ("Daily average", f"{sum(daily) / len(daily):.1f}", "over the past year"),
        ("30 day trend", trend, "vs the 30 before"),
    ]
    col = (W - 40) / len(stats)
    for i, (label, value, sub_) in enumerate(stats):
        sx = 20 + i * col
        out.append(f'<g class="rise"{delay(0.2 + i * 0.1)}>')
        out.append(text(sx, y + 54, label.upper(), "title"))
        out.append(text(sx, y + 82, value, "big"))
        out.append(text(sx, y + 99, sub_, "small"))
        out.append('</g>')

    for frac in (0, 0.5, 1):
        gy = base - (base - top) * frac
        out.append(f'<path d="M{x0} {gy:.1f}H{x1}" stroke="{c["edge"]}" stroke-dasharray="2 5" stroke-linecap="round"/>')
    ay = base - (base - top) * ease(sum(daily) / len(daily))
    out.append(f'<path d="M{x0} {ay:.1f}H{x1}" stroke="{c["muted"]}" stroke-opacity=".6" stroke-dasharray="6 6" class="fade"/>')
    out.append(text(x0 + 4, ay - 6, "average", "small"))

    out.append(f'<path d="{line}L{x1} {base}L{x0} {base}z" fill="url(#area)" class="fade"/>')
    out.append(f'<path d="{line}" fill="none" stroke="{c["ink"]}" stroke-width="2" '
               f'stroke-linejoin="round" stroke-linecap="round" pathLength="1" class="draw"/>')

    hx, hy = pts[peak_i]
    out.append(f'<g class="fade"><path d="M{hx:.1f} {hy - 8:.1f}V{y + 112}" stroke="{c["muted"]}" stroke-opacity=".5"/>'
               f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="5" fill="{c["card"]}" stroke="{c["ink"]}" stroke-width="2"/></g>')

    lx, ly = pts[-1]
    out.append(f'<g class="fade"><circle cx="{lx:.1f}" cy="{ly:.1f}" r="4" fill="{c["ink"]}"/>'
               f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4" fill="none" stroke="{c["ink"]}" class="ping"/></g>')

    out.append(f'<g opacity="0"><circle r="9" fill="{c["ink"]}" fill-opacity=".14"/><circle r="3.5" fill="{c["ink"]}"/>'
               f'<animateMotion path="{line}" dur="7s" begin="2.8s" repeatCount="indefinite"/>'
               f'<animate attributeName="opacity" values="0;1;1;0" keyTimes="0;.04;.94;1" dur="7s" begin="2.8s" repeatCount="indefinite"/></g>')

    month, last_x = None, -100
    for (px, _), (day, _) in zip(pts, bins):
        if day.month != month and px - last_x >= 40 and px < x1 - 24:
            out.append(text(px, y + h - 12, day.strftime("%b"), "small"))
            last_x, month = px, day.month
    out.append(f'<g style="color:{c["ink"]}">{beam(y, h, 10, 7)}</g>')
    return "".join(out), h


def history(d, c, y, x, w, h):
    years = d["by_year"]
    if not years:
        return ""
    out = [card(x, y, w, h, "Year by year", "contributions")]
    peak = max(years.values()) or 1
    top, base = y + 74, y + 142
    slot = (w - 40) / len(years)
    bw = slot * 0.5
    last = max(years)
    for i, (year, v) in enumerate(sorted(years.items())):
        bx = x + 20 + i * slot + (slot - bw) / 2
        bh = max(3, (base - top) * v / peak)
        strong = v == peak
        out.append(f'<rect x="{bx:.1f}" y="{base - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="3" '
                   f'fill="{c["ink"]}" fill-opacity="{1 if strong else 0.28}" class="up"{delay(0.3 + i * 0.1)}/>')
        out.append(text(bx + bw / 2, base - bh - 8, n(v), "small", "middle"))
        out.append(text(bx + bw / 2, base + 18, f"{year}{'*' if year == last else ''}", "small", "middle"))
    return "".join(out)


def rhythm(d, c, y, x, w, h):
    weeks = d["calendar"]
    if not weeks:
        return ""
    days = [day for wk in weeks for day in wk]
    totals = [0] * 7
    for day, v in days:
        totals[(day.weekday() + 1) % 7] += v
    names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
    best = max(range(7), key=lambda i: totals[i])
    peak = totals[best] or 1
    active = sum(1 for _, v in days if v)
    out = [card(x, y, w, h, "Weekly rhythm", f"busiest: {names[best].lower()}")]
    top, base = y + 62, y + 142
    slot = (w - 40) / 7
    bw = slot * 0.5
    for i, v in enumerate(totals):
        bx = x + 20 + i * slot + (slot - bw) / 2
        bh = max(3, (base - top) * v / peak)
        out.append(f'<rect x="{bx:.1f}" y="{base - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="3" '
                   f'fill="{c["ink"]}" fill-opacity="{1 if i == best else 0.28}" class="up"{delay(0.3 + i * 0.07)}/>')
        out.append(text(bx + bw / 2, base + 18, names[i][:3], "small", "middle"))
    out.append(text(x + 20, y + h - 14, f"{active} of {len(days)} days active", "small"))
    return "".join(out)


def pair(d, c, y):
    h = 202
    w = (W - GAP) / 2
    left, right = history(d, c, y, 0, w, h), rhythm(d, c, y, w + GAP, w, h)
    if not (left or right):
        return "", 0
    return left + right, h


def languages(d, c, y):
    langs = d["languages"]
    if not langs:
        return "", 0
    h = 108
    total = sum(cnt for _, cnt in langs)
    x0, width = 20, W - 40
    out = [card(0, y, W, h, "Top languages", "by repository")]
    out.append(f'<clipPath id="barclip"><rect x="{x0}" y="{y+44}" width="{width}" height="14" rx="7"/></clipPath>')
    out.append('<g clip-path="url(#barclip)">')
    cursor = x0
    for i, (lang, cnt) in enumerate(langs):
        w = width * cnt / total
        out.append(f'<rect x="{cursor:.2f}" y="{y+44}" width="{max(w-2, 1):.2f}" height="14" '
                   f'fill="{LANG_COLOURS.get(lang, FALLBACK_COLOUR)}" class="grow"{delay(0.3 + i * 0.18)}/>')
        cursor += w
    out.append('</g>')
    for i, (lang, cnt) in enumerate(langs):
        x = x0 + i * width / 5
        out.append(f'<g class="rise"{delay(0.6 + i * 0.1)}>')
        out.append(f'<circle cx="{x+5:.1f}" cy="{y+82}" r="5" fill="{LANG_COLOURS.get(lang, FALLBACK_COLOUR)}"/>')
        out.append(f'<text x="{x+16:.1f}" y="{y+86}" class="body">{esc(lang)}'
                   f'<tspan class="small" dx="7">{100 * cnt / total:.0f}%</tspan></text>')
        out.append('</g>')
    return "".join(out), h


def repositories(d, c, y):
    h = 232
    w = (W - GAP) / 2
    out = []
    top = d["top_repos"]
    if top:
        out.append(card(0, y, w, h, "Most starred"))
        best = max(r["stars"] for r in top) or 1
        for i, r in enumerate(top):
            ry = y + 56 + i * 36
            out.append(f'<g class="slide"{delay(0.3 + i * 0.1)}>')
            out.append(text(20, ry, f"{i+1:02}", "handle"))
            out.append(text(46, ry, r["name"], "body"))
            out.append(f'<text x="{w-20:.1f}" y="{ry}" class="value" text-anchor="end">'
                       f'<tspan style="fill:{STAR}">★</tspan> {n(r["stars"])}</text>')
            out.append(f'<rect x="46" y="{ry+8}" width="{w-66:.1f}" height="3" rx="1.5" fill="{c["faint"]}"/>')
            out.append(f'<rect x="46" y="{ry+8}" width="{max(3, (w-66) * r["stars"] / best):.1f}" height="3" '
                       f'rx="1.5" fill="{LANG_COLOURS.get(r["language"], FALLBACK_COLOUR)}" class="grow"{delay(0.4 + i * 0.12)}/>')
            out.append('</g>')
    recent = d["recent_repos"]
    if recent:
        x = w + GAP
        out.append(card(x, y, w, h, "Recently shipped to"))
        out.append(f'<path d="M{x+25} {y+52}v{36 * (len(recent) - 1)}" stroke="{c["edge"]}" stroke-width="2"/>')
        for i, r in enumerate(recent):
            ry = y + 56 + i * 36
            out.append(f'<g class="slide"{delay(0.3 + i * 0.1)}>')
            ring = f'<circle cx="{x+25}" cy="{ry-4}" r="5" fill="{LANG_COLOURS.get(r["language"], FALLBACK_COLOUR)}"/>'
            if i == 0:
                ring = f'<circle cx="{x+25}" cy="{ry-4}" r="5" fill="none" stroke="{ADDED}" stroke-width="1.5" class="ping"/>' + ring
            out.append(ring)
            out.append(text(x + 42, ry, r["name"], "body"))
            out.append(text(x + w - 20, ry, r["language"] or "", "small", "end"))
            out.append('</g>')
    return "".join(out), h if (top or recent) else 0


def details(d, c, y):
    lines = "–"
    if d["lines_added"] is not None:
        lines = f'+{n_compact(d["lines_added"])} / -{n_compact(d["lines_removed"])}'
    stats = [
        ("PRs reviewed", n(d["reviews"])), ("Issues opened", n(d["issues"])),
        ("Starred", n(d["starred"])), ("Watching", n(d["watching"])),
        ("Organizations", n(d["orgs"])), ("Sponsoring", n(d["sponsoring"])),
        ("Licensed repos", n(d["licensed"])), ("Storage", f'{n(d["disk"])} MB'),
    ]
    cols, col_w = 4, (W - 40) / 4
    out = []
    for i, (label, value) in enumerate(stats):
        x = 20 + (i % cols) * col_w
        sy = y + 58 + (i // cols) * 46
        out.append(f'<g class="slide"{delay(0.2 + i * 0.07)}>')
        out.append(text(x, sy, value, "value"))
        out.append(text(x, sy + 17, label, "small"))
        out.append('</g>')
    bottom = y + 58 + 46 * 2
    if d["lines_added"] is not None:
        out.append(f'<text x="20" y="{bottom}" class="value"><tspan style="fill:{ADDED}">'
                   f'+{n_compact(d["lines_added"])}</tspan><tspan dx="10" style="fill:{REMOVED}">'
                   f'-{n_compact(d["lines_removed"])}</tspan></text>')
    else:
        out.append(text(20, bottom, lines, "value"))
    out.append(text(20, bottom + 17, f"lines, recent commits (up to {LINES_HISTORY_DAYS} days)", "small"))
    h = 186

    if d["notable"]:
        bx, by = 20, y + h + 6
        out.append(text(bx, by, "CONTRIBUTED TO", "title"))
        by += 14
        for org in d["notable"]:
            label = f"@{org}"
            bw = 24 + len(label) * 7.6
            if bx + bw > W - 20:
                bx, by = 20, by + 36
            out.append(f'<rect x="{bx:.1f}" y="{by}" width="{bw:.1f}" height="28" rx="14" '
                       f'fill="{c["faint"]}" stroke="{c["edge"]}"/>')
            out.append(text(bx + bw / 2, by + 18, label, "body", "middle"))
            bx += bw + 10
        h = by + 28 + 20 - y
    return card(0, y, W, h, "More numbers") + "".join(out), h


def build(d, theme="dark"):
    c = THEMES[theme]
    parts, y = [], 1
    for k, section in enumerate((hero, ticker, tiles, skyline, pulse, pair, languages, repositories, details)):
        svg, h = section(d, c, y)
        if h:
            parts.append(svg if section is tiles else f'<g class="rise"{delay(0.05 * k)}>{svg}</g>')
            y += h + GAP
    parts.append(text(W - 4, y + 6, "© made by @_zubr.l", "small", "end"))
    H = y + 14

    body = "\n".join(parts)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W+2}" height="{H}" viewBox="-1 0 {W+2} {H}" role="img" aria-label="GitHub metrics for {OWNER}">
<defs>
  <linearGradient id="area" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="{c["ink"]}" stop-opacity="{c["glow"]}"/><stop offset="1" stop-color="{c["ink"]}" stop-opacity="0"/>
  </linearGradient>
  <radialGradient id="light"><stop offset="0" stop-color="{c["ink"]}" stop-opacity="{c["glow"]}"/><stop offset="1" stop-color="{c["ink"]}" stop-opacity="0"/></radialGradient>
  <linearGradient id="edgefade" x1="0" y1="0" x2="{W}" y2="0" gradientUnits="userSpaceOnUse">
    <stop offset="0" stop-color="#000"/><stop offset=".07" stop-color="#fff"/><stop offset=".93" stop-color="#fff"/><stop offset="1" stop-color="#000"/>
  </linearGradient>
  <mask id="edge" maskUnits="userSpaceOnUse" x="0" y="0" width="{W}" height="4000"><rect width="{W}" height="4000" fill="url(#edgefade)"/></mask>
  <linearGradient id="hairline"><stop offset="0" stop-color="{c["ink"]}" stop-opacity="0"/><stop offset=".5" stop-color="{c["ink"]}" stop-opacity=".45"/><stop offset="1" stop-color="{c["ink"]}" stop-opacity="0"/></linearGradient>
  <linearGradient id="sheen" gradientUnits="userSpaceOnUse" x1="560" y1="0" x2="810" y2="0">
    <stop offset="0" stop-color="{c["ink"]}"/><stop offset=".38" stop-color="{c["ink"]}"/><stop offset=".5" stop-color="{c["ink"]}" stop-opacity=".3"/><stop offset=".62" stop-color="{c["ink"]}"/><stop offset="1" stop-color="{c["ink"]}"/>
    <animateTransform attributeName="gradientTransform" type="translate" values="-300 0;300 0;300 0" keyTimes="0;.3;1" dur="6s" begin="1.2s" repeatCount="indefinite"/>
  </linearGradient>
</defs>
<style>
  {font_faces()}
  text {{ font-family: {SANS}; fill: {c["fg"]}; font-variant-numeric: tabular-nums; }}
  .card {{ fill: {c["card"]}; stroke: {c["edge"]}; }}
  .name {{ font-family: {DISPLAY}; font-size: 30px; font-weight: 700; letter-spacing: -.5px; }}
  .hero {{ font-family: {DISPLAY}; font-size: 48px; font-weight: 700; letter-spacing: -1.5px; fill: url(#sheen); }}
  .big {{ font-family: {DISPLAY}; font-size: 23px; font-weight: 600; letter-spacing: -.5px; }}
  .value {{ font-size: 15px; font-weight: 700; }}
  .body {{ font-size: 13.5px; }}
  .handle {{ font: 600 13px {MONO}; fill: {c["muted"]}; }}
  .title {{ font: 600 11px {MONO}; letter-spacing: 1.6px; fill: {c["muted"]}; }}
  .small {{ font-size: 11.5px; font-weight: 400; fill: {c["muted"]}; }}
  .tick {{ font: 500 11px {MONO}; letter-spacing: 1px; fill: {c["muted"]}; white-space: pre; }}
  .marquee {{ animation: marquee 60s linear infinite; }}
  .cursor {{ animation: cursor 1.1s steps(1) infinite; }}
  .up {{ transform-box: fill-box; transform-origin: bottom; animation: up .9s cubic-bezier(.2,.9,.3,1.1) backwards; }}
  .beam {{ animation: beam 10s linear infinite; }}
  .wave {{ animation: wave 7s ease-in-out infinite; }}
  .slide {{ animation: slide .6s cubic-bezier(.2,.9,.3,1.1) backwards; }}
  .spinr {{ transform-box: fill-box; transform-origin: center; animation: spin 30s linear infinite reverse; }}
  .rise {{ animation: rise .7s cubic-bezier(.2,.9,.3,1.2) backwards; }}
  .grow {{ transform-box: fill-box; transform-origin: left; animation: grow 1.2s ease-out .3s backwards; }}
  .draw {{ stroke-dasharray: 1; animation: draw 2.4s ease-out .4s backwards; }}
  .fade {{ animation: fade 1.2s ease-in 1.6s backwards; }}
  .spin {{ transform-box: fill-box; transform-origin: center; animation: spin 12s linear infinite; }}
  .drift {{ animation: drift 14s ease-in-out infinite alternate; }}
  .blink {{ animation: blink 1.8s ease-in-out infinite; }}
  .ping {{ transform-box: fill-box; transform-origin: center; animation: ping 1.8s ease-out infinite; }}
  @keyframes marquee {{ to {{ transform: translateX(var(--shift)); }} }}
  @keyframes cursor {{ 50% {{ opacity: 0; }} }}
  @keyframes up {{ from {{ transform: scaleY(0); }} }}
  @keyframes beam {{ to {{ stroke-dashoffset: -1; }} }}
  @keyframes wave {{ 50% {{ opacity: .55; }} }}
  @keyframes slide {{ from {{ opacity: 0; transform: translateX(-16px); }} }}
  @keyframes rise {{ from {{ opacity: 0; transform: translateY(18px); }} }}
  @keyframes grow {{ from {{ transform: scaleX(0); }} }}
  @keyframes draw {{ from {{ stroke-dashoffset: 1; }} }}
  @keyframes fade {{ from {{ opacity: 0; }} }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  @keyframes drift {{ to {{ transform: translate(60px, 24px); }} }}
  @keyframes blink {{ 50% {{ opacity: .25; }} }}
  @keyframes ping {{ to {{ transform: scale(2.8); opacity: 0; }} }}
  @media (prefers-reduced-motion: reduce) {{ * {{ animation: none !important; }} }}
</style>
{body}
</svg>
'''


if __name__ == "__main__":
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent
    if base.suffix == ".svg":
        base = base.parent
    data = collect()
    for theme in THEMES:
        out = base / f"metrics-{theme}.svg"
        out.write_text(build(data, theme))
        print(f"wrote {out}")
    missing = [k for k, v in data.items() if v is None]
    if missing:
        print(f"unreadable, drawn as dashes: {', '.join(missing)}")
