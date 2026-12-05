#!/usr/bin/env python3
"""forgejo-github-sync — reflect Forgejo activity as a GitHub contribution graph.

Pulls the per-day contribution heatmap from one or more self-hosted Forgejo
(or Gitea) instances and reproduces their combined *shape* as backdated empty
commits in a dedicated GitHub repo. No source code, commit messages, repo names,
or diffs ever leave Forgejo — only a list of dates and integers. The GitHub repo
is a heartbeat monitor, not a mirror.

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
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, time, timezone, tzinfo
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
    # Optional multi-instance list. When set, overrides the single-instance
    # forgejo_* / keychain_service fields above. Each entry supports:
    #   name (optional), forgejo_base, forgejo_user,
    #   token_env (optional), forgejo_token_file (optional), keychain_service (optional).
    "instances": None,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def get_instances(cfg: dict) -> list[dict]:
    """Normalize config into a list of Forgejo instance dicts.

    Supports both the multi-instance `instances` array and legacy top-level
    single-instance keys.
    """
    raw = cfg.get("instances")
    if raw is None:
        base = (cfg.get("forgejo_base") or "").rstrip("/")
        return [
            {
                "name": base or "default",
                "forgejo_base": base,
                "forgejo_user": cfg.get("forgejo_user") or "",
                "token_env": "FORGEJO_TOKEN",
                "forgejo_token_file": cfg.get("forgejo_token_file"),
                "keychain_service": cfg.get("keychain_service"),
            }
        ]

    if not isinstance(raw, list) or not raw:
        sys.exit(
            f"Invalid config in {CONFIG_PATH}: 'instances' must be a non-empty list."
        )

    single = len(raw) == 1
    instances = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            sys.exit(
                f"Invalid config in {CONFIG_PATH}: instances[{idx}] must be an object."
            )
        base = (entry.get("forgejo_base") or "").rstrip("/")
        host = urllib.parse.urlparse(base).hostname if base else None
        instances.append(
            {
                "name": entry.get("name") or host or base or f"instance-{idx + 1}",
                "forgejo_base": base,
                "forgejo_user": entry.get("forgejo_user") or "",
                # Avoid silently reusing a single global $FORGEJO_TOKEN across
                # multiple instances unless explicitly specified via token_env.
                "token_env": entry.get("token_env")
                or ("FORGEJO_TOKEN" if single else None),
                "forgejo_token_file": entry.get("forgejo_token_file"),
                "keychain_service": entry.get("keychain_service") or host,
            }
        )
    return instances


def require_configured(cfg: dict) -> list[dict]:
    """Bail with guidance if the user is still on placeholder defaults."""
    instances = get_instances(cfg)
    for idx, inst in enumerate(instances):
        base = inst["forgejo_base"]
        user = inst["forgejo_user"]
        if not base or "example.com" in base or not user or user.startswith("your-"):
            label = (
                f"instance '{inst['name']}' (index {idx})"
                if cfg.get("instances") is not None
                else "config"
            )
            sys.exit(
                f"Not configured yet ({label}). Create/update {CONFIG_PATH} "
                "(see config.example.json) with your forgejo_base, forgejo_user, "
                "github_repo, and author_email, or point $FORGEJO_GITHUB_SYNC_CONFIG at it."
            )
    return instances


def get_token(inst: dict) -> str:
    """Forgejo PAT. Precedence: token_env > forgejo_token_file > macOS Keychain."""
    token_env = inst.get("token_env")
    if token_env:
        token = os.environ.get(token_env)
        if token:
            return token.strip()
    token_file = inst.get("forgejo_token_file")
    if token_file:
        p = Path(token_file).expanduser()
        if p.exists():
            content = p.read_text().strip()
            if content:
                return content
    keychain_service = inst.get("keychain_service")
    if keychain_service:
        try:
            out = subprocess.run(
                ["security", "find-internet-password", "-s", keychain_service, "-w"],
                capture_output=True,
                text=True,
                check=True,
            )
            return out.stdout.strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

    hints = []
    if token_env:
        hints.append(f"set ${token_env}")
    if token_file:
        hints.append(f"populate {token_file}")
    else:
        hints.append("set forgejo_token_file / token_env")
    if keychain_service:
        hints.append(f"store it in macOS Keychain under service '{keychain_service}'")
    raise RuntimeError(
        f"No Forgejo token for '{inst['name']}'. " + ", or ".join(hints) + "."
    )


def fetch_heatmap(inst: dict, token: str) -> list[dict]:
    url = f"{inst['forgejo_base'].rstrip('/')}/api/v1/users/{inst['forgejo_user']}/heatmap"
    req = urllib.request.Request(url, headers={"Authorization": f"token {token}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def resolve_tz(name: str) -> tzinfo:
    if name.upper() == "UTC":
        return timezone.utc
    return ZoneInfo(name)


def aggregate_by_day(heatmap: list[dict], tz: tzinfo) -> dict:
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


def merge_day_counts(day_maps: list[dict]) -> dict:
    """Sum multiple per-day count dicts into one sorted {date: count} dict."""
    merged: dict = defaultdict(int)
    for days in day_maps:
        for day, count in days.items():
            merged[day] += count
    return dict(sorted(merged.items()))


def fetch_all_instances(
    instances: list[dict],
    tz: tzinfo,
    allow_partial: bool = False,
) -> tuple[list[tuple[dict, dict]], list[tuple[dict, str]]]:
    """Fetch and aggregate heatmaps across all configured instances.

    By default, fails fast if any instance cannot be fetched so a force-push
    never silently erases contributions from a temporarily unreachable server.
    """
    results: list[tuple[dict, dict]] = []
    failures: list[tuple[dict, str]] = []
    for inst in instances:
        try:
            token = get_token(inst)
            heatmap = fetch_heatmap(inst, token)
            inst_days = aggregate_by_day(heatmap, tz)
            results.append((inst, inst_days))
        except (
            RuntimeError,
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            OSError,
            KeyError,
            ValueError,
        ) as exc:
            if not allow_partial:
                sys.exit(
                    f"Failed to fetch instance '{inst['name']}' ({inst['forgejo_base']}): {exc}\n"
                    "Aborting to avoid overwriting GitHub with partial data "
                    "(pass --allow-partial to continue without failed instances)."
                )
            failures.append((inst, str(exc)))
            print(
                f"WARNING: skipping instance '{inst['name']}' ({inst['forgejo_base']}): {exc}",
                file=sys.stderr,
            )

    if not results:
        sys.exit("All Forgejo instances failed; aborting.")
    return results, failures


def run_git(repo: Path, *args: str, env: dict | None = None) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def build_repo(cfg: dict, days: dict, tz: tzinfo) -> Path:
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
            run_git(
                repo, "commit", "--allow-empty", "-q", "-m", day.isoformat(), env=env
            )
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
        check=True,
        text=True,
        env=env,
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
        idx = (
            0
            if mx == 0
            else min(len(blocks) - 1, 1 + (n - 1) * (len(blocks) - 2) // mx)
        )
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
    ap.add_argument(
        "--push",
        action="store_true",
        help="Actually rebuild and force-push to GitHub. Default is a dry run.",
    )
    ap.add_argument(
        "--full",
        action="store_true",
        help="Dry run: print every active day, not just the summary.",
    )
    ap.add_argument(
        "--allow-partial",
        action="store_true",
        help="Continue if some Forgejo instances fail to fetch "
        "(warning: omitted instances will be dropped on --push).",
    )
    args = ap.parse_args()

    cfg = load_config()
    instances = require_configured(cfg)
    tz = resolve_tz(cfg["timezone"])

    results, failures = fetch_all_instances(
        instances, tz, allow_partial=args.allow_partial
    )
    days = merge_day_counts([inst_days for _, inst_days in results])
    total = sum(days.values())

    if len(instances) > 1:
        print(f"Instances ({len(results)}/{len(instances)} succeeded):")
        for inst, inst_days in results:
            inst_total = sum(inst_days.values())
            print(
                f"  - {inst['name']} ({inst['forgejo_base']}): "
                f"{inst_total} commits across {len(inst_days)} days"
            )
        for inst, err in failures:
            print(f"  - {inst['name']} ({inst['forgejo_base']}): FAILED ({err})")
        print()

    if not args.push:
        print(
            f"DRY RUN — would paint {total} commits across {len(days)} days "
            f"to {cfg['github_repo']}.\n"
        )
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
