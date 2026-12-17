import os
import sys
import logging
import json
from datetime import datetime, timedelta, timezone
import dlt
from dlt.sources.rest_api import rest_api_source
from dlt.sources.helpers import requests as dlt_requests
from google.cloud.logging.handlers import StructuredLogHandler
from google.cloud import secretmanager
from dotenv import load_dotenv

load_dotenv()

# Configuration Logging
log_format = os.getenv("LOG_FORMAT", "JSON").upper()
log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, log_level_name, logging.INFO)

if log_format == "JSON":
    # Configuration Cloud Logging (JSON Structuré)
    project_id = os.getenv("GOOGLE_CLOUD_PROJECT")
    handler = StructuredLogHandler(project=project_id)
    logging.getLogger().addHandler(handler)
    os.environ["RUNTIME__LOG_FORMAT"] = "JSON"
else:
    # Format texte standard
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stdout
    )
    # dlt interprète RUNTIME__LOG_FORMAT comme un format `{`-style (sauf "JSON").
    # "TEXT" littéral -> 'invalid format: no fields'. On passe un vrai format.
    os.environ["RUNTIME__LOG_FORMAT"] = "{asctime}|[{levelname}]|{name}|{message}"

logging.getLogger().setLevel(log_level)
os.environ["RUNTIME__LOG_LEVEL"] = log_level_name
logging.captureWarnings(True)

def get_secret(secret_name):
    """Récupère un secret depuis GCP Secret Manager."""
    client = secretmanager.SecretManagerServiceClient()
    try:
        response = client.access_secret_version(request={"name": secret_name})
        return response.payload.data.decode("UTF-8").strip()
    except Exception as e:
        logging.error(f"Erreur lors de l'accès au secret {secret_name}: {e}")
        return None

def max_ignoring_future(values):
    """`last_value_func` dlt : max du curseur en ignorant les dates dans le futur.

    Une seule ligne source avec une date aberrante (ex. 2032) suffit a bloquer
    un incremental `max` : le curseur saute dans le futur et tous les runs
    suivants ne ramenent plus rien, sans erreur.
    Vaut pour des curseurs en chaine ISO 8601. La tolerance d'un jour couvre les
    dates en heure locale sans fuseau, quel que soit le decalage avec UTC.
    """
    limit = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    past = [v for v in values if v is not None and str(v)[:19] <= limit]
    return max(past) if past else None


# Fonctions de curseur utilisables par leur nom dans API_CONFIG (qui est du JSON,
# donc sans callable) : "incremental": {"last_value_func": "max_ignoring_future"}.
LAST_VALUE_FUNCS = {"max_ignoring_future": max_ignoring_future}


def resolve_last_value_funcs(resources):
    """Remplace les noms de LAST_VALUE_FUNCS par le callable. "min"/"max" restent a dlt."""
    for resource in resources:
        endpoint = resource.get("endpoint") if isinstance(resource, dict) else None
        if not isinstance(endpoint, dict):
            continue
        params = endpoint.get("params") or {}
        for config in [endpoint.get("incremental"), *params.values()]:
            if isinstance(config, dict) and config.get("last_value_func") in LAST_VALUE_FUNCS:
                config["last_value_func"] = LAST_VALUE_FUNCS[config["last_value_func"]]


