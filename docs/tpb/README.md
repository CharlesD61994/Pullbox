# Recueils TPB dans Pullbox

[Vue mobile, 390 px](shelf-390.png) · [Vue bureau, 1 380 px](shelf-1380.png) · [Exemples JSON](example.json)

La fonctionnalité est désactivée au départ. **Conserver Legacy pour le premier essai**. Aucune des quatre sources de données existantes ne doit changer de chemin dans Pullbox. Le seul changement de bibliothèque pour les modes gérés se fait côté Komga, après vérification des copies. Ne pas monter le répertoire des copies dans une racine source de Pullbox.

## Avant le déploiement

1. Noter la référence immuable de l’image actuellement déployée, les variables, les montages et l’utilisateur effectif du conteneur. Vérifier le chemin SQLite dans `PULLBOX_DB_URL`. Les exemples supposent `/data/pullbox.db`. Conserver les clés existantes et `config.xml`. Exporter ou sauvegarder également la base Komga et ses paramètres avant toute modification du chemin indexé.
2. Attendre la fin des imports, suspendre les écritures et arrêter Pullbox depuis Coolify. Conserver une sauvegarde hors de tous les dossiers indexés. Sur l’hôte, avec les droits adéquats, par exemple

```sh
set -eu
umask 077
backup="/srv/backups/pullbox-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$backup"
test -s /srv/pullbox/config/pullbox.db
sqlite3 -readonly /srv/pullbox/config/pullbox.db 'PRAGMA integrity_check;'
sqlite3 -readonly /srv/pullbox/config/pullbox.db ".backup '$backup/pullbox.db'"
sqlite3 -readonly "$backup/pullbox.db" 'PRAGMA integrity_check;'
tar --acls --xattrs --numeric-owner -C /srv/pullbox -cpf "$backup/config.tar" config
tar -tf "$backup/config.tar" | head
sha256sum "$backup/config.tar" "$backup/pullbox.db" > "$backup/SHA256SUMS"
```

Les deux contrôles SQLite doivent répondre `ok`. Tester une restauration sur une copie. L’archive contient les secrets et les éventuels fichiers WAL et SHM. La protéger, la copier hors du VPS et ne pas la publier. Sauvegarder les fichiers de la bibliothèque selon la procédure habituelle. Après activation, sauvegarder également la zone de publication.

## Construction et Coolify

Le Dockerfile officiel du dépôt utilise Docker Hardened Images, dépendances natives MEGA, RAR et Poppler comprises. Le constructeur doit pouvoir lire `dhi.io/python:3.14-debian13-dev` et `dhi.io/python:3.14-debian13`, les dépôts de paquets et les archives référencées dans le Dockerfile. Fournir les identifiants DHI au moteur de construction, jamais comme arguments de construction ou dans Git.

```sh
git clone --branch feature/tpb-assembly --single-branch https://github.com/CharlesD61994/Pullbox.git
cd Pullbox
git rev-parse HEAD
docker login dhi.io
docker build --pull -f docker/Dockerfile --build-arg GIT_BRANCH=feature/tpb-assembly \
  --build-arg GIT_SHA="$(git rev-parse HEAD)" \
  -t "pullbox:tpb-$(git rev-parse --short HEAD)" .
```

Sur Coolify, utiliser la source Git du fork, branche `feature/tpb-assembly`, type **Dockerfile**, répertoire de base `/`, Dockerfile `/docker/Dockerfile`, port interne **8585**, une seule instance, sans démarrage simultané de deux versions sur la même base. Désactiver le déploiement automatique pendant les essais. Conserver le domaine, HTTPS, les paramètres de proxy et les contrôles de santé habituels. Si le constructeur Coolify ne peut pas accéder à DHI, construire sur une machine autorisée puis utiliser une ressource **Docker Image** avec son registre privé et un tag immuable. Par exemple, une fois `REGISTRY` défini sur votre registre privé et son espace de noms

```sh
tag="tpb-$(git rev-parse --short HEAD)"
docker tag "pullbox:$tag" "$REGISTRY/pullbox:$tag"
docker push "$REGISTRY/pullbox:$tag"
```

Dans **Persistent Storage**, conserver les quatre bind mounts

```text
/srv/pullbox/config:/data
/srv/comics:/comics
/srv/pullbox/downloads:/downloads
/srv/pullbox/imports:/imports
```

