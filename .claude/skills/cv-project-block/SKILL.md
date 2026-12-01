---
name: cv-project-block
description: Turn a real project (a git repo plus its handoff notes) into a CV project block and a Skills update for the four masters (English and French, two-page and one-page). Use when the user shares a repo or project story to put on the CV, or asks to condense or rebalance a project entry.
---

# CV project block

Input: a project repo and its summary notes. Output: a project block in the four masters, a Skills proposal, and a claim ledger. This skill adds the **process for building a new entry**. The rules for formatting, writing style, honesty and Skills sign-off live in `templates/cv_tailoring_workflow.md` (Steps 2 to 4): follow them, do not copy them here.

Run scripts from the repo root with the jobhunter conda env (`/Users/tuboshu/opt/anaconda3/envs/jobhunter/bin/python`).

## What the owner wants (how they think, in their words)

The block is **not a summary of what was done**. Pick the parts an HR reader and a technical lead would care about and make them a story. The owner's own verdict on a first draft full of detail: "you are not summarizing what I did, but picking the important part". The story for an applied ML project is usually: we built a test set, compared technical options on it, and chose the final design from the results; then the generation stage with its own metrics; then the deployment.

## Workflow

**Phase 0. Read the market** (public evidence decides what matters)
1. Run `scripts/keyword_coverage.py`: share of the owner's tracked target postings that mention each term. Edit its `TERMS` to the project's field.
2. Search the web for public guidance and real postings in the same field (`WebSearch`; LinkedIn pages are mostly unreadable, GitHub-hosted resumes and career blogs are readable). Record what is conventions (blogs) and what is data (postings). See "What public sources say" below.
3. Output a coverage table: term, share of postings, used by the project (yes/no), where it goes (bullet, Skills, or nowhere). **Never add a term the project did not truly do**; rare terms that guides love (reranking, guardrails) only when true. List real gaps (for example agents, cloud, Kubernetes) for the cover letter.

**Phase 1. Evidence.** Read the handoff, README, decision notes and, above all, their "limits" or "what it does not see" sections. Spot-check numbers in the repo; do not trust the handoff alone.

**Phase 2. Claim ledger.** Every number or claim gets a source (file and line, or a command) and a status: verified, from the handoff only, or unverified. Unverified claims stay out. Save the ledger next to the example (see `references/legal-rag-example.md`).

**Phase 3. Story.** Choose two or three stages (for RAG: retrieval, generation, deployment). Each stage gets its own representative metrics.

**Phase 4. Draft rich.** Write everything that could matter, with all metrics and design choices. This overshoots on purpose.

**Phase 5. Trim.** Apply the principles below, then measure with `scripts/lengths.py --candidate file`. The new entry must be **lighter than the heaviest internship** and its bullets inside the peers' range. The owner's check: compare with Job Hunter and DiliTrust.

**Phase 6. Apply, one version at a time.** The four masters are `templates/cv_base.tex`, `cv_base_1page.tex`, `cv_base_fr.tex`, `cv_base_1page_fr.tex`. **Show each version in chat and write it only after the owner approves it**, in this order: English two-page (block, then Skills), English one-page, French two-page, French one-page. Writing the French or one-page files before their review was a mistake made on 2026-11-30; do not repeat it. Newest project first; the one-page masters take one bullet and no description line. The Skills changes are proposed first, never written before approval. Then run the tests (see "Plugging the block into the system"), compile, check the page count and render the pages (Step 0.5 and Step 3 of the workflow doc). Do not commit unless asked.

**Phase 7. Report.** Ledger, what was left out and why, gaps, and an interview card per bullet (below).

**Phase 8. Regression run, after every new project.** The owner wants proof that the new entry changes no existing CV for the worse.
1. **Render the basic versions.** Tailor one RAG-type job and one unrelated job (for example an LLM job) on each of the four masters with the real fit step (see "Render and look"), compile, and view the pages: page counts, headings, the new entry in the right place, the conditional Skills line hidden or shown correctly.
2. **Find short last lines.** Run `scripts/short_last_lines.py` on every PDF: it lists bullets whose last printed line has 3 words or fewer. A small rewording saves the line (example: the French Legal RAG deployment bullet ended on "quotidien."; dropping "des requêtes" after "tracing" would fix it). Propose each rewording side by side in English and French, never apply it unseen.
3. **Choose the existing CVs to regenerate**: at most 5 jobs from the owner's current `cv_ready` jobs (`applications.status = 'cv_ready'`), at least 2 English and 2 French postings (by job language), varied in role category and in page mode (one or two pages). The regeneration uses the LLM selection call, which costs subscription quota (the owner's limit: at most 20 jobs per live-LLM test run). **Ask the owner and wait for the go**: they may clean the `cv_ready` list first (moving unavailable jobs).
4. **Regenerate with the normal pipeline** (`jobhunter tailor <job_id>`, with `--pages 1` for one-page jobs): results are new versions next to the old ones in `data/cv/<id>-<company>/`, nothing is overwritten and no status changes.
5. **Leave the results for review**: a table of job, language, pages, projects chosen, whether the new entry appears when relevant, and the short-last-line flags. The owner reviews and decides on rewordings.

