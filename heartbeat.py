#!/usr/bin/env python3
"""forgejo-github-sync — reflect Forgejo activity as a GitHub contribution graph.

Pulls the per-day contribution heatmap from a self-hosted Forgejo (or Gitea)
instance and reproduces its *shape* as backdated empty commits in a dedicated
GitHub repo. No source code, commit messages, repo names, or diffs ever leave
Forgejo — only a list of dates and integers. The GitHub repo is a heartbeat
monitor, not a mirror.

Design notes:
- Idempotent by rebuild: every run regenerates the whole local repo from the
  current heatmap and force-pushes. Self-healing — backfills, new repos, or
  deleted days all reconcile on the next run. No state file to corrupt.
- Counts by commit *author date*, which is how GitHub places squares.
- Aggregates Forgejo's (sometimes day-duplicated) buckets into one count per
  calendar day in a configurable timezone, matching GitHub's graph semantics.

Configure via a JSON file (see config.example.json). Location, in order:
  $FORGEJO_GITHUB_SYNC_CONFIG, else ~/.config/forgejo-github-sync/config.json.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

CONFIG_PATH = Path(
    os.environ.get(
        "FORGEJO_GITHUB_SYNC_CONFIG",
        Path.home() / ".config" / "forgejo-github-sync" / "config.json",
    )
)

# Placeholder defaults — override these in your config file.
DEFAULT_CONFIG = {
    "forgejo_base": "https://forgejo.example.com",
    "forgejo_user": "your-forgejo-username",
    "keychain_service": "forgejo.example.com",  # macOS Keychain item name
    "github_repo": "your-github-username/forgejo-activity",
    "author_name": "Your Name",
    # MUST be tied to your GitHub account or commits won't count. Best choice:
    # your noreply address ('<id>+<login>@users.noreply.github.com') — always counts.
    "author_email": "you@example.com",
    "timezone": "UTC",  # match your GitHub graph timezone
    "branch": "main",
    "repo_dir": str(Path.home() / ".cache" / "forgejo-github-sync" / "repo"),
    "commit_hour": 12,  # noon, local tz — keeps a day's commits squarely inside it
    # Auth/transport. Token precedence: $FORGEJO_TOKEN > token_file > Keychain.
    "forgejo_token_file": None,
    # Push remote. If None, derived as https://github.com/<github_repo>.git
    # (works with gh's credential helper). On hosts without gh, set an ssh
    # remote and git_ssh_command to use a scoped deploy key.
    "github_remote": None,
    "git_ssh_command": None,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def require_configured(cfg: dict) -> None:
    """Bail with guidance if the user is still on placeholder defaults."""
    if "example.com" in cfg["forgejo_base"] or cfg["forgejo_user"].startswith("your-"):
        sys.exit(
            f"Not configured yet. Create {CONFIG_PATH} (see config.example.json) "
            "with your forgejo_base, forgejo_user, github_repo, and author_email, "
            "or point $FORGEJO_GITHUB_SYNC_CONFIG at it."
        )


def get_token(cfg: dict) -> str:
    """Forgejo PAT. Precedence: $FORGEJO_TOKEN > token_file > macOS Keychain."""
    token = os.environ.get("FORGEJO_TOKEN")
    if token:
        return token.strip()
    token_file = cfg.get("forgejo_token_file")
    if token_file:
        p = Path(token_file).expanduser()
        if p.exists():
            return p.read_text().strip()
    try:
        out = subprocess.run(
            ["security", "find-internet-password", "-s", cfg["keychain_service"], "-w"],
            capture_output=True, text=True, check=True,
        )
        return out.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        sys.exit(
            "No Forgejo token. Set $FORGEJO_TOKEN, or store it in the macOS "
            f"Keychain under service '{cfg['keychain_service']}'."
        )


def fetch_heatmap(cfg: dict, token: str) -> list[dict]:
    url = f"{cfg['forgejo_base']}/api/v1/users/{cfg['forgejo_user']}/heatmap"
    req = urllib.request.Request(url, headers={"Authorization": f"token {token}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def aggregate_by_day(heatmap: list[dict], tz: ZoneInfo) -> dict:
    """Sum Forgejo's buckets into {date: count}, bucketed by calendar day in tz."""
    days: dict = defaultdict(int)
    for entry in heatmap:
        n = int(entry.get("contributions", 0))
        if n <= 0:
            continue
        ts = int(entry["timestamp"])
        day = datetime.fromtimestamp(ts, tz).date()
        days[day] += n
    return dict(sorted(days.items()))