**Aucun nouveau montage pour assembler en Legacy**. La zone de travail est un sous-dossier configurable de `/data`, par défaut `/data/tpb`. Choisir son nom avant le premier plan, sans séparateur de chemin. Pour la placer sur un autre disque, le montage facultatif exact avec le nom par défaut est `/srv/pullbox/staging:/data/tpb`. Dans ce cas, sauvegarder séparément `/srv/pullbox/staging`.

**Pour la publication gérée**, ajouter à Pullbox **un** bind mount et une variable

```text
/srv/pullbox/reader:/reader
PULLBOX_TPB_READER_ROOT=/reader
```

Créer sur l’hôte un nouveau dossier vide et sa sous-arborescence `live`. L’image prévoit l’UID/GID 65532:65532, mais vérifier l’utilisateur réellement utilisé, les éventuels mappages Docker et les groupes de Komga. Exemple pour un hôte sans remappage, avec `KOMGA_UID` défini sur l’UID hôte de Komga

```sh
set -eu
test ! -e /srv/pullbox/reader
install -d -m 0750 -o 65532 -g 65532 /srv/pullbox/reader
install -d -m 0750 -o 65532 -g 65532 /srv/pullbox/reader/live
setfacl -m "u:$KOMGA_UID:rx,d:u:$KOMGA_UID:rx" /srv/pullbox/reader/live
getfacl /srv/pullbox/reader/live
```

Exécuter ces commandes uniquement si le dossier n’existe pas. Respecter les ACL héritées, utiliser un groupe partagé si le système ne gère pas les ACL. Vérifier en lecture depuis Komga et en écriture depuis Pullbox. Aucun `chmod 777` ou changement de propriétaire récursif. Utiliser un système de fichiers local acceptant les liens physiques et les renommages atomiques dans chaque zone. Prévoir de la place pour les originaux, les CBZ assemblés, les copies de lecture, les anciennes versions et les fichiers temporaires. Les originaux et les copies n’ont pas d’inode en commun.

## Migration et essai

L’entrée Docker exécute Alembic. La révision `o6i7j8k9l012` suit `n5h6i7j8k901` et crée uniquement `tpb_plans` (série, révision, mode et limites ordonnées) et `tpb_state` (préférences, travaux, couvertures et journal de publication). Aucun déplacement de fichier, changement de statut ou remplacement de configuration. Vérifier les journaux, la santé du conteneur, la connexion, les racines, les nombres possédés, les exclusions et la supervision. Utiliser une copie isolée pour les premiers essais et désactiver les clients d’acquisition dans cette copie.

1. Dans **Settings → Media Management → TPB Assembly**, activer la fonction et conserver **Legacy**. La validation de structure, des CRC et des empreintes est obligatoire. L’option avancée de validation complète décode en plus les images. Laisser **Preserve individual issue covers** activé. Le désactiver omet la première page de chaque numéro de plusieurs pages, même si cette page contient du récit.
2. Sur la série, sélectionner les numéros ou ouvrir **TPB Boundaries**. Renseigner le titre, définir une plage inclusive ou l’ordre exact. Pour les annuals, spéciaux et autres séries, ajouter les identifiants Comic Vine des numéros déjà catalogués. Les identifiants du [fichier d’exemple](example.json) sont fictifs, y compris les correspondances ISBN. Les remplacer avant l’import. `collection_cv` désigne l’identifiant Comic Vine du numéro représentant le recueil, pas celui de la série. Un `issue_id` local ne voyage pas entre bases. L’export privilégie les identifiants Comic Vine.
3. Coller éventuellement le JSON dans **Import or export JSON**, choisir **Load pasted JSON**, puis **Preview changes** et **Confirm and save boundaries**. Le plan remplace toutes les limites de la série. Un nouveau numéro ne prolonge jamais une plage existante. Les estimations sont bloquées à l’assemblage. Une vérification déclarée par l’opérateur exige une source. Les contributions supplémentaires doivent être des numéros identifiés. Signaler les exclusivités absentes dans **Known missing extras**.
4. Ouvrir le menu du recueil. Chercher la couverture, téléverser une image ou fournir une URL HTTPS autorisée. Examiner volume, éditeur, année, langue, format et ISBN avant toute approbation. L’image précédente reste dans l’archive tant que sa remplaçante attend une décision. **Assemble** puis **Download CBZ** permettent de contrôler le résultat. Vérifier l’ordre et `ComicInfo.xml`, puis relancer **Rebuild**. Les actions par lot se trouvent dans le menu en haut de la liste.
5. Vérifier l’appartenance des fichiers d’origine dans **All issues**. Les imports ORM validés réveillent le traitement local, avec un contrôle périodique de secours de cinq minutes. Les recherches de couvertures s’exécutent dans une file séparée. Les travaux enregistrés repartent au redémarrage. En cas de conflit, conserver les deux fichiers, examiner le message et mettre la copie modifiée à l’abri avant de relancer. Aucun nettoyage automatique des anciennes versions ou des copies retirées.

