"""The FUTO Backups standalone API for restic endpoints.

The standalone container's app API (port 22676 by default) can create a
restic endpoint, which is a credential plus a repository in the user's FUTO
account (https://docs.futo.cloud/guides/api-keys). Backuparr uses it to make
one endpoint per app, then talks to that endpoint's restic server on port
22677 with the endpoint name/secret.

The API key is a password: never logged, and only sent to the configured API
base URL.
"""
import requests

ENDPOINTS_PATH = "/api/futo-backups/restic-endpoint"


class FutoAPIError(RuntimeError):
    """The FUTO API refused a request or didn't answer. .detail is the
    user-facing cause; the status is kept for handling."""

    def __init__(self, message, status=None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail or message


def _base(api_url):
    base = (api_url or "").strip().rstrip("/")
    # Accept either the container's origin or its /api prefix.
    if base.endswith("/api"):
        base = base[:-4]
    if not base:
        raise FutoAPIError("FUTO Backups: the API URL is empty")
    return base


def _url(api_url, path=ENDPOINTS_PATH):
    return f"{_base(api_url)}{path}"


def _request(api_url, api_key, method, path=ENDPOINTS_PATH, **kwargs):
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = requests.request(method, _url(api_url, path), headers=headers, timeout=30, **kwargs)
    except requests.exceptions.SSLError:
        raise FutoAPIError("the FUTO Backups API's TLS certificate wasn't trusted - check the API URL or trust the certificate") from None
    except requests.exceptions.Timeout:
        raise FutoAPIError("the FUTO Backups API didn't answer within 30 seconds - check it is running and reachable") from None
    except requests.exceptions.RequestException as exc:
        raise FutoAPIError(f"couldn't reach the FUTO Backups API ({type(exc).__name__}) - check the API URL") from None
    if resp.status_code == 401:
        raise FutoAPIError("FUTO Backups rejected the API key (HTTP 401) - check the key in Settings > Destinations > FUTO Backups", 401)
    if resp.status_code == 403:
        raise FutoAPIError("FUTO Backups refused the API key (HTTP 403) - the key may have been revoked", 403)
    if resp.status_code == 404:
        raise FutoAPIError("FUTO Backups didn't find that API endpoint (HTTP 404) - check the API URL", 404)
    if resp.status_code == 409:
        raise FutoAPIError("FUTO Backups already has a restic endpoint with that name (HTTP 409)", 409)
    if resp.status_code == 400:
        detail = resp.text.strip().splitlines()
        detail = detail[-1] if detail else ""
        raise FutoAPIError(f"FUTO Backups refused the request (HTTP 400): {detail[:500]}", 400)
    if not resp.ok:
        detail = resp.text.strip()
        raise FutoAPIError(f"FUTO Backups API returned HTTP {resp.status_code}: {detail[:500]}", resp.status_code)
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        raise FutoAPIError("FUTO Backups API returned something that wasn't JSON") from None


def list_endpoints(api_url, api_key):
    """The API's endpoint list: {"enabled": bool, "port": int?,
    "publicUrl": str?, "endpoints": [...]}."""
    data = _request(api_url, api_key, "GET")
    if not isinstance(data, dict):
        raise FutoAPIError("FUTO Backups API returned an unexpected endpoint list")
    return data


def create_endpoint(api_url, api_key, name, append_only=False):
    """Create an endpoint and return (endpoint, secret). The secret is shown
    once; the API keeps only its hash."""
    data = _request(api_url, api_key, "POST", json={"name": name, "appendOnly": bool(append_only)})
    if not isinstance(data, dict) or not isinstance(data.get("endpoint"), dict) or not data.get("secret"):
        raise FutoAPIError("FUTO Backups API returned an unexpected endpoint creation response")
    endpoint = data["endpoint"]
    if not endpoint.get("id") or not endpoint.get("name"):
        raise FutoAPIError("FUTO Backups API returned an endpoint without an id or name")
    return endpoint, data["secret"]
