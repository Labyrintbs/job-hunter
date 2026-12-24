## Explication

**Réponse courte.** Vraies : BM25 classe les documents selon la fréquence des mots de la requête (0), il ne demande aucun entraînement (2) et il tient compte de la longueur du document (3). Fausse : il ne trouve pas un document qui n'emploie que des synonymes (1), car il compare des mots exacts.

**Définition précise.** BM25 (Okapi BM25) est une fonction de classement lexicale : pour une requête et un document, elle renvoie un score de pertinence ; on trie les documents par score décroissant. Elle compare des mots exacts, ignore l'ordre des mots (sac de mots, *bag of words*), se calcule à partir de statistiques du corpus (nombre de documents, longueur moyenne, nombre de documents contenant chaque mot) et n'a aucun entraînement. Elle vient du modèle de recherche probabiliste de Robertson et collègues et du système Okapi (City University, Londres).

**Le nom.** « BM » = *Best Match*. Le « 25 » n'est pas expliqué par des sources fiables (un blog parle de « 25e itération », non confirmé) : ne pas l'affirmer. Fait établi : BM15 (b = 0, sans normalisation de longueur) et BM11 (b = 1, normalisation complète) sont des cas limites de la même famille.

**Trois signaux par mot de la requête.**
1. IDF (*inverse document frequency*, fréquence inverse de document) : rareté du mot dans tout le corpus ; même valeur pour tous les documents.
2. TF (*term frequency*, fréquence du terme) : nombre d'occurrences du mot dans le document ; BM25 le corrige par une saturation.
3. Normalisation par la longueur : une occurrence dans un long document compte moins.

Score du document = somme, sur les mots de la requête, de IDF(mot) × TF corrigé(mot, document). Le produit est voulu : un mot présent partout (IDF proche de 0) ne contribue presque pas, même répété 50 fois ; un mot rare contribue beaucoup dès une occurrence.

**Formules** (N documents, n(q) documents contenant le mot q, f(q,D) occurrences dans D, |D| longueur de D, avgdl longueur moyenne) :

```
IDF(q)      = ln( 1 + (N - n(q) + 0,5) / (n(q) + 0,5) )
TF corrigé  = f * (k1 + 1) / ( f + K_D )
K_D         = k1 * ( 1 - b + b * |D| / avgdl )
score(D,Q)  = somme sur q de IDF(q) * TF corrigé(q, D)
```

Réglages : k1 (environ 1,2 à 2) commande la saturation ; b (0 à 1, souvent 0,75) commande la pénalité de longueur. b = 0 : K_D = k1, aucune pénalité (BM15). b = 1 : K_D = k1 * |D|/avgdl, pénalité complète (BM11).

**IDF en chiffres** (N = 1000) : mot dans 1 document : 6,50 ; dans 10 : 4,56 ; dans 100 : 2,30 ; dans 500 : 0,69 ; dans 900 : 0,11 ; dans 1000 : 0,00.

**Saturation** (document de longueur moyenne, k1 = 1,5, donc K_D = 1,5 et TF = f * 2,5 / (f + 1,5)) :

| f | 1 | 2 | 5 | 10 | 50 | 1000 |
|---|---|---|---|---|---|---|
| contribution | 1,00 | 1,43 | 1,92 | 2,17 | 2,43 | 2,50 |

Limite : quand f est très grand, f + K_D vaut à peu près f, donc le TF tend vers k1 + 1 = 2,5. Avec le TF brut (le simple compte), 1000 occurrences compteraient 1000 fois plus.

**Longueur** (f = 1, k1 = 1,5, b = 0,75 ; r = |D| / avgdl ; K_D = 1,5 * (0,25 + 0,75 * r)) :

| r | 0,5 | 1 | 2 | 4 |
|---|---|---|---|---|
| K_D | 0,94 | 1,50 | 2,63 | 4,88 |
| contribution | 1,29 | 1,00 | 0,69 | 0,43 |

**Exemple complet.** Requête « résiliation contrat », 4 documents, longueur moyenne 11,25, k1 = 1,5, b = 0,75. IDF(résiliation) = 0,693 (dans 2 documents sur 4) ; IDF(contrat) = 0,357 (dans 3 sur 4). Document D1 « résiliation du contrat de travail » (5 mots) : K = 0,875, TF corrigé = 2,5 / 1,875 = 1,333 ; contributions 0,693 × 1,333 = 0,924 et 0,357 × 1,333 = 0,476 ; score 1,40.

