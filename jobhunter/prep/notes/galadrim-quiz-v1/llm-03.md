## Explication

**Réponse courte.** La recherche hybride (*hybrid search*) combine une recherche par mots-clés (BM25) et une recherche vectorielle (embeddings), puis fusionne les deux classements.

**Pourquoi combiner.** Les mots-clés (BM25) retrouvent les termes exacts : noms propres, codes, numéros d'article (« L1234-5 »), sigles. Les vecteurs retrouvent le sens : un document qui dit « rupture du contrat » répond à une question sur la « résiliation ». Chaque méthode comble les faiblesses de l'autre.

**BM25 en bref.** Fonction de classement lexicale, sans entraînement : pour une requête et un document, un score fondé sur l'IDF (rareté du mot dans le corpus), le TF corrigé (occurrences dans le document, avec saturation) et la longueur du document. Détails et formules : voir la note de llm-10.

**Comment fusionner.** Les deux méthodes donnent des scores qui n'ont pas la même échelle (un score BM25 n'est pas un cosinus), donc on fusionne plutôt les rangs. La méthode courante est RRF (*Reciprocal Rank Fusion*) : un document reçoit, pour chaque classement où il apparaît, 1 / (k + rang), avec k = 60 couramment ; on additionne puis on trie. Exemple : un document 1er en BM25 et 3e en vecteurs obtient 1/61 + 1/63 = 0,0323.

```
score_RRF(d) = somme sur chaque classement i de  1 / ( k + rang_i(d) ),   k = 60 couramment
```

**Pourquoi les autres choix sont faux.** SQL et cache : c'est une optimisation de vitesse, pas une recherche. Deux modèles de langage qui répondent : c'est un ensemble de modèles, pas une recherche hybride. Texte et images : c'est de la recherche multimodale, un autre sujet.

**Dans notre cas (RAG juridique).** Les références d'articles se retrouvent par BM25 ; les questions en langage courant par les embeddings ; la fusion donne un meilleur rappel que chacune seule. On peut ensuite re-classer les premiers résultats avec un cross-encoder (voir la note de llm-04).

## À retenir

- Hybride = mots-clés (BM25) + vecteurs (embeddings), puis fusion des classements.
- Mots-clés : termes exacts ; vecteurs : sens.
- Fusion courante : RRF sur les rangs, pas sur les scores.
- Phrase d'entretien : « Hybrid search runs BM25 and vector search in parallel and merges the two rankings, for example with reciprocal rank fusion, so exact terms and semantic matches are both retrieved. »

## Questions et réponses

**Q :** Que combine la recherche hybride, et quel est le rôle de BM25 ?
**R :** BM25 (mots-clés) et les embeddings (sens) ; BM25 apporte les mots exacts, les embeddings les synonymes et le sens.

## Vocabulaire

| français | anglais | définition |
|---|---|---|
| recherche hybride | hybrid search | mots-clés et vecteurs combinés |
| recherche par mots-clés | keyword search | recherche de mots exacts (BM25) |
| recherche vectorielle | vector search | recherche par similarité d'embeddings |
| fusion par rangs réciproques | reciprocal rank fusion (RRF) | somme de 1 / (k + rang) sur chaque classement |
| classement | ranking | liste ordonnée de résultats |

## Corrections de français

- ok tu peux enregistrer tous les note pour le llm-rag part -> ok, tu peux enregistrer toutes les notes pour la partie llm-rag
- on peut continue des tests suivants -> on peut continuer avec les tests suivants