def run_git(repo: Path, *args: str, env: dict | None = None) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True, env=env)


def build_repo(cfg: dict, days: dict, tz: ZoneInfo) -> Path:
    """Rebuild the throwaway repo: N empty commits per day, backdated."""
    repo = Path(cfg["repo_dir"])
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)

    run_git(repo, "init", "-q", "-b", cfg["branch"])
    run_git(repo, "config", "user.name", cfg["author_name"])
    run_git(repo, "config", "user.email", cfg["author_email"])
    # ~22k commits cross gc.auto (6700 loose objects); a background auto-gc then races
    # the next commit and git exits 128. The repo is throwaway, so never gc it.
    run_git(repo, "config", "gc.auto", "0")
    run_git(repo, "config", "maintenance.auto", "false")

    base_env = dict(os.environ)
    total = 0
    for day, count in days.items():
        stamp = datetime.combine(day, time(hour=cfg["commit_hour"]), tzinfo=tz)
        iso = stamp.isoformat()
        for _ in range(count):
            env = dict(base_env, GIT_AUTHOR_DATE=iso, GIT_COMMITTER_DATE=iso)
            # Message carries nothing but the date — no leakage of intent.
            run_git(repo, "commit", "--allow-empty", "-q", "-m", day.isoformat(), env=env)
            total += 1
    return repo


def push(cfg: dict, repo: Path) -> None:
    remote = cfg.get("github_remote") or f"https://github.com/{cfg['github_repo']}.git"
    run_git(repo, "remote", "add", "origin", remote)
    env = dict(os.environ)
    if cfg.get("git_ssh_command"):
        # Scoped deploy key for hosts without gh's https credential helper.
        env["GIT_SSH_COMMAND"] = cfg["git_ssh_command"]
    subprocess.run(
        ["git", "-C", str(repo), "push", "--force", "origin", cfg["branch"]],
        check=True, text=True, env=env,
    )


def render_calendar(days: dict) -> str:
    if not days:
        return "  (no contributions found)"
    lines = []
    total = sum(days.values())
    mx = max(days.values())
    first, last = min(days), max(days)
    blocks = " ▁▂▃▄▅▆▇█"

    def bar(n: int) -> str:
        idx = 0 if mx == 0 else min(len(blocks) - 1, 1 + (n - 1) * (len(blocks) - 2) // mx)
        return blocks[idx]

    for day, count in days.items():
        lines.append(f"  {day.isoformat()}  {bar(count)} {count}")
    header = (
        f"  {len(days)} active days · {total} commits · "
        f"{first.isoformat()} → {last.isoformat()} · busiest day {mx}\n"
    )
    return header + "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Forgejo → GitHub contribution heartbeat")
    ap.add_argument("--push", action="store_true",
                    help="Actually rebuild and force-push to GitHub. Default is a dry run.")
    ap.add_argument("--full", action="store_true",
                    help="Dry run: print every active day, not just the summary.")
    args = ap.parse_args()

    cfg = load_config()
    require_configured(cfg)
    tz = ZoneInfo(cfg["timezone"])
    token = get_token(cfg)

    heatmap = fetch_heatmap(cfg, token)
    days = aggregate_by_day(heatmap, tz)
    total = sum(days.values())

    if not args.push:
        print(f"DRY RUN — would paint {total} commits across {len(days)} days "
              f"to {cfg['github_repo']}.\n")
        if args.full:
            print(render_calendar(days))
        else:
            print(render_calendar(days).splitlines()[0])
            print("  (use --full to list every day; --push to apply)")
        return

    print(f"Painting {total} commits across {len(days)} days → {cfg['github_repo']} …")
    repo = build_repo(cfg, days, tz)
    push(cfg, repo)
    print(f"Done. Pushed {total} commits to {cfg['github_repo']} (force).")


if __name__ == "__main__":
    main()
