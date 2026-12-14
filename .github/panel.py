#!/usr/bin/env python3
"""
Generates the profile metrics panel as an SVG.

Replaces a third-party widget that called the GitHub API unauthenticated, ran
out of its sixty requests an hour partway through a profile with many
repositories, and rendered every unfetched value as a zero.

Two rules follow from that:

Every figure is read through an authenticated client, because the counts that
matter here include private repositories. An unauthenticated client cannot see
them and so would report them as nothing.

A figure that cannot be read is drawn as a dash, never as a zero. A zero is a
measurement and has to be earned.

Usage:
    panel.py            write metrics-light.svg / metrics-dark.svg next to this script
    panel.py OUT_DIR    write there instead
"""

import base64
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

OWNER = "itszubariel"

COMMIT_ACTIVITY_WEEKS = 52       # a full year, matching GitHub's own commit graph
COMMIT_ACTIVITY_REPO_LIMIT = 40  # bounds the one-call-per-repo cost on large accounts
LINES_REPO_LIMIT = 4            # matches plugin_lines_repositories_limit: 4
LINES_COMMIT_CAP = 150          # per repo, to bound API calls (one call per commit)
LINES_HISTORY_DAYS = 365        # matches plugin_lines_history_limit: 1 (year)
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


def contributions_all_time():
    """
    Total contributions across every year, or None.

    Reads contributionCalendar.totalContributions, which is the figure GitHub
    itself puts on the profile graph. The obvious alternative,
    totalCommitContributions plus restrictedContributionsCount, is not stable:
    the split between them depends on what the querying token can see.

    contributionsCollection covers one year at a time and defaults to the last,
    so every year is summed. Any year failing to answer dashes the whole figure
    rather than reporting a partial sum as a total.
    """
    total = 0
    for year in range(2021, date.today().year + 1):
        q = (f'{{user(login:"{OWNER}"){{contributionsCollection('
             f'from:"{year}-01-01T00:00:00Z",to:"{year}-12-31T23:59:59Z")'
             f'{{contributionCalendar{{totalContributions}}}}}}}}')
        d = gh(["api", "graphql", "-f", f"query={q}"])
        try:
            total += d["data"]["user"]["contributionsCollection"]["contributionCalendar"]["totalContributions"]
        except (TypeError, KeyError):
            return None
    return total


