"""Which technical terms do French postings keep in English? Counts in the owner's French postings.

    python .claude/skills/cv-project-block/scripts/french_terms.py

For each concept: postings using the English term vs a French equivalent. Where the English term
wins or ties, keep it in the French CV; where the French one clearly wins, translate it.
Run from the repo root with the jobhunter conda env (see CLAUDE.md). Edit PAIRS for the project.
"""
import re

from jobhunter import db

# concept: (English pattern, French pattern)
PAIRS = {
    "retrieval": (r"\bretrieval\b|\bretriever", r"recherche d'information|recherche sémantique|recherche documentaire|récupération"),
    "RAG": (r"\brag\b", r"génération augmentée"),
    "embeddings": (r"embedding", r"plongement|représentations? vectorielles?"),
    "reranking": (r"re-?rank", r"reclassement|ré-?ordonnancement"),
    "chunking": (r"chunk", r"découpage|segmentation en"),
    "hybrid search": (r"hybrid search|hybrid retrieval", r"recherche hybride"),
    "vector database": (r"vector (database|db|store)|pgvector|qdrant|pinecone|weaviate", r"base de données vectorielle|base vectorielle"),
    "guardrails": (r"guardrail", r"garde-fou"),
    "hallucination": (r"hallucination", r"hallucination"),
    "evaluation set": (r"evaluation set|test set|golden set|ground truth", r"jeu d'évaluation|jeu de test|jeu de données d'évaluation|vérité terrain"),
    "monitoring": (r"monitoring", r"supervision|surveillance"),
    "LLM-as-a-judge": (r"llm[- ]as[- ]a[- ]judge|llm judge", r"llm juge|modèle juge"),
    "fine-tuning": (r"fine-?tun", r"affinage|ajustement fin|réentraînement"),
    "prompt engineering": (r"prompt engineering|prompting", r"ingénierie de prompt|ingénierie des prompts|conception de prompts"),
    "pipeline": (r"pipeline", r"chaîne de traitement|flux de traitement"),
    "benchmark": (r"benchmark", r"banc d'essai|étalonnage"),
    "faithfulness": (r"faithfulness|groundedness", r"fidélité|ancrage"),
    "agentic": (r"agentic|agents?\b", r"agentique"),
    "deployment": (r"\bdeployment\b", r"déploiement|mise en production"),
    "latency": (r"\blatency\b", r"latence"),
}


def main():
    with db.connect() as conn:
        rows = [r["d"] for r in conn.execute(
            "SELECT lower(description) d FROM jobs WHERE language = 'fr' AND length(description) > 300")]
    print(f"{len(rows)} French postings\n")
    print(f"{'concept':20} {'English term':>13} {'French term':>12}  verdict")
    for concept, (en, fr) in PAIRS.items():
        a = sum(bool(re.search(en, r)) for r in rows)
        b = sum(bool(re.search(fr, r)) for r in rows)
        if a + b == 0:
            verdict = "no data"
        elif a >= b:
            verdict = "keep English"
        elif b >= 2 * max(a, 1):
            verdict = "translate"
        else:
            verdict = "either"
        print(f"{concept:20} {a:13d} {b:12d}  {verdict}")


if __name__ == "__main__":
    main()
