"""TLS-verified downloads of MinerU's generated result archives."""

from __future__ import annotations

import io
import urllib.error

import httpx


def download_result_archive(url: str, *, timeout: float = 120) -> bytes:
    # The result CDN can fail TLS through a configured proxy even while
    # MinerU's API works. Retry directly, without disabling certificate checks
    # or forwarding the API's authentication headers to the CDN.
    for trust_env in (True, False):
        try:
            with httpx.Client(trust_env=trust_env, follow_redirects=True, timeout=timeout) as client:
                response = client.get(url, headers={"User-Agent": "DocFlow/0.1"})
                response.raise_for_status()
                return response.content
        except httpx.HTTPStatusError as exc:
            raise urllib.error.HTTPError(
                url, exc.response.status_code, "MinerU result download failed", {}, io.BytesIO(),
            ) from None
        except httpx.TransportError as exc:
            if not trust_env:
                # Do not expose the signed result URL in user-facing errors.
                raise urllib.error.URLError(
                    f"{type(exc).__name__}；已尝试系统代理和证书校验直连",
                ) from None
    raise AssertionError("unreachable")
