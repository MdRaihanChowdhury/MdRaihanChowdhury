#!/usr/bin/env python3
"""
Generate a futuristic animated Contribution Activity Graph SVG from real GitHub data.

Data source priority:
1. --input-html <path> (for offline testing / local seeding)
2. GitHub GraphQL API when GITHUB_TOKEN is available (most accurate)
3. Public GitHub contributions endpoint: https://github.com/users/<username>/contributions

Zero third-party dependencies — uses Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple


def fetch_via_graphql(username: str, token: str) -> Tuple[List[Tuple[dt.date, int]], int]:
    query = """
    query($login: String!) {
      user(login: $login) {
        contributionsCollection {
          contributionCalendar {
            totalContributions
            weeks {
              contributionDays {
                date
                contributionCount
              }
            }
          }
        }
      }
    }
    """
    payload = json.dumps({"query": query, "variables": {"login": username}}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "github-profile-activity-generator",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    if data.get("errors"):
        raise RuntimeError(f"GraphQL errors: {data['errors']}")

    calendar = data["data"]["user"]["contributionsCollection"]["contributionCalendar"]
    days: List[Tuple[dt.date, int]] = []
    for week in calendar["weeks"]:
        for day in week["contributionDays"]:
            d = dt.date.fromisoformat(day["date"])
            days.append((d, int(day["contributionCount"])))
    days.sort(key=lambda item: item[0])
    return days, int(calendar["totalContributions"])


def parse_contributions_html(raw: str) -> Tuple[List[Tuple[dt.date, int]], int]:
    # Extract tooltips mapping element id -> exact contribution count
    tip_counts: Dict[str, int] = {}
    for target_id, body in re.findall(
        r'<tool-tip[^>]*for="([^"]+)"[^>]*>(.*?)</tool-tip>', raw, flags=re.DOTALL
    ):
        text = html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
        if text.lower().startswith("no contribution"):
            tip_counts[target_id] = 0
        else:
            m = re.match(r"(\d[\d,]*)\s+contribution", text)
            if m:
                tip_counts[target_id] = int(m.group(1).replace(",", ""))

    # Extract cells (handles attributes in any order)
    days_map: Dict[dt.date, int] = {}
    for tag in re.findall(r"<td[^>]*data-date=\"\d{4}-\d{2}-\d{2}\"[^>]*>", raw):
        date_m = re.search(r'data-date="(\d{4}-\d{2}-\d{2})"', tag)
        id_m = re.search(r'id="([^"]+)"', tag)
        level_m = re.search(r'data-level="(\d+)"', tag)
        if not date_m:
            continue
        d = dt.date.fromisoformat(date_m.group(1))
        if id_m and id_m.group(1) in tip_counts:
            count = tip_counts[id_m.group(1)]
        elif level_m:
            # Rare fallback if tooltip markup changes upstream
            fallback = {0: 0, 1: 1, 2: 3, 3: 6, 4: 10}
            count = fallback.get(int(level_m.group(1)), 0)
        else:
            count = 0
        days_map[d] = count

    if not days_map:
        raise RuntimeError("No contribution cells found in GitHub contributions HTML.")

    days = sorted(days_map.items(), key=lambda item: item[0])
    total_m = re.search(r"([\d,]+)\s+contributions?\s+in\s+the\s+last\s+year", raw)
    total = int(total_m.group(1).replace(",", "")) if total_m else sum(c for _, c in days)
    return days, total


def fetch_via_public_html(username: str) -> Tuple[List[Tuple[dt.date, int]], int]:
    url = f"https://github.com/users/{username}/contributions"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "github-profile-activity-generator/1.0",
            "Accept": "text/html",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return parse_contributions_html(raw)


def compute_stats(days: List[Tuple[dt.date, int]], reported_total: int) -> Dict[str, object]:
    active_days = sum(1 for _, c in days if c > 0)
    peak_date, peak_count = max(days, key=lambda item: (item[1], item[0]))

    longest = 0
    running = 0
    for _, c in days:
        if c > 0:
            running += 1
            longest = max(longest, running)
        else:
            running = 0

    # Current streak: allow today to be 0 if yesterday was active
    current = 0
    idx = len(days) - 1
    if idx >= 0 and days[idx][1] == 0:
        idx -= 1
    while idx >= 0 and days[idx][1] > 0:
        current += 1
        idx -= 1

    # Aggregate into weekly buckets (Mon-Sun / 7-day rolling aligned to end)
    weekly: List[Tuple[dt.date, int]] = []
    chunk_size = 7
    start_offset = len(days) % chunk_size
    if start_offset:
        head = days[:start_offset]
        weekly.append((head[-1][0], sum(c for _, c in head)))
    for i in range(start_offset, len(days), chunk_size):
        chunk = days[i : i + chunk_size]
        weekly.append((chunk[-1][0], sum(c for _, c in chunk)))

    return {
        "total": reported_total,
        "active_days": active_days,
        "peak_count": peak_count,
        "peak_date": peak_date.strftime("%b %d"),
        "longest_streak": longest,
        "current_streak": current,
        "weekly": weekly,
        "last_date": days[-1][0].isoformat(),
    }


def smooth_path(points: List[Tuple[float, float]]) -> str:
    """Create a smooth monotonic-like cubic Bezier SVG path clamped safely to baseline."""
    if not points:
        return ""
    if len(points) == 1:
        return f"M {points[0][0]:.2f} {points[0][1]:.2f}"

    d = [f"M {points[0][0]:.2f} {points[0][1]:.2f}"]
    min_y = min(p[1] for p in points)
    max_y = max(p[1] for p in points)
    for i in range(len(points) - 1):
        p0 = points[i - 1] if i > 0 else points[i]
        p1 = points[i]
        p2 = points[i + 1]
        p3 = points[i + 2] if i + 2 < len(points) else points[i + 1]

        cp1x = p1[0] + (p2[0] - p0[0]) / 6.0
        cp1y = p1[1] + (p2[1] - p0[1]) / 6.0
        cp2x = p2[0] - (p3[0] - p1[0]) / 6.0
        cp2y = p2[1] - (p3[1] - p1[1]) / 6.0

        # Clamp control points inside chart vertical bounds to avoid ugly overshoot below 0
        cp1y = max(min_y, min(max_y, cp1y))
        cp2y = max(min_y, min(max_y, cp2y))
        d.append(f"C {cp1x:.2f} {cp1y:.2f}, {cp2x:.2f} {cp2y:.2f}, {p2[0]:.2f} {p2[1]:.2f}")
    return " ".join(d)


def nice_ceil(value: int) -> int:
    if value <= 4:
        return 4
    if value <= 10:
        return 10
    if value <= 20:
        return 20
    step = 5 if value <= 50 else 10
    return ((value + step - 1) // step) * step


def render_svg(username: str, stats: Dict[str, object]) -> str:
    width, height = 960, 320
    weekly: List[Tuple[dt.date, int]] = stats["weekly"]  # type: ignore[assignment]
    chart_x, chart_y = 60, 126
    chart_w, chart_h = 860, 134
    base_y = chart_y + chart_h

    max_val = max((c for _, c in weekly), default=1)
    y_max = nice_ceil(max_val)

    points: List[Tuple[float, float]] = []
    n = max(len(weekly) - 1, 1)
    for i, (_, count) in enumerate(weekly):
        x = chart_x + (chart_w * i) / n
        y = base_y - (count / y_max) * chart_h
        points.append((x, y))

    line_d = smooth_path(points)
    area_d = f"{line_d} L {points[-1][0]:.2f} {base_y:.2f} L {points[0][0]:.2f} {base_y:.2f} Z"

    # Horizontal gridlines & Y ticks
    grid_parts: List[str] = []
    for tick_idx in range(5):
        frac = tick_idx / 4
        y = base_y - frac * chart_h
        val = round(frac * y_max)
        stroke_opacity = "0.22" if tick_idx == 0 else "0.10"
        grid_parts.append(
            f'<line x1="{chart_x}" y1="{y:.1f}" x2="{chart_x + chart_w}" y2="{y:.1f}" '
            f'stroke="#38bdf8" stroke-opacity="{stroke_opacity}" stroke-width="1" '
            f'{"stroke-dasharray=\"4 6\"" if tick_idx > 0 else ""} />'
        )
        grid_parts.append(
            f'<text x="{chart_x - 10}" y="{y + 4:.1f}" text-anchor="end" '
            f'fill="#64748b" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" '
            f'font-size="10.5">{val}</text>'
        )

    # Month labels along X axis
    label_parts: List[str] = []
    last_month = None
    for i, (wdate, _) in enumerate(weekly):
        ym = (wdate.year, wdate.month)
        if ym != last_month and (i == 0 or i >= 3):
            x = points[i][0]
            if x < chart_x + chart_w - 22:
                label_parts.append(
                    f'<text x="{x:.1f}" y="{base_y + 20}" text-anchor="middle" '
                    f'fill="#94a3b8" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" '
                    f'font-size="10.5">{wdate.strftime("%b")}</text>'
                )
            last_month = ym

    # Subtle glowing dots on non-zero peak weeks
    dot_parts: List[str] = []
    for (x, y), (wdate, count) in zip(points, weekly):
        if count > 0 and count >= max_val * 0.45:
            dot_parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="#060d1f" stroke="#00e5ff" stroke-width="2">'
                f'<title>{wdate.isoformat()}: {count} contributions</title></circle>'
            )
    # Latest point live pulse
    lx, ly = points[-1]
    latest_count = weekly[-1][1]
    dot_parts.append(
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="5" fill="#10b981" fill-opacity="0.35">'
        f'<animate attributeName="r" values="4;11;4" dur="2.4s" repeatCount="indefinite" />'
        f'<animate attributeName="fill-opacity" values="0.65;0.05;0.65" dur="2.4s" repeatCount="indefinite" />'
        f'</circle>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.8" fill="#10b981" stroke="#f8fafc" stroke-width="1.4">'
        f'<title>Latest week ({weekly[-1][0].isoformat()}): {latest_count} contributions</title></circle>'
    )

    kpis = [
        ("TOTAL (1Y)", str(stats["total"]), "#00e5ff"),
        ("ACTIVE DAYS", str(stats["active_days"]), "#38bdf8"),
        ("PEAK DAY", f'{stats["peak_count"]} · {stats["peak_date"]}', "#8b5cf6"),
        ("MAX STREAK", f'{stats["longest_streak"]}d', "#a855f7"),
    ]
    kpi_parts: List[str] = []
    kpi_x_start = 48
    kpi_w = 210
    kpi_gap = 12
    for i, (label, value, color) in enumerate(kpis):
        x = kpi_x_start + i * (kpi_w + kpi_gap)
        kpi_parts.append(
            f'<g transform="translate({x}, 58)">'
            f'<rect width="{kpi_w}" height="46" rx="8" fill="#0b152b" stroke="{color}" stroke-opacity="0.28" stroke-width="1" />'
            f'<rect width="3" height="26" x="0" y="10" rx="1.5" fill="{color}" />'
            f'<text x="14" y="18" fill="#64748b" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" '
            f'font-size="9.5" letter-spacing="1.2">{html.escape(label)}</text>'
            f'<text x="14" y="36" fill="#f8fafc" font-family="ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif" '
            f'font-size="15.5" font-weight="700">{html.escape(value)}</text>'
            f'</g>'
        )

    synced = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d UTC")
    safe_user = html.escape(username)

    return f'''<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{safe_user} Contribution Activity Graph">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="960" y2="320" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#040914" />
      <stop offset="50%" stop-color="#060f24" />
      <stop offset="100%" stop-color="#090c21" />
    </linearGradient>
    <linearGradient id="borderGlow" x1="0" y1="0" x2="960" y2="0" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#00e5ff" stop-opacity="0.55" />
      <stop offset="50%" stop-color="#3b82f6" stop-opacity="0.35" />
      <stop offset="100%" stop-color="#8b5cf6" stop-opacity="0.55" />
    </linearGradient>
    <linearGradient id="lineGrad" x1="{chart_x}" y1="0" x2="{chart_x + chart_w}" y2="0" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#3b82f6" />
      <stop offset="50%" stop-color="#8b5cf6" />
      <stop offset="100%" stop-color="#00e5ff" />
    </linearGradient>
    <linearGradient id="areaGrad" x1="0" y1="{chart_y}" x2="0" y2="{base_y}" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#00e5ff" stop-opacity="0.30" />
      <stop offset="55%" stop-color="#3b82f6" stop-opacity="0.12" />
      <stop offset="100%" stop-color="#8b5cf6" stop-opacity="0.0" />
    </linearGradient>
    <filter id="glow" x="-10%" y="-30%" width="120%" height="160%">
      <feGaussianBlur stdDeviation="3.2" result="blur" />
      <feMerge>
        <feMergeNode in="blur" />
        <feMergeNode in="SourceGraphic" />
      </feMerge>
    </filter>
    <linearGradient id="shimmer" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0%" stop-color="#00e5ff" stop-opacity="0" />
      <stop offset="50%" stop-color="#00e5ff" stop-opacity="0.9" />
      <stop offset="100%" stop-color="#8b5cf6" stop-opacity="0" />
    </linearGradient>
    <clipPath id="cardClip">
      <rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="16" />
    </clipPath>
  </defs>

  <g clip-path="url(#cardClip)">
    <rect width="{width}" height="{height}" rx="16" fill="url(#bg)" />
    <circle cx="840" cy="40" r="180" fill="#8b5cf6" fill-opacity="0.06" />
    <circle cx="140" cy="290" r="180" fill="#00e5ff" fill-opacity="0.05" />

    <!-- Animated top laser rail -->
    <rect x="0" y="0" width="220" height="2" fill="url(#shimmer)">
      <animate attributeName="x" values="-220;960" dur="5.5s" repeatCount="indefinite" />
    </rect>

    <!-- Header -->
    <circle cx="32" cy="30" r="4" fill="#00e5ff">
      <animate attributeName="opacity" values="1;0.35;1" dur="2.2s" repeatCount="indefinite" />
    </circle>
    <text x="46" y="34" fill="#f8fafc" font-family="ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif" font-size="14" font-weight="700" letter-spacing="0.8">WEEKLY CONTRIBUTION TELEMETRY</text>
    <text x="320" y="34" fill="#64748b" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" font-size="11">@{safe_user} · 52-week rolling window</text>
    <text x="928" y="34" text-anchor="end" fill="#10b981" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" font-size="10.5">● LIVE FEED</text>

    <!-- KPI strip -->
    {"".join(kpi_parts)}

    <!-- Grid -->
    {"".join(grid_parts)}

    <!-- Area + Glowing Line -->
    <path d="{area_d}" fill="url(#areaGrad)" />
    <path d="{line_d}" stroke="url(#lineGrad)" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" filter="url(#glow)" fill="none">
      <animate attributeName="stroke-opacity" values="0.88;1;0.88" dur="3.6s" repeatCount="indefinite" />
    </path>

    <!-- Dots -->
    {"".join(dot_parts)}

    <!-- X Axis Month Labels -->
    {"".join(label_parts)}

    <!-- Footer meta -->
    <text x="60" y="302" fill="#475569" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" font-size="10">SOURCE: GITHUB CONTRIBUTIONS CALENDAR · AUTO-UPDATED VIA GITHUB ACTIONS</text>
    <text x="920" y="302" text-anchor="end" fill="#64748b" font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace" font-size="10">SYNCED {synced}</text>
  </g>

  <rect x="0.75" y="0.75" width="{width - 1.5}" height="{height - 1.5}" rx="16" stroke="url(#borderGlow)" stroke-width="1.5" fill="none" />
</svg>
'''


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate animated GitHub contribution activity SVG.")
    parser.add_argument("--username", default="MdRaihanChowdhury", help="GitHub username")
    parser.add_argument("--output", default="assets/activity-graph.svg", help="Output SVG path")
    parser.add_argument("--input-html", default="", help="Optional local contributions HTML file")
    args = parser.parse_args()

    out_path = Path(args.output)
    token = os.environ.get("GITHUB_TOKEN", "").strip()

    days: List[Tuple[dt.date, int]]
    total: int

    try:
        if args.input_html:
            raw = Path(args.input_html).read_text(encoding="utf-8", errors="replace")
            days, total = parse_contributions_html(raw)
        elif token:
            try:
                days, total = fetch_via_graphql(args.username, token)
            except Exception as exc:
                print(f"[warn] GraphQL fetch failed ({exc}); falling back to public HTML.", file=sys.stderr)
                days, total = fetch_via_public_html(args.username)
        else:
            days, total = fetch_via_public_html(args.username)
    except (urllib.error.URLError, RuntimeError, OSError) as exc:
        print(f"[error] Failed to fetch contributions: {exc}", file=sys.stderr)
        if out_path.exists():
            print("[info] Keeping existing SVG untouched.", file=sys.stderr)
            return 0
        return 1

    stats = compute_stats(days, total)
    svg = render_svg(args.username, stats)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(svg, encoding="utf-8")
    print(
        f"[ok] Wrote {out_path} ({len(days)} days, total={stats['total']}, "
        f"active={stats['active_days']}, peak={stats['peak_count']}, max_streak={stats['longest_streak']}d)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
