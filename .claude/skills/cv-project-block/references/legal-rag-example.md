# Worked example: Legal RAG (draft awaiting the owner's final approval)

Project: `/Users/tuboshu/Downloads/legal-rag-eval-fr` (public GitHub repo, live demo droit.hongmingfang.fr). Handoff: `docs/handoff/cv_project_story.md`. Decisions made with the owner: no mention of AI assistance; live demo link in the description line (not the repo link); newest project, dates 10/2026 -- 11/2026.

## The block (two-page master)

```latex
\resumeProjectHeadingFourItemResearch
{\textbf{Legal RAG: Cited Question Answering on French Labour Law and GDPR}}{10/2026 -- 11/2026}
{Personal Project}{Paris, France}

\projectdesc{Question-answering service on French labour law and the GDPR that cites its sources and refuses when the law does not answer. Live demo: \href{https://droit.hongmingfang.fr}{droit.hongmingfang.fr}}
\resumeItemListStart
  \resumeItem{Indexed 12,136 chunks with bge-m3 embeddings in PostgreSQL/pgvector and built a 130-question evaluation set to compare about 14 retrieval options (hybrid search, reranking, chunking). The chosen dense search reaches Recall@10 0.865 and nDCG@10 0.746, while keyword search and rerankers brought no clear gain.}
  \resumeItem{Built a RAG answer engine with three hallucination guardrails (weak-retrieval refusal, model refusal, citation check) and citations tied to numbered legal units that show stored law text. An LLM-as-a-judge validated on hand labels rated 86\% of claims supported by their cited passage (faithfulness), and 47 of 50 answers cited the correct article.}
  \resumeItem{Deployed it as a public bilingual (French/English) service on a VPS with Docker, CI quality checks, request tracing and monitoring, usage limits and a daily cost cap.}
\resumeItemListEnd
```

One-page master (one bullet, no description line):

```latex
\resumeItem{Built a cited-answer RAG service on French labour law and the GDPR (live demo: \href{https://droit.hongmingfang.fr}{droit.hongmingfang.fr}): chose dense bge-m3 search in PostgreSQL/pgvector among about 14 options on a 130-question evaluation set (Recall@10 0.865, nDCG@10 0.746), added guardrails and citation checks (86\% of claims supported), and deployed it publicly with Docker.}
```

Measured 2026-11-30 (`scripts/lengths.py`): two-page block 146 words (DiliTrust 180, Job Hunter 179), longest bullet 52 (peer maximum 53); one-page bullet 43 words.

## Claim ledger

| Claim | Source in the repo | Status |
|---|---|---|
| 12,136 chunks, bge-m3 | README, `EXPERIMENT.md` | verified |
| 130-question evaluation set | `docs/decisions/0003-step-0b-decisions.md` row 19 | verified |
| about 14 retrieval options | the 14 rows of the ablation table in `docs/stage_0c_summary.md` | verified |
| Recall@10 0.865, nDCG@10 0.746 (held-out half) | `EXPERIMENT.md:432`, `docs/stage_0c_summary.md` | verified |
| keyword search and rerankers no clear gain | `stage_0c_summary.md` (keyword alone -0.190; fused no gain; the Qwen reranker passed on dev, not on test: +0.019 [-0.063, +0.101], figure from the handoff) | verified (test figure from the handoff) |
| three guardrails: threshold 0.55, model refusal, code citation check | `docs/stage_0d_summary.md`, `src/legalrag/answering/answer.py` (`refused_by_model`, `invalid_citation`) | verified; the claim judge runs offline only (`evaluation/`) |
| 86% of 195 claims supported; 47 of 50 cite a gold article | `EXPERIMENT.md:516-517`, `stage_0d_summary.md` | verified |
| judge validated on 49 hand-labelled claims | `stage_0d_summary.md` | verified |
| public bilingual service; VPS; Docker | README, `OPERATIONS.md`, live site HTTP 200 on 2026-11-30 | verified |
| CI quality checks | `.github/workflows/ci.yml`, decision `0007` | verified; the CI fails a run but blocks nothing (no branch protection) and replays recorded model replies |
| request tracing, monitoring, limits, cost cap | decisions `0006`, `0008`, `OPERATIONS.md` (0.10 USD a day) | verified |
| 976 tests | not found in any document | unverified, left out |

## Gaps (for cover letters)

Agents (52% of target postings), cloud AWS/GCP/Azure (33%), Kubernetes (15%): none in this project.

## Interview cards

- "How do you know a citation is real?" The model returns ids of numbered legal units; code drops ids that do not exist; the text shown is the stored text of those units, never model-written.
- "Why no reranker?" On the dev half one reranker passed the rule fixed in advance; on the test half the gain was within noise, and a reranker costs tens of seconds per question on CPU (36 to 91 s per the handoff; the `EXPERIMENT.md` matrix confirms 77.2 s for one setup).
- "What does 86% supported mean?" A strict LLM judge, validated against 49 claims labelled by hand, says the cited passage backs the claim; it flags about a quarter of good claims, so 86% is a lower bound.
- "What does the CI protect?" Code changes: retrieval metrics must stay above floors and the answer path must reproduce recorded outcomes. It does not see a model or prompt change.
