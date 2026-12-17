# Projet VR Backend

FastAPI reçoit les scans de Unity, référence les tâches dans SQLite et sert les scènes SPZ depuis le bucket OSS privé. Le projet utilise Python 3.12 et les versions de dépendances relevées sur l'ECS.

## Configuration locale

Depuis le dossier `Backend/` :

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
umask 077
cp .env.example .env
```

Renseigner son propre jeton et le nom du bucket dans `.env`. Ce fichier est ignoré par Git. Depuis le même dossier :

```bash
set -a
. ./.env
set +a
.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Les routes et SQLite peuvent être testés en local. Les opérations OSS utilisent le rôle RAM de l'instance ECS et l'adresse privée du bucket. Elles s'exécutent sur l'ECS.

| Méthode | Route | Fonction |
| --- | --- | --- |
| GET | `/health` | Vérifie que le processus répond |
| POST | `/jobs` | Enregistre le ZIP d'un scan et renvoie son identifiant de tâche |
| GET | `/jobs/{jobId}` | Renvoie l'état d'une tâche |
| GET | `/scenes` | Liste les scènes publiées |
| GET | `/scenes/{sceneId}/asset` | Télécharge le fichier SPZ |

Toutes les routes utilisent le jeton Bearer. L’envoi Unity utilise un corps `application/zip` et les en-têtes `X-Scan-Id` et `Idempotency-Key`.

## Publier une scène sur l'ECS

Charger la configuration du service, puis exécuter depuis `Backend/` avec le compte du service :

```bash
.venv/bin/python -m scripts.publish_scene /chemin/scene.spz \
  --scene-id demo-cat \
  --title "Cat Demo"
```

Le script vérifie le fichier, écrit l’objet `scenes/<sceneId>/scene.spz` et compare son empreinte avant de l’enregistrer dans SQLite. Réexécuter la commande avec la même scène est possible. Chaque scène possède un seul fichier publié. Ajouter `--job-id <jobId>` pour associer la scène à une tâche existante et passer celle-ci à l’état `ready` lors de la publication.

## Reprendre la base existante sur l'ECS

Régler `PROJET_VR_DATA_DIR=/home/ecs-user/projet-vr-api/data` dans l’environnement du service avant de changer son dossier de démarrage. La base `jobs.sqlite3` garde ainsi les scans et les scènes déjà enregistrés. Configurer aussi `PROJET_VR_OSS_BUCKET` avec le nom du bucket actuel. Le compte du service doit pouvoir écrire dans le dossier de données. Le jeton, les fichiers de base de données et les assets restent hors du dépôt.
