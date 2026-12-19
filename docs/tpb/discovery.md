# Découverte et vérification des TPB

## Utilisation

1. Activer **TPB Assembly** dans les paramètres. Pour examiner une seule série, ouvrir sa fiche puis **Boundaries → Discover TPBs now**. Aucun JSON ni ISBN initial n’est requis. Pour le suivi des séries standard surveillées, activer **Automatically discover TPB boundaries**.
2. Laisser la recherche travailler en arrière-plan. Le compteur indique les ISBN vérifiés et les recherches restantes. Le total peut augmenter à mesure que de nouveaux ISBN apparaissent. On peut quitter la fiche, la rouvrir ou continuer à sélectionner des issues.
3. Ouvrir **Discovery details** pour distinguer un désaccord sur les limites d’un incident chez un fournisseur. Vérifier les propositions avant de les enregistrer. Une limite estimée exige une confirmation avant assemblage. Un livre marqué **Awaiting explicit contents** a une fiche bibliographique mais pas encore de sommaire exploitable.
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
- Les fiches anglaises de Penguin Random House Comics et de ses catalogues associés servent à identifier les brochés. Le moteur vérifie le titre, le volume, l’éditeur, le format, la date et l’ISBN, et écarte les éditions spéciales reconnues. Pour DC, un sommaire manquant peut venir de la fiche éditeur si le titre, le volume, la série, son année et la date de parution correspondent. La couverture proposée par ISBN passe par la validation de couverture existante.
- Le moteur confronte les listes entières, dans l’ordre déclaré. Une note explicite du Grand Comics Database correspondant à l’ISBN, au volume, au titre et à l’année peut fournir une proposition à vérifier. Les listes contradictoires restent à examiner. Les tableaux structurés Wikipedia et les éditions Open Library seules restent des estimations.
- Une année de début explicite, une fiche de la série confirmée, une édition déjà identifiée ou des crédits et dates concordants permettent de rattacher un volume à une série. Les crédits des issues citées permettent de reconnaître un changement de scénariste sur une série longue. Un numéro de volume de série isolé demande un alias confirmé ou une année concordante. Les annuals et specials restent distincts des numéros ordinaires.
- Aucun numéro n’est déduit de la pagination du livre ou des recueils voisins. Les sommaires partiels, les extraits, les séries impossibles à distinguer et les numéros non pris en charge peuvent nécessiter une intervention. Le modèle existant garde un seul recueil par numéro de volume dans chaque série. Deux collections différentes redémarrant au volume 1 peuvent donc entrer en conflit.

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
