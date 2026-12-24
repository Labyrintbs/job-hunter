# Job Hunter — Paris ML-Engineer edition

Personal tool to fetch ML-engineer job postings (Paris / Île-de-France, CDI, no
internships), score them against your profile, auto-tailor a LaTeX CV and draft a
cover letter per job, and track every application from a local web dashboard.
**Draft-and-review by design: it never auto-submits applications.**

## Pipeline
The whole flow, in order. `jobhunter run` executes it end to end (the cron
target); individual stages are also their own CLI commands / dashboard buttons.

```
 sources/           fetch every enabled source — WTTJ, company ATS boards,
   │                LinkedIn, France Travail, HelloWork. Each source is
   │                isolated: a bad token / rate-limit / network error only
   │                drops that source's jobs, never the whole run.
   ▼
 match.screen       rule-based score (0–100) + triage:
   │                  not stored   — not ML-relevant by title, excluded term,
   │                                 or blocklisted company
   │                  Filtered     — stored but auto-hidden: senior title,
   │                                 requires > seniority.max_years, citizenship
   │                                 requirement, below min_score, or matched an
   │                                 active filter rule. Never deleted.
   │                  main list    — everything else
   ▼
 db.upsert_job      SQLite (data/jobhunter.db). 3-tier cross-source dedup:
   │                (source, external_id) → exact URL → normalized
   │                (company, title, city). One posting seen on WTTJ + an ATS
   │                board + LinkedIn lands on one row. Records a fetch_runs
   │                snapshot + stamps last_seen (market trends / staleness).
   ▼
 enrich             fetch the full JD text (LinkedIn guest detail endpoint,
   │                others via the job page), re-score with the real content,
   │                feed it to the judge, save it to data/jd/<source>__<id>.txt.
   │                Can move a job into or out of the Filtered bucket (e.g. a
   │                "5+ years" line only visible in the body).
   ▼
 llm/judge          Claude fit-judge: 0–100 score + verdict
   │                (strong | good | stretch | weak) + seniority read, calibrated
   │                for a junior. Injects the learned preference profile. A
   │                weak verdict auto-hides the job into the Filtered bucket.
   │                Skipped (not guessed) when there's no real JD text yet.
   ▼
 verdict != weak ──► tailor/engine        reorder the LaTeX CV by relevance,
   │                                       rewrite the tagline, compile to PDF
   │                                       (latexmk); auto path enforces exactly
   │                                       2 pages and retries once.
   │                  apply/cover_letter   draft a cover letter (Claude), grounded
   │                                       in the real CV, matches the posting's
   │                                       language.
   │                  → data/cv/<job_id>-<company>/   Nothing is ever submitted
   │                                                  for you.
   ▼
 notify/dispatch    digest of new jobs at/above notifications.min_score →
   │                File (always), Telegram, Email. Stale jobs are dropped.
   ▼
 web/               dashboard: table + kanban + rules + companies pages,
 history_app/       plus a standalone Streamlit funnel / Sankey / timeline
                    (`jobhunter history`).
```

**The feedback you give closes the loop.** 👍 interested / 👎 dismiss (with
reason chips) is explicit-only ground truth: `jobhunter profile update` distills
it into a Prefer/Avoid block that feeds back into the judge, and you can hand-add
your own keyword/company filter rules any time with `jobhunter rules add`. See
*The feedback loop* near the bottom.

## Features
- **Fetch** from Welcome to the Jungle (public Algolia backend), company ATS
  boards (Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable,
  Teamtailor, Personio, SuccessFactors — most company career pages are one of
  these underneath), LinkedIn (public guest
  search, read-only, no login, multiple query/location searches per run),
  France Travail (official government API — needs a free key, see
  *Configuration* below), and HelloWork (page-1-only, no login), filtered to
  France. Every source searches a broadened query set — plain "machine
  learning engineer" plus "deep learning engineer", "nlp engineer", "computer
  vision engineer", and "ai engineer" — rather than one narrow phrase.
- **Role category**: each job is classified NLP / CV / AI / ML-DL (title
  first, full description as fallback once enriched — see `role_categories`
  in `config/search.yaml`) and shown as a dashboard column.
- **Score + filter** with a rule-based, junior-tuned matcher: title-based ML
  relevance gate, internships/alternance excluded, Paris/IDF ranked above
  other-France.
