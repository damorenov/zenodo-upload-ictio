"""
Carga masiva de imágenes a Zenodo desde un CSV todo en la misma carpeta.

Flujo API (https://developers.zenodo.org/):
  1. POST /deposit/depositions  — crea el depósito con metadatos
  2. PUT  {bucket_url}/{filename} — sube archivo al bucket
  3. POST /deposit/depositions/{id}/actions/publish — publica

Límite documentado: ~30 req/min en endpoints autenticados.
Cada imagen ≈ 4–5 requests (incl. envío a comunidad y verificación DwC); pausas configurables vía .env.
"""

from __future__ import annotations

import csv
import logging
import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

# ── Configuración (.env) ──────────────────────────────────────────────────────

def _env(key: str, default: str | None = None) -> str:
    value = os.getenv(key, default)
    if value is None or value.strip() == "":
        if default is not None:
            return default
        raise SystemExit(f"Variable de entorno obligatoria no definida: {key}")
    return value.strip()


def _env_float(key: str, default: float) -> float:
    return float(os.getenv(key, str(default)))


def _env_int(key: str, default: int) -> int:
    return int(os.getenv(key, str(default)))


ACCESS_TOKEN = _env("ZENODO_ACCESS_TOKEN")
BASE_URL = _env("ZENODO_BASE_URL", "https://sandbox.zenodo.org/api/")
if not BASE_URL.endswith("/"):
    BASE_URL += "/"

COMMUNITY_ID = _env("ZENODO_COMMUNITY_ID")
COMMUNITY_AUTO_ACCEPT = os.getenv(
    "ZENODO_COMMUNITY_AUTO_ACCEPT", "false"
).strip().lower() in ("1", "true", "yes")
PUBLISHER = os.getenv("ZENODO_PUBLISHER", "Alianza Aguas Amazónicas").strip()
DATA_DIR = Path(_env("DATA_DIR", "./data"))
CSV_PATH = DATA_DIR / _env("CSV_FILENAME", "metadata.csv")
LOG_PATH = Path(_env("UPLOAD_LOG_CSV", "upload_log.csv"))
RECORD_MAP_PATH = Path(_env("RECORD_MAP_CSV", "record_id_mapping.csv"))

DELAY_BETWEEN_UPLOADS = _env_float("DELAY_BETWEEN_UPLOADS", 8.0)
DELAY_BETWEEN_REQUESTS = _env_float("DELAY_BETWEEN_REQUESTS", 1.5)
MAX_RETRIES = _env_int("MAX_RETRIES", 3)
RETRY_BASE_DELAY = _env_int("RETRY_BASE_DELAY", 10)