## Bascule Komga et Komic

| Mode | Contenu de la vue gérée |
| --- | --- |
| Legacy | Pas de copie pour cette série. Garder l’index Komga d’origine si toute la bibliothèque est en Legacy. |
| Issues Only | Copies des numéros possédés associés aux fichiers des racines actives. |
| TPBs Only | Recueils assemblés et validés. Les dossiers d’origine restent privés. |
| TPBs + Latest Issues | Recueils et numéros non couverts. Les numéros d’un recueil avec des suppléments manquants restent visibles. |

Un recueil avec des suppléments déclarés manquants reste téléchargeable en local mais est exclu de la publication gérée. Les dérogations se règlent par série dans l’éditeur. En mode mixte, choisir **Issues Only** pour conserver les numéros d’une série dans la nouvelle vue. Une série laissée en **Legacy** n’y apparaît pas. Les modes gérés ne copient pas les fichiers non associés, les dossiers personnalisés de story arcs ou les fichiers hors catalogue. Vérifier les écarts avant la bascule.

1. Garder l’ancien index le temps de contrôler `/srv/pullbox/reader/live`. Choisir le mode, enregistrer et attendre **Reader synchronized**. Les copies retirées sont déplacées sous `/reader/retired`. Les sources restent dans `/comics`.
2. Monter **uniquement** `/srv/pullbox/reader/live:/pullbox-live:ro` dans Komga. Remplacer la source de la bibliothèque Komga par `/pullbox-live`, ou tester dans une bibliothèque temporaire isolée. Ne pas indexer simultanément l’ancienne source et la nouvelle dans la vue destinée aux lecteurs. Ne jamais indexer `/reader` en entier. Relancer une analyse manuelle, contrôler les séries `(TPBs)`, la numérotation, les couvertures et la lecture dans Komic. Un changement de chemin peut modifier les identités ou la progression de lecture dans Komga.
3. Facultatif, pour déclencher une analyse après publication, définir dans Coolify `PULLBOX_TPB_KOMGA_URL` (racine du serveur, sans `/api`), `PULLBOX_TPB_KOMGA_LIBRARY` (ID de bibliothèque) et `PULLBOX_TPB_KOMGA_KEY` (secret d’API). Utiliser un réseau interne de confiance ou HTTPS. Activer l’option avancée Komga. Le service appelle `POST /api/v1/libraries/{id}/scan` avec `X-API-Key`. Une erreur de scan laisse les fichiers en place. L’intégration est facultative.

## Retour arrière

Arrêter les écritures. Repointer Komga vers son ancien montage et restaurer sa base sauvegardée si nécessaire. Pour désactiver seulement la fonctionnalité, couper **Enable TPB assembly**, ce qui suspend les travaux et laisse les copies en place. Pour revenir à la version précédente, arrêter Pullbox, archiver l’état actuel et restaurer l’intégralité de la sauvegarde initiale dans un dossier vide. Exemple avec `backup` défini sur le chemin de sauvegarde de départ

```sh
set -eu
sha256sum -c "$backup/SHA256SUMS"
mv /srv/pullbox/config "/srv/pullbox/config-before-rollback-$(date -u +%Y%m%dT%H%M%SZ)"
tar --acls --xattrs --numeric-owner -C /srv/pullbox -xpf "$backup/config.tar"
sqlite3 -readonly /srv/pullbox/config/pullbox.db 'PRAGMA integrity_check;'
```

Redéployer l’ancienne image et ses variables. Ne pas mélanger un fichier SQLite restauré avec un WAL plus récent. Une restauration à date perd les changements de base postérieurs à la sauvegarde. Rapprocher les nouveaux imports avant de réactiver les recherches. Pour une base de test exactement à cette révision, `alembic -c alembic/alembic.ini downgrade n5h6i7j8k901` retire les deux tables et leur journal, sans effacer les fichiers. Ne pas réutiliser ensuite une vue gérée sans restaurer le journal correspondant.

## Références, limites et validation