**Phase 9. Last procedure: single words alone on a line, then rephrase.** Run it on the regenerated CVs and on the masters, after the owner has reviewed Phase 8.
1. Run `scripts/short_last_lines.py` on every PDF (`--max-words 3`). It reads the printed lines, so a link inside a bullet (the demo URL) leaves a blank line in the text; the script looks past one blank line, since the first version missed the Legal RAG bullet this way (the French one-page CV ended on "monitoring." and was reported clean).
2. For each flag, find the shortest rewording that removes the line: drop a filler word ("un jeu de" before "130 questions"), use a shorter equivalent ("ouvert au public" to "public"), or remove a trailing detail. Keep every number and every claim; never cut a metric to save a line.
3. Show the old and the new bullet side by side, English and French, and apply only after approval. Same rule as Phase 6, and this applies when another model (Gemini on 2026-12-01) proposes the rewording: the owner approves it before it stays.
4. Apply the same rewording in the sibling master (two-page and one-page, English and French) when the text is the same, then re-tailor the affected CVs, re-run the script and check the page count. Fixed on 2026-12-01: French two-page deployment bullet (c184df6) and French one-page Legal RAG bullet ("évaluées sur 130 questions", "déploiement public").
5. Leftovers that are not worth a rewording (education bullets such as "for Image Understanding") are listed, not changed.
6. Cover letters get the same read: signature present in every letter, no claim stretched beyond the CV (for example "closest to Kubernetes"), numbers copied exactly. The owner confirms each letter.

## Principles (from the owner's feedback)

1. Pick what HR and a technical lead care about; tell a story, do not summarize.
2. Say the **decision**, not the experiment log ("compared about 14 options and chose X"). Keeping the line that what was *not* chosen brought no clear gain reads as professional.
3. Only the most representative metrics (Recall@k, nDCG for retrieval; faithfulness and citation accuracy for generation). Do not name the data split. Use only numbers measured on the configuration the CV describes (a cost measured with another model provider than the deployed one does not belong).
4. Drop methodological detail: kappa, library comparisons, character counts, CI mechanics, load tests, backup details, provider comparisons, privacy test counts.
5. Use the vocabulary of the postings, with standard names (faithfulness, Recall@k) so that ATS and readers match them.
6. Respect the master's length: 2 to 4 short bullets in two pages, one bullet in one page.
7. Nothing the description line already says; no jargon an HR reader would not know ("gold article").
8. **Check what a mechanism really does** before describing it. "Blocks", "prevents", "guarantees" must match the code and the limits sections. Example: the CI gate fails a run but nothing blocks a merge, and its answer replay uses recorded replies, so it never saw model quality.
9. Tooling belongs in the Skills section unless the tool is the achievement. Keep one keyword per bullet where ATS matching helps (Docker, for example).
10. Separate **runtime guardrails** (act on each request) from **offline evaluation** (measures quality). A judge that measures must not read like a check on every answer.
11. Say what each number measures. In RAG there are three pairs: question to context (retrieval metrics), context to answer (faithfulness, "supported by its cited passage"), answer to question (answer relevance).
12. Bullets must be **self-contained**: the automatic tailoring (`jobhunter/tailor/fit.py`) removes the lowest-scored bullets first, so any bullet may disappear. Shared context goes in the description line.
13. Do not mention AI-assisted coding unless the owner asks (their decision on this project). Avoid wording that claims the opposite, such as "hand-coded"; "built" and "designed" are fine. Everything on the page must be explainable by the owner without notes.
14. Real-user claims only with real data. Friends testing is not usage.
15. **No semicolons** in bullets and project descriptions, in English and in French (workflow doc, Step 4): split into two sentences or use a comma. Skills lines keep semicolons between groups, because the tailoring parser (`snippet_bank.split_skill_items`) splits items on ", " and "; " and keeps the groups when it trims; a semicolon inside parentheses does not split. Check the new entry in all four masters with `grep -n ';'`.
16. **Skills: 3 to 5 category lines, never one new line per project.** Merge what belongs together; put evaluation and similar concepts into the main line as hard items (metrics, tools), not as activity descriptions ("failure taxonomy design" reads as a soft skill and repeats a bullet). Guides suggest 12 to 20 skills in 3 to 5 groups, relevant to the job; keep the section lighter than before the project was added (Legal RAG: 104 words in 6 lines became about 90 in 5, hidden to 4 for non-vision jobs). Rare but true keywords (hybrid search, reranking) stay in the master Skills lines, even the one-page one: the fit step removes the items a given job does not mention.

