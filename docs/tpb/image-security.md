# Sécurité de l’image publique TPB

Le [run Docker Validate nº 3](https://github.com/CharlesD61994/Pullbox/actions/runs/50105917428/job/154489704001) du commit `636f869` signale **31 lignes Critical et 200 High**. Un même avis peut apparaître sur plusieurs paquets et un GHSA peut aussi avoir un identifiant CVE. Le tableau compte les lignes du journal pour permettre le rapprochement.

## Choix de construction

La base publique précédente utilisait Debian 13. Sur ses 170 lignes natives, Grype indique une version corrigée pour deux lignes, aucune version pour 23 et « won't fix » pour 145. Mettre à jour uniquement les paquets de cette distribution laissait donc des alertes, notamment sur les deux variantes de libcurl. La variante DHI reste disponible via le Dockerfile amont et exige des accès distincts. Ses résultats doivent être vérifiés séparément.

`docker/Dockerfile.public` utilise l’image officielle Python 3.14 Alpine 3.25 épinglée par SHA-256. APK vérifie les signatures et actualise les paquets de cette branche stable, y compris ceux de la base. L’image conserve la base APK et les métadonnées Python. La résolution des paquets peut changer entre deux constructions. Conserver l’empreinte de l’image analysée. Le SDK MEGA et UnRAR sont compilés depuis les mêmes sources vérifiées. Le [correctif musl](../../docker/mega-musl.patch) compare explicitement les callbacks OpenSSL à `nullptr`. Les licences, les contrôles TLS et les vérifications d’empreintes sont conservés.

## Rapprochement des alertes du nº 3

| Composant | Lignes | Traitement dans la nouvelle image |
| --- | ---: | --- |
| Pillow | 61 | Passage de 12.3.0 à [13.0.0](https://pypi.org/project/pillow/13.0.0/), la version corrective indiquée pour les 61 lignes. La contrainte du projet couvre également les installations hors Docker. |
| libcurl | 62 | Les deux variantes Debian 8.14.1 partageaient 31 identifiants. Les 31 figurent dans les [correctifs de curl](https://github.com/alpinelinux/aports/blob/3.25-stable/main/curl/APKBUILD). Le pont MEGA utilise désormais libcurl ≥ 8.24.0 avec OpenSSL. |
| SQLite | 4 | [sqlite-libs 3.54.1-r1](https://github.com/alpinelinux/aports/blob/3.25-stable/main/sqlite/APKBUILD) ou supérieur. La révision r1 apporte CVE-2026-119586, après les corrections de CVE-2026-119373, 119374 et 119379. Le test vérifie la révision APK et la version chargée par Python. |
| 7-Zip | 4 | [7-Zip ≥ 26.06](https://github.com/ip7z/7zip/releases/tag/26.06) remplace 25.01. Les avis concernent NTFS, XZ, LZX et l’interface Windows. Pullbox garde UnRAR pour les CBR et 7-Zip pour les CB7. |
| TIFF, X11, XRender et ncurses | 8 | [TIFF 4.7.2](https://github.com/alpinelinux/aports/blob/3.25-stable/main/tiff/APKBUILD), libX11 1.8.14, libXrender 0.9.13 et ncurses 6.6. Les outils tiffcrop et infocmp ne sont pas requis. |
| Perl, Kerberos, SASL, GnuPG, shadow, glibc et ACL | 38 | Les paquets Debian concernés sont absents. La bibliothèque C est musl. L’authentification Pullbox et les permissions des répertoires montés restent inchangées. |
| util-linux | 36 | L’image contient libuuid 2.42.4. Les quatre avis concernent nsenter ou les opérations de montage privilégiées d’util-linux. Le service lancé sous 65532 ne monte aucun système de fichiers. |
| Expat | 7 | Quatre avis corrigés à partir de [2.10.0](https://github.com/alpinelinux/aports/blob/3.25-stable/main/expat/APKBUILD). Pour les trois suivants, voir les protections et limites ci-dessous. |
| Crypto++, libstdc++ et Poppler | 11 | Analyse détaillée ci-dessous. |

## Correctif BusyBox et catalogue Grype

Au [run nº 5](https://github.com/CharlesD61994/Pullbox/actions/runs/50110563963/job/154506093223), Grype détecte Alpine 3.25.1. Il reste trois lignes High pour la même CVE et aucune Critical. La base Grype du 17 décembre 2026 ne mentionne aucune correction de CVE-2026-38755. [Alpine a intégré le correctif ash dans 1.38.0-r13](https://github.com/alpinelinux/aports/commit/56d8982b5536a784f19e6f5dbb5a14c55d4d7b2a). Les paquets busybox-binsh et ssl_client proviennent de la même recette. Le problème concerne la profondeur de récursion de fonctions du shell. Pullbox démarre avec Python et appelle ses outils natifs par arguments, sans évaluer les entrées des utilisateurs dans ash.

Le Dockerfile impose au minimum r13. La validation hors ligne contrôle la révision APK et, pour r13, la présence du message de la nouvelle garde de récursion dans le binaire. La configuration Grype conserve les lignes visibles dans le tableau et exclut du verdict cette seule CVE pour les trois noms de paquets APK à cette révision exacte. Une autre CVE, une autre version ou un autre paquet reste bloquant au seuil High. Retirer les trois règles dès que la base reconnaît le correctif ou que la version change. Pour revérifier le verdict brut sans aucune exception, créer un fichier `raw.yaml` contenant `ignore: []` et lancer `grype -c raw.yaml --fail-on high "$image"`.

## Risques à réexaminer à chaque mise à jour

Le catalogue de vulnérabilités dépend de la distribution. Un changement de catalogue ne prouve pas la correction d’un défaut du code source. Aucun des avis ci-dessous ne fait l’objet d’une nouvelle exception.

- **Crypto++ 8.9.0-r2** reste nécessaire au [SDK MEGA épinglé](https://github.com/meganz/sdk/blob/e11a1a4648bdee70dac67ecb2200c1507e4de53c/src/crypto/cryptopp.cpp). La dernière [version publiée](https://github.com/weidai11/cryptopp/releases) examinée est 8.9.0. [CVE-2022-48570](https://www.cve.org/CVERecord?id=CVE-2022-48570) décrit la signature ECDSA jusqu’à 8.4. [CVE-2023-50981](https://github.com/weidai11/cryptopp/issues/1249) vise le traitement de points de courbe via ModularSquareRoot. [CVE-2024-28285](https://www.cve.org/CVERecord?id=CVE-2024-28285) vise ElGamal avec injection de faute et co-résidence. Aucun de ces chemins n’a été trouvé dans les sources du pont et du SDK utilisé. La compilation contrôle aussi les imports dynamiques directs du binaire avec `nm`. Ce contrôle ne constitue pas une preuve sur tous les appels internes de la bibliothèque. Réexaminer les deux derniers avis lors d’un changement de SDK ou de bibliothèque.
- **Expat 2.11.0** reste concerné par [CVE-2026-137992](https://github.com/libexpat/libexpat/pull/1537), [CVE-2026-141595](https://github.com/libexpat/libexpat/pull/1535) et [CVE-2026-141596](https://github.com/libexpat/libexpat/pull/1545). Les correctifs amont ont été fusionnés après cette version. Les lectures XML de Pullbox refusent les DTD avant traitement des listes d’attributs et les entités. Cela couvre ComicInfo, les indexeurs, NZBGet, la configuration et les diagnostics. Les deux analyses XML internes au générateur TPB concernent le XML qu’il produit lui-même. Une entrée contenant une DTD est désormais rejetée, même sans entité. Cette protection applicative ne met pas à jour les autres consommateurs natifs, dont fontconfig. Conserver la configuration système des polices sous contrôle de l’administrateur et surveiller les mises à jour de Python et du paquet Expat.
- **Poppler 25.12.0-r1** reste dans la plage de [CVE-2026-107705](https://www.cve.org/CVERecord?id=CVE-2026-107705). La condition publiée exige un mot de passe de plus de 127 octets passé à la bibliothèque pour un PDF chiffré. Le lecteur, le convertisseur et le vérificateur de Pullbox invoquent pdf2image sans mot de passe utilisateur ou propriétaire. Aucun champ ne fournit cette valeur. Réexaminer avant d’ajouter la lecture avec mot de passe et adopter un paquet corrigé dès que disponible.
- **libstdc++ 15.2.0-r9** reste utilisée par les exécutables natifs. [CVE-2026-95619](https://www.cve.org/CVERecord?id=CVE-2026-95619) concerne les allocations alignées de taille extrême. [GCC 15.2](https://github.com/gcc-mirror/gcc/blob/releases/gcc-15.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/new_opa.cc) privilégie posix_memalign sur les systèmes qui le fournissent, dont musl. [CVE-2026-102010](https://www.cve.org/CVERecord?id=CVE-2026-102010) concerne erase_if sur la file de priorité binaire GNU PBDS. Aucun usage de cette API n’a été trouvé dans le pont ou le SDK. L’absence de ces chemins dans chaque bibliothèque transitive n’est pas établie. Vérifier la prochaine mise à jour de GCC et reconstruire aussi les consommateurs C++.

## Vérification

Les procédures de [construction et de déploiement](README.md#construction-et-coolify) conservent les montages, la configuration, le port et l’UID/GID. Pour tester une image locale à la racine du dépôt avec Grype installé, exécuter les commandes suivantes sur la même révision.

```sh
set -eu
TPB_BASE=public bash scripts/build_tpb_image.sh
image="pullbox:tpb-1.3.0-public-$(git rev-parse HEAD | cut -c1-12)"
docker run --rm --network none --entrypoint apk "$image" list --installed
grype db update
grype -v --config .grype.yaml --fail-on high "$image"
```

Contrôler la distribution détectée, la date de la base Grype et le rapport du run exact avant publication. Un échec de l’analyse bloque la publication automatique. Les tests hors ligne ne sollicitent ni comptes MEGA ni services de production.