- **Seniority screen + Filtered bucket**: obvious senior/lead/staff/confirmé
  titles and postings requiring more than `seniority.max_years` are auto-hidden
  into a Filtered bucket (never deleted — reviewable and restorable). A
  junior/new-grad title always overrides the gate; below-`min_score` jobs land
  there too. `jobhunter list --filtered` or the 🕳 filtered pill in the dashboard.
- **Enrichment**: LinkedIn guest cards and SmartRecruiters carry no description, and
  WTTJ's profile field is sometimes empty; `jobhunter run` fetches the full text for
  every new job automatically (LinkedIn via its guest detail endpoint, others via the
  job page), re-scores it with that real content, feeds the full text (up to 8000
  chars) to the LLM judge, and writes it back — so the rule score, the judge, and any
  local corpus built from the DB all see actual JD text, not just the title. Older/
  backlog jobs you engage with later (marked interested, or moved past `new`) are
  enriched lazily the same way. Each enriched JD is also saved as a plain-text file
  under `data/jd/<source>__<external_id>.txt` for offline analysis outside the DB;
  `jobhunter jd-dump` backfills those files for jobs enriched before this existed.
  CLI: `jobhunter enrich [<id>]`.
- **LLM fit-judge** (Claude): 0–100 score + verdict + reasons + seniority read
  (`seniority`, `min_years_required`), junior-calibrated.
- **LaTeX CV auto-tailoring**: reorders your projects/experience by relevance to
  each job, rewrites the "Seeking" tagline, compiles to PDF (`latexmk`). Each CV
  version is tagged `ai` / `revised` / `base`.
- **Upload your revised CV**: hand the system the final human-polished PDF and it
  becomes that job's CV of record (latest-wins, badged `✎ revised`) without
  destroying the AI versions. `jobhunter cv upload <id> --pdf CV.pdf` / `cv list <id>`,
  or the ⬆ button in the dashboard.
- **Cover-letter drafting** (Claude): grounded in your real CV, matches the
  posting's language, never fabricates.
- **Auto-tailor on a good verdict**: during `jobhunter run`, any new job the LLM
  judge doesn't rate `weak` (i.e. `strong`/`good`/`stretch`) automatically gets a
  CV tailored and a cover letter drafted — capped at `--tailor-limit` (default 10)
  per run since each cover letter is an LLM call. Draft-and-review only: nothing is
  ever submitted for you. The dashboard's **Ready** column shows `✅ ready` once
  both artifacts exist, or `⚠ CV failed` if a compile was attempted but failed
  (check `data/cv/<job>/cv.compile.log`). Disable with `jobhunter run --no-tailor`.
- **Feedback (explicit-only)**: 👍 interested / 👎 dismiss with fixed reason chips
  (`too_senior`, `wrong_domain`, `location`, …). Dismissed jobs leave the main list
  into a Dismissed view; 👍 rescues a job from the Filtered bucket. This is the
  clean ground-truth signal the learning phase (4) draws on. CLI:
  `jobhunter feedback <id> --label dismissed --reasons too_senior,location`.
- **Manual filter rules**: hand-add a keyword or company block any time you know
  for certain you never want to see it again — applies immediately (no approval
  step), shown and removable on the Rules page. CLI: `jobhunter rules add|list|approve|reject`.
- **Preference profile (LLM-condensed)**: Claude distills your interested-vs-dismissed
  jobs into a short "Prefer … / Avoid …" instruction block, versioned in the DB and
  shown on the Rules page. It's injected into the LLM judge (Phase 5). Grounded in
  your evidence only — each update re-derives the profile from the full current
  evidence, using the prior version only as a reference to refine (never appended
  to or copied unchanged). CLI: `jobhunter profile show|update`.
- **Track**: SQLite with cross-run dedup (by id *and* content); each posting moves
  through a status lifecycle from a table + kanban dashboard.
- **Market trends**: every fetch records an aggregate snapshot (`fetch_runs`) and
  stamps each job's `last_seen`; jobs carry a `geo_tier` (idf/france/remote/outside).
  Grafana/Metabase-ready SQL views + `jobhunter export` (CSV/JSON). See *Market trends* below.
- **Stale/ghost flag**: a posting not seen in `staleness_days` (default 14, measured
  against the latest fetch run — so a fetch gap never false-flags) is marked stale, so
  you don't waste time on delisted jobs. `⚠ stale` badge + view in the dashboard,
  `jobhunter list --stale`, a count in `jobhunter metrics`; stale jobs are dropped from
  notifications.
- **Notify**: after each scheduled run, a digest of new high-fit jobs goes to the
  configured channels — File (always on), Telegram, or Email.