## Working with the owner

1. **Ask the project-specific choices early**, before drafting: how to word AI-assisted coding (Legal RAG: say nothing), which link to show (repo or live demo; Legal RAG: live demo), dates and whether the project is ongoing, which metrics are the headline.
2. **One decision at a time**, with options and a recommendation, in plain words.
3. **Always show the whole block** (title, description, every bullet) in each round, never only the bullets. Showing only the bullets made the owner think the description had been lost.
4. **Show before writing**: each version in chat, side by side with its counterpart (English and French; two-page and one-page), then write after approval. Say explicitly when a code constraint forces a change to something already approved (for example keeping two Skills lines instead of the approved merged one) before applying it.
5. **Compare with the peers**: after each trim, show the length table (the new entry against DiliTrust and Job Hunter) and the rendered pages.
6. **Back every claim you make to the owner** with a command or a file line; the owner challenges claims ("are you sure the CI blocks regressions?") and is usually right.

## Mistakes made building the Legal RAG block (do not repeat)

| Mistake | What to do instead |
|---|---|
| Wrote the French and one-page masters before review | Show first, write after approval (Phase 6) |
| Showed only the bullets, so the owner thought the description was gone | Show title, description and bullets every time |
| Wrote "the CI blocks regressions" | It fails a run, blocks no merge, and replays recorded model answers (principle 8) |
| Counted the claim judge as a guardrail | It runs offline only (principle 10) |
| Proposed merging Deep Learning and Computer Vision without reading the engine | Read `engine.py` and the tests before changing the Skills structure: the vision line is conditional and matched by exact name |
| Proposed a 7-line, 141-word Skills section (heavier than before) | Merge to 3 to 5 lines and measure the words before and after |
| Put "soft" evaluation items in Skills ("failure taxonomy design") | Hard items only: metrics, tools |
| English title of 65 characters collided with its dates; French title of 87 overflowed the margin | Title limits 58 (English) and 66 (French); render and look |
| Translated "public service" as "service public" (a state service) | Translate the sense, and read each French sentence alone |
| First bullet of 54 words, above the 53-word peer maximum | Run `lengths.py --candidate` before showing |
| Planned to use a cost per answer measured with another model provider than the deployed one | Use only numbers measured on the configuration that is shown; mark the rest unverified |
| Quoted "976 tests" and a latency range from the handoff only | Ledger: handoff-only claims stay out or are marked |
| First `lengths.py` counted macro definitions as entries | Test scripts on the real masters and read the output |
| `short_last_lines.py` stopped at the blank line a link leaves in the PDF text, so it reported the one-word "monitoring." as clean | Test the script on a bullet with a link; it now looks past one blank line |
| Hard-coded entry counts in two tests broke when an entry was added | Update the counts in the same change (Plugging, point 2) |

**Environment pitfalls on this Mac.** There is no `timeout` command. zsh does not split unquoted variables and fails on unmatched globs, so quote patterns (`--include='*.py'`). TeX is not on PATH (`PATH="/Library/TeX/texbin:$PATH"`). Render PDFs with the dalas env `pdftoppm` (`DYLD_LIBRARY_PATH`), see CLAUDE.md. LinkedIn pages cannot be read; GitHub-hosted resumes and career blogs can. Run the full suite on the unmodified state first, so any later failure is attributable to one change.

## What public sources say (indicative, not hiring-manager data)