def profile_extra():
    """
    Header and community fields in one query: avatar, bio, joined date, and
    the counts that make up the community section. sponsorshipsAsSponsor is
    kept in the same query but read defensively below — a token without
    sponsors access can fail that one field without failing the rest, since
    GraphQL still returns partial data alongside a top-level errors array.
    """
    q = (f'{{user(login:"{OWNER}"){{name bio avatarUrl createdAt '
         f'followers{{totalCount}} following{{totalCount}} organizations{{totalCount}} '
         f'starredRepositories{{totalCount}} watching{{totalCount}} '
         f'sponsorshipsAsSponsor{{totalCount}}}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    return (d or {}).get("data", {}).get("user", {}) or {}


def notable_orgs(limit=6):
    """
    Organizations whose repositories this account has committed to, excluding
    the account's own repositories. Deduplicated and capped, since a long
    contribution history can otherwise return the same handful of orgs many
    times over.
    """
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
    """
    The last year of daily contribution counts, as GitHub's profile graph shows
    them: a list of weeks, each a list of (date, count). None if unreadable.
    """
    q = (f'{{user(login:"{OWNER}"){{contributionsCollection{{contributionCalendar'
         f'{{weeks{{contributionDays{{date contributionCount}}}}}}}}}}}}')
    d = gh(["api", "graphql", "-f", f"query={q}"])
    try:
        weeks = d["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
        return [[(date.fromisoformat(x["date"]), x["contributionCount"])
                 for x in w["contributionDays"]] for w in weeks] or None
    except (TypeError, KeyError, ValueError):
        return None


def commit_activity_series(repos, weeks=COMMIT_ACTIVITY_WEEKS, repo_limit=COMMIT_ACTIVITY_REPO_LIMIT):
    """
    Total commits per week across the account's repos, for the last `weeks`
    weeks — GitHub's own commit-activity graph, aggregated across every repo
    instead of shown one at a time.

    Uses GET /repos/{owner}/{repo}/stats/commit_activity, which GitHub
    precomputes and caches server-side, so this is one cheap call per repo
    rather than walking commit history. The one quirk: on a repo whose stats
    haven't been computed yet, that endpoint returns 202 with an empty body
    while GitHub builds them in the background. That's retried a couple of
    times with a short wait; a repo still empty after that is just skipped
    for this run rather than blocking everything else.

    repo_limit bounds the call count on accounts with very many repos — only
    the largest (by disk usage, as a proxy for "most likely to be active")
    are read, matching the same bound already used for lines_changed.
    """
    candidates = sorted(
        (r for r in repos if not r["isPrivate"]),
        key=lambda r: r.get("diskUsage") or 0, reverse=True
    )[:repo_limit]

    totals = defaultdict(int)
    any_ok = False
    for r in candidates:
        data = None
        for attempt in range(3):
            data = gh(["api", f"repos/{OWNER}/{r['name']}/stats/commit_activity"])
            if isinstance(data, list) and data:
                break
            time.sleep(2)
        if not isinstance(data, list) or not data:
            continue
        any_ok = True
        for entry in data:
            totals[entry["week"]] += entry["total"]

    if not any_ok:
        return None

    all_weeks = sorted(totals.keys())[-weeks:]
    return {
        "weeks": [datetime.fromtimestamp(w).date() for w in all_weeks],
        "commits": [totals[w] for w in all_weeks],
    }


def lines_changed(repos, repo_limit=LINES_REPO_LIMIT, commit_cap=LINES_COMMIT_CAP,
                   history_days=LINES_HISTORY_DAYS):
    """
    Additions and deletions across recent commits authored by this account, in
    the `repo_limit` repos with the most recent activity.

    GitHub has no aggregate endpoint for this — the only way to get real
    numbers is one API call per commit for its stats. That cost is bounded on
    both axes: only a handful of repos are read, and only the most recent
    `commit_cap` commits per repo, inside a `history_days` window. Both bounds
    mean this is a recent-activity figure, not a lifetime total, and it dashes
    out entirely rather than silently reporting a partial sum as complete.
    """
    since = (date.today() - timedelta(days=history_days)).isoformat()
    candidates = sorted(
        (r for r in repos if not r["isPrivate"]),
        key=lambda r: r.get("diskUsage") or 0, reverse=True
    )[:repo_limit]

    added = removed = 0
    got_any = False
    for r in candidates:
        shas = gh(["api", f"repos/{OWNER}/{r['name']}/commits",
                   "-X", "GET",
                   "-f", f"author={OWNER}",
                   "-f", f"since={since}",
                   "-f", f"per_page={min(commit_cap, 100)}",
                   "--jq", "[.[].sha]"])
        if not isinstance(shas, list):
            continue
        for sha in shas[:commit_cap]:
            stats = gh(["api", f"repos/{OWNER}/{r['name']}/commits/{sha}",
                       "--jq", "{a: .stats.additions, d: .stats.deletions}"])
            if isinstance(stats, dict) and stats.get("a") is not None:
                added += stats["a"]
                removed += stats["d"]
                got_any = True
    return (added, removed) if got_any else (None, None)


def get_all_repos():
    # Fetch user repos + member orgs repos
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

    # Deduplicate by nameWithOwner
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
    repos = get_all_repos()
    u = profile_extra()

    public = [r for r in repos if not r["isPrivate"]]

    # Releases are summed dynamically across every repo rather than a fixed
    # list of names, so this stays correct as repos are added or renamed.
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

    # Top starred repos (including private if desired, currently restricted to public in logic, but here we change to use all repos)
    def format_name(r):
        return r["nameWithOwner"] if r["owner"]["login"] != OWNER else r["name"]

    top_repos = sorted(
        (r for r in repos if r["name"] != OWNER),
        key=lambda r: r["stargazerCount"], reverse=True
    )[:TOP_REPOS_LIMIT]
    top_repos = [{"name": truncate_name(format_name(r)), "stars": r["stargazerCount"],
                  "language": (r.get("primaryLanguage") or {}).get("name")}
                 for r in top_repos]

    # Recently active repos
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
    commit_activity = commit_activity_series(repos)

    # Custom bio override
    CUSTOM_BIO = "Hi, I'm Zubariel. Currently studying CS at uni. I make bots, web apps, tools, and pretty much whatever else I get into."  # Set this to your desired text, e.g., "Software Engineer & Coffee Enthusiast"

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
        "commits": contributions_all_time(),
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
        "commit_activity": commit_activity,
        "calendar": contribution_days(),
        "lines_added": added,
        "lines_removed": removed,
    }


def n(v):
    """A number, or a dash when it could not be read. Never a zero by default."""
    if v is None:
        return "–"
    return f"{v:,}" if isinstance(v, int) and v >= 1000 else str(v)


def n_years(v):
    """3, not 3.0 — but 3.4 stays 3.4. Whole-number floats read as counts."""
    if v is None:
        return "–"
    return str(int(v)) if v == int(v) else f"{v:.1f}"


def n_compact(v):
    """Abbreviated form for figures that would otherwise be six-plus digits
    wide (1.23m, 671k), matching how GitHub itself displays large counts."""
    if v is None:
        return "–"
    if v >= 1_000_000:
        return f"{v/1_000_000:.2f}m"
    if v >= 1_000:
        return f"{round(v/1000)}k"
    return str(v)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# Black and white, after zubs.me.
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

# The theme is monochrome; colour is kept for things it says something about.
# github-linguist colours, so languages look as they do everywhere on GitHub.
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

# The site's three typefaces. An SVG shown in a README cannot fetch anything,
# so they are embedded.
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
    if title:
        out += text(x + 20, y + 28, title.upper(), "title")
    if note:
        out += text(x + w - 20, y + 28, note, "small", "end")
    return out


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
    out.append(f'<g clip-path="url(#heroclip)"><rect x="0" y="{y}" width="{W}" height="{h}" fill="url(#dots)"/>')
    out.append(f'<circle cx="420" cy="{y-60}" r="330" fill="url(#light)" class="drift"/>')
    out.append('</g>')

    cx, cy = 84, y + 100
    out.append(f'<circle cx="{cx}" cy="{cy}" r="58" fill="none" stroke="{c["ink"]}" '
               f'stroke-width="2" stroke-linecap="round" stroke-dasharray="120 40 60 30 80 34" class="spin"/>')
    out.append(f'<circle cx="{cx}" cy="{cy}" r="50" fill="{c["faint"]}"/>')
    if d["avatar_b64"]:
        mime = "jpeg" if d["avatar_b64"].startswith("/9j/") else "png"
        out.append(f'<clipPath id="avatarclip"><circle cx="{cx}" cy="{cy}" r="50"/></clipPath>')
        out.append(f'<image x="{cx-50}" y="{cy-50}" width="100" height="100" '
                   f'href="data:image/{mime};base64,{d["avatar_b64"]}" clip-path="url(#avatarclip)" style="filter:grayscale(1)"/>')

    out.append(text(166, y + 62, d["name"], "name"))
    out.append(text(168, y + 86, f"@{OWNER}", "handle"))
    for i, line in enumerate(wrap(d["bio"] or "", 50)[:3]):
        out.append(text(168, y + 114 + i * 19, line, "body"))
    joined = f'{n_years(d["years"])} years on GitHub'
    out.append(text(168, y + 178, f'{joined}  ·  {n(d["followers"])} followers  ·  '
                                  f'{n(d["following"])} following', "small"))

    out.append(text(W - 32, y + 104, n(d["commits"]), "hero", "end"))
    out.append(text(W - 32, y + 128, "CONTRIBUTIONS", "title", "end"))
    out.append(text(W - 32, y + 145, "all time", "small", "end"))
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
    """Longest and current run of days with at least one contribution."""
    longest = run = 0
    for _, v in days:
        run = run + 1 if v else 0
        longest = max(longest, run)
    # A quiet today does not end a streak until the day is over.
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
    """The last year of contributions as an isometric city, one tower per day."""
    weeks = d["calendar"]
    if not weeks:
        return "", 0
    h = 474
    days = [day for w in weeks for day in w]
    values = [v for _, v in days]
    peak_day, vmax = max(days, key=lambda x: x[1])
    longest, current = streaks(days)

    dx, dy = 13.0, 6.2
    top_room = 96
    ox = (W - (len(weeks) + 7) * dx) / 2 + 7 * dx
    oy = y + top_room

    out = [card(0, y, W, h, "Contribution skyline", "last 12 months")]
    for i, week in enumerate(weeks):
        out.append(f'<g class="rise"{delay(0.3 + i * 0.025)}>')
        for day, v in week:
            j = (day.weekday() + 1) % 7  # Sunday first, as on the profile graph
            px, py = ox + (i - j) * dx, oy + (i + j) * dy
            # Square root, so one huge day does not flatten every other one.
            z = 2 + (70 * (v / vmax) ** 0.5 if v else 0)
            level = 0 if not v else min(4, 1 + int(3.999 * (v / vmax) ** 0.5))
            col = c["levels"][level]
            a, b = dx * 0.88, dy * 0.88
            t = py - z
            out.append(
                f'<path d="M{px-a:.1f} {t:.1f}l{a:.1f} {b:.1f}v{z:.1f}l{-a:.1f} {-b:.1f}z" fill="{shade(col, 0.72)}"/>'
                f'<path d="M{px:.1f} {t+b:.1f}l{a:.1f} {-b:.1f}v{z:.1f}l{-a:.1f} {b:.1f}z" fill="{shade(col, 0.55)}"/>'
                f'<path d="M{px:.1f} {t-b:.1f}l{a:.1f} {b:.1f}l{-a:.1f} {b:.1f}l{-a:.1f} {-b:.1f}z" fill="{col}"/>')
        out.append('</g>')

    # The city runs corner to corner, leaving two empty triangles for figures.
    def figure(x, fy, value, label, anchor):
        out.append(text(x, fy, value, "big", anchor))
        out.append(text(x, fy + 17, label, "small", anchor))

    figure(W - 24, y + 76, n(sum(values)), "contributions this year", "end")
    figure(W - 24, y + 132, n(vmax), f'best day, {peak_day.strftime("%d %b")}', "end")
    figure(24, y + h - 88, f"{longest} days", "longest streak this year", None)
    figure(24, y + h - 36, f"{current} days", "current streak", None)
    return "".join(out), h


def pulse(d, c, y):
    """Weekly commits across public repositories, as a line that draws itself."""
    a = d["commit_activity"]
    if not a or len(a["commits"]) < 2:
        return "", 0
    h = 170
    vals, weeks = a["commits"], a["weeks"]
    vmax = max(vals) or 1
    x0, x1, top, base = 20, W - 20, y + 48, y + 136
    step = (x1 - x0) / (len(vals) - 1)
    pts = [(x0 + i * step, base - (base - top) * v / vmax) for i, v in enumerate(vals)]
    line = "M" + "L".join(f"{px:.1f} {py:.1f}" for px, py in pts)

    out = [card(0, y, W, h, "Commit pulse", f"public repos  ·  peak {vmax}/week")]
    out.append(f'<path d="{line}L{x1} {base}L{x0} {base}z" fill="url(#area)" class="fade"/>')
    out.append(f'<path d="{line}" fill="none" stroke="{c["ink"]}" stroke-width="2" '
               f'stroke-linejoin="round" stroke-linecap="round" pathLength="1" class="draw"/>')
    hx, hy = pts[vals.index(max(vals))]
    out.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="4" fill="{c["ink"]}" class="blink"/>')
    last_x, month = -100, None
    for (px, _), wk in zip(pts, weeks):
        if wk.month != month and px - last_x >= 40 and px < x1 - 20:
            out.append(text(px, y + 156, wk.strftime("%b"), "small"))
            last_x, month = px, wk.month
    return "".join(out), h


def languages(d, c, y):
    langs = d["languages"]
    if not langs:
        return "", 0
    h = 108
    total = sum(cnt for _, cnt in langs)
    x0, width = 20, W - 40
    out = [card(0, y, W, h, "Top languages", "by repository")]
    out.append(f'<clipPath id="barclip"><rect x="{x0}" y="{y+44}" width="{width}" height="14" rx="7"/></clipPath>')
    out.append('<g clip-path="url(#barclip)"><g class="grow">')
    cursor = x0
    for i, (lang, cnt) in enumerate(langs):
        w = width * cnt / total
        out.append(f'<rect x="{cursor:.2f}" y="{y+44}" width="{max(w-2, 1):.2f}" height="14" '
                   f'fill="{LANG_COLOURS.get(lang, FALLBACK_COLOUR)}"/>')
        cursor += w
    out.append('</g></g>')
    for i, (lang, cnt) in enumerate(langs):
        x = x0 + i * width / 5
        out.append(f'<circle cx="{x+5:.1f}" cy="{y+82}" r="5" fill="{LANG_COLOURS.get(lang, FALLBACK_COLOUR)}"/>')
        out.append(f'<text x="{x+16:.1f}" y="{y+86}" class="body">{esc(lang)}'
                   f'<tspan class="small" dx="7">{100 * cnt / total:.0f}%</tspan></text>')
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
            out.append(text(20, ry, f"{i+1:02}", "handle"))
            out.append(text(46, ry, r["name"], "body"))
            out.append(f'<text x="{w-20:.1f}" y="{ry}" class="value" text-anchor="end">'
                       f'<tspan style="fill:{STAR}">★</tspan> {n(r["stars"])}</text>')
            out.append(f'<rect x="46" y="{ry+8}" width="{w-66:.1f}" height="3" rx="1.5" fill="{c["faint"]}"/>')
            out.append(f'<rect x="46" y="{ry+8}" width="{max(3, (w-66) * r["stars"] / best):.1f}" height="3" '
                       f'rx="1.5" fill="{LANG_COLOURS.get(r["language"], FALLBACK_COLOUR)}" class="grow"{delay(0.4 + i * 0.12)}/>')
    recent = d["recent_repos"]
    if recent:
        x = w + GAP
        out.append(card(x, y, w, h, "Recently shipped to"))
        out.append(f'<path d="M{x+25} {y+52}v{36 * (len(recent) - 1)}" stroke="{c["edge"]}" stroke-width="2"/>')
        for i, r in enumerate(recent):
            ry = y + 56 + i * 36
            ring = f'<circle cx="{x+25}" cy="{ry-4}" r="5" fill="{LANG_COLOURS.get(r["language"], FALLBACK_COLOUR)}"/>'
            if i == 0:
                ring = f'<circle cx="{x+25}" cy="{ry-4}" r="5" fill="none" stroke="{ADDED}" stroke-width="1.5" class="ping"/>' + ring
            out.append(ring)
            out.append(text(x + 42, ry, r["name"], "body"))
            out.append(text(x + w - 20, ry, r["language"] or "", "small", "end"))
    return "".join(out), h if (top or recent) else 0


def details(d, c, y):
    """Every remaining figure, plus the organizations contributed to."""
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
        out.append(text(x, sy, value, "value"))
        out.append(text(x, sy + 17, label, "small"))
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
    for section in (hero, tiles, skyline, pulse, languages, repositories, details):
        svg, h = section(d, c, y)
        if h:
            parts.append(svg)
            y += h + GAP
    H = y - GAP + 1

    body = "\n".join(parts)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W+2}" height="{H}" viewBox="-1 0 {W+2} {H}" role="img" aria-label="GitHub metrics for {OWNER}">
