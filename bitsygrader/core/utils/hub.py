from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import aiohttp

from ..exceptions.hub import (
    BitsyGraderServiceError,
    JupyterHubApiError,
    JupyterHubEnvironmentError,
)

logger = logging.getLogger(__name__)


class HubApiClient:
    """Async client for communicating with JupyterHub and the BitsyGrader Hub service."""

    STREAM_CHUNK_SIZE = 64 * 1024

    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self._api_token: Optional[str] = None
        self._hub_api_url: Optional[str] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def api_token(self) -> str:
        if self._api_token is None:
            self._api_token = os.getenv("JUPYTERHUB_API_TOKEN")
            if not self._api_token:
                raise JupyterHubEnvironmentError(
                    "JUPYTERHUB_API_TOKEN environment variable is required"
                )
        return self._api_token

    @property
    def hub_api_url(self) -> str:
        if self._hub_api_url is None:
            self._hub_api_url = os.environ.get(
                "JUPYTERHUB_API_URL", "http://127.0.0.1:8081/hub/api"
            )
        return self._hub_api_url

    @property
    def service_url(self) -> str:
        explicit_url = os.getenv("BITSYGRADER_SERVICE_EXTERNAL_URL")
        if explicit_url:
            return explicit_url

        hub_host = os.getenv("JUPYTERHUB_HOST")
        scheme = "http"
        if not hub_host:
            parsed = urlparse(self.hub_api_url)
            if parsed.hostname:
                hub_host = parsed.hostname
            if parsed.scheme:
                scheme = parsed.scheme
        if not hub_host:
            hub_host = "127.0.0.1"

        port = os.getenv("JUPYTERHUB_PROXY_PORT", "")
        port_suffix = f":{port}" if port else ""

        return f"{scheme}://{hub_host}{port_suffix}/services/bitsygrader"

    async def _get_session(self) -> aiohttp.ClientSession:
        running_loop = asyncio.get_running_loop()
        if (
            self._session is None
            or self._session.closed
            or self._session_loop is not running_loop
        ):
            if self._session is not None and not self._session.closed:
                try:
                    await self._session.close()
                except Exception:
                    pass
            client_timeout = aiohttp.ClientTimeout(total=self.timeout)
            self._session = aiohttp.ClientSession(timeout=client_timeout)
            self._session_loop = running_loop
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._session_loop = None

    def _build_service_url(self, api_path: str) -> str:
        base_url = self.service_url.rstrip("/") + "/"
        return urljoin(base_url, api_path.lstrip("/"))

    def _build_hub_url(self, api_path: str) -> str:
        base_url = self.hub_api_url.rstrip("/") + "/"
        return urljoin(base_url, api_path.lstrip("/"))

    async def query_hub_service(
        self,
        method: str,
        api_path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = self._build_service_url(api_path)
        headers = {
            "Authorization": f"token {self.api_token}",
            "Content-Type": "application/json",
        }
        session = await self._get_session()
        try:
            logger.debug("Making async %s request to service: %s", method, url)
            async with session.request(
                method=method,
                url=url,
                json=data,
                params=params,
                headers=headers,
            ) as response:
                text = await response.text()
                if 200 <= response.status < 300:
                    try:
                        return await response.json(content_type=None)
                    except Exception as exc:
                        raise BitsyGraderServiceError(
                            f"Invalid JSON response from service: {exc}",
                            response.status,
                            text,
                        ) from exc

                error_msg = (
                    f"Service returned status {response.status} for {method} {url}"
                )
                logger.error("%s: %s", error_msg, text)
                raise BitsyGraderServiceError(error_msg, response.status, text)
        except BitsyGraderServiceError:
            raise
        except asyncio.TimeoutError as exc:
            error_msg = f"Request timeout after {self.timeout}s for {url}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc
        except aiohttp.ClientError as exc:
            error_msg = f"Request failed for {url}: {exc}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc

    async def download_hub_service_to_path(
        self,
        api_path: str,
        dest_path: Path,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        """Stream a binary response from the central BitsyGrader service directly to disk."""
        url = self._build_service_url(api_path)
        headers = {
            "Authorization": f"token {self.api_token}",
        }
        session = await self._get_session()
        try:
            async with session.get(url, params=params, headers=headers) as response:
                if not (200 <= response.status < 300):
                    text = await response.text()
                    error_msg = f"BitsyGrader service returned status {response.status} for GET {url}"
                    logger.error("%s: %s", error_msg, text)
                    raise BitsyGraderServiceError(error_msg, response.status, text)

                await asyncio.to_thread(dest_path.parent.mkdir, parents=True, exist_ok=True)
                handle = await asyncio.to_thread(dest_path.open, "wb")
                try:
                    async for chunk in response.content.iter_chunked(self.STREAM_CHUNK_SIZE):
                        if chunk:
                            await asyncio.to_thread(handle.write, chunk)
                    await asyncio.to_thread(handle.flush)
                finally:
                    await asyncio.to_thread(handle.close)

                return {k.lower(): v for k, v in response.headers.items()}
        except BitsyGraderServiceError:
            raise
        except asyncio.TimeoutError as exc:
            error_msg = f"Request timeout after {self.timeout}s for {url}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc
        except aiohttp.ClientError as exc:
            error_msg = f"Request failed for {url}: {exc}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc

    async def upload_hub_service_files(
        self,
        api_path: str,
        file_fields: Iterable[tuple[str, str, Path, str]],
        text_fields: Optional[Iterable[tuple[str, str, str]]] = None,
    ) -> Dict[str, Any]:
        """Stream multipart file uploads to the central BitsyGrader service.

        `file_fields`: iterable of `(field_name, relative_filename, local_path, content_type)`
        `text_fields`: optional iterable of `(field_name, text_payload, content_type)`
        """
        url = self._build_service_url(api_path)
        headers = {
            "Authorization": f"token {self.api_token}",
        }
        session = await self._get_session()
        open_handles = []
        try:
            form = aiohttp.FormData(quote_fields=False)
            if text_fields:
                for field_name, payload, content_type in text_fields:
                    form.add_field(field_name, payload, content_type=content_type)

            for field_name, rel_filename, local_path, content_type in file_fields:
                fh = await asyncio.to_thread(local_path.open, "rb")
                open_handles.append(fh)
                form.add_field(
                    field_name,
                    fh,
                    filename=rel_filename,
                    content_type=content_type,
                )

            async with session.post(url, data=form, headers=headers) as response:
                text = await response.text()
                if 200 <= response.status < 300:
                    try:
                        return await response.json(content_type=None)
                    except Exception as exc:
                        raise BitsyGraderServiceError(
                            f"Invalid JSON response from service: {exc}",
                            response.status,
                            text,
                        ) from exc

                error_msg = f"BitsyGrader service returned status {response.status} for POST {url}"
                logger.error("%s: %s", error_msg, text)
                raise BitsyGraderServiceError(error_msg, response.status, text)
        except BitsyGraderServiceError:
            raise
        except asyncio.TimeoutError as exc:
            error_msg = f"Request timeout after {self.timeout}s for {url}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc
        except aiohttp.ClientError as exc:
            error_msg = f"Request failed for {url}: {exc}"
            logger.error(error_msg)
            raise BitsyGraderServiceError(error_msg) from exc
        finally:
            for fh in open_handles:
                try:
                    await asyncio.to_thread(fh.close)
                except Exception:
                    pass

    async def query_jupyterhub_api(
        self,
        method: str,
        api_path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = self._build_hub_url(api_path)
        headers = {
            "Authorization": f"token {self.api_token}",
            "Content-Type": "application/json",
        }
        session = await self._get_session()
        try:
            async with session.request(
                method=method,
                url=url,
                json=data,
                params=params,
                headers=headers,
            ) as response:
                text = await response.text()
                if 200 <= response.status < 300:
                    try:
                        return await response.json(content_type=None)
                    except Exception as exc:
                        raise JupyterHubApiError(
                            f"Invalid JSON response from JupyterHub API: {exc}",
                            response.status,
                            text,
                        ) from exc

                error_msg = (
                    f"JupyterHub API returned status {response.status} for {method} {url}"
                )
                logger.error("%s: %s", error_msg, text)
                raise JupyterHubApiError(error_msg, response.status, text)
        except JupyterHubApiError:
            raise
        except asyncio.TimeoutError as exc:
            error_msg = f"Request timeout after {self.timeout}s for {url}"
            logger.error(error_msg)
            raise JupyterHubApiError(error_msg) from exc
        except aiohttp.ClientError as exc:
            error_msg = f"Request failed for {url}: {exc}"
            logger.error(error_msg)
            raise JupyterHubApiError(error_msg) from exc

    async def __aenter__(self) -> HubApiClient:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        await self.close()
        return False
