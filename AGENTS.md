# Working on skill-crib

- The active contracts in [docs/contracts.md](docs/contracts.md) and the
  JSON Schemas under `contracts/` are the source of truth for behavior,
  wire formats, exit codes, and the `skill_crib.embed` facade.
- Keep runtime dependencies minimal: Python 3.12+ standard library plus
  `pyyaml>=6.0.3,<7`. Keep `skill_crib.embed` free of import-time side
  effects and keep state-root/home-directory resolution inside
  `src/skill_crib/state.py`.
- Before each subagent dispatch, agree on the model and reasoning effort
  with the owner. This includes fixes, continuations, reviews, and
  re-reviews. Use a fresh reviewer for independent review.
- The controller stages and commits explicit paths. Subagents use Git
  read-only. Pushes, merges to `main`, and package releases require
  authorization and review, and CI must be checked by exact SHA. Do not
  use `git reset`, force pushes, or unreviewed package publication.
- Standing dependency cooldown: any change to external dependencies in
  `uv.lock` (`uv lock --upgrade`, `--upgrade-package`, `uv add`, or a new
  dependency) must pass `--exclude-newer` set to the UTC date seven days
  earlier, and review must verify every updated file's upload time is
  before that cutoff.
- Never commit private paths, usernames, hostnames, credentials, tokens,
  or local `.dev/` notes. `AGENTS.md` and `.dev/` are excluded from
  published source and wheel distributions.

Run from the repository root with Python 3.12 or newer and `uv`:

```sh
uv sync --locked
uv run --locked pytest -q -ra
uv build --wheel
```

On Windows, run the same commands in PowerShell. To use the repository's
ignored cache and temp directories for the session, set them before running
`uv`:

```powershell
New-Item -ItemType Directory -Force .uv-cache, .uv-tmp | Out-Null
$env:UV_CACHE_DIR = (Resolve-Path .uv-cache).Path
$env:TEMP = (Resolve-Path .uv-tmp).Path
$env:TMP = $env:TEMP
uv sync --locked
uv run --locked pytest -q -ra
```
