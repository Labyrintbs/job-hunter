## Explication

**Réponse courte.** Le cross-encoder lit la question et le document ensemble, donc il est plus précis ; mais il est plus lent, donc on ne l'utilise que pour re-classer un petit nombre de candidats.

**Bi-encoder.** Le même Transformer encode chaque texte seul, ce qui donne un vecteur (par exemple de dimension 384 ou 768). Le score est la similarité cosinus entre le vecteur de la question et celui du document. Les vecteurs des documents sont calculés une seule fois à l'avance et rangés dans un index. À chaque requête : un passage dans le modèle (pour la question) plus une recherche de voisins approchés, soit quelques millisecondes même sur un million de documents.

**Cross-encoder.** L'entrée contient les deux textes : `[CLS] question [SEP] document [SEP]`. L'attention relie chaque mot de la question à chaque mot du document, à toutes les couches. Une petite couche linéaire posée sur le vecteur de `[CLS]` donne un score. Rien ne peut être calculé à l'avance, car le score dépend du couple : il faut un passage de modèle par couple (question, document).

**Ordres de grandeur (illustration).** Avec un million de documents et environ 5 ms par passage, un cross-encoder sur tout le corpus demande environ 5 000 s par requête : impossible. Sur les 50 meilleurs candidats du bi-encoder : environ 0,25 s.

**Pourquoi plus précis.** Le bi-encoder doit résumer tout le document en un vecteur sans connaître la question. Le cross-encoder compare mot à mot. Exemple : un paragraphe parle d'un préavis de 1 mois (démission) et de 2 mois (licenciement). Pour « préavis de licenciement ? », le cross-encoder peut choisir la bonne partie.

**Entraînement (deux étapes).** (1) Pré-entraînement : le modèle de base apprend la langue sur un énorme volume de texte ; il ne sait pas encore ce qu'est un passage pertinent. (2) Fine-tuning de pertinence : des triplets (question, passage, étiquette), par exemple MS MARCO, avec des négatifs difficiles pris dans les résultats d'un BM25 ou d'un bi-encoder. Perte la plus simple : entropie croisée binaire. Sans la seconde étape, les scores sont aléatoires. Le bi-encoder aussi s'entraîne, par apprentissage contrastif. Le score d'un cross-encoder sert à classer pour une même question ; comparer deux scores de questions différentes n'a pas de sens.

**En pratique.** On utilise un re-ranker déjà entraîné (par exemple `cross-encoder/ms-marco-MiniLM-L-6-v2`, `BAAI/bge-reranker-v2-m3` qui est multilingue, ou l'API Rerank de Cohere ; vérifier les versions actuelles). Pour des documents français, choisir un modèle multilingue. Fine-tuner soi-même seulement si le domaine est très spécifique et si l'on a des paires étiquetées. Alternative sans fine-tuning : un LLM qui note chaque passage (plus lent et plus coûteux).

**Quand l'ajouter.** Un RAG avec seulement un bi-encoder est normal ; le re-ranking est une étape optionnelle. Symptôme qui le justifie : le bon passage est dans le top 20-50 mais pas dans les 3-5 premiers (Recall@50 bon, Recall@5 ou MRR faibles). Si le bon passage n'est pas dans le top 50, un re-ranker ne sert à rien : améliorer d'abord la recherche initiale (découpage, modèle d'embeddings, recherche hybride). Coûts : latence supplémentaire (un passage par candidat, lent sur CPU) et un modèle de plus à héberger ou une API payante.

**Pourquoi les autres options sont fausses.** « Plus rapide que le bi-encoder » : c'est l'inverse. « Sans GPU » : c'est un Transformer, plus coûteux. « Remplace la recherche initiale » : trop lent sur tout le corpus, il s'ajoute après.

**Piège.** Le re-ranking ne retrouve pas un document absent des k candidats : si le bon document n'est pas dans le top 50, le cross-encoder ne le voit jamais.

## À retenir

- Bi-encoder : chaque texte encodé seul en vecteur, documents précalculés, très rapide, moins précis.
- Cross-encoder : question et document lus ensemble, un score par couple, plus précis, trop lent pour tout le corpus.
- Schéma usuel : bi-encoder (top 50) puis cross-encoder (re-classement), puis les 3-5 meilleurs passages vont au LLM.
- Le cross-encoder doit être entraîné (pré-entraînement puis fine-tuning de pertinence) ; on utilise en général un modèle déjà entraîné, multilingue pour le français.
- Le re-ranking est optionnel : on l'ajoute si l'évaluation montre que le bon passage est dans le top 50 mais pas en tête.

## Questions et réponses

**Q :** Le cross-encoder a-t-il besoin d'un pré-entraînement pour donner un score ?
**R :** Oui, et même de deux étapes : pré-entraînement sur la langue, puis fine-tuning sur des paires (question, passage, étiquette). Sans la seconde, les scores sont aléatoires. Le bi-encoder s'entraîne aussi (apprentissage contrastif).

**Q :** Est-il courant d'utiliser un cross-encoder, alors que mon projet de RAG n'utilise qu'un bi-encoder ?
**R :** Un RAG avec seulement un bi-encoder est normal. Le re-ranking est une étape optionnelle fréquente en production et un sujet classique d'entretien. On l'ajoute si la mesure le justifie. En entretien : dire honnêtement « j'utilise un bi-encoder ; je connais le re-ranking et je l'ajouterais si mon évaluation montrait que le bon passage est dans le top 50 mais pas en tête ». Expérience utile : essayer un re-ranker multilingue sur le top 50 et comparer MRR et Recall@5 avant et après.

## Vocabulaire

| français | anglais | définition |
|---|---|---|
| re-classement | re-ranking | second tri, plus précis, des meilleurs candidats |
| voisins approchés | approximate nearest neighbours (ANN) | recherche rapide des vecteurs les plus proches |
| pré-entraînement | pre-training | apprentissage de la langue sur un grand volume de texte |
| affinage | fine-tuning | entraînement supplémentaire sur une tâche précise |
| négatifs difficiles | hard negatives | mauvais exemples proches du sujet, donc difficiles à écarter |
| apprentissage contrastif | contrastive learning | rapproche les vecteurs d'un bon couple, éloigne les autres |
| perte | loss | valeur que l'entraînement cherche à diminuer |

## Corrections de français

- a besoin de pre-training -> a besoin d'un pré-entraînement
- llm-04? -> llm-04 ?
- Mais c'est courant d'utiliser cette méthode de cross-encoder parce que dans mon projet de RAG, j'utilise plutôt le bi-encoder -> Est-ce courant d'utiliser un cross-encoder ? Dans mon projet de RAG, j'utilise plutôt un bi-encoder.