| Document | Longueur | Score | Pourquoi |
|---|---|---|---|
| D1 « résiliation du contrat de travail » | 5 | 1,40 | court, les deux mots |
| D3 (long texte, 3 fois « contrat ») | 29 | 0,83 | les deux mots, mais pénalisé par la longueur |
| D2 « contrat » répété 6 fois | 6 | 0,77 | mot peu rare, répétition saturée, « résiliation » absent |
| D4 « recette de cuisine au chocolat » | 5 | 0 | aucun mot de la requête |

**Ce que BM25 fait.** Retrouver des mots exacts (noms propres, codes, numéros d'article, sigles) là où les embeddings sont faibles ; fonctionner sans entraînement ; être rapide grâce à l'index inversé (pour chaque mot, la liste des documents qui le contiennent) ; tenir compte de la fréquence et de la longueur.

**Ce qu'il ne fait pas.** Comprendre les synonymes (un document qui dit « rupture » n'est pas trouvé par « résiliation ») ou le sens ; gérer seul accents, pluriels et conjugaisons (il faut une tokenisation et une racinisation adaptées à la langue). Ce n'est ni un modèle de langage, ni un embedding, ni une probabilité : le score n'a pas de valeur absolue, il compare des documents pour une même requête. Il retrouve des documents, il ne génère rien.

**Pourquoi chaque option de llm-10.** (0) vraie : le score augmente avec la fréquence des mots de la requête (avec saturation). (1) fausse : un document qui n'emploie que des synonymes n'a aucun mot commun avec la requête, donc score 0. (2) vraie : c'est une formule, pas un modèle appris. (3) vraie : le paramètre b normalise par la longueur.

## À retenir

- BM25 = fonction de classement lexicale, sans entraînement, qui note un document pour une requête.
- Score = somme sur les mots de la requête de IDF (rareté dans le corpus) × TF corrigé (insistance du document, saturée, normalisée par la longueur).
- Le TF corrigé est plafonné par k1 + 1 ; b règle la pénalité de longueur (b = 0 : BM15, b = 1 : BM11).
- Il retrouve les mots exacts mais pas les synonymes : on le combine avec des embeddings (recherche hybride).
- Phrase d'entretien : « BM25 is a lexical ranking function: for a query and a document it computes a relevance score from term frequency, inverse document frequency and document length, with no training. It ranks by exact word matches, so it can't handle synonyms, which is why I pair it with embeddings. »

## Questions et réponses

**Q :** Explique le principe de BM25, je ne suis pas sûr.
**R :** Il compte les mots de la requête dans chaque document avec trois corrections : mot rare plus important (IDF), répétition de moins en moins utile (saturation), long document pénalisé (longueur).

**Q :** D'où vient le nom BM25 ? Est-ce la 25e variante ?
**R :** « BM » veut dire *Best Match*. Je n'ai pas trouvé de source fiable pour le « 25 » : mon affirmation « 25e variante » n'était pas vérifiée et je l'ai retirée.

**Q :** Le lien entre TF et IDF n'est pas clair.
**R :** Deux questions distinctes : l'IDF dit si le mot est rare dans toute la collection (même valeur pour tous les documents) ; le TF dit combien le document insiste sur ce mot. On les multiplie, puis on additionne sur les mots de la requête.

**Q :** C'est quoi précisément BM25 ?
**R :** Une fonction de classement lexicale, sans entraînement, qui renvoie un score de pertinence pour une requête et un document (voir la définition précise).

## Vocabulaire

| français | anglais | définition |
|---|---|---|
| fonction de classement | ranking function | formule qui note chaque document pour une requête |
| lexical | lexical | basé sur les mots exacts, pas sur le sens |
| sac de mots | bag of words | on compte les mots, l'ordre est ignoré |
| fréquence du terme (TF) | term frequency | nombre d'occurrences du mot dans le document |
| fréquence inverse de document (IDF) | inverse document frequency | rareté du mot dans tout le corpus |
| saturation | saturation | plafonnement de l'effet des répétitions |
| normalisation par la longueur | length normalization | pénalité pour les longs documents |
| index inversé | inverted index | pour chaque mot, la liste des documents qui le contiennent |
| racinisation | stemming | ramener un mot à sa racine (« résiliations » vers « résili ») |
| recherche hybride | hybrid search | mots-clés (BM25) et vecteurs fusionnés |

## Corrections de français

- explique-moi le principe de BM25 où je suis pas sûr -> explique-moi le principe de BM25 dont je ne suis pas sûr
- la part de llm est finie -> la partie llm est finie
- c'est quou le BM25 -> c'est quoi BM25
- explique-moi plus sur ce statement -> explique-moi davantage cette phrase
- de plus des tf et lien avec idf n'est pas claire -> de plus, le TF et son lien avec l'IDF ne sont pas clairs
- Pour des formulaire utilise le latex -> pour les formules, utilise LaTeX
- donc c'est quoi précisement le BM25 -> donc c'est quoi précisément BM25
