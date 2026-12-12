"""Browser transport backed by UmEkO's download network policy."""
import asyncio
from base64 import b64encode
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http import client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import socket
import ssl
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from umeko.config import DownloadConfig, normalize_download_host
from umeko.skills.download import _addresses, download_tls_context

logger = logging.getLogger(__name__)


def _connect(host: str, port: int, config: DownloadConfig) -> socket.socket:
    last_error = None
    for address in _addresses(host, port, config.blocked_hosts):
        try:
            return socket.create_connection((address, port), timeout=10)
        except OSError as exc:
            last_error = exc
    raise OSError('无法连接目标站点') from last_error


def _browser_side_tls():
    """Trust this relay key only in the private Chromium process."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'UmEkO browser relay')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(['http/1.1'])
    with TemporaryDirectory(prefix='umeko-browser-cert-') as directory:
        cert_path = Path(directory) / 'certificate.pem'
        key_path = Path(directory) / 'key.pem'
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        context.load_cert_chain(cert_path, key_path)
    public_key = key.public_key().public_bytes(serialization.Encoding.DER,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    return context, b64encode(sha256(public_key).digest()).decode('ascii')


_HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
                'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade'}


class BrowserProxyHandler(BaseHTTPRequestHandler):
    timeout = 15
    rbufsize = 0

    @staticmethod
    def log_message(format_string, *args):
        # A browser can send private path data in requests, even when proxying fails.
        pass

    def _send_failure(self, host, failure):
        if isinstance(failure, ssl.SSLCertVerificationError):
            reason = f'TLS_CERTIFICATE_VERIFY_FAILED：{failure.verify_message}。检查 UMEKO_DOWNLOAD_CA_FILE。'
        elif isinstance(failure, ssl.SSLError):
            reason = 'TLS_ERROR：与目标站点握手失败。'
        elif isinstance(failure, socket.gaierror):
            reason = 'DNS_ERROR：目标域名无法解析。'
        elif isinstance(failure, ValueError):
            reason = str(failure)
        else:
            reason = 'CONNECT_ERROR：无法连接目标站点。'
        self.server.errors[host] = reason
        self.send_error(403 if isinstance(failure, ValueError) else 502)

    def do_CONNECT(self):
        host = ''
        try:
            target = urlsplit(f'//{self.path}')
            if (not target.port or not target.hostname or target.username is not None
                    or target.path or target.query or target.fragment):
                raise ValueError('仅支持有效的 HTTPS 目标主机及端口。')
            host = normalize_download_host(target.hostname)
            self.server.errors.pop(host, None)
            config = self.server.download_config
            tls_context = download_tls_context(host, config)
            tls_context.set_alpn_protocols(['http/1.1'])
            with _connect(host, target.port, config) as upstream:
                asyncio.run(self._tunnel(upstream, host, tls_context))
        except (OSError, ValueError) as exc:
            self._send_failure(host, exc)

    async def _tunnel(self, upstream, host, tls_context):
        remote_reader, remote_writer = await asyncio.open_connection(
            sock=upstream, ssl=tls_context, server_hostname=host, ssl_handshake_timeout=10,
        )
        browser_writer = None
        try:
            self.send_response_only(200, 'Connection Established')
            self.end_headers()
            loop = asyncio.get_running_loop()
            browser_reader = asyncio.StreamReader()
            protocol = asyncio.StreamReaderProtocol(browser_reader)
            transport, _ = await loop.connect_accepted_socket(
                lambda: protocol, self.connection, ssl=self.server.browser_tls, ssl_handshake_timeout=10,
            )
            browser_writer = asyncio.StreamWriter(transport, protocol, browser_reader, loop)
            uploads = asyncio.create_task(self._relay(browser_reader, remote_writer))
            downloads = asyncio.create_task(self._relay(remote_reader, browser_writer))
            _, pending = await asyncio.wait((uploads, downloads), return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(uploads, downloads, return_exceptions=True)
        except OSError as exc:
            logger.debug('Browser tunnel closed for %s: %s', host, exc)
        finally:
            await self._close_writer(browser_writer)
            await self._close_writer(remote_writer)

    @staticmethod
    async def _relay(reader, writer):
        while True:
            data = await asyncio.wait_for(reader.read(65536), 60)
            if not data:
                return
            writer.write(data)
            await asyncio.wait_for(writer.drain(), 10)

    @staticmethod
    async def _close_writer(writer):
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await asyncio.wait_for(writer.wait_closed(), 2)

    def _plain_request(self):
        host = ''
        connection = None
        try:
            target = urlsplit(self.path)
            if target.scheme != 'http' or not target.hostname or target.username is not None:
                raise ValueError('仅支持不带凭据的 HTTP 地址。')
            if self.headers.get('Transfer-Encoding'):
                raise ValueError('浏览器试用暂不支持分块上传。')
            host = normalize_download_host(target.hostname)
            self.server.errors.pop(host, None)
            port = target.port or 80
            connection = client.HTTPConnection(host, port, timeout=10)
            connection.sock = _connect(host, port, self.server.download_config)
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 <= length <= 20 * 1024 * 1024:
                raise ValueError('请求正文超过试用上限。')
            headers = {key: val for key, val in self.headers.items() if key.lower() not in _HOP_HEADERS}
            path = target.path or '/'
            if target.query:
                path += '?' + target.query
            connection.request(
                self.command, path, body=self.rfile.read(length) if length else None, headers=headers,
            )
            response = connection.getresponse()
        except (OSError, ValueError, client.HTTPException) as exc:
            if connection is not None:
                connection.close()
            self._send_failure(host, exc)
            return
        try:
            with response:
                self.send_response_only(response.status)
                for key, val in response.getheaders():
                    if key.lower() not in _HOP_HEADERS:
                        self.send_header(key, val)
                self.end_headers()
                for chunk in iter(lambda: response.read(65536), b''):
                    self.wfile.write(chunk)
        except OSError:
            pass
        finally:
            connection.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _plain_request


class _RelayServer(ThreadingHTTPServer):
    def __init__(self, config: DownloadConfig):
        self.download_config = config
        self.browser_tls, self.pin = _browser_side_tls()
        self.errors: dict[str, str] = {}
        self._slots = BoundedSemaphore(32)
        super().__init__(('127.0.0.1', 0), BrowserProxyHandler)

    def process_request(self, request, client_address):
        if self._slots.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class BrowserProxy:
    def __init__(self, config: DownloadConfig):
        self.server = _RelayServer(config)
        self.worker = Thread(target=self.server.serve_forever, daemon=True, name='browser-network')
        self.worker.start()

    def failure(self, host):
        return self.server.errors.get(host)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_port}'

    @property
    def pin(self):
        return self.server.pin

    def close(self):
        self.server.shutdown()
        self.server.server_close()
