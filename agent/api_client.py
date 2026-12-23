"""REST client for ERP API v1. Its only job besides HTTP is to classify every failure
into the taxonomy in ``errors.py`` (decision table: docs/blueprint.md §3)."""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import httpx

from .errors import FallbackRequired, NonRetryableError, RemoteAlreadyExists
from .models import OrderIn
from .resilience import Deadline

# Status codes after which the ERP may or may not have committed the write.
_AMBIGUOUS = {500, 502, 504}


class ErpApiClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_s: float = 3.0,
        connect_timeout_s: float = 2.0,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self._timeout_s = timeout_s
        self._connect_timeout_s = connect_timeout_s
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"X-Api-Key": api_key, "User-Agent": "hybrid-legacy-agent/0.1"},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _timeout(self, deadline: Optional[Deadline]) -> httpx.Timeout:
        total = self._timeout_s if deadline is None else deadline.timeout_s(self._timeout_s, what="api call")
        return httpx.Timeout(total, connect=min(self._connect_timeout_s, total))

    # -- operations ------------------------------------------------------------
    def get_order(self, external_id: str, deadline: Optional[Deadline] = None) -> Optional[dict]:
        """Pre-flight lookup. ``None`` = definitely not in the ERP. Any failure -> FallbackRequired,
        because we must never treat "could not check" as "does not exist"."""
        # Encode the id as ONE path segment: unencoded, "PO-7#2" would be sent as "PO-7"
        # (the rest becomes a URL fragment) and the lookup would answer for another order.
        path = f"/api/v1/orders/{quote(external_id, safe='')}"
        try:
            resp = self._http.get(path, timeout=self._timeout(deadline))
        except httpx.TimeoutException as exc:
            raise FallbackRequired(f"API lookup timed out: {exc}", code="api_get_timeout") from exc
        except httpx.TransportError as exc:
            raise FallbackRequired(f"API unreachable: {exc}", code="api_unreachable") from exc
        if resp.status_code == 200:
            try:
                found = resp.json()
            except ValueError as exc:
                raise FallbackRequired(
                    f"API lookup answered 200 but not with JSON: {_detail(resp)}", code="api_get_invalid_body"
                ) from exc
            if not isinstance(found, dict) or found.get("external_id") != external_id:
                # The ERP answered for a different order: the lookup cannot be trusted,
                # so let the browser's exact-match lookup decide.
                got = found.get("external_id") if isinstance(found, dict) else None
                raise FallbackRequired(
                    f"API lookup for {external_id!r} returned order {got!r}", code="api_get_id_mismatch"
                )
            if not found.get("erp_order_no"):
                raise FallbackRequired("API lookup answered without an ERP order number", code="api_get_invalid_body")
            return found
        if resp.status_code == 404 and _json_field(resp, "error") == "not_found":
            return None  # the ERP's own "no such order", not a missing route
        if resp.status_code in (401, 403):
            raise NonRetryableError(f"API rejected credentials ({resp.status_code})", code="api_auth_error")
        raise FallbackRequired(
            f"API lookup failed with HTTP {resp.status_code}",
            code=f"api_get_http_{resp.status_code}",
            counts_toward_breaker=resp.status_code >= 500 or resp.status_code == 429,
        )

    def create_order(self, order: OrderIn, deadline: Optional[Deadline] = None) -> dict:
        try:
            resp = self._http.post("/api/v1/orders", json=order.to_erp_api(), timeout=self._timeout(deadline))
        except httpx.ConnectTimeout as exc:
            raise FallbackRequired(f"API connect timed out: {exc}", code="api_unreachable") from exc
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            # The request may have reached the ERP and been committed: outcome unknown.
            raise FallbackRequired(f"API timed out after sending: {exc}", code="api_timeout", ambiguous=True) from exc
        except httpx.TimeoutException as exc:
            raise FallbackRequired(f"API timed out: {exc}", code="api_timeout") from exc
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
            # The connection broke after it was established: same doubt as a read timeout.
            raise FallbackRequired(f"API connection lost: {exc}", code="api_unreachable", ambiguous=True) from exc
        except httpx.TransportError as exc:
            raise FallbackRequired(f"API unreachable: {exc}", code="api_unreachable") from exc

        code = resp.status_code
        if code in (200, 201):
            if not _json_field(resp, "erp_order_no"):
                # A maintenance or proxy page, or a broken answer. The ERP may have created the order.
                raise FallbackRequired(
                    f"API answered HTTP {code} without an ERP order number: {_detail(resp)}",
                    code="api_invalid_body", ambiguous=True,
                )
            return resp.json()
        if code in (400, 422):
            raise NonRetryableError(f"ERP rejected the order: {_detail(resp)}", code="validation_error")
        if code in (401, 403):
            raise NonRetryableError(f"API rejected credentials ({code})", code="api_auth_error")
        if code == 409:
            raise RemoteAlreadyExists("ERP says the order already exists", code="already_exists")
        if code in (404, 405, 501):
            raise FallbackRequired(
                f"API cannot handle this order: {_detail(resp)}", code="api_not_implemented", counts_toward_breaker=False
            )
        if code == 429:
            raise FallbackRequired("API rate limited", code="api_rate_limited")
        if code >= 500:
            raise FallbackRequired(
                f"API unavailable (HTTP {code})", code=f"api_http_{code}", ambiguous=code in _AMBIGUOUS
            )
        raise NonRetryableError(f"unexpected API response HTTP {code}: {_detail(resp)}", code=f"api_http_{code}")


def _json_field(resp: httpx.Response, key: str) -> Optional[str]:
    try:
        body = resp.json()
    except ValueError:
        return None
    return body.get(key) if isinstance(body, dict) else None


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300]
    if isinstance(body, dict):
        body = body.get("message") or body.get("error") or body
    return str(body)[:300]