- **Bullet formula:** action, technique, scale, then a quantified result; the tech stack is included but does not lead.
- **Size:** name the module you owned, the approach and the measurable result; keep to two or three deep points per project.
- **The "how?" test:** a skeptical engineer reading a bullet should find a specific answer to "how?" in the text. A claim like "cites the exact passage" fails it; "citations are ids of numbered legal units, so the displayed text is stored law text" passes.
- **Keywords:** mirror the posting's own words, without stuffing. Skills guides list RAG, vector databases, evaluation, chunking, reranking, grounded answers with citations, guardrails, Docker, CI/CD, LangChain or LangGraph, cloud.
- **Guides overstate some terms.** In the owner's 353 target postings, guardrails and reranking appear in about 4%, LLM-as-a-judge in 2.5%, hybrid search under 1%, while agents (52%), RAG (44%), monitoring (33%), cloud (33%), Docker (29%) and CI/CD (28%) lead. Spend the words accordingly.
- **Example worth imitating:** a GitHub resume describes a RAG evaluator that "scores answers for citation coverage and groundedness": one short line saying what was measured.
- **Links:** a public repo or a live demo is expected for AI roles; a live demo is the stronger proof.

Sources used on 2026-11-30: careery.pro and monster.com ML resume guides, besthub.dev "Turn your RAG project into a resume bullet", cvowl.com RAG engineer template, resumegeni.com AI engineer ATS checklist, scaler.com "AI engineer skills in 2026", upgrad.com RAG engineer job description, a GitHub Pages RAG resume. Re-search each time: guidance and postings change.

## Length budget

`scripts/lengths.py` prints every entry of both masters (description words, bullets, words per bullet, total) and, with `--candidate`, checks the new block: total below the heaviest experience, longest bullet not above the longest peer project bullet. Reference values at 2026-11-30: DiliTrust 180 words (bullets up to 68), Job Hunter 179 (up to 53), other projects 32 to 105; one-page bullets 28 to 63. Rebalance the neighbours too if the new block makes an older project the heaviest.

## Reviewing the French versions: length and translation correctness

Both matter; check them every time. **Show the English and the French text side by side in chat, element by element (title, description, each bullet, each Skills line), with the proposed translation fixes marked, and write the French files only after approval** (see Phase 6). Describing the French text without showing it, or showing French alone, does not let the owner review it.

**Length.** French runs longer than English: in the masters, each entry is 1.2 to 1.5 times its English word count (Legal RAG: 1.32). `scripts/lengths.py` prints the ratio per entry; a ratio far above the peers means the translation is too heavy. Titles: at most about 58 characters in English and 66 in French, or the heading runs into its dates (the first French Legal RAG title, 87 characters, overflowed the margin; the French Job Hunter title at 72 and the Polyps title at 68 already touch their dates, which is an old defect). Render the fitted CV (two-page and one-page) and check the page count and the headings. Watch for ugly hyphenation fragments in the Skills lines ("la-tence"); a shorter form ("coût/latence") avoids them.

