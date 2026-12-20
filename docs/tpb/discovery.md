# Découverte et vérification des TPB

## Utilisation

1. Activer **TPB Assembly** dans les paramètres. Pour examiner une seule série, ouvrir sa fiche puis **Boundaries → Discover TPBs now**. Aucun JSON ni ISBN initial n’est requis. Pour le suivi des séries standard surveillées, activer **Automatically discover TPB boundaries**.
2. Laisser la recherche travailler en arrière-plan. Le compteur indique les ISBN vérifiés et les recherches restantes. Le total peut augmenter à mesure que de nouveaux ISBN apparaissent. On peut quitter la fiche, la rouvrir ou continuer à sélectionner des issues.
3. Ouvrir **Suggestions to review** pour examiner les éditions non confirmées et les corrections, une à la fois. **Approve** charge uniquement cette proposition dans le brouillon, **Edit** permet de modifier ses issues et **Reject / Keep current** mémorise le refus. Une proposition ne réserve pas les issues et ne modifie pas la bibliothèque. **Preview changes → Confirm and save boundaries** enregistre les choix. Les avertissements techniques restent sous **Discovery details**. Un livre marqué **Awaiting explicit contents** a une fiche bibliographique mais pas encore de sommaire exploitable.
4. Pour rechercher une issue manquante, utiliser sa loupe ou celle du groupe. Une correspondance nouvellement trouvée par la loupe demande confirmation. Le résultat indique aussi les refus, par exemple un saut manuel, une date future, plusieurs séries homonymes ou l’absence de fournisseur. En cas d’ambiguïté, renseigner l’identifiant exact de l’issue dans **Boundaries**.
5. Pour récupérer des limites supprimées, relancer explicitement **Discover TPBs now**. Les ISBN antérieurs servent de pistes. La reconstruction dépend toujours des données disponibles. Une suppression survenue pendant la recherche reste prioritaire.

Une fiche déjà affectée par de fausses mentions **Pending Catalogue** peut être rouverte directement. La lecture résout les références certaines sans écriture. Le traitement de fond enregistre ces réparations. Il est inutile de supprimer les limites pour lancer ce rapprochement.

## Résultats de l’audit

| Problème constaté | Cause et correction |
| --- | --- |
| Des issues possédées apparaissent en attente | Le texte de la série incluait parfois son année ou son numéro de volume. Le résolveur des références nommées excluait la série principale. La découverte, la fiche et la recherche partagent désormais les mêmes règles d’identité. |
| Faux libellé **Multi-series** | Une référence sans identifiant suffisait à déclencher le libellé. Deux identifiants de séries locales distincts sont maintenant nécessaires. |
| Une loupe ne trouve pas le crossover | La recherche externe exigeait un préfixe commun avec le titre principal et négligeait certaines correspondances locales. Le catalogue local, l’instantané Comic Vine disponible puis la recherche explicite du fournisseur sont consultés dans cet ordre. |
| Résultats variables après suppression | Les anciens plafonds et la première page de certains catalogues limitaient les recherches. Le moteur garde les ISBN, sépare les suppressions volontaires des nouvelles découvertes et reprend les pages en attente. |
| Avertissements obsolètes | Les rapports enregistrés reflétaient l’ancien état des références. La fiche recalcule les avertissements à partir des associations courantes. Une panne secondaire ou une couverture de faible résolution reste un diagnostic. |
| Corrections propres à une série | Les données d’exception ont été retirées du moteur. Les preuves des éditions imprimées sont extraites par ISBN au moyen de la même logique pour toutes les séries. |

## Sources et niveau de confiance

