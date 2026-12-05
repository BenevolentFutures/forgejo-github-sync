# forgejo-github-sync

Moved your work to a self-hosted **[Forgejo](https://forgejo.org/)** (or Gitea)
instance and watched your **GitHub contribution graph** go gray? This keeps the
graph alive — **without putting a single line of your code on GitHub.**

It reads Forgejo's per-day contribution heatmap and reproduces its *shape* as
backdated empty commits in a dedicated GitHub repo. Only **dates and integers**
cross the wire — no source, no commit messages, no repo names, no diffs. Think
**heartbeat monitor, not mirror**: GitHub learns that work happened, how much,
and on which day — never *what*.

```
Your Forgejo (canonical, private)                GitHub profile
┌────────────────────────────┐                  ┌────────────────────────┐
│ real repos · real commits  │   dates+ints     │ 🟩🟩⬜🟩🟩🟩⬜🟩🟩  │
│ real code  ───────────────────────────────▶   │ contribution graph     │
│ (never leaves your server) │   only           │ (empty backdated commits)│
└────────────────────────────┘                  └────────────────────────┘
```

## Why empty commits?

GitHub places a square on the day of a commit's **author date**, and counts
commits authored with an email verified on your account — even empty ones, even
in a private repo. So we generate, per active day, one empty commit per Forgejo
contribution, backdated to that day. The graph's relative shading stays honest
because the real per-day counts are preserved.

## How it works

1. Pull `GET {forgejo}/api/v1/users/{user}/heatmap`.
2. Aggregate buckets into one count per **calendar day** (in your timezone).
3. Rebuild a throwaway local repo: `N` backdated empty commits per day.
4. **Force-push** to a dedicated GitHub repo.

Every run is a full rebuild, so it's **idempotent and self-healing** — backfills,
new repos, deleted days all reconcile next run. No state file to corrupt.

## Requirements

- Python 3.9+ (standard library only — no pip installs)
- `git`
- A Forgejo/Gitea **API token** (read-only is enough)
- A GitHub repo to paint into, and a way to push to it (`gh`, or an SSH deploy key)

## Setup

```bash
git clone https://github.com/<you>/forgejo-github-sync.git
cd forgejo-github-sync

# 1. Create the target GitHub repo (private is fine; see "Private repos" below)
gh repo create <you>/forgejo-activity --private

# 2. Configure
mkdir -p ~/.config/forgejo-github-sync
cp config.example.json ~/.config/forgejo-github-sync/config.json
$EDITOR ~/.config/forgejo-github-sync/config.json   # set forgejo_base, forgejo_user, github_repo, author_email, timezone

# 3. Provide the Forgejo token (pick one):
export FORGEJO_TOKEN=xxxx                                  # env var, or
#   set "forgejo_token_file": "~/.config/forgejo-github-sync/.token"  in config, or
#   (macOS) store under "keychain_service" as an internet password

# 4. Dry run, then paint
python3 heartbeat.py --full     # preview the exact commit calendar
python3 heartbeat.py --push     # rebuild + force-push for real
```

Config file location: `$FORGEJO_GITHUB_SYNC_CONFIG`, else
`~/.config/forgejo-github-sync/config.json`. See `config.example.json` for every key.

## Multiple Forgejo instances

To aggregate heatmaps from multiple Forgejo/Gitea servers into a single GitHub
repo, add an `instances` array to your `config.json` (when `instances` is
present, the top-level `forgejo_base`, `forgejo_user`, `forgejo_token_file`, and
`keychain_service` keys are ignored):

```json
{
  "instances": [
    {
      "name": "home",
      "forgejo_base": "https://git.home.example",
      "forgejo_user": "alice",
      "token_env": "FORGEJO_TOKEN_HOME",
      "forgejo_token_file": "~/.config/forgejo-github-sync/home.token",
      "keychain_service": "git.home.example"
    },
    {
      "name": "work",
      "forgejo_base": "https://git.work.example",
      "forgejo_user": "alice-work",
      "token_env": "FORGEJO_TOKEN_WORK",
      "forgejo_token_file": "~/.config/forgejo-github-sync/work.token",
      "keychain_service": "git.work.example"
    }
  ],
  "github_repo": "your-github-username/forgejo-activity",
  "author_name": "Your Name",
  "author_email": "1234567+your-github-username@users.noreply.github.com",
  "timezone": "UTC",
  "branch": "main",
  "commit_hour": 12
}
```

- **Per-instance token precedence:** `token_env` env var > `forgejo_token_file` > macOS Keychain (`keychain_service`, defaulting to the instance hostname). When multiple instances are configured, `$FORGEJO_TOKEN` is **not** shared automatically — specify `token_env`, `forgejo_token_file`, or `keychain_service` per instance.
- **Fail-fast by default:** because `--push` rebuilds and force-pushes the repo, if any instance fails to fetch, the run aborts instead of overwriting GitHub with partial data. Pass `--allow-partial` if you explicitly want to continue without failed instances.

## Make the squares actually show

1. **Use an `author_email` GitHub will count.** A commit only lands on the graph if
   its author email is tied to your account. Two options:
   - **Recommended — your GitHub noreply address.** It *always* counts, no
     verification step, and keeps your real email off the commits. Find it at
     *Settings → Emails → "Keep my email addresses private"*; it looks like
     `1234567+yourname@users.noreply.github.com` (the numeric id is
     `gh api user -q .id`). This is the bulletproof choice.
   - Or a **verified** email from *Settings → Emails*. ⚠️ If the address isn't
     verified on the account, commits silently **don't count** — the single most
     common reason this tool "does nothing." (Check with the GraphQL
     `contributionsCollection` query, or just prefer noreply.)
2. If the target repo is **private**, enable *Settings → Profile →* **"Include
   private contributions on my profile."** Others see the green (anonymized), not
   the repo. (Public target repo: no toggle needed. Note: your *own* profile view
   shows private contributions regardless of this toggle — handy for verifying.)

## Running it on a schedule

Because each run is a self-healing rebuild, **once a day is plenty**; twice gives
same-day freshness. Reruns are safe — they just force-push the same picture.

**Linux (systemd timer):**

```ini
# ~/.config/systemd/user/forgejo-github-sync.service
[Service]
Type=oneshot
Environment=FORGEJO_TOKEN=xxxx
ExecStart=/usr/bin/python3 %h/forgejo-github-sync/heartbeat.py --push
```
```ini
# ~/.config/systemd/user/forgejo-github-sync.timer
[Timer]
OnCalendar=*-*-* 12,18:00:00
[Install]
WantedBy=timers.target
```
```bash
systemctl --user enable --now forgejo-github-sync.timer
```

**macOS (launchd):** a `StartCalendarInterval` LaunchAgent calling
`python3 heartbeat.py --push`. On a headless Mac without `gh`, push via a scoped
deploy key: set `github_remote` to the SSH URL and
`git_ssh_command` to `ssh -i /path/to/deploy_key -o IdentitiesOnly=yes`, and add
that key (write access) to the target repo's *Settings → Deploy keys*.

**cron** works too, but a launchd/systemd timer is preferred — it catches up on
runs missed while the machine was asleep.

## Pushing without `gh` (deploy key)

```bash
ssh-keygen -t ed25519 -f ~/.config/forgejo-github-sync/deploy_key -N "" -C forgejo-github-sync
gh repo deploy-key add ~/.config/forgejo-github-sync/deploy_key.pub \
    -R <you>/forgejo-activity --title forgejo-github-sync --allow-write
# then in config.json:
#   "github_remote": "git@github.com:<you>/forgejo-activity.git",
#   "git_ssh_command": "ssh -i ~/.config/forgejo-github-sync/deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
```

## Teardown

Delete the target GitHub repo to erase every square. Disable the timer to stop syncing.

## Notes & caveats

- The graph reflects **all** activity Forgejo counts in its heatmap (commits, PRs,
  issues, etc.), aggregated per day — a truer picture of effort than default-branch
  commits alone.
- This paints *your own* activity. It is not affiliated with Forgejo, Gitea, or GitHub.
- The target repo's commits are intentionally empty. Some people prefer a public
  target repo with a clear README (like this one) so the intent is transparent.

## License

[MIT](LICENSE)
