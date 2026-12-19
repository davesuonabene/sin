"""Zero-dependency HTTP client for the GAIA CLI."""

from __future__ import annotations

import json
import os
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VALIDATION = 2
EXIT_NOT_FOUND = 3
EXIT_CONFLICT = 4
EXIT_SERVER_OFFLINE = 5


class GaiaCliError(Exception):
    def __init__(
        self,
        message: str,
        exit_code: int = EXIT_ERROR,
        detail: Any = None,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.detail = detail
        self.status_code = status_code


class GaiaClient:
    def __init__(
        self,
        base_url: str | None = None,
        actor: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        raw_url = base_url or os.environ.get("GAIA_URL") or "http://127.0.0.1:8001"
        self.base_url = raw_url.rstrip("/")
        self.actor = (actor or os.environ.get("GAIA_ACTOR") or "cli").strip() or "cli"
        self.timeout = timeout
        self._vaults_cache: list[dict[str, Any]] | None = None
        self._resolve_endpoint_unavailable: bool = False

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            clean_params: list[tuple[str, str]] = []
            for k, v in params.items():
                if v is None or v == "":
                    continue
                if isinstance(v, bool):
                    clean_params.append((k, "true" if v else "false"))
                else:
                    clean_params.append((k, str(v)))
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"

        headers = {
            "Accept": "application/json",
            "X-Gaia-Actor": self.actor,
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            detail: Any = raw_err
            msg = f"HTTP {exc.code}"
            try:
                parsed = json.loads(raw_err)
                detail = parsed
                if isinstance(parsed, dict) and parsed.get("detail"):
                    msg = str(parsed["detail"])
            except Exception:
                if raw_err.strip():
                    msg = raw_err.strip()
            if exc.code in (400, 422):
                raise GaiaCliError(msg, EXIT_VALIDATION, detail=detail, status_code=exc.code) from exc
            if exc.code == 404:
                raise GaiaCliError(msg, EXIT_NOT_FOUND, detail=detail, status_code=exc.code) from exc
            if exc.code == 409:
                raise GaiaCliError(msg, EXIT_CONFLICT, detail=detail, status_code=exc.code) from exc
            raise GaiaCliError(msg, EXIT_ERROR, detail=detail, status_code=exc.code) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise GaiaCliError(
                f"GAIA server offline or unreachable at {self.base_url} ({exc})",
                EXIT_SERVER_OFFLINE,
            ) from exc

    def vaults(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        if self._vaults_cache is None or refresh:
            self._vaults_cache = self.request("GET", "/vaults/")
        return list(self._vaults_cache or [])