- Les ISBN du plan, les métadonnées Comic Vine déjà présentes dans Pullbox, les recherches Open Library et Google Books, les liens Wikipedia et les titres apparentés de Penguin Random House fournissent des pistes. Un ISBN seul ne confirme aucun sommaire.
- Les fiches anglaises de Penguin Random House Comics et de ses catalogues associés servent à identifier les brochés. Le moteur vérifie le titre, le numéro de volume lorsqu’il existe, l’éditeur, le format, la date et l’ISBN, et écarte les éditions spéciales reconnues. Pour DC, un sommaire manquant peut venir de la fiche éditeur si le titre, le volume, la série, son année et la date de parution correspondent. La couverture proposée par ISBN passe par la validation de couverture existante.
- Le moteur confronte les listes entières, dans l’ordre déclaré. Une note explicite du Grand Comics Database correspondant à l’ISBN, au volume, au titre et à l’année peut fournir une proposition à vérifier. Les listes contradictoires restent à examiner. Les tableaux structurés Wikipedia et les éditions Open Library seules restent des estimations.
- Une année de début explicite, une fiche de la série confirmée, une édition déjà identifiée ou des crédits et dates concordants permettent de rattacher un volume à une série. Les crédits des issues citées permettent de reconnaître un changement de scénariste sur une série longue. Un numéro de volume de série isolé demande un alias confirmé ou une année concordante. Les annuals et specials restent distincts des numéros ordinaires.
- Aucun numéro n’est déduit de la pagination du livre ou des recueils voisins. Les sommaires partiels, les extraits, les séries impossibles à distinguer et les numéros non pris en charge peuvent nécessiter une intervention. Une série peut contenir plusieurs événements sans numéro. Si deux brochés revendiquent le même numéro officiel dans la série principale, le conflit reste à examiner.

## Recueils sans numéro et événements

### Recherche ciblée par ISBN

Dans **Boundaries → Add TPB**, saisir l’ISBN-10 ou ISBN-13 de l’édition puis **Find contents by ISBN**. La recherche examine uniquement cette édition (distributeur PRH et ses miroirs, Open Library, puis DC et Grand Comics Database lorsque la fiche correspondante le permet). Elle n’ouvre pas de liste d’éditions apparentées et ne modifie pas la base. Si plusieurs sommaires diffèrent, ils restent distincts et peuvent être comparés. Un ISBN valide n’est pas en soi une preuve du contenu ou du bon lancement de série : une année contradictoire est écartée, et l’absence de confirmation du lancement est signalée. **Use these issues** remplit le brouillon ; si le recueil est nouveau, il est inséré en fonction des numéros de la série principale lorsque l’ordre existant est chronologique. Un sommaire incomplet ou inaccessible impose une saisie manuelle. Aucune API payante n’est nécessaire.

**Import / export JSON** est visible directement dans Boundaries et accepte un fichier JSON ou le texte collé. L’import remplace le brouillon, jamais les données enregistrées sans confirmation. Les anciennes listes et les objets `{"books": [...]} ` restent acceptés.

Dans l'éditeur d'un TPB, **Remove TPB from draft** retire le livre du brouillon sans boîte de dialogue du navigateur ; **Undo remove** permet de le rétablir avant confirmation. Le contrôle des volumes déjà publiés reste appliqué au moment de l'enregistrement.

Les issues multi-séries sont recherchées dans le catalogue local par titre, lancement de série, numéro et type. Les annuals et specials peuvent aussi être catalogués à l'intérieur d'une autre série régulière ; une année explicitement indiquée doit correspondre à celle de publication de l'issue. Pour les séries homonymes, un ancien catalogue terminé et complet peut exclure une numérotation hors de ses limites ; un catalogue incomplet ne le peut pas. **Find in my library** montre les correspondances locales restantes, avec l'année du lancement, la date et l'état Owned. L'utilisateur choisit l'identité exacte lorsque plusieurs runs restent possibles ; la seule possession d'un fichier n'est pas une preuve d'identité. Les fichiers déjà comptabilisés dans un TPB restent reconnus via les mécanismes de propriété existants.

