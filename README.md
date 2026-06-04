# zenodo-upload-ictio

Carga masiva de fotografías de observaciones a [Zenodo](https://zenodo.org) (o [sandbox](https://sandbox.zenodo.org)) a partir de un CSV y las imágenes en la misma carpeta. Pensado para subir la versión legacy de imágenes en ML (CLO). Se suben los metadatos de cita, comunidad, publisher, rol Data collector y términos [Darwin Core](https://dwc.tdwg.org/terms/) opcionales, usando la **Deposit API** clásica de Zenodo.

## Características

- Un registro Zenodo por imagen (`upload_type: image`, `image_type: photo`)
- Configuración vía `.env` (token, comunidad, publisher, rutas, throttling)
- **Reanudación**: omite filas ya marcadas como `ok` en `upload_log.csv`
- **`creators`** (autor de la cita) + **`contributors`** con rol `DataCollector`
- **Publisher** configurable (`ZENODO_PUBLISHER` → `metadata.imprint_publisher`)
- **Comunidad**: inclusión tras publicar vía `POST /records/{id}/communities`; aceptación automática opcional
- **Identificadores alternativos** desde columna CSV `identifier` (`metadata.identifiers`)
- **Darwin Core** en `metadata.custom` (prefijo `dwc:*`), con verificación tras publicar
- **Mapa de enlaces**: CSV `observation_id` → `record_id` para construir URLs
- Reintentos ante errores transitorios y 429; pausas configurables (~30 req/min autenticadas)
- Errores 400 con detalle de campo en `upload.log` (respuesta JSON de Zenodo)

## Requisitos

- Python 3.10+
- Cuenta en Zenodo (o sandbox) y token personal con permisos **`deposit:write`** y **`deposit:actions`**
- [Crear token (sandbox)](https://sandbox.zenodo.org/account/settings/applications/tokens/new/) · [Producción](https://zenodo.org/account/settings/applications/tokens/new/)
- `ZENODO_COMMUNITY_ID` obligatorio (slug de la comunidad destino)

## Instalación

```bash
pip install -r requirements.txt
cp .env.template .env   # Linux/macOS; en Windows: copy .env.template .env
```

Edita `.env` con el token, el slug de comunidad, publisher y rutas. Plantilla completa: `.env.template`.

## Estructura de datos

En `DATA_DIR` (por defecto `./data`) van el CSV de metadatos y las imágenes referenciadas en `filename`. Respeta mayúsculas/minúsculas de la extensión (`.jpg` ≠ `.JPG`):

```
data/
  metadata.csv
  foto1.jpg
  foto2.jpg
  ...
```

Copia y adapta `data/metadata.csv.example` → `data/metadata.csv`. El CSV se lee con codificación **UTF-8 con BOM** (`utf-8-sig`) para tolerar archivos exportados desde Excel.

### Columnas del CSV

| Columna | Obligatoria | Uso |
|---------|-------------|-----|
| `filename` | Sí | Nombre del archivo de imagen en `DATA_DIR` |
| `observation_id` | Sí | ID de observación; título Zenodo: `Fotografía {observation_id}` |
| `identifier` | No | Identificador alternativo → `metadata.identifiers` (`scheme: other`) |
| `publication_date` | Sí | Fecha de publicación `YYYY-MM-DD` |
| `family_name`, `given_names` | Condicional (*) | Persona: cita y Data collector (`Apellido, Nombre`) |
| `org_name` | Condicional (*) | Organización si no hay persona |
| `affiliation` | No | Afiliación en creators/contributors |
| `species` | No | Descripción HTML y `dwc:scientificName` |
| `common_name` | No | Descripción HTML y `dwc:vernacularName` |
| `locality` | No | Descripción HTML y `dwc:locality` |
| `obs_date` | No | Descripción HTML y `dwc:eventDate` |
| `description` | No | Texto adicional en descripción y `dwc:occurrenceRemarks` |
| `license_text` | No | Se concatena en `notes` (junto al acuerdo Cornell) |
| `decimal_latitude`, `decimal_longitude` | No | DwC |
| `country`, `state_province` | No | DwC |
| `verbatim_locality`, `catalog_number` | No | DwC |
| `institution_code`, `collection_code` | No | DwC |

(*) Usar **`family_name`** (con o sin `given_names`) **o** `org_name`, no ambos.

### Metadatos enviados a Zenodo

| Campo API | Valor |
|-----------|--------|
| `upload_type` / `image_type` | `image` / `photo` |
| `creators` | Autor de la cita |
| `contributors` | Mismo autor, `type: DataCollector` |
| `imprint_publisher` | `ZENODO_PUBLISHER` (por defecto `Alianza Aguas Amazónicas`) |
| `access_right` / `license` | `open` / `other-open` |
| `notes` | Acuerdo Cornell + `license_text` |
| `description` | HTML con especie, localidad, fechas, etc. |
| `identifiers` | Columna `identifier` → `{identifier, scheme: other}` |
| `custom` | Términos `dwc:*` si `ZENODO_DWC_ENABLED=true` |
| Comunidad | Tras publicar: `POST /records/{id}/communities` (`ZENODO_COMMUNITY_ID`) |

> **Publisher:** no se usa `metadata.publisher`; la Deposit API lo ignora y la UI muestra «Zenodo». El campo correcto es **`imprint_publisher`** ([documentación](https://developers.zenodo.org/)).
>
> **Identificadores:** no uses `metadata.alternate_identifiers`; en sandbox devuelve 400. Usa **`metadata.identifiers`**.

## Darwin Core

Zenodo admite campos de biodiversidad en `metadata.custom` (prefijo `dwc:`). El script los toma desde el CSV y, tras publicar, llama a `GET /api/records/{id}` para comprobar si quedaron almacenados en el metadato.

| Columna CSV | Término |
|-------------|---------|
| `observation_id` | `dwc:occurrenceID` |
| `species` | `dwc:scientificName` |
| `common_name` | `dwc:vernacularName` |
| `locality` | `dwc:locality` |
| `verbatim_locality` | `dwc:verbatimLocality` |
| `obs_date` | `dwc:eventDate` |
| `decimal_latitude` | `dwc:decimalLatitude` |
| `decimal_longitude` | `dwc:decimalLongitude` |
| `country` | `dwc:country` |
| `state_province` | `dwc:stateProvince` |
| `catalog_number` | `dwc:catalogNumber` |
| `institution_code` | `dwc:institutionCode` |
| `collection_code` | `dwc:collectionCode` |
| `description` | `dwc:occurrenceRemarks` |
| *(env)* | `dwc:basisOfRecord` ← `ZENODO_DWC_BASIS_OF_RECORD` (por defecto `HumanObservation`) |

Solo se envían términos con valor no vacío. La [Deposit API](https://developers.zenodo.org/) no documenta `custom` explícitamente: si el 400 apunta a `metadata.custom`, el script reintenta **solo entonces** sin DwC. Otros errores 400 (p. ej. identificadores inválidos) se registran con detalle y no se confunden con DwC. Los datos siguen en `description` aunque falle DwC.

Referencias: [términos DwC](https://dwc.tdwg.org/terms/), [blog Zenodo – biodiversidad](https://blog.zenodo.org/page/3/), ejemplo API: [record 10882735](https://zenodo.org/api/records/10882735).

## Uso

```bash
python main.py
```

### Salidas

| Archivo | Configurable | Contenido |
|---------|--------------|-----------|
| `upload.log` | — | Log detallado (DwC, comunidad, errores API, 429) |
| `upload_log.csv` | `UPLOAD_LOG_CSV` | `filename`, `status`, `record_id`, `doi`, `error` |
| `record_id_mapping.csv` | `RECORD_MAP_CSV` | `observation_id`, `record_id` — para enlaces |

- Filas con `status=ok` se omiten en ejecuciones posteriores.
- Si una fila ya estaba subida, su par `observation_id` / `record_id` se añade al mapeo desde `upload_log.csv` si aún no existía.
- Enlace al registro: `{host}/records/{record_id}` (p. ej. `https://sandbox.zenodo.org/records/12345678`), donde `host` es la URL de Zenodo **sin** `/api/`.

### Re-subir o corregir registros

Para volver a procesar una fila (p. ej. corregir publisher o comunidad), elimina su línea de `upload_log.csv` antes de ejecutar de nuevo. Los registros ya publicados en Zenodo no se sobrescriben automáticamente; haría falta editar/republicar/borrar en la WEB o vía API (no implementado).

## Comunidades

En Zenodo actual (InvenioRDM), **`metadata.communities` en la Deposit API ya no incluye el registro en la comunidad**. Tras publicar, el script:

1. `POST /api/records/{record_id}/communities` con `{"communities": [{"id": "<id>"}]}`
2. Opcionalmente acepta la solicitud (paso 2 abajo)

Al inicio valida la comunidad con `GET /api/communities/{ZENODO_COMMUNITY_ID}`. Usa el **slug** de la URL (`zenodo.org/communities/<slug>`), no el nombre visible.

Por defecto la inclusión queda **pendiente de aprobación** del curador. Para evitar aprobar una a una en la [cola de requests](https://sandbox.zenodo.org/communities/uploadtest/requests):

### Opción A — Política de la comunidad (recomendada)

En **Settings → Submission policy → Review policy** ([doc InvenioRDM](https://inveniordm.docs.cern.ch/use/communities/)):

- **Allow curators, managers, and owners to publish without review** — curadores quedan incluidos sin revisión manual.
- **Allow all members to publish without review** — cualquier miembro igual.

### Opción B — Aceptación automática en el script

Si el token pertenece a un **curator, manager u owner** de la comunidad:

```env
ZENODO_COMMUNITY_AUTO_ACCEPT=true
```

Tras la solicitud, el script llama a `POST /api/requests/{request_id}/actions/accept` ([Requests API](https://inveniordm.docs.cern.ch/reference/rest_api_requests/)). Sin permisos de curador se hace registro en el log.

Registros ya publicados sin comunidad: **Submit to community** en la UI, o reenvío manual vía API.

## Flujo API

Por cada imagen (≈5–7 peticiones con DwC y auto-aceptación):

1. `POST /api/deposit/depositions` — crea depósito con metadata (+ `custom` si aplica)
2. `PUT {links.bucket}/{filename}` — sube el archivo
3. `POST .../actions/publish` — publica
4. `POST /api/records/{record_id}/communities` — solicita inclusión en la comunidad
5. `POST /api/requests/{request_id}/actions/accept` — solo si `ZENODO_COMMUNITY_AUTO_ACCEPT=true`
6. `GET /api/records/{record_id}` — verifica `metadata.custom` (solo si DwC activo)

Autenticación: `Authorization: Bearer <token>`.

Documentación: [developers.zenodo.org](https://developers.zenodo.org/).

## Configuración (`.env`)

| Variable | Obligatoria | Descripción |
|----------|-------------|-------------|
| `ZENODO_ACCESS_TOKEN` | Sí | Token personal |
| `ZENODO_COMMUNITY_ID` | Sí | Slug de la comunidad (p. ej. `ictio`) |
| `ZENODO_PUBLISHER` | No | Editor en la cita (`imprint_publisher`; por defecto `Alianza Aguas Amazónicas`) |
| `ZENODO_COMMUNITY_AUTO_ACCEPT` | No | `true` = aceptar solicitudes vía API (rol curador+) |
| `ZENODO_BASE_URL` | No | Por defecto `https://sandbox.zenodo.org/api/` |
| `ZENODO_DWC_ENABLED` | No | `true` / `false` (por defecto `true`) |
| `ZENODO_DWC_BASIS_OF_RECORD` | No | Por defecto `HumanObservation` |
| `DATA_DIR` | No | Por defecto `./data` |
| `CSV_FILENAME` | No | Por defecto `metadata.csv` |
| `UPLOAD_LOG_CSV` | No | Por defecto `upload_log.csv` |
| `RECORD_MAP_CSV` | No | Por defecto `record_id_mapping.csv` |
| `DELAY_BETWEEN_UPLOADS` | No | Segundos entre imágenes (por defecto `8`) |
| `DELAY_BETWEEN_REQUESTS` | No | Segundos entre requests (por defecto `1.5`) |
| `MAX_RETRIES` | No | Reintentos por imagen (por defecto `3`) |
| `RETRY_BASE_DELAY` | No | Base del back-off en segundos (por defecto `10`) |

## Sandbox vs producción

| Entorno | `ZENODO_BASE_URL` | Token | DOI (prefijo) |
|---------|-------------------|-------|----------------|
| Pruebas | `https://sandbox.zenodo.org/api/` | Cuenta sandbox | `10.5072/...` |
| Producción | `https://zenodo.org/api/` | Cuenta zenodo.org | `10.5281/...` |

Usar siempre el token del mismo entorno que la URL. Para pruebas/test realizarlas en el sandbox

## Limitaciones (Deposit API)

Este script usa la **Deposit API** clásica, no la API Records de InvenioRDM. Implicaciones conocidas:

- Comunidad: hay que usar `POST /records/{id}/communities` tras publicar (no basta `metadata.communities` en el depósito para que el regristro quede en la comunidad).
- Publisher: solo `imprint_publisher`; `publisher` no surte efecto.
- Identificadores: `identifiers` sí, `alternate_identifiers` no.
- DwC: envío vía `metadata.custom` funciona en sandbox, pero no está documentado en la Deposit API; conviene verificar en la UI.

## Licencia del proyecto

Ver `LICENSE` en el repositorio.
