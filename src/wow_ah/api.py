"""Read-only Battle.net Game Data API client.

Tolerant by design: retries with backoff on 429/5xx/network errors, honours
Retry-After, refreshes the OAuth token on 401, and on 404 retries the same path
with the trailing slash toggled (remembering which variant worked).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)


@dataclass
class ApiResponse:
    status: int
    url: str
    headers: dict[str, str]
    content: bytes
    path_used: str
    elapsed: float

    def json(self):
        import json

        return json.loads(self.content)

    @property
    def last_modified(self) -> str | None:
        return self.headers.get("last-modified")


class ApiError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class RateLimiter:
    def __init__(self, per_second: float):
        self.interval = 1.0 / max(per_second, 0.1)
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next_at - now
            self.next_at = max(now, self.next_at) + self.interval
        if delay > 0:
            time.sleep(delay)


class BnetClient:
    def __init__(self, api_cfg: dict, client_id: str, client_secret: str):
        self.cfg = api_cfg
        self.client_id = client_id
        self.client_secret = client_secret
        self.host = api_cfg["host"].rstrip("/")
        self.http = httpx.Client(
            timeout=httpx.Timeout(api_cfg.get("timeout_seconds", 180), connect=20),
            follow_redirects=True,
            headers={"Accept-Encoding": "gzip", "User-Agent": "wow-ah/0.1 (personal use)"},
        )
        self.limiter = RateLimiter(api_cfg.get("max_requests_per_second", 10))
        self.max_retries = int(api_cfg.get("max_retries", 5))
        self.backoff_base = float(api_cfg.get("backoff_base_seconds", 2.0))
        self.backoff_max = float(api_cfg.get("backoff_max_seconds", 120.0))
        self._token: str | None = None
        self._token_exp = 0.0
        self._token_lock = threading.Lock()
        # path -> variant that worked (with/without trailing slash)
        self._slash_pref: dict[str, str] = {}

    # -- auth -------------------------------------------------------------
    def token(self, force: bool = False) -> str:
        with self._token_lock:
            if not force and self._token and time.time() < self._token_exp - 300:
                return self._token
            for attempt in range(self.max_retries + 1):
                try:
                    r = self.http.post(
                        self.cfg["oauth_url"],
                        data={"grant_type": "client_credentials"},
                        auth=(self.client_id, self.client_secret),
                    )
                except httpx.TransportError as e:
                    if attempt >= self.max_retries:
                        raise ApiError(f"token request failed: {e}") from e
                    self._sleep_backoff(attempt, None)
                    continue
                if r.status_code == 200:
                    body = r.json()
                    self._token = body["access_token"]
                    self._token_exp = time.time() + int(body.get("expires_in", 3600))
                    return self._token
                if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    self._sleep_backoff(attempt, r.headers.get("retry-after"))
                    continue
                raise ApiError(f"token request failed: HTTP {r.status_code} {r.text[:200]}", r.status_code)
        raise ApiError("token request failed")

    # -- requests ---------------------------------------------------------
    def _sleep_backoff(self, attempt: int, retry_after: str | None) -> None:
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = self.backoff_base * 2**attempt
        else:
            delay = self.backoff_base * 2**attempt
        delay = min(delay, self.backoff_max) * (0.75 + random.random() * 0.5)
        log.info("backing off %.1fs (attempt %d)", delay, attempt + 1)
        time.sleep(delay)

    @staticmethod
    def _toggle_slash(path: str) -> str:
        return path[:-1] if path.endswith("/") else path + "/"

    def get(
        self,
        path: str,
        namespace: str,
        params: dict | None = None,
        if_modified_since: str | None = None,
        locale: str | None = None,
        toggle_slash_on_404: bool = True,
    ) -> ApiResponse:
        """GET a Game Data path. Returns 200 or 304 responses; raises ApiError otherwise.

        404 is returned (not raised) only after both slash variants were tried.
        """
        canonical = path.rstrip("/") or path
        first = self._slash_pref.get(canonical, path)
        variants = [first]
        if toggle_slash_on_404:
            variants.append(self._toggle_slash(first))
        last: ApiResponse | None = None
        for variant in variants:
            resp = self._get_once(variant, namespace, params, if_modified_since, locale)
            if resp.status != 404:
                if resp.status in (200, 304):
                    self._slash_pref[canonical] = variant
                return resp
            last = resp
        assert last is not None
        return last

    def _get_once(self, path, namespace, params, ims, locale) -> ApiResponse:
        url = self.host + path
        q = {"namespace": namespace}
        if locale:
            q["locale"] = locale
        if params:
            q.update(params)
        refreshed = False
        attempt = 0
        while True:
            self.limiter.wait()
            headers = {"Authorization": f"Bearer {self.token()}"}
            if ims:
                headers["If-Modified-Since"] = ims
            t0 = time.monotonic()
            try:
                r = self.http.get(url, params=q, headers=headers)
            except httpx.TransportError as e:
                if attempt >= self.max_retries:
                    raise ApiError(f"GET {path}: {type(e).__name__}: {e}") from e
                log.warning("GET %s transport error %s; retrying", path, e)
                self._sleep_backoff(attempt, None)
                attempt += 1
                continue
            elapsed = time.monotonic() - t0
            if r.status_code == 401 and not refreshed:
                self.token(force=True)
                refreshed = True
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_retries:
                    raise ApiError(f"GET {path}: HTTP {r.status_code} after {attempt} retries", r.status_code)
                log.warning("GET %s HTTP %s; retrying", path, r.status_code)
                self._sleep_backoff(attempt, r.headers.get("retry-after"))
                attempt += 1
                continue
            resp = ApiResponse(
                status=r.status_code,
                url=str(r.url),
                headers={k.lower(): v for k, v in r.headers.items()},
                content=r.content,
                path_used=path,
                elapsed=elapsed,
            )
            if r.status_code in (200, 304, 404):
                return resp
            raise ApiError(f"GET {path}: HTTP {r.status_code} {r.text[:300]}", r.status_code)

    def close(self) -> None:
        self.http.close()


def make_client(cfg) -> BnetClient:
    cid, sec = cfg.credentials()
    return BnetClient(cfg.api, cid, sec)
