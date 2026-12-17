# API to BigQuery dlt Ingestor

Cette image permet d'ingérer des données depuis n'importe quelle API REST vers Google BigQuery en utilisant la puissance de `dlt`.

## Configuration

La configuration se fait via des variables d'environnement.

### Paramètres GCP
- `GOOGLE_CLOUD_PROJECT` : ID du projet Google Cloud (Requis).
- `BQ_DATASET_ID` : Nom du dataset BigQuery cible (Requis).
- `BQ_LOCATION` : Localisation du dataset (Défaut: `EU`).
- `BUCKET_URL` : (Optionnel) URL GCS pour le staging (ex: `gs://my-bucket/staging`).

### Paramètres API
- `API_BASE_URL` : URL de base de l'API (ex: `https://api.github.com/`).
- `API_SECRET` : Nom (chemin Secret Manager) du secret contenant le token/clé (Optionnel).
- `API_AUTH_TYPE` : Type d'auth (`bearer` ou `api_key`. Défaut: `bearer`).
- `API_KEY_NAME` : (auth `api_key`) nom du paramètre/header (Défaut: `Authorization`).
- `API_KEY_LOCATION` : (auth `api_key`) `header` (défaut), `query` ou `cookie`.
- `API_CONFIG` : JSON définissant les ressources et l'incrémental.

### Robustesse réseau (optionnel)
Utile pour les gros `/exports` lents qui dépassent le timeout par défaut de `dlt`.
- `API_REQUEST_TIMEOUT` : timeout HTTP en secondes — `"<read>"` ou `"<connect>,<read>"` (ex: `"600"` ou `"10,600"`).
- `API_REQUEST_MAX_ATTEMPTS` : nombre de tentatives (Défaut `dlt` = 5).

Non défini ⇒ comportement `dlt` par défaut (rétro-compatible).

### Exemple de `API_CONFIG` (Incrémental)
```json
{
  "resources": [
    {
      "name": "issues",
      "endpoint": {
        "path": "repos/owner/repo/issues",
        "params": {
          "since": {
            "type": "incremental",
            "cursor_path": "updated_at",
            "initial_value": "2024-01-01T00:00:00Z"
          }
        }
      }
    }
  ]
}
```

### Incrémental avec placeholder (filtre côté serveur)

Quand l'API attend une **expression** de filtre (et non une simple valeur), on injecte la
valeur du curseur via le placeholder `{incremental.start_value}` dans `params`, et on déclare
le bloc `incremental` à côté. `dlt` remplace le placeholder par `initial_value` au 1er run, puis
par le max du curseur aux runs suivants → l'API ne renvoie que les nouvelles lignes.

#### Exemple OpenDataSoft (ODS Explore v2) — détail des hits, gros volume

`ods-api-monitoring` peut compter plusieurs millions de lignes ; l'endpoint `records` plafonne
à 10000, donc on passe par `exports/json` (tableau plat, non paginé) + filtre incrémental `where`.

```json
{
  "paginator": { "type": "single_page" },
  "resource_defaults": {},
  "resources": [
    {
      "name": "ods_api_monitoring",
      "write_disposition": "append",
      "endpoint": {
        "path": "monitoring/datasets/ods-api-monitoring/exports/json",
        "data_selector": "$",
        "params": { "where": "timestamp > '{incremental.start_value}'" },
        "incremental": { "cursor_path": "timestamp", "initial_value": "1970-01-01T00:00:00Z" }
      }
    }
  ]
}
```

Avec `API_AUTH_TYPE=api_key`, `API_KEY_NAME=apikey`, `API_KEY_LOCATION=query`.

- **`resource_defaults: {}`** est requis : le défaut intégré (`primary_key: "id"`, `merge`) ferait
  échouer l'incrémental (`id` absent de l'export) — on le neutralise.
- **`append`** (pas `merge`) : l'incrémental `>` strict ne renvoie que le strictement nouveau à
  chaque run → pas de doublon, pas besoin de clé. (Un `merge` ici échouerait : l'export n'a pas de
  `record.id`, et une clé naturelle inclurait des colonnes nullables → `Cannot coerce NULL`.)
- 1er run = fenêtre complète (prévoir `API_REQUEST_TIMEOUT` élevé + mémoire), runs suivants = le nouveau.
  Les lignes déjà chargées restent → historique conservé au-delà de la fenêtre glissante de l'API.

### Curseur protégé contre les dates dans le futur

Par défaut le curseur incrémental est le **max** de `cursor_path`. Une seule ligne source avec
une date aberrante (ex. `2032-03-17`) suffit donc à le bloquer : tous les runs suivants demandent
« modifié depuis 2032 », ne ramènent rien, et le job reste vert.

Pour s'en protéger, nommer la fonction de curseur dans le bloc `incremental` :

```json
"incremental": {
  "cursor_path": "dateMaj",
  "initial_value": "2000-01-01T00:00:00",
  "last_value_func": "max_ignoring_future"
}
```

- Les valeurs au-delà de **maintenant + 1 jour** (UTC) sont ignorées pour le calcul du curseur.
  La tolérance d'un jour couvre les dates en heure locale sans fuseau.
- Vaut pour des curseurs en **chaîne ISO 8601** (`AAAA-MM-JJTHH:MM:SS…`).
- Les lignes datées dans le futur ne sont plus chargées (sauf au tout premier run d'un incrémental
  sans `initial_value`) : elles restent telles que chargées précédemment.
- Un curseur **déjà** bloqué dans le futur n'est pas réparé : il faut en plus réinitialiser l'état
  dlt du pipeline.

## Build & Run
```bash
docker build -t api-to-bq-dlt .
docker run --env-file .env api-to-bq-dlt
```