## Setup
The environment is a conda env living outside the repo tree — important because
this repo lives under an iCloud-synced folder, and macOS "Optimize Mac Storage"
evicts binaries (like `pydantic_core`'s `.so`) to the cloud, silently breaking a
local `.venv`. A conda env under `~/opt/anaconda3/envs` is not evicted.
```bash
conda create -n jobhunter python=3.13 -y
conda run -n jobhunter pip install -e '.[dev,llm]'
```
LLM features use whichever is available: `ANTHROPIC_API_KEY` (`pip install -e '.[llm]'`)
or the local `claude` CLI (subscription) — check with `jobhunter llm-status`.

## Use
```bash
conda activate jobhunter
P=$CONDA_PREFIX/bin/python
$P -m jobhunter.cli fetch            # fetch + score + store new jobs (WTTJ + ATS)
$P -m jobhunter.cli backfill         # deep sweep for older listings (see "Daily automation" below)
$P -m jobhunter.cli judge --min-score 40   # LLM-judge promising jobs
$P -m jobhunter.cli tailor <job_id>  # tailored CV -> data/cv/<job>/cv.pdf
$P -m jobhunter.cli cover  <job_id>  # cover letter -> data/cv/<job>/cover_letter.md
$P -m jobhunter.cli list  --min-score 40
$P -m jobhunter.cli web              # dashboard at http://127.0.0.1:8000
```

## Connect via MCP
Job Hunter ships a local `stdio` MCP server so you can onboard a new profile/CV,
tweak search settings, or sync application emails from Claude Desktop, Cursor, or
Antigravity. Install the optional extra (`pip install -e '.[mcp]'`), then add this
to your MCP client config:

```json
{
  "mcpServers": {
    "job-hunter": {
      "command": "/Users/<you>/opt/anaconda3/envs/jobhunter/bin/python",
      "args": ["-m", "jobhunter.cli", "mcp"],
      "cwd": "/path/to/job-hunter"
    }
  }
}
```

Example starter message:
> "Here is my CV — help me set up Job Hunter for ML Engineer roles in Paris and run a small test fetch."

## Daily automation (launchd, not cron)
`jobhunter run` is the scheduled entrypoint: fetch everywhere, then LLM-judge the
new promising jobs (capped per run). Despite the command name (`cron`, kept for
familiarity), this is scheduled via a per-user **launchd LaunchAgent**, not the
`cron` daemon — see "Why not plain cron?" below for why that matters. Manage it
with:
```bash
$P -m jobhunter.cli run                 # run once now (what the schedule calls)
$P -m jobhunter.cli cron show           # preview what would be scheduled (no changes)
$P -m jobhunter.cli cron install --time 08:00   # add a once-daily entry at 08:00
$P -m jobhunter.cli cron install --interval-hours 12   # or run every N hours instead (anchored at --time)
$P -m jobhunter.cli cron install --time 02:20 --interval-hours 1 --no-judge --no-tailor  # hourly, fetch-only
$P -m jobhunter.cli cron install --job backfill   # deep sweep, Wed (EURES only) + Sat + Sun 09:00
$P -m jobhunter.cli cron uninstall      # remove it
```
Installing is opt-in because the daily run makes LLM calls (more frequent runs
mean more judge calls — factor that into `--interval-hours`, or pass
`--no-judge --no-tailor` once a separate `process` cron already covers judging,
see "Decoupling fetch from judge cadence" below). Only jobhunter's own
LaunchAgents (`~/Library/LaunchAgents/com.jobhunter.*.plist`) are ever touched;
nothing else on the system is affected.

If running this alongside hourly `watchdog`/`process` crons (both anchor at
minute `:00`), pick a different `--time` minute for `daily` (e.g. `02:20`) so
the three don't all fire in the same instant — confirmed directly that they
otherwise collide (`sqlite3.OperationalError: database is locked` on whichever
job loses the race). `db.get_connection()` also sets a 30s busy timeout and
WAL mode as a second line of defense, but staggering avoids the contention
in the first place.

**Per-source fetch cadence**: raising the outer trigger to hourly doesn't mean
every source fetches every hour. Each source in `config/search.yaml` has its
own `fetch_interval_hours` (e.g. LinkedIn/WTTJ every 3h, HelloWork every 24h,
company ATS boards every 12h) — a source not yet due is skipped that tick
(logged as `"skipped (next due in ~Xh)"` in the per-source breakdown), tracked
in the `source_fetch_state` table. `jobhunter fetch --force` / `run --force`
bypasses all of that for an on-demand check-now. Tune these per source based
on how often its results actually change — a source whose visible results are
relevance- not recency-ranked (see HelloWork below) gains nothing from
frequent checks.

A companion watchdog (`cron install --job watchdog`, hourly by default) self-heals
missed runs — if the last fetch is older than `--max-gap-hours` (default 15h, kept
above half the main interval so it doesn't duplicate every cycle's normal gap) it
triggers a catch-up fetch and logs to `data/watchdog.log`.
Output is appended to `data/cron.log`.

**Weekly deep-sweep backfill** (`jobhunter backfill`, or `cron install --job
backfill` for Wednesday+Saturday+Sunday automation): the regular polls above always
restart at position 0/page 1 and are capped shallow for freshness — anything
older gets pushed out and is never reached again. Backfill walks much deeper:
arbeitnow/wttj/workday do a full-depth sweep every run (dedup absorbs the
overlap — no cursor, since a saved page/offset number doesn't survive a week of
new postings; confirmed live for arbeitnow), while francetravail resumes a
real calendar-anchored date window across weeks (`minCreationDate`/
`maxCreationDate`), since that position is safe to save. Split across
Saturday (arbeitnow, wttj) and Sunday (workday, francetravail, a wide-window
linkedin pass) to spread the load; EURES also gets a Wednesday sweep, since a failed
Saturday would otherwise leave its postings unseen for a week. Deliberately excluded from the
market-velocity stats (`fetch_runs`/`v_market_by_run`, which stay
regular-poll-only) — logs to `data/backfill.log` instead.

The interpreter baked into the LaunchAgent is resolved by `schedule._python()`:
first the `JOBHUNTER_PYTHON` env var, then the active conda env (`CONDA_PREFIX`),
then the project `.venv`, then `sys.executable`. Run `cron install` from the
activated env (or with `JOBHUNTER_PYTHON` set explicitly) to get the right
interpreter — it's resolved once at install time and written into the plist as a
literal path, not re-resolved on every run.

### Why not plain cron?
Every judge/tailor call goes through `claude` CLI, which stores its login
credential in the macOS **login Keychain**. A `cron`-invoked process runs as a
LaunchDaemon in the non-interactive "Background" security session, which macOS
denies access to Keychain items gated to the interactive user session — so
`claude` fails with "Not logged in" even though the exact same command works
fine when run from a Terminal, and every cron-scheduled judge/tailor call was
silently failing (confirmed directly: `launchctl managername` reports
"Background" under cron vs "Aqua" under a LaunchAgent or a Terminal session,
and a LaunchAgent-invoked `claude -p` succeeds where an identical cron-invoked
call fails with the same PATH and environment). A per-user LaunchAgent runs
inside the same Aqua session as an interactive login and has the same Keychain
access, so it doesn't hit this. If you ever switch the LLM backend to
`ANTHROPIC_API_KEY` (env var, no Keychain involved), this stops mattering.

### Decoupling fetch from judge + auto-tailor cadence
`jobhunter run`'s judge/auto-tailor steps only ever look at jobs fetched *in that
same run* — anything that misses that run's `--tailor-limit`/judge cutoff is never
revisited automatically. Since fetching is the proven, LLM-free half of this
pipeline and judging/tailoring are the half that can hit an LLM quota, it's worth
running them on two separate, independently-tunable crons instead of one combined
one:
```bash
$P -m jobhunter.cli process               # judge + auto-tailor the whole backlog, once
$P -m jobhunter.cli cron install --job process --interval-hours 1   # e.g. hourly
```
`jobhunter process` sweeps every not-yet-judged job and every judged-but-not-
tailored job in the DB (not just this run's fresh crop), so nothing gets
permanently stuck just because it missed a prior cutoff. Recommended split
setup: fetch cron on its normal cadence with judge/tailor turned off there
(`cron install --interval-hours 12` after also passing `--no-judge --no-tailor`
to the underlying `run` call), plus the `process` cron running much more often.
This way a quota/rate-limit problem only ever stalls the `process` cron — fetch
keeps running unaffected — and you can throttle judge/tailor volume
(`--judge-limit`/`--tailor-limit`/`--judge-min-score`) or pause it entirely
(`cron uninstall --job process`) without touching the fetch schedule at all.
Its own tagged `# jobhunter-process` crontab line is managed the same way as
the watchdog's, and it logs to `data/process_cron.log`.

## Market trends (Grafana / Metabase)
Trend data accumulates automatically: each `fetch`/`run` inserts a `fetch_runs` row
and refreshes every job's `last_seen`. Four SQL views are the query surface:
`v_new_jobs_by_day` (volume + IDF share via `geo_tier`), `v_market_by_run`,
`v_top_companies`, `v_score_seniority_mix`.

SQLite stays the source of truth — point a BI tool at it:
- **Metabase** reads `data/jobhunter.db` natively → query the views directly.
- **Grafana** needs the `frser-sqlite-datasource` plugin for direct SQLite, **or** the
  no-plugin path: run `jobhunter web` and add a CSV/Infinity datasource at
  `http://127.0.0.1:8000/export/<view>.csv`.
- **Files**: `jobhunter export [--view <name>] [--format csv|json] [--out DIR]` dumps
  one file per view (default `data/export/`).

## Configuration
- `config/search.yaml` — query, role/boost keywords, geo, languages, exclude
  terms, company blocklist, `min_score`, `max_hits`, `linkedin`, `francetravail`,
  `hellowork`, `notifications`.
- `config/companies.yaml` — ATS boards to pull (`name`, `ats`, `token`).
- `templates/cv_base.tex` — the base CV the tailoring reorders.

### France Travail
The only source here backed by an official, documented API rather than a scrape.
Register a free account at [francetravail.io](https://francetravail.io), create an
application, subscribe it to "Offres d'emploi v2", then:
```bash
export FRANCE_TRAVAIL_CLIENT_ID=... FRANCE_TRAVAIL_CLIENT_SECRET=...
```
Without these set, `francetravail.fetch()` silently contributes nothing — same
posture as `linkedin.enabled: false`, no error, no crash.

### Notifications
Set `notifications.channels` in `search.yaml` (e.g. `[file, telegram]`) and provide
credentials via environment:
```bash
# Telegram
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
# Email (SMTP)
export SMTP_HOST=smtp.example.com SMTP_PORT=587 SMTP_USER=you@example.com \
       SMTP_PASSWORD=... EMAIL_TO=you@example.com
```
Test any time: `jobhunter notify --min-score 60` (File channel needs no setup and
writes `data/notifications/`).

## Tests
```bash
$P -m pytest -q
```

## Layout
```
jobhunter/
  sources/                          fetch: wttj, ats, linkedin, francetravail, hellowork
  match.py                          scoring + relevance/seniority gate; applies active filter rules
  enrich.py                         full-description fetch (new jobs + engaged backlog)
  jd_store.py                       saves each enriched JD to data/jd/ as plain text
  learn.py                          LLM preference-profile condenser
  llm/provider.py                   Claude seam (API key or claude CLI)
  llm/judge.py, apply/cover_letter.py   LLM fit-judge (profile-injected) + cover letter
  tailor/snippet_bank.py, tailor/engine.py   parse + reorder + compile CV
  db.py                             SQLite: jobs / applications / cv_artifacts / filter_rules / preference_profile
  pipeline.py                       fetch / enrich / judge / tailor / cover orchestration
  cli.py, web/                      CLI + FastAPI/Jinja dashboard (table + kanban + rules)
config/, templates/, tests/, data/  (data/ created on first run; git-ignored)
```

## The feedback loop (how filtering sharpens over time)
1. **Screen** — obvious senior/mismatch jobs auto-hide into the Filtered bucket.
2. **Judge** you — 👍/👎 with reasons; explicit-only ground truth.
3. **Enrich** — engaged jobs get their full description fetched.
4. **Learn** — `profile update` distills a Prefer/Avoid block; hand-add a
   keyword/company rule any time with `rules add`.
5. **Apply** — active rules feed `match.screen`; the profile feeds the LLM judge.
6. **Calibrate** — `jobhunter metrics` reports the false-negative rate (interested
   jobs the screen had hidden); if it climbs, loosen `seniority.max_years` or drop a rule.

## Roadmap
- Indeed / Glassdoor: investigated, not viable without headless-browser/proxy
  infra — both hard-block on the first unauthenticated request (Cloudflare
  bot-challenge), and Indeed's old Publisher API was discontinued in 2023 with
  no self-serve replacement. Not planned unless that infra gets added.
- HelloWork pagination past page 1: needs a real browser (Playwright or similar)
  to discover the JS-triggered load-more request; deliberately deferred.
- LinkedIn logged-in enrichment (`li_at` cookie, secondary account) for
  descriptions.
- LLM-assisted screening-question answers with a cached Q→A store.
- Auto-suggest a `seniority.max_years` bump when the false-negative rate is high.
- Weekly digest of rule hit-counts + profile drift.