Un fichier individuel déjà associé à l'identité exacte d'un issue peut rester marqué Skipped ou Wanted après un changement de suivi. La vue reconnaît le fichier local unique, présent dans une racine active, et le worker réconcilie le statut des références enregistrées vers Owned. Une exclusion manuelle, une association ambiguë, un fichier absent ou un transfert actif ne sont pas réparés automatiquement. Les états d'acquisition distinguent également l'attente d'approbation, l'attente de retry ou d'import et une absence de transfert actif.

**Reorder TPBs** permet de déplacer les livres avec les flèches (mobile) ou le glisser-déposer (ordinateur). L’ordre de la liste enregistrée est utilisé par Pullbox et exporté dans le JSON. Les nouveaux recueils s’insèrent chronologiquement si cet ordre l’est déjà ; sinon ils sont ajoutés en fin de liste pour ne pas modifier un classement personnalisé.

La recherche utilise le nom de la série sans exiger la mention « Vol. ». Les liens renvoyés par une recherche chez le distributeur peuvent désigner un événement dont le titre ne mentionne même pas la série. Le moteur examine alors le sommaire explicite du livre. Une simple mention du personnage ou une liste telle que « Collects #1–5 » sans série identifiée ne suffit pas pour un événement.

Pour un nouvel ajout automatique, le classement initial sur la fiche Pullbox dépend du plus petit numéro ordinaire de la série principale présent dans le sommaire. Un recueil débutant par un autre titre conserve sa place dans la série consultée. À l’intérieur du TPB, la liste reste dans l’ordre fourni par la source. Quand l’éditeur regroupe les numéros par série, cet ordre peut différer de l’ordre des chapitres du livre imprimé. Pullbox ne tente pas de reconstituer une alternance non documentée.

