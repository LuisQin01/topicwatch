"""Public-only requests through an explicitly trusted local HTTP proxy.

CONNECT addresses are pinned, but a proxy can choose its own upstream peer.
This transport cannot verify the remote socket peer beyond that trusted hop.
TLS still verifies the original hostname using HTTPX's standard CA bundle.
"""

import ipaddress
import json
import re

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend

from .urls import UnsafeURL, normalize_host, require_public_ip, validate_public_url

_DOH_URL = 'https://dns.google/resolve'
_DNS_MAX_BYTES = 64 * 1024


def validate_proxy_url(proxy_url):
    match = re.fullmatch(r'http://127\.0\.0\.1:([0-9]{1,5})',
                        proxy_url if isinstance(proxy_url, str) else '')
    if not match or not 1 <= int(match[1]) <= 65535:
        raise UnsafeURL('Proxy must be explicitly configured as http://127.0.0.1:PORT')
    return proxy_url


def _parse_dns(body, record_type):
    try:
        payload = json.loads(body)
        if (not isinstance(payload, dict) or type(payload.get('Status')) is not int
                or payload['Status'] != 0 or payload.get('TC', False) is not False):
            raise ValueError
        answers = payload.get('Answer', [])
        if not isinstance(answers, list):
            raise TypeError
        addresses = []
        for answer in answers:
            if not isinstance(answer, dict) or type(answer.get('type')) is not int:
                raise ValueError
            data = answer.get('data')
            if not isinstance(data, str) or not isinstance(answer.get('name'), str):
                raise TypeError
            normalize_host(answer['name'])
            if answer['type'] == 5:  # CNAME metadata; never resolve it separately.
                normalize_host(data)
            elif answer['type'] == record_type:
                address = ipaddress.ip_address(data)
                if address.version != (4 if record_type == 1 else 6):
                    raise ValueError
                addresses.append(require_public_ip(data))
            else:
                raise ValueError
        return addresses
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise UnsafeURL('Invalid or unsafe DNS response') from None


class _IdentityStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream, hostname):
        self._stream = stream
        self._hostname = hostname

    async def read(self, max_bytes, timeout=None):
        return await self._stream.read(max_bytes, timeout)

    async def write(self, buffer, timeout=None):
        await self._stream.write(buffer, timeout)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = await self._stream.start_tls(
            ssl_context=ssl_context, server_hostname=self._hostname, timeout=timeout,
        )
        return _IdentityStream(stream, self._hostname)

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)

    async def aclose(self):
        await self._stream.aclose()


class _IdentityBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, backend, hostname):
        self._backend = backend
        self._hostname = hostname

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = await self._backend.connect_tcp(
            host, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
        )
        return _IdentityStream(stream, self._hostname)


class _ProxyResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, close_pool):
        self._stream = stream
        self._close_pool = close_pool

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self):
        with anyio.CancelScope(shield=True):
            try:
                await self._stream.aclose()
            finally:
                await self._close_pool()


class PublicProxyTransport(httpx.AsyncBaseTransport):
    """Use only with a trusted, explicitly supplied loopback HTTP proxy.

    ``resolver``, ``doh_transport`` and ``network_backend`` are trusted test
    seams, never values derived from a target URL or model output. The default
    resolver queries both address families via the fixed HTTPS DoH service.
    Each target response owns a fresh proxy pool until its stream is closed;
    closing this transport also closes all outstanding pools and the DNS client.
    """
    def __init__(self, proxy_url, *, resolver=None, network_backend=None,
                 doh_transport=None, dns_timeout=10.0):
        validate_proxy_url(proxy_url)
        if not isinstance(dns_timeout, (int, float)) or not 0 < dns_timeout <= 30:
            raise ValueError('DNS timeout must be positive and at most 30 seconds')
        self._proxy_url = proxy_url
        self._dns_timeout = dns_timeout
        self._dns_client = httpx.AsyncClient(
            transport=doh_transport or httpx.AsyncHTTPTransport(
                proxy=proxy_url, trust_env=False, retries=0,
            ),
            trust_env=False, follow_redirects=False, timeout=dns_timeout,
        )
        self._resolver = resolver or self._resolve
        self._backend = network_backend or AnyIOBackend()
        self._pools = set()
        self._closed = False

    async def _close_pool(self, pool):
        with anyio.CancelScope(shield=True):
            try:
                await pool.aclose()
            finally:
                self._pools.discard(pool)

    async def _resolve(self, hostname, port):
        addresses = []
        for record_type in (1, 28):
            async with self._dns_client.stream(
                'GET', _DOH_URL, params={'name': hostname, 'type': record_type},
                headers={'Accept': 'application/dns-json', 'Accept-Encoding': 'identity'},
            ) as response:
                if response.status_code in {408, 429, 502, 503, 504}:
                    # Public-target resolution has not completed. Let the caller
                    # retry the whole attempt under Runtime's durable budget.
                    raise httpx.ConnectError('DNS service temporarily unavailable')
                if response.status_code != 200:
                    raise UnsafeURL('DNS service returned an unsuccessful response')
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise UnsafeURL('Compressed DNS responses are forbidden')
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _DNS_MAX_BYTES:
                        raise UnsafeURL('DNS response exceeds size limit')
                    body.extend(chunk)
                addresses.extend(_parse_dns(body, record_type))
        return addresses

    async def handle_async_request(self, request):
        if self._closed:
            raise RuntimeError('Proxy transport is closed')
        validate_public_url(str(request.url))
        hostname = normalize_host(request.url.host)
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            try:
                with anyio.fail_after(self._dns_timeout):
                    addresses = await self._resolver(hostname, request.url.port or (
                        443 if request.url.scheme == 'https' else 80
                    ))
            except TimeoutError:
                raise httpx.ConnectTimeout('DNS resolution timed out', request=request) from None
        else:
            addresses = [hostname]
        if not addresses:
            raise UnsafeURL('DNS returned no addresses')
        public = [require_public_ip(address) for address in addresses]
        if self._closed:
            raise RuntimeError('Proxy transport is closed')
        pinned_host = f'[{public[0]}]' if ':' in public[0] else public[0]
        pool = httpcore.AsyncHTTPProxy(
            self._proxy_url, ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=_IdentityBackend(self._backend, hostname),
            max_connections=1, max_keepalive_connections=0, retries=0,
        )
        self._pools.add(pool)
        headers = [(key, value) for key, value in request.headers.raw if key.lower() != b'host']
        headers.append((b'Host', request.url.netloc))
        extensions = dict(request.extensions, sni_hostname=hostname)
        try:
            response = await pool.handle_async_request(httpcore.Request(
                method=request.method,
                url=httpcore.URL(scheme=request.url.raw_scheme, host=pinned_host.encode('ascii'),
                                 port=request.url.port, target=request.url.raw_path),
                headers=headers, content=request.stream, extensions=extensions,
            ))
        except BaseException:
            await self._close_pool(pool)
            raise
        return httpx.Response(response.status, headers=response.headers,
                              stream=_ProxyResponseStream(response.stream, lambda: self._close_pool(pool)),
                              extensions=response.extensions)

    async def aclose(self):
        self._closed = True
        with anyio.CancelScope(shield=True):
            try:
                await self._dns_client.aclose()
            finally:
                for pool in list(self._pools):
                    await self._close_pool(pool)