DWC_ENABLED = os.getenv("ZENODO_DWC_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)
DWC_BASIS_OF_RECORD = os.getenv("ZENODO_DWC_BASIS_OF_RECORD", "HumanObservation").strip()

# Columna CSV → término Darwin Core (https://dwc.tdwg.org/terms/)
DWC_CSV_MAP: dict[str, str] = {
    "observation_id": "dwc:occurrenceID",
    "species": "dwc:scientificName",
    "common_name": "dwc:vernacularName",
    "locality": "dwc:locality",
    "verbatim_locality": "dwc:verbatimLocality",
    "obs_date": "dwc:eventDate",
    "decimal_latitude": "dwc:decimalLatitude",
    "decimal_longitude": "dwc:decimalLongitude",
    "country": "dwc:country",
    "state_province": "dwc:stateProvince",
    "catalog_number": "dwc:catalogNumber",
    "institution_code": "dwc:institutionCode",
    "collection_code": "dwc:collectionCode",
    "description": "dwc:occurrenceRemarks",
}

AUTH_HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"}

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("upload.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


# ── Rate-limit tracker ────────────────────────────────────────────────────────

class RateLimiter:
    """Controla el tiempo de requests para evitar HTML error 429 / headers de rate-limit."""

    def __init__(self, min_gap: float = DELAY_BETWEEN_REQUESTS):
        self.min_gap = min_gap
        self._last_call = 0.0

    def wait(self):
        elapsed = time.time() - self._last_call
        if elapsed < self.min_gap:
            time.sleep(self.min_gap - elapsed)
        self._last_call = time.time()

    def handle_response(self, response: requests.Response):
        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining is not None and int(remaining) < 5:
            log.warning(
                "  Rate-limit cercano (remaining=%s), pausando 15 s...",
                remaining,
            )
            time.sleep(15)

    def handle_429(self, response: requests.Response):
        retry_after = response.headers.get("Retry-After")
        wait_secs = int(retry_after) if retry_after else 60
        log.warning(
            "  429 Too Many Requests — esperando %s s antes de reintentar...",
            wait_secs,
        )
        time.sleep(wait_secs)


limiter = RateLimiter()


# ── Helpers ───────────────────────────────────────────────────────────────────

def api_request(method: str, url: str, **kwargs) -> requests.Response:
    """Request autenticado con Bearer token y throttling."""
    limiter.wait()
    headers = {**AUTH_HEADERS, **kwargs.pop("headers", {})}
    response = requests.request(
        method, url, headers=headers, timeout=120, **kwargs
    )
    limiter.handle_response(response)
    if response.status_code == 429:
        limiter.handle_429(response)
        raise requests.HTTPError("429 Too Many Requests", response=response)
    response.raise_for_status()
    return response


def format_api_error(response: requests.Response) -> str:
    """Texto legible del cuerpo JSON de error de Zenodo."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:500] or f"HTTP {response.status_code}"
    parts = [body.get("message") or f"HTTP {response.status_code}"]
    for err in body.get("errors") or []:
        field = err.get("field", "?")
        for msg in err.get("messages") or []:
            parts.append(f"{field}: {msg}")
    return "; ".join(p for p in parts if p)


def is_dwc_validation_error(response: requests.Response) -> bool:
    """True si el 400 apunta a metadata.custom (no a otros campos)."""
    try:
        body = response.json()
    except ValueError:
        return False
    for err in body.get("errors") or []:
        if "custom" in (err.get("field") or ""):
            return True
    return False


def get_logged_upload(filename: str) -> dict | None:
    if not LOG_PATH.exists():
        return None
    with LOG_PATH.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row.get("filename") == filename and row.get("status") == "ok":
                return row
    return None


def already_uploaded(filename: str) -> bool:
    return get_logged_upload(filename) is not None


_record_map_observation_ids: set[str] | None = None


def _load_record_map_observation_ids() -> set[str]:
    global _record_map_observation_ids
    if _record_map_observation_ids is None:
        _record_map_observation_ids = set()
        if RECORD_MAP_PATH.exists():
            with RECORD_MAP_PATH.open(newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    oid = row.get("observation_id", "").strip()
                    if oid:
                        _record_map_observation_ids.add(oid)
    return _record_map_observation_ids


def write_record_map(observation_id: str, record_id: str | int) -> None:
    """Append observation_id → record_id for link generation (skips duplicates)."""
    oid = observation_id.strip()
    rid = str(record_id).strip()
    if not oid or not rid:
        return
    seen = _load_record_map_observation_ids()
    if oid in seen:
        return
    file_exists = RECORD_MAP_PATH.exists()
    with RECORD_MAP_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["observation_id", "record_id"])
        if not file_exists:
            writer.writeheader()
        writer.writerow({"observation_id": oid, "record_id": rid})
    seen.add(oid)


def write_log(row: dict):
    file_exists = LOG_PATH.exists()
    fieldnames = ["filename", "status", "record_id", "doi", "error"]
    with LOG_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def build_party(row: dict) -> dict:
    """Nombre para creators/contributors: persona 'Apellido, Nombre' u organización."""
    if row.get("family_name", "").strip():
        party: dict = {
            "name": f"{row['family_name'].strip()}, {row.get('given_names', '').strip()}",
        }
    else:
        party = {"name": row.get("org_name", "").strip() or "Unknown"}
    if row.get("affiliation", "").strip():
        party["affiliation"] = row["affiliation"].strip()
    return party


def build_contributor(row: dict) -> dict:
    """Rol DataCollector (vocabulario controlado de la API Zenodo)."""
    return {**build_party(row), "type": "DataCollector"}


def build_identifiers(row: dict) -> list[dict]:
    """Identificadores alternativos (DataCite) — metadata.identifiers en Deposit API."""
    value = row.get("identifier", "").strip()
    if not value:
        return []
    return [{"identifier": value, "scheme": "other"}]


def build_darwin_core_custom(row: dict) -> dict[str, list[str]]:
    """
    Metadatos DwC en metadata.custom (formato Zenodo: valores como listas).
    Ver https://zenodo.org/api/records/10882735 como ejemplo publicado.
    """
    custom: dict[str, list[str]] = {}
    for csv_col, dwc_term in DWC_CSV_MAP.items():
        value = row.get(csv_col, "").strip()
        if value:
            custom[dwc_term] = [value]
    if DWC_BASIS_OF_RECORD:
        custom["dwc:basisOfRecord"] = [DWC_BASIS_OF_RECORD]
    return custom


def verify_darwin_core_on_record(record_id: int | str) -> dict[str, list[str]] | None:
    """Tras publicar, comprueba si Zenodo persistió metadata.custom."""
    try:
        r = api_request("GET", f"{BASE_URL}records/{record_id}")
        meta = r.json().get("metadata", {})
        custom = meta.get("custom") or meta.get("custom_fields")
        if isinstance(custom, dict) and custom:
            return custom
    except requests.RequestException as e:
        log.warning("  No se pudo verificar DwC en el registro %s: %s", record_id, e)
    return None


_community_api_id: str | None = None


def resolve_community_api_id() -> str:
    """Resuelve slug/.env → id interno vía GET /communities/{slug}."""
    global _community_api_id
    if _community_api_id is None:
        r = api_request("GET", f"{BASE_URL}communities/{COMMUNITY_ID}")
        data = r.json()
        _community_api_id = data.get("id") or COMMUNITY_ID
        log.info(
            "Comunidad '%s' resuelta (id API: %s)",
            COMMUNITY_ID,
            _community_api_id,
        )
    return _community_api_id


def submit_record_to_community(record_id: int | str) -> None:
    """
    Asocia un registro publicado a la comunidad (API InvenioRDM / Zenodo nuevo).
    metadata.communities en Deposit API ya no basta; ver zen4R submitRecordToCommunities.
    """
    payload = {"communities": [{"id": resolve_community_api_id()}]}
    r = api_request(
        "POST",
        f"{BASE_URL}records/{record_id}/communities",
        json=payload,
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
    )
    log.info("    → Solicitud de inclusión en comunidad '%s' enviada", COMMUNITY_ID)

    if not COMMUNITY_AUTO_ACCEPT:
        return

    for item in r.json().get("processed") or []:
        request_id = item.get("request_id")
        if not request_id:
            req = item.get("request") or {}
            request_id = req.get("id")
        if request_id:
            accept_community_request(request_id, record_id)


def accept_community_request(request_id: str, record_id: int | str) -> None:
    """Acepta una solicitud community-inclusion (requiere rol curador/manager/owner)."""
    try:
        api_request(
            "POST",
            f"{BASE_URL}requests/{request_id}/actions/accept",
            json={},
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        )
        log.info(
            "    → Solicitud %s aceptada; registro %s incluido en '%s'",
            request_id,
            record_id,
            COMMUNITY_ID,
        )
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 403:
            log.warning(
                "    → No se pudo aceptar la solicitud %s automáticamente: "
                "el token no tiene rol de curador en '%s'. "
                "Aprueba en la UI o ajusta la política de revisión de la comunidad.",
                request_id,
                COMMUNITY_ID,
            )
            return
        raise


def build_description(row: dict) -> str:
    """HTML de descripción: solo párrafos con etiqueta si la columna tiene valor."""
    parts: list[str] = []
    for col, label in (
        ("common_name", "Nombre común"),
        ("species", "Especie"),
        ("locality", "Cuenca"),
        ("obs_date", "Fecha de observación"),
    ):
        value = row.get(col, "").strip()
        if value:
            parts.append(f"<p>{label}: {value}</p>")
    extra = row.get("description", "").strip()
    if extra:
        parts.append(f"<p>{extra}</p>")
    return "".join(parts)


def build_metadata(row: dict, *, include_dwc: bool = True) -> dict:
    metadata: dict = {
        "title": f"Fotografía {row['observation_id']}",
        "upload_type": "image",
        "image_type": "photo",
        "publication_date": row["publication_date"],
        "description": build_description(row),
        "creators": [build_party(row)],
        "contributors": [build_contributor(row)],
        "imprint_publisher": PUBLISHER,
        "access_right": "open",
        "license": "other-open",
        "notes": (
            "License: Cornell Media Licensing Agreement — "
            "https://support.ebird.org/en/support/solutions/articles/"
            "48000952192-cornell-media-licensing-agreement\n\n"
            f"{row.get('license_text', '')}"
        ),
    }
    ids = build_identifiers(row)
    if ids:
        metadata["identifiers"] = ids
    if DWC_ENABLED and include_dwc:
        dwc = build_darwin_core_custom(row)
        if dwc:
            metadata["custom"] = dwc
    return {"metadata": metadata}


# ── Upload de una imagen ──────────────────────────────────────────────────────

def upload_one(row: dict) -> dict:
    filename = row["filename"].strip()
    file_path = DATA_DIR / filename

    def create_deposition(*, include_dwc: bool) -> requests.Response:
        return api_request(
            "POST",
            f"{BASE_URL}deposit/depositions",
            json=build_metadata(row, include_dwc=include_dwc),
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        )

    include_dwc = DWC_ENABLED
    try:
        r = create_deposition(include_dwc=include_dwc)
    except requests.HTTPError as e:
        if (
            include_dwc
            and e.response is not None
            and e.response.status_code == 400
            and is_dwc_validation_error(e.response)
        ):
            log.warning(
                "    → Deposit API rechazó metadata.custom; reintentando sin DwC..."
            )
            include_dwc = False
            try:
                r = create_deposition(include_dwc=False)
            except requests.HTTPError as retry_err:
                if retry_err.response is not None:
                    log.error(
                        "    → Error API (sin DwC): %s",
                        format_api_error(retry_err.response),
                    )
                raise
        else:
            if e.response is not None:
                log.error("    → Error API: %s", format_api_error(e.response))
            raise
    deposition = r.json()
    dep_id = deposition["id"]
    bucket_url = deposition["links"]["bucket"]
    log.info("    → Depósito creado: %s", dep_id)

    with file_path.open("rb") as fp:
        api_request("PUT", f"{bucket_url}/{filename}", data=fp)
    log.info("    → Archivo subido")

    r = api_request(
        "POST",
        f"{BASE_URL}deposit/depositions/{dep_id}/actions/publish",
    )
    published = r.json()
    log.info("    → Publicado")

    record_id = published.get("record_id") or published.get("id") or dep_id
    doi = published.get("doi", "") or published.get("metadata", {}).get("doi", "")
    result = {"record_id": record_id, "doi": doi, "dwc_terms": []}

    submit_record_to_community(record_id)

    if DWC_ENABLED and include_dwc:
        posted = build_darwin_core_custom(row)
        if posted:
            result["dwc_terms"] = sorted(posted.keys())
            log.info("    → DwC enviados: %s", ", ".join(result["dwc_terms"]))
            custom = verify_darwin_core_on_record(record_id)
            if custom:
                log.info(
                    "    → DwC verificados en registro (%s términos)",
                    len(custom),
                )
            else:
                log.warning(
                    "    → DwC no visibles vía GET /records/%s "
                    "(la Deposit API puede ignorar metadata.custom; revisar en la UI)",
                    record_id,
                )

    return result


def upload_with_retry(row: dict) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return upload_one(row)
        except requests.HTTPError as e:
            last_error = e
            if e.response is not None:
                log.warning(
                    "  Intento %s/%s fallido — %s",
                    attempt,
                    MAX_RETRIES,
                    format_api_error(e.response),
                )
            if e.response is not None and e.response.status_code == 429:
                log.warning("  Reintento %s/%s tras 429...", attempt, MAX_RETRIES)
                continue
            delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            if e.response is None or e.response.status_code != 429:
                log.warning("  Esperando %s s antes del siguiente intento...", delay)
            if attempt < MAX_RETRIES:
                time.sleep(delay)
        except requests.RequestException as e:
            last_error = e
            delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            log.warning(
                "  Intento %s/%s fallido (%s), esperando %s s...",
                attempt,
                MAX_RETRIES,
                e,
                delay,
            )
            if attempt < MAX_RETRIES:
                time.sleep(delay)
    raise last_error or RuntimeError("upload_with_retry agotó reintentos sin excepción")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    if not CSV_PATH.exists():
        log.error("No se encontró el CSV: %s", CSV_PATH)
        sys.exit(1)
    if not DATA_DIR.is_dir():
        log.error("No existe la carpeta de datos: %s", DATA_DIR)
        sys.exit(1)

    with CSV_PATH.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        log.warning("El CSV no contiene filas.")
        return

    required = {"filename", "observation_id", "publication_date"}
    missing_cols = required - set(rows[0].keys())
    if missing_cols:
        log.error("Columnas obligatorias ausentes en el CSV: %s", ", ".join(sorted(missing_cols)))
        sys.exit(1)

    total = len(rows)
    mins_estimados = (total * (DELAY_BETWEEN_UPLOADS + 4.5)) / 60
    log.info("Zenodo API: %s", BASE_URL)
    log.info("Datos: %s", DATA_DIR.resolve())
    log.info(
        "Iniciando carga de %s imágenes — tiempo estimado: ~%.0f min",
        total,
        mins_estimados,
    )
    log.info(
        "Throttling: %s s entre imágenes, %s s entre requests",
        DELAY_BETWEEN_UPLOADS,
        DELAY_BETWEEN_REQUESTS,
    )
    log.info(
        "Darwin Core (metadata.custom): %s",
        "activado" if DWC_ENABLED else "desactivado (ZENODO_DWC_ENABLED=false)",
    )
    log.info(
        "Aceptación automática en comunidad: %s",
        "activada (ZENODO_COMMUNITY_AUTO_ACCEPT=true)"
        if COMMUNITY_AUTO_ACCEPT
        else "desactivada",
    )

    try:
        resolve_community_api_id()
    except requests.RequestException as e:
        log.error(
            "No se encontró la comunidad '%s' en %s: %s",
            COMMUNITY_ID,
            BASE_URL,
            e,
        )
        sys.exit(1)

    for i, row in enumerate(rows, 1):
        filename = row["filename"].strip()
        log.info("[%s/%s] %s", i, total, filename)

        if already_uploaded(filename):
            log.info("  Ya subido anteriormente, saltando.")
            logged = get_logged_upload(filename)
            if logged and logged.get("record_id"):
                write_record_map(row["observation_id"], logged["record_id"])
            continue

        file_path = DATA_DIR / filename
        if not file_path.is_file():
            log.error("  Archivo no encontrado: %s", file_path)
            write_log(
                {
                    "filename": filename,
                    "status": "error",
                    "record_id": "",
                    "doi": "",
                    "error": "archivo no encontrado",
                }
            )
            continue

        if not row.get("family_name", "").strip() and not row.get("org_name", "").strip():
            log.error("  Falta family_name/given_names u org_name para el creador.")
            write_log(
                {
                    "filename": filename,
                    "status": "error",
                    "record_id": "",
                    "doi": "",
                    "error": "creador no definido",
                }
            )
            continue

        try:
            result = upload_with_retry(row)
            log.info("  OK — DOI: %s (record_id=%s)", result["doi"], result["record_id"])
            write_log(
                {
                    "filename": filename,
                    "status": "ok",
                    "record_id": result["record_id"],
                    "doi": result["doi"],
                    "error": "",
                }
            )
            write_record_map(row["observation_id"], result["record_id"])
        except Exception as e:
            log.error("  Error: %s", e)
            write_log(
                {
                    "filename": filename,
                    "status": "error",
                    "record_id": "",
                    "doi": "",
                    "error": str(e),
                }
            )

        if i < total:
            time.sleep(DELAY_BETWEEN_UPLOADS)

    log.info("Proceso terminado.")


if __name__ == "__main__":
    main()