**Translation correctness.**
1. Every number identical to the English one, with French typography: decimal comma (0,865), thin space in thousands (`12\,136`), thin space before the percent sign (`86\,\%`), a space before `:` `;` `?`.
2. **Common technical terms stay in English; decide with evidence, not intuition.** Run `scripts/french_terms.py` (English term versus French equivalent in the owner's 2,479 French postings). Results on 2026-11-30: keep English: retrieval (150 vs 104), RAG, embeddings, reranking, chunking, vector database, hallucination, monitoring (500 vs 204), LLM-as-a-judge, fine-tuning, prompt engineering, pipeline, benchmark; a tie, so use each once: guardrails / garde-fous (67 vs 63); translate: recherche hybride, déploiement, latence. "Fidélité" for faithfulness cannot be counted (it also means customer loyalty), so keep "faithfulness". Fixed equivalents for the rest: claims = affirmations, hand labels = annotations manuelles, evaluation set = jeu d'évaluation, cost cap = plafond de coût.
3. Bullets start like the existing French bullets (nominal: "Indexation de", "Conception d'un", "Déploiement d'un"), not with a conjugated verb.
4. **Translate the sense, not the words.** The French must carry the same overall meaning as the English and read as if it had been written in French; do not follow the English sentence structure. Read each French sentence alone, as a French recruiter would. Calques to avoid: "service public" for "public service" (it means a state service; write "ouvert au public"), "juge 86 % des affirmations soutenues" for "rated 86% of claims supported" (ambiguous; write "estime que 86 % des affirmations sont soutenues par leur passage cité"), "options de recherche" for "retrieval options" (write "configurations de retrieval").
5. Back-translate each bullet to English and compare it with the English bullet: same claims, same metrics, nothing added or lost.
6. Run `tests/test_cv_base_fr.py` (same entries, bullets, dates, Skills lines as the English master).

## Plugging the block into the system (what else changes)

A new entry or a new Skills line touches the tailoring code and its tests. Check each point; read `jobhunter/tailor/` and the tests first (workflow rule: tests for workflow changes).

1. **Parsing** (`tailor/snippet_bank.py`): entries are found by the macros `\resumeProjectHeadingFourItemResearch` and `\resumeSubheading`, bullets by `\resumeItem`, the date range from the heading. Commented-out entries are ignored. Keep the macros and the four-argument heading exactly as in the other entries.
2. **Entry counts in tests.** `tests/test_tailor.py::test_parse_blocks` and `tests/test_cv_base_fr.py::test_same_number_of_entries` hard-code the number of projects, experiences and Skills lines. Update them in the same change. The French master must mirror the English one: same entries, same bullets per entry, same end dates, same number of Skills lines (`tests/test_cv_base_fr.py`).
3. **The conditional Computer Vision line.** The Skills line named `Computer Vision \& Medical Imaging` (alias `Computer Vision` in the one-page master; French `Vision par ordinateur et imagerie médicale` and `Vision par ordinateur`) is dropped for a job with no vision signal (`engine.py`: `_CONDITIONAL_SKILL_CATEGORY`, `_CONDITIONAL_SKILL_ALIASES`, `_CONDITIONAL_MAX_SCORE = 25`; without the LLM, dropped unless its keyword tags overlap the job). Never merge it with another line and never rename it: the match is on the exact name, and tests check it (`tests/test_tailor.py` lines about the conditional category, `tests/test_tailor_fr.py`). Moving vision tools into that line (OpenCV, Open3D) hides them for non-vision jobs, which is intended.
4. **Fixed and main Skills lines.** `Languages` is the last line and is never trimmed; the first line (Programming & Tools) is trimmed last (`engine.py`, `fit.py`). The automatic fit removes the lowest-scored Skills items, at least 2 per line.
5. **Matching vocabulary** (`snippet_bank.VOCAB`). When a project brings a new field, add its terms in English and French so the keyword fallback (used when the LLM is unavailable) can tag the entry and the Skills lines. Add a test in the style of `tests/test_tailor.py` (`terms_in`). Terms are matched on a leading word boundary plus prefix, so avoid very short tokens.
6. **Presets.** `templates/general_briefs.yaml` pins entries by name for `tailor-general`. A new entry is not pinned by default; ask the owner whether a preset should show it.
7. **Existing tailored CVs** under `data/cv/` keep the old text until they are re-tailored.
8. **Render and look.** Tailor one real job on each master and view the pages. Two-page: `engine.tailor_tex(job, ...)` then `engine.compile_tex`. One-page: `engine._draft(job, None, None, "AI", "en", pages=1)` then `engine._fit_cv(draft, out_dir, "cv")` (its `FitResult.tex` is the fitted CV; compile it to get the PDF); set `engine.provider.available = lambda: False` to avoid a model call. The one-page master alone compiles to two pages by design; only the fitted CV must be one page. Check that the heading and the dates do not collide: the first Legal RAG title ("... French Labour Law and GDPR", about 65 characters) ran into its dates; keep titles near the length of the Job Hunter title (about 58 characters or fewer).
9. **Tests to run:** `tests/test_tailor.py`, `test_cv_base_fr.py`, `test_tailor_fr.py`, `test_page_fit.py`, `test_courses.py`, then the full suite: `PATH="/Library/TeX/texbin:$PATH" python -m pytest -q --ignore=tests/test_ats_discovery.py`. Also tailor one real job with the new masters and look at the rendered pages.

## Interview card (not on the CV)

For each bullet: the question a skeptical reader would ask ("how do you know the citation is real?", "why not a reranker?") and a one-sentence answer the owner can say. The owner's live technical interviews walk through anything on the page.

## Done when

Ledger saved; coverage table shown; block in the four masters; sync test and the project tests pass; two-page and one-page PDFs render at the right page count; the Phase 8 regression run is done or deferred with the owner's agreement; Skills changes approved before being written; nothing committed. At the end, ask the owner how to commit: the masters, `tests/`, `snippet_bank.py`, the workflow doc and the skill folder (`.claude/` is untracked), together or separately.

## Worked example

`references/legal-rag-example.md`: the Legal RAG block, its ledger, gaps and interview cards.
