# Documentation

L'ensemble de la [documentation](https://rnb.beta.gouv.fr/doc) destinée aux utilisateurs du RNB est accessible sur notre site sous forme d'un Gitbook.
Ce readme est quant à lui destiné aux personnes amenées à contribuer au code du projet.


# RNB-coeur

RNB-coeur contient le backend du projet RNB.

Le code du [site internet du RNB](https://rnb.beta.gouv.fr/) est quant à lui publié dans [ce repo](https://github.com/fab-geocommuns/RNB-site).

RNB-coeur est la partie backend du projet RNB, codé en Python/Django. Il contient :

- le modèle de données (base PostgreSQL) et la logique métier
- les outils d'import des bâtiments
- les API bâtiments
- les API Autorisations du Droit des Sols (ADS)

## Installation en local

Pour contribuer à ce repo, il faut commencer par le faire tourner en local sur sa machine. Nous parlons ici de contribution au code du RNB, pas au contenu du référentiel. Il vous faudra :

### 1. Installer git et docker sur votre machine

### 2. Cloner le repo
`git clone git@github.com:fab-geocommuns/RNB-coeur.git`

### 3. Renseigner les fichiers de configuration

Créez les fichiers de configuration des variables d’environnement locales (.env.*.dev) à partir des fichiers d’exemple (.env.*.example).
Ces fichiers contiennent les paramètres nécessaires au fonctionnement de l’application en local.
Le détail des paramètres à modifier est disponible dans chacun des fichiers d'exemple.

Pour les générer automatiquement :
```
make env-local
```

### 4. Construire et démarrer les conteneurs docker

```
docker compose build
docker compose up -d
```

Metabase ne démarre pas avec cette commande (profil dédié). Pour le lancer aussi :
```
docker compose --profile metabase up -d
```

Le serveur local est lancé à l'adresse http://localhost:8000

#### Passage de PostgreSQL 16 à 17 (base locale existante)

Le conteneur `db` utilise `postgis/postgis:17-3.5`. Une base créée en 16 ne démarre pas en 17 : après `git pull` et `docker compose up -d`, `db` redémarre en boucle et `docker compose logs db` affiche :

```
FATAL:  database files are incompatible with server
```

`docker-compose.test.yml` partage le même volume (`name: rnb-coeur`) : faire la procédure une seule fois suffit. Ne pas la rejouer avec `-f docker-compose.test.yml` : son `down -v` effacerait la base restaurée.

**Option A : repartir d'une base vide**

```
docker compose down -v
docker compose up -d
```

`down -v` supprime les volumes du projet (base et RabbitMQ local). Les migrations sont jouées au démarrage de `web`. Réimporter ensuite des données (§ 6).

**Option B : garder ses données**

Tant que `db` tourne encore en 16 (après le `git pull`, avant tout `up`) :

```
docker compose stop web worker celery_beat
docker compose exec -T db pg_dump -U postgres -Fc -f /tmp/rnb_pg16.dump postgres
docker compose cp db:/tmp/rnb_pg16.dump ./rnb_pg16.dump
```

Le `stop` évite qu'une écriture arrive après le dump : elle serait perdue au `down -v`.

Si `db` boucle déjà en 17 : remettre temporairement `postgis/postgis:16-3.5` dans `docker-compose.common.yml`, lancer `docker compose up -d --wait db` (les données n'ont pas été touchées), faire les trois commandes ci-dessus, `stop` compris, puis annuler la modification.

Puis :

```
docker compose down -v
docker compose up -d --wait db
docker compose cp ./rnb_pg16.dump db:/tmp/rnb_pg16.dump
docker compose exec -T db psql -U postgres -d template1 -c "DROP DATABASE postgres" -c "CREATE DATABASE postgres"
docker compose exec -T db pg_restore -U postgres -d postgres --no-owner /tmp/rnb_pg16.dump
docker compose exec -T db psql -U postgres -c "VACUUM (ANALYZE)"
docker compose up -d
```

Comme en option A, `down -v` supprime aussi le volume RabbitMQ local. La base est recréée vide depuis `template1` : l'image y crée sinon déjà les extensions PostGIS et leurs schémas (`tiger`, `topology`), et `pg_restore` échoue sur ces doublons.

Garder `rnb_pg16.dump` jusqu'à ce que tout fonctionne en 17 : c'est le seul retour possible (une base 17 ne se relit pas en 16). Le supprimer ensuite.

### 5. Créer un super utilisateur

```
docker exec -it web python manage.py createsuperuser
```

L'admin (`/admin/`) demande un code de double authentification, quel que soit `MFA_ENFORCEMENT`. Pour une première connexion, générer un code à usage unique :

```
docker exec -it web python manage.py addstatictoken <username>
```

Sur la page de connexion de l'admin, saisir l'identifiant et le mot de passe puis valider : la page revient avec « Veuillez saisir votre jeton OTP. » et un champ « Appareil OTP ». Y choisir « Backup Code », saisir le code affiché dans « Jeton OTP » (identifiant et mot de passe à nouveau), puis valider. Pour un accès durable, configurer une application d'authentification depuis la page de connexion de RNB-site.

### 6. Importer des données de travail

La commande `seed_local_db` remplit la base locale avec les bâtiments situés autour d'un ou plusieurs points GPS, extraits d'une base existante (typiquement la sandbox, copie de la prod). Elle importe aussi les adresses liées à ces bâtiments ainsi que les communes et départements concernés. Aucun utilisateur n'est copié.

Renseigner les paramètres dans `.env.seed.dev` (créé par `make env-local`, puis `docker compose up -d` pour le prendre en compte), puis :

```
docker exec -it web python manage.py seed_local_db
```

Chaque paramètre peut aussi être passé en ligne de commande, et est demandé de façon interactive s'il manque :

```
docker exec -it web python manage.py seed_local_db --point 48.8584,2.2945 --point 45.7640,4.8357 --radius-km 2
```

Avant l'import, la commande vérifie que les points sont en France, affiche le volume à importer et demande confirmation. `--truncate` vide d'abord les tables locales concernées, pour repartir de zéro.

## Double authentification (2FA)

La connexion par mot de passe (`POST /api/alpha/login/`) et l'admin acceptent un code d'application d'authentification (TOTP) ou un code de secours. Les clés API (`Authorization: Token`) et ProConnect ne sont pas concernés.

`MFA_ENFORCEMENT`, dans `.env.app.<env>`, règle `/login/` :

| Valeur | Effet |
|---|---|
| `OFF` | aucun code demandé, même aux comptes qui ont une application |
| `OPTIONAL` | code demandé aux comptes qui ont une application ; les autres doivent en configurer une s'ils sont staff ou superuser, sinon elle leur est proposée (`mfa_setup_suggested: true`) |
| `REQUIRED` | tout compte doit avoir une application ; valeur appliquée si la variable est absente |

Une autre valeur fait échouer le démarrage. Dans le vault Ansible de RNB-infra, la mettre entre guillemets (`"OFF"`) : sans guillemets, YAML la lit comme un booléen. La règle est dans `login_mfa_outcome` (`app/batid/services/mfa.py`). L'admin exige le code quel que soit le mode.

Depuis l'admin :

* téléphone perdu : action « Réinitialiser la double authentification » sur l'utilisateur, qui reconfigure son application à la connexion suivante. Un utilisateur ne peut pas remplacer lui-même une application déjà confirmée ;
* premier accès à l'admin : `addstatictoken`, voir « Créer un super utilisateur ».

## Lancer les tests
```
docker exec -ti web python manage.py test
```

## Déploiement et migrations

Le déploiement se fait sans coupure : les migrations passent dans un conteneur jetable, puis le nouveau `web` remplace l'ancien. Pendant environ 1 min 30, l'ancien code tourne donc sur le nouveau schéma. C'est le cas de tout déploiement sans coupure (release phase de Heroku, Job Kubernetes…).

**Toute migration doit fonctionner avec la version précédente du code.** En pratique :

* ajouter une table, un index, une colonne nullable ou avec `db_default` : rien de particulier ;
* renommer un champ : le renommer côté Python en gardant `db_column="ancien_nom"`, aucune migration en base ;
* supprimer un champ : le retirer du code avec une migration `SeparateDatabaseAndState` qui ne change que l'état Django (et rend la colonne nullable si elle est `NOT NULL`), puis faire le `DROP COLUMN` dans un déploiement suivant ;
* autre changement cassant (type de colonne, contrainte) : le découper, ou accepter environ 1 min 30 d'erreurs sur les routes concernées, à une heure calme.

Pendant environ 30 s, l'ancienne et la nouvelle version répondent toutes les deux : un changement d'API qui casse les clients (par exemple l'échange de code ProConnect de #1107) doit rester compatible le temps d'un déploiement, sinon accepter quelques erreurs.

`POSTGRES_STATEMENT_TIMEOUT` s'applique aussi à `migrate`. Une migration plus longue lève elle-même la limite avec `SET statement_timeout = '0'; SET lock_timeout = '5s';`, comme les migrations `0148` et `0156`. Un verrou `ACCESS EXCLUSIVE` bloque l'API en service pendant toute la migration. Le `lock_timeout` borne l'attente de ce verrou, pendant laquelle les requêtes de l'API s'accumulent derrière la migration : le garder court. Ces 5 s valent aussi pour les opérations `CONCURRENTLY` : elles ne bloquent pas l'API, mais attendent plusieurs fois la fin des transactions ouvertes sur la table, et le délai vaut pour chaque attente. Un `CREATE INDEX CONCURRENTLY` attend aussi les requêtes longues en cours sur les autres tables. S'il expire, le déploiement s'arrête et l'ancienne version reste en service : relancer plus tard, après avoir supprimé l'index `INVALID` si l'opération était un `CREATE INDEX`.

Une recopie de données ne se fait pas dans la migration mais dans une tâche Celery par lots. Chaque lot sélectionne avec `LIMIT` des lignes qui restent à traiter et s'écrit dans sa propre transaction courte ; la tâche s'arrête quand plus aucune ligne ne correspond, ce qui permet de la relancer là où elle s'était arrêtée. Sur `batid_building`, un changement de statut, d'adresses ou de géométrie passe par les fonctions métier du RNB. Remplir une nouvelle colonne se fait en SQL dans `building_versioning_dangerously_disabled()` (`batid/utils/db.py`), à l'intérieur de la transaction du lot. Sans lui, l'historique reçoit une version en trop par ligne, et la modification suivante du bâtiment peut échouer. `bulk_update` est refusé, et `ALTER TABLE ... DISABLE TRIGGER` n'est pas à utiliser.

Sur les serveurs, le conteneur `web` n'a pas de nom fixe : `docker exec web` ne fonctionne qu'en local. Utiliser, avec `<env>` = `prod`, `staging` ou `sandbox` :
```
cd /srv/RNB-coeur && docker compose -f docker-compose.<env>.yml exec web python manage.py …
```

La séquence du déploiement et son comportement en cas d'échec sont décrits dans la section « Déploiement de RNB-cœur » du [README de RNB-infra](https://github.com/fab-geocommuns/RNB-infra#readme).

## Ajouter une dépendance python

Nous utilisons [Poetry](https://python-poetry.org/) pour gérer nos dépendances Python.
Pour ajouter une dépendance au projet, il faut [installer](https://python-poetry.org/docs/#installation) Poetry sur son poste.

Puis executer la commande `poetry add nom_du_package`.

Cela va mettre à jour le fichier pyproject.toml qui liste les dépendances du projet, ainsi que le fichier poetry.lock.
pyproject.toml ne liste que nos dépendances directes, tandis que poetry.lock contient également toutes les dépendances de nos dépendances.
Il n'est pas recommandé d'éditer le fichier pyproject.toml à la main.

### Options supplémentaires

* spécifier une version du package : `poetry add celery="~5.4.0"`
* ajouter le package en dépendance de dev uniquement : `poetry add --group=dev notebook="~6.5.4"`

## Formattage du code

Le projet utilise [pre-commit](https://pre-commit.com/) pour garantir le bon formattage du code. La configuration se trouve [ici](https://github.com/fab-geocommuns/RNB-coeur/blob/main/.pre-commit-config.yaml).
[precommit-ci](https://pre-commit.ci/) tourne sur chaque PR et commit automatiquement les corrections de formattage en cas d'erreur.

Il est possible d'[installer](https://pre-commit.com/#install) pre-commit en local sur sa machine pour que les corrections soient faites avant même de créer la PR, lors de chaque commit fait en local.

## Effectuer des rapprochements

Retrouvez les étapes pour effectuer des rapprochements à partir d'un accès à une base du RNB dans la section [`Rapprochements`](app/notebooks/rapprochements/README.md)

## Durée de conservation du journal des appels à l'API

Les appels à l'API sont enregistrés dans la table `rest_framework_tracking_apirequestlog`, avec notamment l'adresse IP, l'utilisateur, le chemin et les paramètres d'URL (jetons masqués), le corps de la requête, et en cas d'erreur la trace de l'exception (colonne `errors`), qui peut reprendre une valeur refusée.

1. En base : 1 an. La tâche `purge_old_api_request_logs` supprime chaque nuit à 04:30 UTC, par lots, les lignes de plus d'un an, sans lancer de nouveau lot passé 1 h : un retard se résorbe les nuits suivantes.
2. Sauvegardes : jusqu'à 35 jours (copie OVH hebdomadaire supprimée au passage qui suit ses 30 jours, sauvegardes automatiques Scaleway 20 jours, export Scaleway 7 jours), hors envois OVH inachevés, jamais supprimés pour l'instant.
3. Journaux des conteneurs : effacés à chaque recréation du conteneur, sans limite de volume pour l'instant.

## A propos du RNB

La mission du RNB est de référencer l’intégralité des bâtiments du territoire français au sein d’un géocommun

Il s'agit d'un projet porté et financé par :
- l'Institut national de l’information géographique et forestière (IGN)
- l'Agence de l'environnement et de la maîtrise de l'énergie (Ademe)
- le Centre scientifique et technique du bâtiment (CSTB)
- la Direction générale de l'aménagement, du logement et de la nature (DGALN)

Le projet est incubé au sein du programme beta.gouv.fr.

## License

Projet distribué sous la License Apache 2. Voir la [`LICENSE`](LICENSE) pour plus de détails.