| Cas vérifié | Éléments relevés dans les catalogues | Position dans Superman (2023) |
| --- | --- | --- |
| [Superman: House of Brainiac](https://prhcomics.com/book/?isbn=9781779527561) · [DC](https://www.dc.com/graphic-novels/superman-2023/superman-house-of-brainiac) | Action Comics #1064–1066, Superman #13–15 et Superman: House of Brainiac Special #1 | À partir du #13, après The Chained |
| [DC K.O. Superman](https://prhcomics.com/book/?isbn=9781799508694) · [DC](https://www.dc.com/graphic-novels/superman-2023/dc-k-o-superman) | Superman #28–35. La ponctuation de la fiche retenue est conservée. | À partir du #28, sans créer un tome 6 |
| [Superman: Kingdom of Zod](https://prhcomics.com/wp-content/uploads/2026/09/2026_October_PRH-Panels-Catalog-PDF-.pdf#page=98) | Action Comics #1100–1102, Superman #41–42, Supergirl #16–17, Superman Unlimited #16–17, Superman Annual: Year One Thousand #1, Superman: Kingdom of Zod Special #1 et Summer of Supergirl Special #1 | À partir du #41, après les #36–40 |

Les tests rejouent des champs bibliographiques retranscrits dans du HTML synthétique. Le troisième sommaire provient d’une annonce PRH de broché pour le 9 février 2027. Il peut évoluer. La consultation du PDF a servi à vérifier le cas de test. La détection en production exige une fiche exploitable par une source prise en charge. Les appels directs aux trois fiches depuis cet environnement ont échoué au niveau du proxy ou de la résolution DNS.

### Identité et compatibilité

- Les nouveaux recueils découverts reçoivent un `book_id` numérique stable, dérivé de leur ISBN validé. Les actions, les liens directs et les transferts le réutilisent indépendamment de la position du livre. Les anciennes limites gardent leur adresse et leurs empreintes de construction. Les champs historiques `volume` des routes et journaux acceptent la clé interne. Le champ `volume` du livre représente uniquement un numéro dans la série.
- Le champ **Volume (optional)** peut rester vide. Dans le JSON, on peut omettre `volume` ou lui donner la valeur `null`. Pour un recueil sans numéro importé manuellement, la clé initiale provient de l’ISBN, à défaut de l’identifiant Comic Vine du recueil, puis du titre normalisé. Conserver le `book_id` exporté lors des corrections.
- Les fichiers non numérotés utilisent le titre et un suffixe de distinction. Le champ `Number` est omis de leur `ComicInfo.xml`. Le tri décrit ci-dessus concerne Pullbox. Komga et les autres lecteurs peuvent appliquer leur propre classement.
- Un même ISBN trouvé dans une autre série est signalé dans les diagnostics. La découverte ne crée pas de deuxième copie du crossover. Un événement dont le rattachement au bon lancement de série reste incertain est proposé pour examen seulement si un indice positif propre à la série subsiste ; les simples homonymes et recueils d’archives sans preuve restent dans les diagnostics. Les éditions estimées ne sont plus ajoutées automatiquement, numérotées ou non. Un conflit de contenu ne remplace pas un livre existant.

Exemple d’import d’un recueil sans numéro dans la série ouverte, avec deux numéros de la série et une issue externe identifiée par son ID Comic Vine fictif.

```json
{
  "books": [
    {
      "title": "The Gathering",
      "issues": [
        {"series_id": 42, "number": "13"},
        {"comicvine_id": 900001},
        {"series_id": 42, "number": "14"}
      ]
    }
  ]
}
```

Remplacer les identifiants de l’exemple et conserver les autres livres lors d’un import de la carte complète. Vérifier l’aperçu avant d’enregistrer.

## Reprise et sécurité

Le traitement procède par tranches de 28 requêtes au plus, dont 24 premières consultations de produits au maximum, avec une cible de 45 secondes par tranche. Trois hôtes différents peuvent répondre simultanément. Les requêtes utilisent HTTPS, une liste de destinations autorisées et des limites de taille, de temps et de fréquence. Les résultats positifs sont réutilisables pendant six heures. Les demandes réseau de découverte se font hors transaction SQLite.

La table existante `TPBState` contient le rapport `boundary-discovery:<id>`, la file de reprise `discovery-cursor:<id>` et les faits bibliographiques `discovery-evidence:<id>`. Un redémarrage permet de reprendre au dernier lot enregistré. Les propositions concurrentes sont examinées ensemble avant l’enregistrement des nouvelles limites.

| État du rapport | Interprétation |
| --- | --- |
| `queued` / `running` | Recherche demandée ou poursuivie, y compris après un délai fournisseur. |
| `partial` | Couverture incomplète, par exemple en cas de source indisponible ou de pagination interrompue. Les résultats exploitables restent visibles. |
| `attention` | Une intervention est requise. Le champ `incomplete` reste vrai si des recherches ont également échoué. |
| `completed` | Pages annoncées parcourues sans interruption connue. Des éditions absentes des catalogues peuvent toujours manquer. |
| `paused` / `failed` | Vérifier les paramètres, les métadonnées de la série ou les diagnostics. |

Les recherches automatiques réussies sont renouvelées quotidiennement. Une recherche dégradée est à nouveau admissible au bout d’une heure si le suivi automatique est actif. Les recherches manuelles en cours reprennent même si le suivi automatique est désactivé.

Les associations en attente ou orphelines sont réparées uniquement sur concordance exacte. Une correction changeant la série d’une issue déjà liée exige une limite gérée par ce moteur, une preuve de l’édition et des références concordantes. Les modifications manuelles et les archives déjà assemblées ou en transfert sont protégées. La découverte peut cataloguer une issue manquante identifiée dans l’instantané local pour un TPB vérifié. Elle ne lance aucun téléchargement. Les recherches explicites réutilisent les contrôles habituels de Pullbox, notamment la possession, les transferts, les exclusions manuelles et la parution. La publication, l’assemblage et Komga conservent leurs propres réglages.

Aucune migration Alembic, variable d’environnement ou modification des volumes Docker n’est nécessaire pour cette refonte. Un accès sortant aux catalogues reste nécessaire pour les recherches distantes. L’accès en ligne à Comic Vine réutilise la configuration Pullbox.

## Vérifications bibliographiques

Les exemples suivants consignent ce que les sources indiquent. Ils ne constituent pas un inventaire exhaustif. Le catalogue du distributeur peut diverger du livre imprimé.

| Série et volume | Numéros indiqués et source |
| --- | --- |
| Superman (2023), 1, Supercorp | #1–5. [PRH](https://prhcomics.com/book/?isbn=9781779527967) |
| Superman (2023), 2, The Chained | #6–12 selon le distributeur. [PRH](https://prhcomics.com/book/?isbn=9781779525048) |
| Superman (2023), 3, The Dark Path | #16–21 selon le distributeur. L’index imprimé indique #16–18 et Knight Terrors: Superman #1–2. [PRH](https://prhcomics.com/book/?isbn=9781779528537) · [GCD](https://www.comics.org/issue/2688529/) |
| Superman (2023), 4, Rise of the Superwoman | La fiche PRH ne détaille pas le sommaire. DC annonce #19–24 et Superwoman Special #1. GCD indique #19–23 et le même spécial. Le #24 demande vérification. [PRH](https://prhcomics.com/book/?isbn=9781799501817) · [DC](https://www.dc.com/graphic-novels/superman-2023/superman-vol-4-rise-of-the-superwoman) · [GCD](https://www.comics.org/issue/2742153/) |
| Batman, Failsafe | #125–130. [PRH](https://prhcomics.com/book/?isbn=9781779524751) |
| Detective Comics, Gotham Nocturne, Overture | #1062–1065 selon DC. L’ISBN du broché vient du catalogue PRH. Les deux formats ont été distingués lors de la vérification. [Catalogue PRH](https://prhcomics.com/wp-content/uploads/2024/03/2024_April_PRH-Panels-Catalog-PDF.pdf#page=30) · [DC](https://www.dc.com/graphic-novels/detective-comics-2016/batman-detective-comics-vol-1-gotham-nocturne-overture) |
| Green Lantern (2023), Back in Action | #1–6 et Knight Terrors: Green Lantern #1–2. [PRH](https://prhcomics.com/book/?isbn=9781779525093) |
| Absolute Batman, The Zoo | #1–6. [PRH](https://prhcomics.com/book/?isbn=9781799505259) |
| Absolute Superman, Last Dust of Krypton | #1–6. [PRH](https://prhcomics.com/book/?isbn=9781799505334) |
| Absolute Wonder Woman, The Last Amazon | #1–7. [PRH](https://prhcomics.com/book/?isbn=9781799505303) |
| Absolute Green Lantern, Without Fear | #1–6. [PRH](https://prhcomics.com/book/?isbn=9781799505556) |
| Absolute Green Lantern, 4 | #18–24, parution annoncée pour le 1er juin 2027. [PRH](https://prhcomics.com/book/?isbn=9781799515982) |
| X-Men (2024), Homecoming | La fiche du livre indique #1–6. Une annonce antérieure indiquait #1–7. [PRH](https://prhcomics.com/book/?isbn=9781302959364) · [Annonce](https://prhcomics.com/wp-content/uploads/2024/10/PREVIEWS2021038_January_2025_FINAL.pdf#page=102) |

Les consultations web ont servi à vérifier les données et à reconstituer des extraits de test. Douze fiches PRH ont été rejouées avec leurs champs retranscrits dans un HTML simplifié. Les douze brochés ont été reconnus et onze comportaient une liste explicite analysable. Le douzième correspond à *Rise of the Superwoman*. Les tests couvrent séparément la fiche DC et la divergence de l’index. Le cas *Detective Comics* combine deux sources. Le moteur ne lit pas les catalogues PDF.

Les requêtes HTTPS directes de l’environnement de test ont reçu HTTP 403. Les vérifications web et les tests locaux ne valident donc ni l’accès réel depuis un VPS, ni l’intégralité du balisage servi à Pullbox, ni une acquisition réelle auprès d’un indexeur. Les archives de test et les bibliothèques sont synthétiques.