def run_pipeline():
    # Paramètres de base
    base_url = os.getenv("API_BASE_URL")
    bq_dataset_id = os.getenv("BQ_DATASET_ID")
    bq_project_id = os.getenv("GOOGLE_CLOUD_PROJECT")
    api_config_raw = os.getenv("API_CONFIG", "{}")
    
    if not base_url or not bq_dataset_id:
        logging.error("API_BASE_URL et BQ_DATASET_ID sont requis.")
        sys.exit(1)

    # Récupération de l'authentification (optionnelle)
    api_secret_name = os.getenv("API_SECRET")
    auth_config = {}
    if api_secret_name:
        secret_value = get_secret(api_secret_name)
        if secret_value:
            # On suppose par défaut que c'est un token Bearer ou spécifié par API_AUTH_TYPE
            auth_type = os.getenv("API_AUTH_TYPE", "bearer").lower()
            if auth_type == "bearer":
                auth_config = {"token": secret_value}
            elif auth_type == "api_key":
                auth_config = {
                    "type": "api_key",
                    "api_key": secret_value,
                    "name": os.getenv("API_KEY_NAME", "Authorization"),
                    "location": os.getenv("API_KEY_LOCATION", "header")
                }
            logging.info(f"Authentification {auth_type} configurée via Secret Manager.")

    # Parsing de la configuration des endpoints
    try:
        api_config = json.loads(api_config_raw)
    except json.JSONDecodeError as e:
        logging.error(f"Erreur lors du parsing de API_CONFIG: {e}")
        sys.exit(1)

    resolve_last_value_funcs(
        [*api_config.get("resources", []), api_config.get("resource_defaults", {})]
    )

    logging.info(f"Démarrage de la pipeline API -> BigQuery (Dataset: {bq_dataset_id})")

    # Configuration de la source REST API dlt
    source_config = {
        "client": {
            "base_url": base_url,
            "auth": auth_config if auth_config else None,
            "paginator": api_config.get("paginator", "auto")
        },
        "resource_defaults": api_config.get("resource_defaults", {
            "primary_key": "id",
            "write_disposition": "merge",
        }),
        "resources": api_config.get("resources", [])
    }

    # Timeout / retries HTTP configurables (optionnel, rétro-compatible).
    # Utile pour les gros exports lents (ex: /exports/json de plusieurs M de lignes)
    # qui dépassent le timeout par défaut de dlt.
    # API_REQUEST_TIMEOUT : "<read>" (secondes) ou "<connect>,<read>".
    # API_REQUEST_MAX_ATTEMPTS : nombre de tentatives (défaut dlt = 5).
    request_timeout_raw = os.getenv("API_REQUEST_TIMEOUT")
    if request_timeout_raw:
        try:
            if "," in request_timeout_raw:
                connect_s, read_s = (float(x) for x in request_timeout_raw.split(",", 1))
                request_timeout = (connect_s, read_s)
            else:
                request_timeout = float(request_timeout_raw)
        except ValueError as e:
            logging.error(f"API_REQUEST_TIMEOUT invalide ('{request_timeout_raw}'): {e}")
            sys.exit(1)

        client_kwargs = {"request_timeout": request_timeout}
        max_attempts_raw = os.getenv("API_REQUEST_MAX_ATTEMPTS")
        if max_attempts_raw:
            try:
                client_kwargs["request_max_attempts"] = int(max_attempts_raw)
            except ValueError as e:
                logging.error(f"API_REQUEST_MAX_ATTEMPTS invalide ('{max_attempts_raw}'): {e}")
                sys.exit(1)

        source_config["client"]["session"] = dlt_requests.Client(**client_kwargs).session
        # NB: rest_api attend une requests.Session sur client.session, d'où .session
        # sur le wrapper dlt_requests.Client (qui porte la config timeout/retry).
        logging.info(f"Session HTTP personnalisée : timeout={request_timeout}s, "
                     f"max_attempts={client_kwargs.get('request_max_attempts', 'défaut')}.")

    source = rest_api_source(source_config)

    # Destination BigQuery
    destination_params = {"location": os.getenv("BQ_LOCATION", "EU")}
    if bq_project_id:
        destination_params["project_id"] = bq_project_id

    bucket_url = os.getenv("BUCKET_URL")
    staging = 'filesystem' if bucket_url else None

    pipeline_name = os.getenv("PIPELINE_NAME", f"api_to_bq_{bq_dataset_id}")
    
    pipeline = dlt.pipeline(
        pipeline_name=pipeline_name,
        destination=dlt.destinations.bigquery(**destination_params, loader_file_format="parquet"),
        dataset_name=bq_dataset_id,
        staging=staging,
        progress="log",
    )

    try:
        logging.info("Exécution du pipeline dlt...")
        load_info = pipeline.run(source)
        logging.info(f"Pipeline terminée. Info: {load_info}")
    except Exception as e:
        logging.error(f"Erreur fatale lors de l'exécution: {e}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    run_pipeline()
