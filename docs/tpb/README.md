# Recueils TPB dans Pullbox

[Vue mobile, 390 px](shelf-390.png) · [Vue bureau, 1 380 px](shelf-1380.png) · [Exemples JSON](example.json)

La fonctionnalité est désactivée au départ. **Conserver Legacy pour le premier essai**. Aucune des quatre sources de données existantes ne doit changer de chemin dans Pullbox. La [publication sur place](#publication-sur-place) garde le chemin actuel de Komga. La vue de lecture séparée reste une autre option. Ne pas monter le répertoire des copies dans une racine source de Pullbox.

## Avant le déploiement

1. Noter la référence immuable de l’image actuellement déployée, les variables, les montages et l’utilisateur effectif du conteneur. Vérifier le chemin SQLite dans `PULLBOX_DB_URL`. Les exemples supposent `/data/pullbox.db`. Conserver les clés existantes et `config.xml`. Exporter ou sauvegarder également la base Komga et ses paramètres avant toute modification du chemin indexé.
2. Préparer d’abord l’image comme indiqué dans [Construction et Coolify](#construction-et-coolify). Lors de la bascule, attendre la fin des imports, suspendre les écritures et arrêter Pullbox depuis Coolify. Conserver une sauvegarde hors de tous les dossiers indexés. Sur l’hôte, avec les droits adéquats, par exemple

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

**Préparer et contrôler l’image avant la fenêtre de maintenance.** Pour réduire la charge du VPS, utiliser GitHub Actions puis la ressource **Docker Image** de Coolify. Les workflows de cette branche ciblent Linux x86-64. Vérifier `uname -m` sur le serveur. Pour ARM64, construire et tester sur une machine native. Ne jamais démarrer deux instances sur le même fichier SQLite.

### Choisir le constructeur

| Choix | Dockerfile | Prérequis |
| --- | --- | --- |
| DHI, recommandé si disponible | `docker/Dockerfile` du projet amont, inchangé | Accès authentifié à `dhi.io`, accès à RARLAB, GitHub, Debian et PyPI |
| Public, valeur initiale des tâches TPB | `docker/Dockerfile.public` | Docker avec BuildKit, Docker Hub, GitHub, CDN Alpine, Debian (sources UnRAR) et PyPI |

Les deux chemins utilisent Python 3.14, les dépendances `.[prod]`, le pont MEGA compilé avec le même SDK, UnRAR, 7-Zip, Poppler, les certificats et fuseaux horaires. Ils conservent le démarrage Python, la migration Alembic, le contrôle de santé, le port 8585 et l’UID/GID 65532. La variante publique utilise Python 3.14 sur Alpine 3.25, avec une image épinglée par empreinte et des paquets signés. Les deux étapes de compilation et le conteneur final utilisent la même libc (musl). Le shell, APK et sa base de paquets restent disponibles pour l’inventaire. Les compilateurs restent dans les étapes de construction. Consulter le [bilan de sécurité](image-security.md) avant de changer de base ou de mettre à jour le SDK.

Le constructeur de test a reçu un refus HTTP 403 du proxy pendant `CONNECT` vers `dhi.io` et `www.rarlab.com`, avant toute authentification. Cela ne renseigne pas sur la connectivité du VPS. La variante publique compile UnRAR 7.3.3 depuis le [tarball original distribué par Debian](https://deb.debian.org/debian/pool/non-free/u/unrar-nonfree/), avec repli sur Debian Snapshot et contrôle SHA-256. Elle conserve les licences UnRAR et MEGA. Réexaminer les empreintes de Python, MEGA et UnRAR lors des mises à jour de sécurité. Les paquets APK et Python évoluent, il faut conserver la référence de l’image contrôlée.

### Accès DHI facultatif

1. Sur la machine qui construit, avec le compte qui exécute Docker, essayer `curl -sSI https://dhi.io/v2/`. Un défi HTTP 401 du registre est normal. Un rejet du tunnel par le proxy nécessite de rendre le domaine accessible ou de changer de constructeur. Tester également l’accès à l’URL `UNRAR_SOURCE_URL` du Dockerfile.
2. Pour [DHI](https://docs.docker.com/dhi/how-to/use/), créer un jeton Docker Hub personnel en lecture seule. Utiliser l’identifiant Docker, pas l’adresse électronique. Avec un jeton d’organisation, utiliser le nom de l’organisation et les droits de lecture DHI appropriés. Saisir le jeton de manière confidentielle. En Bash, tester les deux images avant de lancer la construction.

```bash
read -rp 'Docker ID: ' DHI_USERNAME
read -rsp 'Docker token: ' DHI_TOKEN
printf '\n'
printf '%s' "$DHI_TOKEN" | docker login dhi.io --username "$DHI_USERNAME" --password-stdin
unset DHI_TOKEN
docker pull dhi.io/python:3.14-debian13-dev
docker pull dhi.io/python:3.14-debian13
```

3. Pour une compilation directement dans Coolify, ouvrir **Servers → serveur de construction → Registries → Log in → Custom**, saisir `dhi.io`, l’identifiant et le jeton. Sur une version sans cette page, utiliser la commande ci-dessus avec le compte SSH configuré dans Coolify. Répéter sur chaque serveur qui doit accéder au registre concerné. Pour GitHub Actions, voir l’étape suivante. Ne transmettre aucun jeton par argument de build, par variable applicative ou dans le dépôt.

### Construire et publier avec GitHub Actions

1. Dans le fork [CharlesD61994/Pullbox](https://github.com/CharlesD61994/Pullbox/actions), ouvrir **Actions** et vérifier que les workflows du fork sont activés. GitHub peut les désactiver par défaut dans un fork. Les fichiers de **Docker Validate** et **Docker Release** existent sur la branche par défaut. Toujours sélectionner **Use workflow from → feature/tpb-assembly**. Les tâches TPB vérifient le dépôt, le type d’événement et la référence. Elles utilisent un runner GitHub `ubuntu-24.04`.
2. Dans **Settings → Secrets and variables → Actions → Variables**, laisser `TPB_BASE` absent ou le régler sur `public`. Pour utiliser le Dockerfile d’origine, définir `TPB_BASE=dhi` et renseigner **Secrets → New repository secret** pour `DHI_USERNAME` et `DHI_TOKEN`. Un échec DHI interrompt le traitement. La sélection d’une autre base reste explicite.
3. Chaque push sur `feature/tpb-assembly` lance **Quick Validate (TPB)** : tests Python ciblés et syntaxe JavaScript, sans compilation Docker. Pour une validation complète, lancer **Docker Validate → Run workflow** sur la branche indiquée. Cette tâche exécute aussi les tests rapides et ne publie rien. La publication manuelle exécute les mêmes tests rapides, puis reconstruit, contrôle et scanne l’image finale. Les couches BuildKit de l’image publique sont partagées entre validation et publication avec une portée renouvelée chaque semaine ; la variante DHI n’exporte pas de cache partagé. Contrôler le SHA du commit, les tests du conteneur et le rapport Grype. Pour l’équivalent en ligne de commande avec [GitHub CLI](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow), utiliser

```sh
gh workflow run docker-validate.yml --repo CharlesD61994/Pullbox --ref feature/tpb-assembly
```

4. **Uniquement pour publier**, lancer **Docker Release → Run workflow** sur cette même branche. La tâche reconstruit l’image du commit sélectionné, la teste et la scanne avant de publier cette même image. Le jeton automatique `GITHUB_TOKEN` reçoit `packages: write` dans cette tâche. Si le package existe déjà, vérifier **Package settings → Manage Actions access** et donner au dépôt du fork les droits d’écriture nécessaires. Aucune clé d’écriture GHCR personnelle à fournir. La commande de publication explicite est

```sh
gh workflow run docker-release.yml --repo CharlesD61994/Pullbox --ref feature/tpb-assembly
```

5. Dans **Summary**, relever le SHA Git, le tag et l’empreinte du registre pour `ghcr.io/charlesd61994/pullbox-tpb`. Le tag est de la forme `tpb-1.3.0-public-<sha12>-<run_id>-<attempt>`. Seul ce package reçoit l’image TPB. Aucun tag `latest`, aucune publication Docker Hub, aucune signature Cosign du canal officiel. Vérifier la visibilité du package. L’empreinte permet de contrôler la version même si un tag est modifié.

Les deux tâches refusent de valider si le démarrage, les migrations, le redémarrage, les contrôles de sécurité ou l’assemblage synthétique échouent. Grype utilise la politique existante `.grype.yaml`, seuil **High**. L’indisponibilité de sa base sur `grype.anchore.io` ou une vulnérabilité bloquante peut interrompre la publication. Examiner le rapport et mettre à jour les dépendances concernées avant de recommencer. Les tests de conteneur utilisent une base temporaire, sans volume de production ni accès réseau sortant.

### Reproduire la construction localement

```bash
git clone --branch feature/tpb-assembly --single-branch https://github.com/CharlesD61994/Pullbox.git
cd Pullbox
git rev-parse HEAD
TPB_BASE=public bash scripts/build_tpb_image.sh
# Avec les accès DHI et RARLAB vérifiés
# TPB_BASE=dhi bash scripts/build_tpb_image.sh
```

Le script affiche `Verified pullbox:<tag>`. Il ne publie rien. Derrière un proxy TLS d’entreprise, la variante publique accepte `BUILD_CA_FILE=/chemin/ca-bundle.pem` avant la commande. Utiliser un bundle complet d’autorités publiques et privées de confiance sans clé privée. Docker doit aussi faire confiance au registre de la base. Le secret BuildKit est temporaire. Ne pas désactiver TLS. Pour reproduire le contrôle de sécurité, installer le scanner avec `bash scripts/install_ci_tool.sh grype` puis lancer `.cache/tools/grype docker:pullbox:<tag> --config .grype.yaml --fail-on high` en remplaçant `<tag>`.

### Contrôler les migrations de l’image publique

Lors du [run Docker Validate nº 2](https://github.com/CharlesD61994/Pullbox/actions/runs/50102357540), Docker 28.0.4 a copié les fichiers avec une expression symbolique qui retirait le droit de traversée de `versions/`. Alembic pouvait lister le premier nom mais ne pouvait pas ouvrir le script. L’image publique définit maintenant les répertoires d’Alembic en `0755` et les fichiers en `0644`, sous `root:root`. Aucun changement de droits dans les volumes persistants.

Pour contrôler une image déjà construite, depuis la racine du dépôt correspondant à son commit, lancer `bash scripts/verify_tpb_image.sh pullbox:<tag>` avec le tag local. Le contrôle compare les empreintes SHA-256 des fichiers suivis dans `alembic/` au contenu de l’image sous son utilisateur configuré. Il charge toutes les révisions, teste une création de base et un redémarrage, puis utilise un second volume Docker temporaire préparé par Alembic jusqu’à la révision 1.3.0 `n5h6i7j8k901`. Le démarrage normal doit conserver la série surveillée et le numéro annuel ignoré, et atteindre la tête de migration. Aucun montage de production n’est nécessaire.

### Déployer dans Coolify

1. Préparer l’image et vérifier le registre **avant** d’arrêter l’application. Si le package [GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry) est privé, créer un **personal access token (classic)** GitHub avec seulement `read:packages` pour un compte ayant accès au package. Dans [Coolify → Servers → serveur de déploiement → Registries → Log in](https://coolify.io/docs/applications/builds/docker-registries), choisir GitHub Container Registry, ou **Custom** avec `ghcr.io`. Saisir le nom du compte GitHub et ce jeton. Répéter pour chaque serveur qui tire l’image. Aucun identifiant DHI nécessaire pour tirer l’image finale de GHCR.
2. Dans le projet et l’environnement existants, choisir **New resource → [Docker Image](https://coolify.io/docs/applications/deployments/docker-image)** si la ressource actuelle provient de Git. Garder l’ancienne ressource arrêtée disponible pour le retour arrière. Saisir **Image** `ghcr.io/charlesd61994/pullbox-tpb` et **Tag** exactement comme dans le résumé, sans le préfixe d’image. Si le champ accepte la référence complète, préférer `ghcr.io/charlesd61994/pullbox-tpb@sha256:<empreinte>`. En cas de doute, contrôler avant déploiement avec le même compte Docker que Coolify.

```sh
image=ghcr.io/charlesd61994/pullbox-tpb
read -r -p 'Tag GHCR: ' tag
docker pull "$image:$tag"
docker image inspect "$image:$tag" --format '{{.Architecture}} {{.Config.User}} {{.RepoDigests}}'
```

3. Pour une compilation Git directe, utiliser le dépôt du fork, **Branch** `feature/tpb-assembly`, **Build Pack** Dockerfile, **Base Directory** et contexte `/`, **Dockerfile Location** `/docker/Dockerfile.public` ou `/docker/Dockerfile` après configuration DHI. Utiliser BuildKit. Vérifier les contrôles de sécurité sur la même révision avant la bascule. Une construction directe ne reprend pas l’artefact contrôlé par GHCR.
4. Dans **General**, régler **Ports Exposes** sur `8585`, une seule instance, sans commande de démarrage personnalisée. Conserver le domaine, le proxy et TLS. Ne pas publier de port hôte supplémentaire. Conserver le **HEALTHCHECK** de l’image ou configurer la sonde HTTP **GET** `/ping`, port `8585`, statut `200`, intervalle 30 s, délai limite 10 s, trois tentatives et au moins 60 s au démarrage. Adapter le délai initial à une migration longue. Désactiver les déploiements automatiques et les redémarrages simultanés de versions différentes.
5. Dans **Environment Variables**, conserver les valeurs de production, notamment la clé existante `PULLBOX_SECRET_KEY` si définie, les paramètres de téléchargement et `PULLBOX_DB_URL` (par défaut `sqlite+aiosqlite:////data/pullbox.db`). Ne pas régénérer les secrets, réinitialiser `config.xml` ou changer de chemin SQLite. Dans **Persistent Storage**, reporter les montages ci-dessous comme **Bind Mounts**. Vérifier les droits de lecture et d’écriture de l’utilisateur effectif sur les répertoires et sur SQLite, WAL et SHM compris.
6. Tester d’abord sur des copies isolées. Lors de la bascule, arrêter l’ancienne instance, réaliser et contrôler la sauvegarde décrite plus haut puis transférer le domaine si nécessaire et cliquer sur **Deploy**. Contrôler la révision Alembic, l’état **Healthy**, l’accès opérateur et les bibliothèques avant d’activer les options TPB. En cas d’échec suivre **Retour arrière** ci-dessous.

### Montages persistants

Dans **Persistent Storage**, conserver les quatre bind mounts

```text
/srv/pullbox/config:/data
/srv/comics:/comics
/srv/pullbox/downloads:/downloads
/srv/pullbox/imports:/imports
```

**Aucun nouveau montage pour assembler en Legacy**. La zone de travail est un sous-dossier configurable de `/data`, par défaut `/data/tpb`. Choisir son nom avant le premier plan, sans séparateur de chemin. Pour la placer sur un autre disque, le montage facultatif exact avec le nom par défaut est `/srv/pullbox/staging:/data/tpb`. Dans ce cas, sauvegarder séparément `/srv/pullbox/staging`.

**Pour publier sur place**, conserver les quatre montages et laisser `PULLBOX_TPB_READER_ROOT` absent. Komga continue de lire `/srv/comics`. Prévoir de la place pour les assemblages temporaires et les numéros hors recueil en mode TPBs Only. Les anciens originaux et les archives qui exigent une copie exacte peuvent aussi occuper `/data/tpb-recovery`. Pour les placer sur un autre disque dès le départ, le montage facultatif est `/srv/pullbox/recovery:/data/tpb-recovery`. Préparer ce répertoire privé accessible à l’UID/GID du conteneur et le sauvegarder séparément. Monter un dossier vide sur des sauvegardes existantes les rendrait inaccessibles.

**Uniquement pour la vue de lecture séparée**, ajouter à Pullbox **un** bind mount et une variable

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
3. Coller éventuellement le JSON dans **Import or export JSON**, choisir **Load pasted JSON**, puis **Preview changes** et **Confirm and save boundaries**. Le bouton **Import series JSON** ouvre directement l’import global. Une seule confirmation applique tous les TPB du plan. Le plan remplace toutes les limites de la série. Les numéros réguliers futurs compris dans les plages déclarées et les identifiants Comic Vine non encore catalogués restent en attente et bloquent uniquement l’assemblage du recueil concerné. Le worker associe les références exactes à leur entrée de catalogue dès qu’elle est disponible, sans les déclarer possédées. Un nouveau numéro ne prolonge jamais une plage existante. Les raisons du blocage sont visibles dans les actions de chaque TPB. Les estimations sont bloquées à l’assemblage. Une vérification déclarée par l’opérateur exige une source. Les contributions supplémentaires doivent être des numéros identifiés. Signaler les exclusivités absentes dans **Known missing extras**.
4. Ouvrir le menu du recueil. Chercher la couverture, téléverser une image ou fournir une URL HTTPS autorisée. Examiner volume, éditeur, année, langue, format et ISBN avant toute approbation. L’image précédente reste dans l’archive tant que sa remplaçante attend une décision. **Assemble** puis **Download CBZ** permettent de contrôler le résultat. Vérifier l’ordre et `ComicInfo.xml`, puis relancer **Rebuild**. Les actions par lot se trouvent dans le menu en haut de la liste.
5. Vérifier l’appartenance des fichiers d’origine dans **All issues**. Les imports ORM validés réveillent le traitement local, avec un contrôle périodique de secours de cinq minutes. Les recherches de couvertures s’exécutent dans une file séparée. Les travaux enregistrés repartent au redémarrage. En cas de conflit, conserver les deux fichiers, examiner le message et mettre la copie modifiée à l’abri avant de relancer. Les copies de récupération historiques ne sont pas purgées rétroactivement.

## Un seul TPB et désassemblage automatique

Activer **Automatically publish in the comics library** et choisir **TPBs + Latest Issues** ou **TPBs Only**. Garder **Preserve individual issue covers** activé. Activer aussi l’assemblage automatique pour traiter les nouveaux imports. Les mêmes règles s’appliquent après un assemblage manuel. Aucune action de suppression supplémentaire n’est nécessaire.

Pour un nouveau TPB éligible publié sur place, Pullbox enregistre les identifiants, les plages de pages de chaque numéro, les empreintes SHA-256 et le fichier `ComicInfo.xml` de chaque numéro lorsqu’il existe. Cet index se trouve dans la base et dans `Pullbox.json` à l’intérieur du CBZ. Les images ne figurent qu’une fois dans le recueil. La couverture officielle du TPB reste séparée des pages des numéros.

Pullbox relit le fichier publié, vérifie son empreinte, son index et toutes les pages, puis inscrit les associations dans le journal avant de supprimer les archives individuelles gérées. Il retire aussi les copies temporaires de cet assemblage et les copies privées identifiées comme créées par cette version pour les numéros en attente. Le recueil vérifié maintient les numéros **Owned** et les exclut des recherches **Wanted**. Les changements de couverture réutilisent directement les pages du recueil.

Pour désassembler, **laisser la publication sur place active** et passer la série à **Issues Only** ou **Legacy**. Pullbox recrée chaque numéro dans son dossier, avec les mêmes octets d’image, dans le même ordre, et ses métadonnées XML d’origine si présentes. Les fichiers internes sont renumérotés et la sortie est toujours un CBZ, même pour un autre format d’entrée. L’archive reconstruite peut donc différer de l’original. Le TPB est retiré après vérification de tous les fichiers recréés et validation des associations en base. Un conflit de chemin suspend la restauration sans écraser le fichier existant.

Les fichiers annexes non représentés dans l’index imposent de garder une copie exacte. Des pages omises empêchent le transfert complet. Les numéros non recueillis restent disponibles pour les prochains assemblages. Les anciennes copies de récupération sont conservées. La publication dans une vue séparée conserve également les sources.

**Sauvegarder ensemble la bibliothèque et la base hors de Pullbox.** L’index ne permet pas de recréer une image perdue. Si le seul TPB est supprimé ou corrompu, restaurer le CBZ vérifié depuis la sauvegarde externe avant de relancer la synchronisation.

## Bascule Komga et Komic pour la vue séparée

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

Après une publication sur place, désassembler les TPB et vérifier les numéros avant de revenir à une ancienne version, ou restaurer une sauvegarde cohérente de la bibliothèque et de la base. Arrêter les écritures. Si la vue séparée était activée, repointer Komga vers son ancien montage et restaurer sa base sauvegardée si nécessaire. Pour désactiver seulement la fonctionnalité, couper **Enable TPB assembly**, ce qui suspend les travaux et laisse les copies en place. Pour revenir à la version précédente, arrêter Pullbox, archiver l’état actuel et restaurer l’intégralité de la sauvegarde initiale dans un dossier vide. Exemple avec `backup` défini sur le chemin de sauvegarde de départ

```sh
set -eu
sha256sum -c "$backup/SHA256SUMS"
mv /srv/pullbox/config "/srv/pullbox/config-before-rollback-$(date -u +%Y%m%dT%H%M%SZ)"
tar --acls --xattrs --numeric-owner -C /srv/pullbox -xpf "$backup/config.tar"
sqlite3 -readonly /srv/pullbox/config/pullbox.db 'PRAGMA integrity_check;'
```

Redéployer l’ancienne image et ses variables. Ne pas mélanger un fichier SQLite restauré avec un WAL plus récent. Une restauration à date perd les changements de base postérieurs à la sauvegarde. Rapprocher les nouveaux imports avant de réactiver les recherches. Pour une base de test exactement à cette révision, `alembic -c alembic/alembic.ini downgrade n5h6i7j8k901` retire les deux tables et leur journal, sans effacer les fichiers. Ne pas réutiliser ensuite une vue gérée sans restaurer le journal correspondant.

## Références, limites et validation

- Pullbox `ff8ebd5` utilise FastAPI, SQLAlchemy, Alembic, Jinja, Alpine et HTMX. Les routes `/api/v1/tpb` utilisent l’authentification opérateur interactive et le mécanisme CSRF existants. La vue séparée conserve les lignes `LibraryFile`. Sur place, le journal garde les associations originales et le registre de possession vérifie les contenus avant d’écarter un numéro des recherches.
- La référence est répartie sur trois branches du fork Tankarr. `feature/portable-covers` à `132bb62` fournit les comportements de `assemble.py`, `cover_search.py`, `existing_cover.py`, `portable.py`, `publication.py` et les contrôles de publication. `feature/official-cbz-covers` à `e55271f` inclut les séries en cours et la grille des vignettes 48 × 69 px de `e4ea232`. `feature/clean-portable-books` à `a67e138` apporte l’export de `ChapterMapEditor.tsx`. Les améliorations de `feature/prologue-book-map` sont intégrées dans la branche des couvertures officielles.
- Tankarr déclare GPL-3.0-only et Pullbox GPL-3.0-or-later. La version 3 est commune. La réalisation utilise les composants de Pullbox et une implémentation indépendante des comportements observés. Aucun fichier Tankarr ou élément graphique tiers n’est incorporé.
- Les mappages doivent être fournis. Pas de preuve automatique du sommaire par Wikipédia, de devinette sur les numéros futurs, de recherche automatique de numéros non surveillés ou d’équivalence visuelle au pixel près. La page classique reste accessible. L’assemblage lit CBZ, CBR, CB7 et CBT selon les codecs installés, sans conversion PDF ou EPUB. La détection ne peut pas garantir l’absence d’une page jamais publiée dans les numéros sources.
- La réécriture des couvertures se limite aux assemblages locaux. Le premier visuel d’un recueil identifié dans Pullbox peut être examiné. Les images candidates utilisent Comic Vine avec la configuration Pullbox, les URL éditeur, Open Library, Google Books et des liens distributeur PRH pour certains éditeurs. L’autovérification est volontairement stricte et dépend des données de reliure disponibles. Les URL sont limitées à des hôtes HTTPS connus dans `services/tpb/covers.py`. Pas de conversion automatique TIFF ou de récupération de contenu protégé. Les téléchargements sont plafonnés et les couvertures stockées par empreinte. Les échecs sont retentés quotidiennement au maximum trois fois si les deux options de recherche et de relance sont actives.
- Les tests utilisent des images synthétiques et des réponses HTTP simulées. Les captures proviennent de Chromium, pas d’un iPhone physique. Les performances d’une grande bibliothèque sur le VPS, les services externes réels, les ACL de production, Komga et Komic réels doivent être validés dans votre environnement de préproduction.

## Résultats antérieurs sur Debian 13

Les résultats ci-dessous sont historiques. Pour la version Alpine, consulter [le bilan de sécurité de l’image](image-security.md). La correction des droits de l’image publique est dans `9ac0bca`. Les résultats des suites générales ci-dessous proviennent de la précédente validation du code applicatif. Si la migration expérimentale du commit intermédiaire `dc7b528` a déjà été appliquée à une base de test, repartir de sa sauvegarde antérieure. Les tables TPB ont reçu entre-temps les identifiants et horodatages standard sous le même numéro de migration. Cette précaution ne concerne pas une installation Pullbox 1.3 d’origine.

| Contrôle | Résultat |
| --- | --- |
| Image publique | Construction Linux amd64, Python 3.14, 406 360 055 octets. Tag local `pullbox:tpb-1.3.0-public-9ac0bca8d613`. Aucun tag GHCR publié. |
| Migrations dans l’image | Les 106 révisions sont lisibles et chargées sous 65532:65532. Initialisation à neuf et mise à niveau depuis une base de test Pullbox 1.3.0 peuplée, avec conservation du suivi et du statut ignoré. |
| Vérifications hors ligne | UID/GID 65532, Expat 2.11.0, CA, fuseaux, archives, Poppler, protocole MEGA, intégrité SQLite, migration `o6i7j8k9l012`, génération puis reconstruction du CBZ avec couverture après redémarrage. |
| Tests HTTP sur l’image | 7 réussites. Empreinte SHA-256 du fichier `tpb.js` servi identique à celle de la branche. |
| Suite hors navigateur sur Python 3.12 | 11 251 réussites sur deux lots, 14 ignorés, 1 échec attendu, 2 échecs sous charge, 1 avertissement SQLAlchemy de connexion non rendue au pool. Les deux modules concernés, transport HTTP et ordonnanceur, passent à la relance avec leurs délais d’origine, soit 68 réussites. |
| Chromium Playwright 1259 | 564 réussites, 2 ignorés, 1 échec intermittent de l’aperçu de disposition à l’import. Les 54 tests du module d’import passent à la relance, sans modification. |
| Firefox Playwright 1586 | 565 réussites, 2 ignorés. |
| Gestion des TPB | Parcours sur les deux navigateurs en 390 × 844 puis 1 380 × 900. Création, aperçu, sélection et approbation de la couverture. |
| Accessibilité | Contraste et 25 tests Chromium réussis. |
| Vérifications statiques | actionlint sur les deux workflows, syntaxe Bash, Ruff et mypy ciblés réussis. |
| Limites du constructeur de test | DHI et RARLAB refusés par le proxy. Base Grype inaccessible (403). Le scan reste obligatoire dans les deux workflows. Les tâches distantes, la publication GHCR et Coolify restent à vérifier. |

Les relances recouvrent des tests de la suite générale. Aucun échec persistant observé. Les tests hors navigateur et Chromium ont nécessité des relances ciblées. Les navigateurs Playwright ont été extraits de couches Browserless dont les empreintes ont été vérifiées, le CDN Playwright étant inaccessible.

Le commit du build et son tag local identifient l’essai. Utiliser le tag réellement indiqué dans le résumé GitHub Actions pour un déploiement GHCR.

Le contrôle de débordement du menu **Colon Replacement** échouait aussi sur la version amont `ff8ebd5`. Le test attend désormais l’affichage des exemples de nommage et centre le bouton, pour exercer l’ouverture vers le bas avant de mesurer le menu. Les assertions et le comportement de l’application sont conservés. Le test du convertisseur compare maintenant les styles calculés à un élément de référence CSS. Chromium 160 renvoie `flow-end` pour la déclaration `justify-content: flex-end`.

## Publication sur place

### Activation dans Coolify

1. Sauvegarder la base, le contenu de `/data` et les fichiers de la bibliothèque à la même date. Inclure les éventuels montages de staging et de récupération. Tester la restauration sur des copies. Exécuter **une seule instance** avec la commande par défaut, SQLite local et un système de fichiers POSIX supportant `flock`, les liens physiques dans un même dossier et le renommage atomique. Ne jamais supprimer `.tpb-runtime.lock`. Pullbox doit être le seul écrivain dans la bibliothèque. Les clients externes déposent les téléchargements dans `/downloads`, Komga lit `/comics` en lecture seule.
2. Dans **Settings → Media → TPB Assembly**, activer l’assemblage et choisir le mode par défaut **Legacy**. Enregistrer les limites et vérifier les mappages. Utiliser **Preview in-place series publication** pour contrôler les actions de la série dans le mode souhaité.
3. Activer **Automatically publish in the comics library**, l’assemblage automatique et, si souhaité, la recherche et l’intégration des couvertures officielles. Confirmer le changement. Commencer par une dérogation sur une série. Le mode global concerne les séries ayant un plan TPB dans Pullbox. Les autres séries restent en place.
4. Conserver le répertoire actuel de Komga. Pour demander une analyse, renseigner `PULLBOX_TPB_KOMGA_URL`, `PULLBOX_TPB_KOMGA_LIBRARY` et `PULLBOX_TPB_KOMGA_KEY`, puis activer **Request Komga scan after publication**. La demande est persistante et retentée après échec HTTP. Le transfert local reste acquis.

| Mode sur place | Fichiers visibles |
| --- | --- |
| Legacy | Aucun changement initial. Retour aux numéros individuels après une conversion. |
| Issues Only | Numéros individuels restaurés ou reconstruits en CBZ dans leurs dossiers initiaux. |
| TPBs + Latest Issues | TPB vérifiés et numéros hors des volumes publiés. |
| TPBs Only | TPB vérifiés. Les autres numéros gérés et possédés sont conservés en privé, réutilisables pour les prochains assemblages. |

Pour restaurer les fichiers, **garder la publication active**, modifier le mode de la série ou le mode global, puis attendre la synchronisation. Une dérogation par série prévaut sur le mode global. Désactiver la publication suspend le traitement. Cela ne restaure aucun fichier. Les anciens fichiers préexistants, fichiers référencés (par défaut), fichiers non associés et chemins en lecture seule sont préservés. Après sauvegarde, **Allow publishing verified TPBs from referenced issues** autorise explicitement le remplacement des seules sources référencées associées à un TPB complet avec index réversible, dans des racines autorisant les écritures gérées. Réassembler les anciens volumes non indexés. Le désassemblage recrée des CBZ gérés, pas les archives référencées originales octet pour octet. Les références non collectées restent visibles même en mode TPBs Only. Les volumes multi-séries (Annuals, Specials et crossovers) peuvent être publiés sur place si chaque source est gérée ou explicitement autorisée, accessible en écriture et vérifiée. Le dossier de la série principale est déterminé par ses propres issues, et chaque numéro est restauré dans son dossier d’origine. Un numéro déjà engagé dans un autre TPB publié ou en cours de transfert empêche un second retrait ; les autres assemblages restent locaux jusqu’à résolution du chevauchement. Les volumes incomplets ou estimés ne sont jamais publiés.

### Coordination et récupération

Le serveur standard réserve le verrou exclusif pendant toute son exécution. Les requêtes normales, tâches planifiées et traitements détachés peuvent se chevaucher. Le worker attend une fenêtre libre, ferme l’admission, revérifie les travaux persistants et applique une action du journal. Les opérations qui arrivent pendant ce temps attendent. Les flux de progression passifs et la sonde de santé restent disponibles. Une grosse copie peut retarder une requête. Les recherches de couverture et les appels Komga se font hors de cette section exclusive. Il n’y a aucun redémarrage de publication.

La publication sur place suit les règles de [stockage et désassemblage](#un-seul-tpb-et-désassemblage-automatique). Les chemins publiés restent réservés aux scans, y compris si le fichier est endommagé. La réparation automatique d’un fichier manquant est réservée aux anciens transferts qui disposent encore d’une version intermédiaire vérifiée. Un changement de couverture ou d’ISBN est publiable si les pages et les métadonnées des numéros restent identiques. Revenir aux numéros individuels avant de changer les limites d’un volume publié.

Les journaux utilisent les tables TPB existantes sans migration supplémentaire. Après interruption, la reprise part du dernier état enregistré. En cas de blocage, corriger les droits ou la collision avant de réenregistrer les réglages. Pour une intervention hors ligne, arrêter toutes les instances et tout autre écrivain. Utiliser la même image, les mêmes volumes, le même utilisateur et la même base SQLite existante avec `python` comme point d’entrée. Vérifier les identifiants et les jetons affichés par l’aperçu avant d’appliquer les commandes correspondantes.

```sh
python -m pullbox.services.tpb.maintenance_cli --offline preview SERIES_ID VOLUME
python -m pullbox.services.tpb.maintenance_cli --offline convert SERIES_ID VOLUME TOKEN
python -m pullbox.services.tpb.maintenance_cli --offline restore TOKEN
python -m pullbox.services.tpb.maintenance_cli --offline preview-series SERIES_ID issues
python -m pullbox.services.tpb.maintenance_cli --offline sync-series SERIES_ID issues BATCH_TOKEN
```

Les jetons de volume et de lot sont distincts. Le dernier exemple restaure également les numéros stockés en privé. Le mode peut être `issues`, `legacy`, `tpbs` ou `latest`. Aligner les réglages avant la remise en route pour éviter une reconversion. Avant un retour à une ancienne version, restaurer ou reconstruire les numéros et vérifier les associations ou restaurer ensemble la base, la bibliothèque et les sauvegardes correspondantes. Une restauration de la seule base après des retraits peut rompre les associations.

### ISBN et recherche de couverture

Les ISBN du JSON sont validés et conservés. `Find official cover` cherche d’abord un ISBN absent, puis utilise l’édition vérifiée pour chercher la meilleure couverture disponible ; `Find ISBN only` est une action secondaire. La découverte vérifie les fiches d’édition physique Open Library, avec Google Books comme source de candidats à corroborer. Les ISBN ambigus ou non confirmés ne sont pas enregistrés. Les ISBN découverts sont stockés à part des boundaries pour conserver les clés d’assemblage et les publications existantes, affichés dans la fiche, inclus à l’export JSON et lors des assemblages suivants. Une recherche sans ISBN confirmé continue via les identifiants Comic Vine ou les liens éditeur disponibles. Aucun ISBN déjà fourni n’est remplacé automatiquement.

## Découverte automatique des limites de TPB

Dans **Settings → TPB Assembly**, activer **Automatically discover TPB boundaries**.
La recherche prend en charge les séries de comics standard surveillées : une nouvelle
série devient admissible au prochain passage (environ une minute en l'absence d'autres
recherches), puis une nouvelle vérification est effectuée chaque jour. Le bouton
**Discover TPBs now** dans la fiche de série force une recherche, même si l'option
automatique est désactivée. La recherche s'exécute dans sa propre file d'arrière-plan :
elle n'attend pas les téléchargements et ne bloque pas la consultation de la fiche.

Aucune clé d'IA ni nouvel abonnement n'est requis. Les ISBN issus de Wikipédia et
Open Library, les ISBN déjà enregistrés, et les liens vers les éditions du catalogue
Penguin Random House servent de pistes. Une fiche anglaise de l'édition brochée,
avec l'éditeur et le contenu exact, est requise avant de créer un regroupement. Si le
run de la série n'est pas identifié de manière indépendante, les limites restent
estimées et demandent confirmation avant assemblage. Les crossovers nommés peuvent
être rattachés à des issues exactes déjà cataloguées ; les références ambiguës ou des
séries externes non cataloguées sont signalées pour révision. Les catalogues peuvent
être incomplets, indisponibles ou changer avant la parution : la recherche n'invente
ni ISBN ni issues et ne couvre pas tous les éditeurs.

Les issues futures d'un nouveau TPB restent en attente dans sa fiche jusqu'à ce que
le catalogue local les identifie. La disponibilité réelle des fichiers est contrôlée
par l'assembleur existant ; la découverte ne lance pas de téléchargements. Une fois
les issues acquises, **Assemble** est disponible selon les règles habituelles. L'option
séparée **Automatically assemble eligible TPBs** garde son fonctionnement. La
publication en bibliothèque conserve également ses propres conditions et réglages.

La découverte ne réécrit aucun regroupement existant, n'écrase pas les couvertures
approuvées et ne retire aucun fichier. Si une nouvelle annonce contredit une carte
existante, la fiche signale la divergence pour vérification manuelle. Un volume déjà
vu puis volontairement supprimé n'est pas recréé silencieusement. Les erreurs et
limites des fournisseurs sont visibles dans **TPB discovery review** ; les requêtes
sont limitées et les échecs peuvent être relancés manuellement.

### Repair standalone issue metadata in Komga

For an in-place library with Komga integration configured, use **Repair issue
metadata in Komga** in the series TPB options menu, or in TPB Assembly settings
for all series. Review the scope and changes before applying. The repair uses
the original issue numbers and titles from Pullbox and locks those fields and
the numeric sort value in Komga. It only matches individual owned files by
exact relative path and size, and never writes to the comic archives, changes
reading progress, or purges Komga's trash. An Administrator Komga API key is
required for metadata writes.

Enable **Automatically repair standalone issue titles and numbers in Komga**
in Advanced options to repeat the check after in-place publication and
periodically. Automatic repair respects conflicting existing metadata locks;
manual repair can replace those after confirmation. Komga's Empty trash after
scan library setting remains independently controlled by its administrator.
If a CBZ is imported into a different reader, its embedded ComicInfo metadata
is unchanged by this Komga-only repair.