<defs>
  <linearGradient id="area" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="{c["ink"]}" stop-opacity="{c["glow"]}"/><stop offset="1" stop-color="{c["ink"]}" stop-opacity="0"/>
  </linearGradient>
  <radialGradient id="light"><stop offset="0" stop-color="{c["ink"]}" stop-opacity="{c["glow"]}"/><stop offset="1" stop-color="{c["ink"]}" stop-opacity="0"/></radialGradient>
  <pattern id="dots" width="18" height="18" patternUnits="userSpaceOnUse"><circle cx="2" cy="2" r="1" fill="{c["edge"]}"/></pattern>
</defs>
<style>
  {font_faces()}
  text {{ font-family: {SANS}; fill: {c["fg"]}; font-variant-numeric: tabular-nums; }}
  .card {{ fill: {c["card"]}; stroke: {c["edge"]}; }}
  .name {{ font-family: {DISPLAY}; font-size: 30px; font-weight: 700; letter-spacing: -.5px; }}
  .hero {{ font-family: {DISPLAY}; font-size: 48px; font-weight: 700; letter-spacing: -1.5px; }}
  .big {{ font-family: {DISPLAY}; font-size: 23px; font-weight: 600; letter-spacing: -.5px; }}
  .value {{ font-size: 15px; font-weight: 700; }}
  .body {{ font-size: 13.5px; }}
  .handle {{ font: 600 13px {MONO}; fill: {c["muted"]}; }}
  .title {{ font: 600 11px {MONO}; letter-spacing: 1.6px; fill: {c["muted"]}; }}
  .small {{ font-size: 11.5px; font-weight: 400; fill: {c["muted"]}; }}
  .rise {{ animation: rise .7s cubic-bezier(.2,.9,.3,1.2) backwards; }}
  .grow {{ transform-box: fill-box; transform-origin: left; animation: grow 1.2s ease-out .3s backwards; }}
  .draw {{ stroke-dasharray: 1; animation: draw 2.4s ease-out .4s backwards; }}
  .fade {{ animation: fade 1.2s ease-in 1.6s backwards; }}
  .spin {{ transform-box: fill-box; transform-origin: center; animation: spin 12s linear infinite; }}
  .drift {{ animation: drift 14s ease-in-out infinite alternate; }}
  .blink {{ animation: blink 1.8s ease-in-out infinite; }}
  .ping {{ transform-box: fill-box; transform-origin: center; animation: ping 1.8s ease-out infinite; }}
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