- Pullbox `ff8ebd5` utilise FastAPI, SQLAlchemy, Alembic, Jinja, Alpine et HTMX. Les routes `/api/v1/tpb` utilisent l’authentification opérateur interactive et le mécanisme CSRF existants. Les `LibraryFile` restent reliés aux `Issue`. Les story arcs, le moteur de recherche, les downloads et les statuts ne sont pas modifiés par la publication.
- La référence est répartie sur trois branches du fork Tankarr. `feature/portable-covers` à `132bb62` fournit les comportements de `assemble.py`, `cover_search.py`, `existing_cover.py`, `portable.py`, `publication.py` et les contrôles de publication. `feature/official-cbz-covers` à `e55271f` inclut les séries en cours et la grille des vignettes 48 × 69 px de `e4ea232`. `feature/clean-portable-books` à `a67e138` apporte l’export de `ChapterMapEditor.tsx`. Les améliorations de `feature/prologue-book-map` sont intégrées dans la branche des couvertures officielles.
- Tankarr déclare GPL-3.0-only et Pullbox GPL-3.0-or-later. La version 3 est commune. La réalisation utilise les composants de Pullbox et une implémentation indépendante des comportements observés. Aucun fichier Tankarr ou élément graphique tiers n’est incorporé.
- Les mappages doivent être fournis. Pas de preuve automatique du sommaire par Wikipédia, de devinette sur les numéros futurs, de recherche automatique de numéros non surveillés ou d’équivalence visuelle au pixel près. La page classique reste accessible. L’assemblage lit CBZ, CBR, CB7 et CBT selon les codecs installés, sans conversion PDF ou EPUB. La détection ne peut pas garantir l’absence d’une page jamais publiée dans les numéros sources.
- La réécriture des couvertures se limite aux assemblages locaux. Le premier visuel d’un recueil identifié dans Pullbox peut être examiné. Les images candidates utilisent Comic Vine avec la configuration Pullbox, les URL éditeur, Open Library, Google Books et des liens distributeur PRH pour certains éditeurs. L’autovérification est volontairement stricte et dépend des données de reliure disponibles. Les URL sont limitées à des hôtes HTTPS connus dans `services/tpb/covers.py`. Pas de conversion automatique TIFF ou de récupération de contenu protégé. Les téléchargements sont plafonnés et les couvertures stockées par empreinte. Les échecs sont retentés quotidiennement au maximum trois fois si les deux options de recherche et de relance sont actives.
- Les tests utilisent des images synthétiques et des réponses HTTP simulées. Les captures proviennent de Chromium, pas d’un iPhone physique. Les performances d’une grande bibliothèque sur le VPS, les services externes réels, les ACL de production, Komga et Komic réels doivent être validés dans votre environnement de préproduction.

## Compte rendu de vérification

Le code final testé est celui de `4731afa`. Pour un premier déploiement, utiliser cette révision ou une révision ultérieure de la branche. Si la migration expérimentale du commit intermédiaire `dc7b528` a déjà été appliquée à une base de test, repartir de sa sauvegarde antérieure. Les tables TPB ont reçu entre-temps les identifiants et horodatages standard sous le même numéro de migration. Cette précaution ne concerne pas une installation Pullbox 1.3 d’origine.

| Contrôle | Résultat |
| --- | --- |
| Suite générale hors navigateur en cours de développement | 11 222 réussites, 14 tests ignorés, 1 échec attendu, 11 échecs et 8 erreurs, soit 18 cas distincts à reprendre |
| Relance après correction des modèles, des journaux et de la détection SQLite en mémoire sous SQLAlchemy 2.1 | 86 réussites incluant les 18 cas précédents et les 16 tests d’intégration TPB |
| Cinq modules d’import complets après correction | 309 réussites |
| Migrations | 58 réussites pendant le développement, puis 3 tests ciblés sur le schéma final incluant le nouvel aller-retour avec un annual ignoré |
| Chromium, fenêtre de 390 × 844 puis 1 380 × 900 | Parcours réussi depuis les paramètres, création et aperçu du plan, expansion, téléversement et approbation |
| Paquet et contrôles statiques | Wheel construite et contrôlée, Tailwind compilé, Ruff et mypy ciblés réussis |
| Image de production | Construction bloquée avant compilation par le refus HTTP 403 du registre DHI |

Ces groupes se recoupent. La suite générale entière n’a pas été relancée après les corrections. Les échecs d’import ont aussi été reproduits sur le code d’origine. Les chemins SQLite réels conservent leurs sessions séparées. La correction lit le nom de la base directement pour éviter que l’encodage de `:memory:` en `%3Amemory%3A` n’ouvre des sessions concurrentes sur la même connexion de test.
