"""Share of the user's target postings that mention each term, and whether a draft uses it.

    python .claude/skills/cv-project-block/scripts/keyword_coverage.py [--text draft.txt]

Run from the repo root with the jobhunter conda env (see CLAUDE.md). Targets are the tracked
postings with a rule score of 40 or more, and the ones already applied to or CV-ready.
Edit TERMS to the project's field: only terms the project truly did belong in the CV.
"""
import argparse
import re

from jobhunter import db

TERMS = {
    "RAG": r"\brag\b|retrieval[- ]augmented",
    "agents": r"\bagents?\b|agentic",
    "embeddings": r"embedding",
    "vector database": r"vector (database|db|store|search)|pgvector|qdrant|pinecone|weaviate|milvus|faiss|chroma",
    "hybrid search": r"hybrid (search|retrieval)|\bbm25\b",
    "reranking": r"re-?rank",
    "LLM evaluation": r"(llm|rag|model)s? evaluation|evaluat(e|ing|ion) (of )?(llm|rag|model)|\bevals?\b|llm[- ]as[- ]a[- ]judge",
    "LLM-as-a-judge": r"llm[- ]as[- ]a[- ]judge|llm judge",
    "guardrails": r"guardrail",
    "hallucination": r"hallucinat",
    "citations / grounding": r"citation|grounded|groundedness|faithfulness",
    "prompt engineering": r"prompt engineering|prompting",
    "fine-tuning": r"fine-?tun",
    "LangChain / LlamaIndex": r"langchain|llamaindex|llama-index|langgraph",
    "FastAPI": r"fastapi",
    "PostgreSQL": r"postgres",
    "Docker": r"docker",
    "CI/CD": r"ci/cd|\bci\b|github actions|gitlab ci",
    "Kubernetes": r"kubernetes|\bk8s\b",
    "cloud (AWS/GCP/Azure)": r"\baws\b|\bgcp\b|google cloud|azure",
    "observability / monitoring": r"observab|monitoring|tracing|langsmith|langfuse|opentelemetry",
    "privacy / GDPR": r"gdpr|rgpd|privacy",
}


def share(rows, pattern):
    return sum(bool(re.search(pattern, r)) for r in rows) / max(len(rows), 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", help="draft (bullets and skills) to check against the terms")
    args = ap.parse_args()
    draft = open(args.text, encoding="utf-8").read().lower() if args.text else None
    with db.connect() as conn:
        targets = [r["d"] for r in conn.execute(
            "SELECT lower(description) d FROM jobs WHERE score >= 40 AND filtered = 0 AND length(description) > 300")]
        applied = [r["d"] for r in conn.execute(
            "SELECT lower(description) d FROM jobs j JOIN applications a ON a.job_id = j.id "
            "WHERE a.status IN ('applied','responded','interview','cv_ready') AND length(description) > 300")]
    print(f"targets: {len(targets)} postings; applied or CV-ready: {len(applied)}\n")
    print(f"{'term':28} {'targets':>8} {'applied':>8}" + ("  in draft" if draft else ""))
    for term, p in sorted(TERMS.items(), key=lambda kv: -share(targets, kv[1])):
        line = f"{term:28} {100 * share(targets, p):7.1f}% {100 * share(applied, p):7.1f}%"
        if draft:
            line += "  " + ("yes" if re.search(p, draft) else "-")
        print(line)


if __name__ == "__main__":
    main()
