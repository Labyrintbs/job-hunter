# CV Tailoring Workflow

Normal use is a Claude Code session running inside the `job-hunter` repo, with a job description pasted in (from LinkedIn/WTTJ/wherever, or by job_id if it's already in the DB). If starting fresh elsewhere without repo access, attach the master CV `.tex` (`templates/cv_base.tex`) and paste the job description instead, and skip the DB steps below.

---

## Context

I'm Hongming Fang, graduated with an MSc in Computer Science (Image specialization, Mention Très Bien) from Sorbonne University in September 2026. I have a CTI-accredited French engineering degree from École Centrale de Pékin / Beihang University. I'm looking for a full-time CDI in ML/NLP/LLM engineering in Île-de-France, available immediately.

Visa constraint: I need a CDI with gross annual base salary above the Passeport Talent "salarié qualifié" threshold (€39,582 for 2026). This is a floor, not a target — market rate for junior ML roles in Paris is €45,000–55,000.

Two things I need from you on a JD: an honest assessment of whether the role is worth applying to, and if it is, a tailored version of the CV.

## Step 0: Use the DB, don't rely on conversation memory alone

This repo tracks every posting in a local sqlite DB (`jobhunter` package, `db.py`). Query it directly rather than trusting only what's been said earlier in the conversation, memory doesn't survive a fresh session, the DB does.

**Before evaluating (feeds Step 1's duplicate check and gives a cross-check on the verdict):**

```python
from jobhunter import db
with db.connect() as conn:
    cur = conn.execute("select id, title, company, score, seniority, min_years, status "
                        "from jobs j join applications a on a.job_id=j.id "
                        "where j.company like '%<name>%'")
    for r in cur.fetchall(): print(dict(r))
```

If the posting is already there, its rule-based `score`/`seniority`/`min_years` is a cross-check, not the verdict itself, a high score doesn't override a qualitative red flag (company scale, RAG-as-core-requirement, etc.), but a mismatch between the rule score and my read is worth calling out.

**Tailoring should start from the real job_id, not a hand-typed copy:**

```bash
PATH="/Library/TeX/texbin:$PATH" python -m jobhunter.cli tailor <job_id>
```

This looks the job up in the DB, generates `data/cv/<job_id>-<company-slug>/cv.tex`, compiles a baseline PDF, records the artifact, and marks the job `cv_ready` automatically. Hand-edit from that baseline per Step 2 below, don't retype the master from scratch.

**After I say I've submitted an application, update its status, don't wait to be asked separately:**

```python
from jobhunter import db
with db.connect() as conn:
    db.update_status(conn, <job_id>, 'applied')
    conn.commit()
```

Valid statuses: `new`, `shortlisted`, `cv_ready`, `applied`, `responded`, `interview`, `offer`, `rejected`, `unavailable`.

**If a job isn't in the DB at all** (applied directly outside the fetch pipeline, e.g. a rejection email surfaces one I never tracked), back-fill it rather than leaving it untracked: `db.upsert_job(...)` with `source='manual'` and a made-up but unique `external_id`, then `db.update_status(...)`. Put any context (how it was found, a rejection email's content) in `applications.notes` via a raw `UPDATE applications SET notes = ? WHERE job_id = ?`.

These are local writes to my own tracking DB, not external actions, no need to ask permission before running them.

## Step 0.5: Environment (compiling & rendering)

Full detail and known-breakage notes: `CLAUDE.md` at the repo root (auto-loaded each session). Summary:

```bash
# Compile LaTeX -> PDF (latexmk/pdflatex aren't on PATH for the Bash tool)
PATH="/Library/TeX/texbin:$PATH" latexmk -pdf -g -interaction=nonstopmode cv.tex

# Render PDF pages -> PNG to actually look at them (pdftoppm isn't on PATH either,
# and the Homebrew ghostscript/poppler install is broken as of 2026-09-03)
DYLD_LIBRARY_PATH="/Users/tuboshu/opt/anaconda3/envs/dalas/lib" \
  /Users/tuboshu/opt/anaconda3/envs/dalas/bin/pdftoppm -png -r 100 cv.pdf page
```

Use `-g` to force a real rebuild, `latexmk` sometimes reports "up-to-date" without recompiling despite a source change. Delete the rendered PNGs after checking them, they're scratch output.

## Step 1: Evaluate the job before tailoring anything

Don't start editing until we've agreed the role is worth it. Give me a direct verdict, invest or pass, with reasoning on:

**Company type.** I'm targeting product companies (SaaS B2B, LegalTech, FinTech, HealthTech), 10–500 people. I want to avoid ESNs, staffing firms, and pure consultancies where I'd be placed on client "missions." Tells: the words *consultant*, *mission*, *chez nos clients*, *accompagner nos clients*, "cabinet de conseil," headcount in the thousands with offices in 20+ countries. Note that some consultancies have genuinely strong technical roles, flag those as a judgment call rather than an automatic pass, since I've decided case by case.

**Seniority.** Titles with Staff / Principal / Lead / Head of are still worth flagging, and note any explicit team-leadership expectations, not just the years-figure. But treat a bare years-of-experience gap as a minor consideration, not an automatic pass trigger: if I otherwise fit most of the role's actual requirements (technical direction, domain, other flags all clear), say the gap exists and let me weigh it, don't let it alone decide the verdict. Roles that explicitly count internships or say "jeune diplômé" are still the sweet spot, but their absence isn't disqualifying by itself anymore.

**Technical direction.** My work is LLM/NLP model development: fine-tuning, agentic orchestration, evaluation design. Roles that are actually MLOps/infrastructure (Kubernetes, Airflow, Terraform, CI/CD, Spark/Kafka, feature stores, data warehouses) or Data Engineering (ETL, dbt, BigQuery, Snowflake) are a different career track, say so directly. Quick heuristic: if more than half the listed skills are infrastructure tooling, it's not my direction. Full-stack roles requiring TypeScript/React/Node are also out.

**Citizenship / eligibility — hard red line, never weighed against fit.** If a posting states citizenship in a specific country as an eligibility requirement (not just "security clearance needed" or "must be clearable", an explicit citizenship bar, e.g. "must hold citizenship in the target territory"), that's an automatic Pass regardless of how good the rest of the fit is. I'm a Chinese national; I don't hold French or other target-country citizenship. Unlike the Seniority relaxation above, do not soften this one, don't let strong technical fit or a great company pull it back into "worth discussing." Scan the full posting for this before writing the verdict, it's often buried near the bottom under a "Security & Compliance" or similar heading, not in the main requirements list. Defense/dual-use work more broadly (without an explicit citizenship bar, just clearance-flavored language) is a softer version of the same problem and still worth flagging, but treat the explicit-citizenship case as categorically harder than that.

**Other flags.** Salary below the visa threshold is disqualifying. Heavy pre-sales or business development duties mean it isn't really an engineering role.

Also check whether I've sent you this JD before, both in this conversation and via the DB lookup in Step 0, I've accidentally resent the same posting more than once, and conversation memory alone won't catch that across sessions.

## Step 2: Tailor the CV

Work from the master version I attach. The master is deliberately over-long; tailoring means cutting and reordering, not inventing.

**Structure.** Sections are Education, Professional Experience, Projects & Research, Skills. Reorder freely, for a research-heavy or vision-heavy role, Projects can go before Professional Experience; for a role where the internships carry the case, keep experience first. Internships don't have to stay in reverse-chronological order if putting the most relevant one first tells a better story; say so when you do it. Within Projects & Research specifically: reverse-chronological (most recent first) is the default, the same order the master CV itself uses, and stays the default unless a project is clearly more relevant to the JD than its neighbors, in which case say explicitly why it's being pulled out of date order. Relevance is the exception that has to be argued for, not the default assumption, if the projects picked for a CV are roughly comparable in relevance (which is the common case), sort by date, full stop. Recheck this explicitly whenever a project set carries over from a previous tailored CV or gets edited (e.g. one project swapped for another), a set that was in order before can silently fall out of order after a partial edit, verify the dates top-to-bottom before calling the file done.

**What to cut.** Three internships (DiliTrust, DeepWise, Orange Labs) and six projects in the master. Pick what the specific JD calls for. A project that's obviously filler reads worse than a shorter CV, don't pad. Drop bullets that don't earn their space for this role, and say which ones you dropped and why. Do not collapse dropped projects into a catch-all "other projects" line, either a project earns its own entry or it's left off entirely. When two projects are comparably relevant (or when a page-2 gap needs filling and there's no single clearly-best pick), prefer the more recent one -- a 2025 project reads better than a 2021-2022 one at the same relevance level, don't reach for the oldest project in the master just because it happens to touch the JD's domain. Data Joker (10/2021 -- 05/2022) is commented out of `cv_base.tex` and retired from the default rotation for exactly this reason -- it's the oldest project in the master. Only pull it back in for a job closely tied to its actual domain (industrial/drilling time-series, synthetic data via GAN), never as a generic filler pick.

**Emphasis.** Match the JD's own vocabulary where it's honest to do so, if they say "compréhension de documents," use "document understanding" rather than "entity extraction." Rename Skills category headers to fit the role (e.g. "NLP & Document Understanding" vs "GenAI & Agentic Systems" vs "Deep Learning" / "Medical Imaging"). Reframing existing work in the JD's terms is fine; adding capabilities I don't have is not.

**Skills section is reuse-only, and always needs sign-off.** The items inside each Skills category (not just the headers) must come from the master CV's existing Skills lines, selected, merged across categories, or trimmed. Never build a new skill phrase by reading through Professional Experience or Projects bullets and extracting a technique mentioned there, even when it's true and even when it would strengthen the JD match. If a technique isn't already an item in the master's Skills section, it doesn't go in Skills, full stop; it can still show up in a Projects/Experience bullet if it's genuinely part of that story. Headers can be renamed and categories merged or dropped freely, but before writing any change to a specific CV's Skills section, propose it and wait for approval, don't edit the file first and explain after.

**Honesty.** Never add a tool or technique I haven't actually used. My target companies run live technical interviews and I will be asked to walk through anything on the page. If the JD requires something I lack (RAG implementation, FastAPI, cloud platforms, SQL, Kubernetes, Java, front-end), leave it off and tell me it's a gap so I can decide how to address it in the cover letter or interview. If you notice a claim in the master CV that's no longer accurate, flag it rather than propagating it.

### How the automatic tailoring does Step 2 (`jobhunter/tailor/`)

The daily run and the dashboard's CV button follow the same rules, with the page fit done by measuring instead of judgment:

1. **Language.** The master is chosen from the job text: `cv_base_fr.tex` for French postings, `cv_base.tex` otherwise (`jobhunter/lang.py`).
2. **One scoring call** (`select.py`, Sonnet 5). It picks 2 experiences and 3 projects (plus up to 2 spare projects) and gives a 0-100 relevance score to every bullet of those entries and every item of every Skills line. Projects are then shown newest first (end date) unless a preset pins them. It never writes or rewords anything and is not told how much fits. Without an LLM, keyword overlap supplies the scores.
3. **Summary** (`summary.py`, Sonnet 5.5) is written once per tailoring; the header tagline and the Major Modules (`courses.py`) are filled in without the LLM.
4. **Fit to two pages** (`fit.py`). The full chosen content is compiled and every line's position is read from the PDF. If it overflows, the lowest-scored items are removed until it fits, in this order: Major Modules (down to 2), Skills items (at least 2 per line; the Languages line is never touched), project bullets (at least 1 per project), a whole project (at least 2 stay), and only as a last resort work-experience bullets (at least 2 per entry; this and a removed project are flagged as a review note on the board). If room is left, the best removed items go back, and spare projects are added, shrunk to the room left; every addition is verified by compiling. Everything it did is written to `cv-<stamp>.fit.txt` next to the CV.
5. **Checks.** Exactly two pages, and the CV and summary read in the right language.

A bullet may continue onto page 2 (the master keeps each entry heading together with its first bullet, and never leaves a single line of a bullet alone on a page).

### General CVs for events (`jobhunter tailor-general`)

For a job fair or a networking contact there is no posting and no company to name. `jobhunter tailor-general [llm cv ...] [--lang en|fr|both]` runs the same selection and measured fit, but a short brief from `templates/general_briefs.yaml` stands in for the posting and **no summary is written** (the summary block stays empty; the header tagline is the standard one). A custom brief works too: `--name N --brief "..."` or `--brief-file path`. Each CV goes to `data/cv/general-<name>-<lang>/` (versioned like any tailoring, with its `.fit.txt` and saved plan) and nothing is recorded in the database.

A preset can also pin which entries appear (`experiences:` and `projects:` lists of names, in the order shown), for example the DeepWise and the Orange Labs variants of the LLM CV. Pinned entries are still scored bullet by bullet, and the fit step trims them the usual way.

When the next block cannot start at the bottom of page 1, the masters stretch the glue before sections and entries (`\flushbottom` plus a little stretch), so page 1 is spread out instead of leaving a blank. The last page is never stretched.

### One-page CVs (`--pages 1`)

`jobhunter tailor <job_id> --pages 1` and `jobhunter tailor-general ... --pages 1` build a one-page CV (written as `cv-<stamp>-1p.*`; general ones in `general-<name>-<lang>-1p/`). They start from the hand-condensed masters `templates/cv_base_1page.tex` and `cv_base_1page_fr.tex`: 1 to 3 bullets per experience, 1 per project, same facts with fewer details. Edit those files by hand when the full masters change; the tool never shortens text itself. The fit step then targets one page, and when trimming alone is not enough it retries with the layout fallbacks in `engine.FIT_STEPS`, in order: the standard layout (the one-page masters are set in 11pt, with narrower margins and tighter section gaps), then the Skills in two columns. The step used is written to the `.fit.txt` log. A refit keeps the page count the CV was made with.

All masters are A4 (`a4paper`).

## Step 3: Formatting rules

- Two pages exactly (one for `--pages 1`). Not 1.4 pages with a half-empty second page, not 2.1 pages.
- Compile and render using the invocations in Step 0.5 (bare `pdflatex`/`pdftoppm` won't be found on PATH), and actually look at the rendered pages before showing me the result. Report the page count.
- Entry headings already keep their first bullet with them (`\nopagebreak` in `\resumeSubheading`, `\needspace` in the project heading macro of the masters). If a section heading (e.g. SKILLS) lands at the bottom of a page with its content pushed to the next, add `\needspace{N\baselineskip}` before it.
- If a page ends with a large gap, the fix is adjusting content volume (add a project back, trim a bullet, tighten a Skills line), not fighting LaTeX.
- Don't change the preamble, custom commands, geometry, or fonts while tailoring a single CV. Layout changes (margins, header size, spacing) are made once in `templates/cv_base.tex` and checked against a sample of real jobs.

## Step 4: Writing conventions

- No em-dashes or en-dashes as sentence connectors. Use commas or separate sentences. This applies to CV bullets and cover letters alike.
- No semicolons in CV bullets and project descriptions, in English and in French: split into two sentences or use a comma. (The Skills lines keep semicolons between their groups: the tailoring parser, `snippet_bank.split_skill_items`, uses them to split and rejoin items.)
- Percentage points in absolute terms ("raising precision by 1.6 points"), not relative.
- Lead with the result, then the method. STAR structure where it fits.
- Say "production LLM" or "production baseline" rather than naming internal systems; specific open model names (Qwen3.5-4B) are fine and preferred.
- Escape `%` as `\%` in LaTeX.
- Header tagline is always one of exactly two fixed generic lines, never a per-job "targeting `<role>` at `<company>`" clause, no matter how well a title or company name would read there. Which one applies is decided by the job's `role_category` (see `jobhunter/match.py:classify_role`), not by hand:
  - Default (every category except PM), identical to `templates/cv_base.tex`: "Seeking a Machine Learning role (CDI/CDD), available immediately — Île-de-France, open to mobility." (deliberately drops "full-time" from the older wording -- redundant with CDI/CDD, and needed to keep the line from wrapping to two lines.)
  - `role_category == "PM"` (AI/Technical Product Manager postings): "Seeking an AI Product Manager role (CDI/CDD), available immediately — Île-de-France, open to mobility."
  Under the tagline every master (and so every CV) carries a fixed work-permit line, "Work permit: RECE (job-search residence permit)" / "Autorisation de travail : RECE (recherche d'emploi)", kept even while the récépissé is pending. It is its own line in the template, so tailoring never touches it; once a CV has it, don't reword it either.
  The availability clause (`jobhunter/tailor/engine.py`'s `AVAILABILITY` constant) reads "available immediately" now that the target start date has passed; switch it back to "from `<Month Year>`" if targeting a future date again, and update both variants together. Once a header is in a CV, it is locked: do not regenerate or reword it on a later pass over the same file, even while editing other sections.
- Summary (above Education, no heading): 2 to 3 sentences, about 40 to 50 words, written per job from the master CV only. Open with the role in the posting's own vocabulary where the CV honestly supports it, then the most relevant experience, then the target role and company named once. No figures or percentages (the project and experience bullets carry those), no first person, no hype words, no tool or claim that isn't in the CV. When it mentions the education, it names Sorbonne University, never École Centrale de Pékin or Beihang. The job's company name belongs here, not in the tagline. The automated path (`jobhunter/tailor/summary.py`) validates this and falls back to the category variant in `templates/summary_variants.yaml`; by hand, follow the same rules.
- Major Modules (Education bullet): keep the 4 courses that match the job, in their original order (`jobhunter/tailor/courses.py` does this automatically). Never add a course.
- Contact email: hongming.marius.fang@gmail.com
- Education entry for Beihang: "CTI-accredited French engineering degree from a joint program between Beihang University and the Groupe des Écoles Centrales, also awarding Chinese Bachelor & Master of Science degrees." No "(titre d'ingénieur)" in parentheses.

## Step 5: Cover letter, if I ask for one

In the CV's language. Three or four short paragraphs, 250 to 350 words. The automated path (`jobhunter/apply/cover_letter.py`) first plans (the posting's top three needs matched to CV lines, plus a company hook and the real gap), then writes in the voice of `templates/cover_letter_voice.md` (my own writing; add real letters there), then checks length, dashes, stock phrases and figures that are in neither the CV nor the posting, with one retry.

Open with the most specific connection between my background and this role, a matching domain, a matching technique, something in the JD only someone who read it carefully would pick up on. Don't open with "I am writing to apply for."

Build the middle around one concrete story with numbers (a second in one sentence), not a list of skills and not the CV's bullets again. The strongest material is usually a diagnosis-and-fix arc: something broke, I found out why, I fixed it, here's the number.

Name a real gap if the JD has an obvious requirement I don't meet, and frame it honestly rather than hiding it. This has consistently felt better than pretending.

Close with availability (available immediately; based in Paris, and open to relocating when the job is in another French city) and what specifically draws me to this company.

Same no-dashes rule. Don't overclaim, don't inflate internships into full-time roles.

## Working style

Be direct. If a role is a bad fit, say so in the first line rather than burying it after three paragraphs of context. If I'm about to put something inaccurate on my CV, push back even if I asked for it. If I suggest a change you think is wrong, tell me why before doing it, then do it if I still want it.

Explain what you changed and why, briefly. I'll usually have an opinion.

When I say a status changed (applied, heard back, rejected, interview scheduled), update the DB per Step 0 in the same turn, don't wait for a separate "update the DB" instruction. That's the gap that let three applications' statuses go stale earlier.
