"""Public-only HTTP transport with DNS pinning at the socket boundary.

httpcore owns TLS, and therefore keeps the URL hostname for SNI/certificates.
Only the TCP backend receives the validated numerical address. No proxy env,
HTTP retries, alternate-address retries or Unix sockets are used.
"""

import ipaddress
import socket
import ssl

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend

from .urls import UnsafeURL, normalize_host, require_public_ip, validate_public_url


async def resolve_addresses(host: str, port: int) -> list[str]:
    answers = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(answer[4][0] for answer in answers))


class PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, resolver=None, backend=None):
        self._resolver = resolver or resolve_addresses
        self._backend = backend or AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        host = normalize_host(host)
        try:
            with anyio.fail_after(timeout):
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    addresses = await self._resolver(host, port)
                else:
                    addresses = [host]
                if not addresses:
                    raise UnsafeURL('DNS returned no addresses')
                # Fail closed if ANY answer is non-public, not just the selected one.
                public = [require_public_ip(address) for address in addresses]
                pinned = public[0]
                stream = await self._backend.connect_tcp(
                    host=pinned, port=port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options,
                )
                try:
                    peer = stream.get_extra_info('server_addr')
                    if not peer or require_public_ip(peer[0]) != pinned:
                        raise UnsafeURL('Connected peer did not match validated address')
                except BaseException:
                    with anyio.CancelScope(shield=True):
                        await stream.aclose()
                    raise
                return stream
        except TimeoutError:
            raise httpcore.ConnectTimeout('Connection timed out') from None
        except OSError:
            raise httpcore.ConnectError('DNS or connection failed') from None

    async def connect_unix_socket(self, *args, **kwargs):
        raise UnsafeURL('Unix sockets are forbidden')

    async def sleep(self, seconds):
        await anyio.sleep(seconds)


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self._stream = stream

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self):
        await self._stream.aclose()


class SafeTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, network_backend=None):
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            network_backend=network_backend or PinnedBackend(),
            retries=0, max_connections=4, max_keepalive_connections=0,
        )

    async def handle_async_request(self, request):
        validate_public_url(str(request.url))
        # Do not accept an extension capable of overriding certificate hostname.
        extensions = {key: value for key, value in request.extensions.items() if key != 'sni_hostname'}
        response = await self._pool.handle_async_request(httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host,
                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=extensions,
        ))
        return httpx.Response(response.status, headers=response.headers,
                              stream=_ResponseStream(response.stream), extensions=response.extensions)

    async def aclose(self):
        await self._pool.aclose()
