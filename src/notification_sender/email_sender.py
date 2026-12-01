# -*- coding: utf-8 -*-
"""
Email 发送提醒服务

职责：
1. 通过 SMTP 发送 Email 消息
"""
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.request
from typing import Dict, Optional, List, Tuple
from datetime import datetime
from email.message import Message
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.image import MIMEImage
from email.header import Header
from email.utils import formataddr
import smtplib

from data_provider.base import normalize_stock_code
from src.config import Config
from src.formatters import markdown_to_html_document, strip_hidden_markdown_metadata


logger = logging.getLogger(__name__)


# SMTP 服务器配置（自动识别）
SMTP_CONFIGS = {
    # QQ邮箱
    "qq.com": {"server": "smtp.qq.com", "port": 465, "ssl": True},
    "foxmail.com": {"server": "smtp.qq.com", "port": 465, "ssl": True},
    # 网易邮箱
    "163.com": {"server": "smtp.163.com", "port": 465, "ssl": True},
    "126.com": {"server": "smtp.126.com", "port": 465, "ssl": True},
    # Gmail
    "gmail.com": {"server": "smtp.gmail.com", "port": 587, "ssl": False},
    # Outlook
    "outlook.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    "hotmail.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    "live.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    # 新浪
    "sina.com": {"server": "smtp.sina.com", "port": 465, "ssl": True},
    # 搜狐
    "sohu.com": {"server": "smtp.sohu.com", "port": 465, "ssl": True},
    # 阿里云
    "aliyun.com": {"server": "smtp.aliyun.com", "port": 465, "ssl": True},
    # 139邮箱
    "139.com": {"server": "smtp.139.com", "port": 465, "ssl": True},
}


# ---------------------------------------------------------------------------
# SMTP 传输覆盖（可选）：企业内网 / 系统级 TUN 代理环境下，直接连接
# smtp.<domain>:465 会被代理接管并握手超时；此时可显式指定出口源地址，
# 让连接绑定物理网卡直连（DoH 解析真实 IP，SNI 仍用真实域名）。
# ---------------------------------------------------------------------------
_DOH_TTL_SECONDS = 300.0
_DOH_ENDPOINTS = (
    "https://223.5.5.5/resolve",   # AliDNS
    "https://doh.pub/dns-query",   # DNSPod
)
_DOH_CACHE: Dict[str, Tuple[float, str]] = {}


def _doh_lookup(host: str) -> Optional[str]:
    """Resolve the first A record through DoH so a hijacking resolver cannot feed a fake IP."""
    cached = _DOH_CACHE.get(host)
    if cached and time.monotonic() - cached[0] < _DOH_TTL_SECONDS:
        return cached[1]
    for endpoint in _DOH_ENDPOINTS:
        try:
            request = urllib.request.Request(
                f"{endpoint}?name={host}&type=A", headers={"Accept": "application/dns-json"}
            )
            with urllib.request.urlopen(request, timeout=6) as response:
                data = json.loads(response.read().decode("utf-8"))
            for answer in data.get("Answer") or []:
                if answer.get("type") == 1 and answer.get("data"):
                    address = str(answer["data"]).strip()
                    _DOH_CACHE[host] = (time.monotonic(), address)
                    return address
        except Exception as error:  # noqa: BLE001 - fallback endpoint / system resolver
            logger.warning("SMTP DoH lookup via %s failed: %s", endpoint, error)
    return None


def _is_ip_literal(value: str) -> bool:
    try:
        socket.inet_aton(value)
        return True
    except OSError:
        return False


def _default_route_address() -> Optional[str]:
    """Best-effort source address the OS would use for outbound traffic."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("223.5.5.5", 443))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except Exception:  # noqa: BLE001 - probing is opportunistic
        return None


_IPV4_PATTERN = re.compile(
    r"\b(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}\b"
)


def _enumerate_local_ipv4() -> List[str]:
    """List local IPv4 addresses using the OS view, ignoring loopback and link-local.

    ``socket.getaddrinfo(hostname)`` misses adapters on Windows boxes with VPN/Hyper-V
    helpers, which is exactly the case where the source address matters.
    """
    found: List[str] = []
    try:
        if os.name == "nt":
            command = ["ipconfig"]
        else:
            command = ["ip", "-o", "-4", "addr"]
        output = subprocess.run(
            command, capture_output=True, text=True, timeout=8, check=False
        ).stdout
        for match in _IPV4_PATTERN.finditer(output or ""):
            address = match.group(0)
            if address.startswith(("127.", "169.254.", "255.", "0.")):
                continue
            if address not in found:
                found.append(address)
    except Exception as error:  # noqa: BLE001 - enumeration is best effort
        logger.debug("Local address enumeration failed: %s", error)
    return found


def _candidate_local_addresses() -> List[str]:
    """IPv4 addresses worth trying as an SMTP egress source, best candidate first.

    Physical adapters come first; the address the default route would pick — usually
    the TUN adapter of a system proxy — comes last, because that is the path we are
    trying to escape.
    """
    default_route = _default_route_address()
    physical: List[str] = []

    def add(address: Optional[str]) -> None:
        if not address or address.startswith("127.") or address.startswith("169.254."):
            return
        if address == default_route:
            return
        if address not in physical:
            physical.append(address)

    for address in _enumerate_local_ipv4():
        add(address)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            add(info[4][0])
    except Exception:  # noqa: BLE001 - host name may not resolve
        pass

    ordered = list(physical)
    if default_route and default_route not in ordered:
        ordered.append(default_route)
    return ordered



_AUTO_EGRESS_CACHE: Dict[str, str] = {}


class EmailSender:
    
    def __init__(self, config: Config):
        """
        初始化 Email 配置

        Args:
            config: 配置对象
        """
        self._email_config = {
            'sender': config.email_sender,
            'sender_name': getattr(config, 'email_sender_name', 'daily_stock_analysis股票分析助手'),
            'password': config.email_password,
            'receivers': config.email_receivers or ([config.email_sender] if config.email_sender else []),
        }
        self._stock_email_groups = getattr(config, 'stock_email_groups', None) or []
        self._smtp_transport = {
            'host': getattr(config, 'email_smtp_host', None),
            'port': getattr(config, 'email_smtp_port', None),
            'local_address': getattr(config, 'email_smtp_local_address', None),
        }
        
    def _is_email_configured(self) -> bool:
        """检查邮件配置是否完整（只需邮箱和授权码）"""
        return bool(self._email_config['sender'] and self._email_config['password'])
    
    def get_receivers_for_stocks(self, stock_codes: List[str]) -> List[str]:
        """
        Look up email receivers for given stock codes based on stock_email_groups.
        Returns union of receivers for all matching groups; falls back to default if none match.
        Stock codes are canonicalized before comparison so that equivalent
        formats (e.g. SH600519 vs 600519) match correctly.
        """
        if not stock_codes or not self._stock_email_groups:
            return self._email_config['receivers']
        normalized_codes = [normalize_stock_code(c) for c in stock_codes]
        seen: set = set()
        result: List[str] = []
        for stocks, emails in self._stock_email_groups:
            for code in normalized_codes:
                if code in stocks:
                    for e in emails:
                        if e not in seen:
                            seen.add(e)
                            result.append(e)
                    break
        return result if result else self._email_config['receivers']

    def get_all_email_receivers(self) -> List[str]:
        """
        Return union of all configured email receivers (all groups + default).
        Used for market review which should go to everyone.
        """
        seen: set = set()
        result: List[str] = []
        for _, emails in self._stock_email_groups:
            for e in emails:
                if e not in seen:
                    seen.add(e)
                    result.append(e)
        for e in self._email_config['receivers']:
            if e not in seen:
                seen.add(e)
                result.append(e)
        return result

    def _format_sender_address(self, sender: str) -> str:
        """Encode display name safely so non-ASCII sender names work across SMTP providers."""
        sender_name = self._email_config.get('sender_name') or '股票分析助手'
        return formataddr((str(Header(str(sender_name), 'utf-8')), sender))

    @staticmethod
    def _close_server(server: Optional[smtplib.SMTP]) -> None:
        """Best-effort SMTP cleanup to avoid leaving sockets open on header/build errors.

        Exceptions from quit()/close() are intentionally silenced — connection may already
        be in a broken state, and there is nothing useful to do at this point.
        """
        if server is None:
            return
        try:
            server.quit()
        except Exception:
            try:
                server.close()
            except Exception:
                pass

    def _resolve_smtp_target(self, sender: str) -> Dict[str, object]:
        """Resolve the SMTP endpoint, honouring the optional EMAIL_SMTP_* overrides."""
        domain = sender.split('@')[-1].lower()
        smtp_config = SMTP_CONFIGS.get(domain)

        if smtp_config:
            server = smtp_config['server']
            port = smtp_config['port']
            use_ssl = smtp_config['ssl']
            logger.info(f"Auto-detected email provider: {domain} -> {server}:{port}")
        else:
            # 未知邮箱，尝试通用配置
            server = f"smtp.{domain}"
            port = 465
            use_ssl = True
            logger.warning(f"Unknown email provider {domain}, trying generic config: {server}:{port}")

        host_override = str(self._smtp_transport.get('host') or '').strip()
        if host_override:
            server = host_override

        port_override = self._smtp_transport.get('port')
        if port_override:
            try:
                port = int(port_override)
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid EMAIL_SMTP_PORT: %r", port_override)

        local_address = str(self._smtp_transport.get('local_address') or '').strip() or None
        return {
            'host': server,
            'port': port,
            'use_ssl': use_ssl,
            'local_address': local_address,
        }

    def _connect_bound(
        self,
        host: str,
        port: int,
        use_ssl: bool,
        local_address: str,
        timeout: float,
    ) -> smtplib.SMTP:
        """Open one SMTP session bound to ``local_address``.

        The real A record is resolved through DoH first, so a hijacking resolver cannot
        feed a synthetic address; SNI and certificate checks keep the real hostname.
        """
        connect_host = host if _is_ip_literal(host) else (_doh_lookup(host) or host)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        tls_sock: Optional[ssl.SSLSocket] = None
        try:
            sock.bind((local_address, 0))
            sock.connect((connect_host, port))
            if use_ssl:
                context = ssl.create_default_context()
                tls_sock = context.wrap_socket(sock, server_hostname=host)
                server = smtplib.SMTP_SSL(context=context)
                server.sock = tls_sock  # type: ignore[assignment]
                server.file = tls_sock.makefile('rb')
            else:
                server = smtplib.SMTP(timeout=timeout)
                server.sock = sock  # type: ignore[assignment]
                server.file = sock.makefile('rb')
        except Exception:
            for closable in (tls_sock, sock):
                if closable is not None:
                    try:
                        closable.close()
                    except Exception:
                        pass
            raise

        code, message = server.getreply()
        if code != 220:
            server.close()
            raise smtplib.SMTPConnectError(code, message)

        if not use_ssl:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()

        logger.info(
            "SMTP session opened directly: source=%s target=%s (%s:%s)",
            local_address, connect_host, host, port,
        )
        return server

    def _open_smtp(self, target: Dict[str, object], timeout_seconds: Optional[float] = None) -> smtplib.SMTP:
        """Open an SMTP session (SSL or STARTTLS).

        Three modes, all opt-in through ``EMAIL_SMTP_LOCAL_ADDRESS``:

        * unset — plain connect, exactly the historical behaviour; if that fails because a
          system-wide TUN proxy swallows the SMTP port, retry once with a detected source
          address so end users never have to know their own adapter address.
        * ``auto`` — skip the plain attempt and bind to a detected local address directly.
        * an IPv4 literal — bind that exact address.
        """
        timeout = timeout_seconds or 30
        host = str(target['host'])
        port = int(target['port'])
        use_ssl = bool(target['use_ssl'])
        raw_local = target.get('local_address')
        explicit = str(raw_local).strip() if raw_local else ''

        if explicit and explicit.lower() != 'auto' and _is_ip_literal(explicit):
            return self._connect_bound(host, port, use_ssl, explicit, timeout)

        if not explicit:
            try:
                if use_ssl:
                    # SSL 连接（端口 465）
                    return smtplib.SMTP_SSL(host, port, timeout=timeout)
                # TLS 连接（端口 587）
                server = smtplib.SMTP(host, port, timeout=timeout)
                server.starttls()
                return server
            except Exception as error:  # noqa: BLE001 - retried below with a bound socket
                logger.warning(
                    "Plain SMTP connect to %s:%s failed (%s); retrying with a detected local address",
                    host, port, error,
                )

        cached = _AUTO_EGRESS_CACHE.get(host)
        candidates = ([cached] if cached else []) + [
            address for address in _candidate_local_addresses() if address != cached
        ]
        if not candidates:
            raise smtplib.SMTPConnectError(-1, b'no local address available for SMTP egress')

        last_error: Optional[BaseException] = None
        for address in candidates:
            per_try = timeout if address == cached else min(timeout, 8)
            try:
                server = self._connect_bound(host, port, use_ssl, address, per_try)
                _AUTO_EGRESS_CACHE[host] = address
                logger.info("SMTP auto egress selected: %s", address)
                return server
            except Exception as error:  # noqa: BLE001 - try the next candidate
                last_error = error
                logger.debug("SMTP egress candidate %s failed: %s", address, error)

        raise last_error or smtplib.SMTPConnectError(-1, b'no usable local address')
    
    def _deliver_markdown_report(
        self,
        content: str,
        subject: Optional[str],
        receivers: List[str],
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Send one Markdown report and return ``(ok, error_code, error_detail)``.

        The transport concerns stay here so callers that need a per-recipient
        result (the send-report confirmation page) can reuse the exact same
        SMTP outlet as the scheduled notifications instead of a second one.
        """
        if not self._is_email_configured():
            logger.warning("Email configuration incomplete, skipping notification")
            return False, 'email_not_configured', None

        sender = self._email_config['sender']
        password = self._email_config['password']
        server: Optional[smtplib.SMTP] = None

        try:
            # 生成主题
            if subject is None:
                date_str = datetime.now().strftime('%Y-%m-%d')
                subject = f"📈 股票智能分析报告 - {date_str}"

            sanitized_content = strip_hidden_markdown_metadata(content).strip()

            # 将 Markdown 转换为简单 HTML
            html_content = markdown_to_html_document(sanitized_content)

            # 构建邮件
            msg = MIMEMultipart('alternative')
            msg['Subject'] = Header(subject, 'utf-8')
            msg['From'] = self._format_sender_address(sender)
            msg['To'] = ', '.join(receivers)

            # 添加纯文本和 HTML 两个版本
            text_part = MIMEText(sanitized_content, 'plain', 'utf-8')
            html_part = MIMEText(html_content, 'html', 'utf-8')
            msg.attach(text_part)
            msg.attach(html_part)

            # 自动识别 SMTP 配置（可用 EMAIL_SMTP_HOST/PORT/LOCAL_ADDRESS 覆盖）
            target = self._resolve_smtp_target(sender)
            server = self._open_smtp(target, timeout_seconds)

            server.login(sender, password)
            server.send_message(msg)

            logger.info(f"Email sent successfully to recipients: {receivers}")
            return True, None, None

        except smtplib.SMTPAuthenticationError:
            logger.error("Email send failed: authentication error, please check email and auth code")
            return False, 'authentication_failed', None
        except smtplib.SMTPConnectError as e:
            logger.error(f"Email send failed: unable to connect to SMTP server - {e}")
            return False, 'smtp_connect_failed', str(e)
        except Exception as e:
            logger.error(f"Failed to send email: {e}")
            return False, 'send_failed', str(e)
        finally:
            self._close_server(server)

    def send_to_email(
        self,
        content: str,
        subject: Optional[str] = None,
        receivers: Optional[List[str]] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """
        通过 SMTP 发送邮件（自动识别 SMTP 服务器）
        
        Args:
            content: 邮件内容（支持 Markdown，会转换为 HTML）
            subject: 邮件主题（可选，默认自动生成）
            receivers: 收件人列表（可选，默认使用配置的 receivers）
            
        Returns:
            是否发送成功
        """
        ok, _error_code, _error_detail = self._deliver_markdown_report(
            content,
            subject,
            receivers or self._email_config['receivers'],
            timeout_seconds,
        )
        return ok

    def send_to_email_with_detail(
        self,
        content: str,
        subject: Optional[str] = None,
        receivers: Optional[List[str]] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Same transport as :meth:`send_to_email`, but expose why it failed.

        Returns:
            ``(ok, error_code, error_detail)``. ``error_code`` is a stable
            machine-readable token (``authentication_failed``,
            ``smtp_connect_failed``, ``send_failed``, ``email_not_configured``)
            so the web UI can translate it, while ``error_detail`` carries the
            raw SMTP/library message when there is one.
        """
        return self._deliver_markdown_report(
            content,
            subject,
            receivers or self._email_config['receivers'],
            timeout_seconds,
        )

    def send_prepared_message(
        self,
        message: Message,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """Send an already built MIME message through the same direct SMTP outlet.

        The daily summary builds a ``multipart/related`` message with inline
        PNGs and hands it over here; only the transport concerns stay in this
        class. ``From`` is filled from ``EMAIL_SENDER_NAME`` / ``EMAIL_SENDER``
        when the caller left it empty, and ``To`` falls back to the configured
        receivers. ``send_to_email`` keeps its own Markdown pipeline untouched.
        """
        if not self._is_email_configured():
            logger.warning("Email configuration incomplete, skipping prepared message")
            return False
        if message is None:
            logger.warning("Prepared email message is empty, skipping send")
            return False

        sender = self._email_config['sender']
        password = self._email_config['password']
        receivers = self._email_config['receivers']
        server: Optional[smtplib.SMTP] = None

        try:
            if not message.get('From'):
                message['From'] = self._format_sender_address(sender)
            if not message.get('To'):
                if not receivers:
                    logger.warning("Prepared email has no recipient, skipping send")
                    return False
                message['To'] = ', '.join(receivers)

            target = self._resolve_smtp_target(sender)
            server = self._open_smtp(target, timeout_seconds)
            server.login(sender, password)
            server.send_message(message)

            recipient_count = len(message.get_all('To') or [])
            logger.info("Prepared email sent successfully to %d recipient(s)", recipient_count)
            return True

        except smtplib.SMTPAuthenticationError:
            logger.error(
                "Prepared email send failed: authentication error, please check email and auth code"
            )
            return False
        except smtplib.SMTPConnectError as e:
            logger.error("Prepared email send failed: unable to connect to SMTP server - %s", e)
            return False
        except Exception as e:
            logger.error("Failed to send prepared email: %s", e)
            return False
        finally:
            self._close_server(server)

    def _send_email_with_inline_image(
        self, image_bytes: bytes, receivers: Optional[List[str]] = None
    ) -> bool:
        """Send email with inline image attachment (Issue #289)."""
        if not self._is_email_configured():
            return False
        sender = self._email_config['sender']
        password = self._email_config['password']
        receivers = receivers or self._email_config['receivers']
        server: Optional[smtplib.SMTP] = None
        try:
            date_str = datetime.now().strftime('%Y-%m-%d')
            subject = f"📈 股票智能分析报告 - {date_str}"
            msg = MIMEMultipart('related')
            msg['Subject'] = Header(subject, 'utf-8')
            msg['From'] = self._format_sender_address(sender)
            msg['To'] = ', '.join(receivers)

            alt = MIMEMultipart('alternative')
            alt.attach(MIMEText('报告已生成，详见下方图片。', 'plain', 'utf-8'))
            html_body = (
                '<p>报告已生成，详见下方图片（点击可查看大图）：</p>'
                '<p><img src="cid:report-image" alt="股票分析报告" style="max-width:100%%;" /></p>'
            )
            alt.attach(MIMEText(html_body, 'html', 'utf-8'))
            msg.attach(alt)

            img_part = MIMEImage(image_bytes, _subtype='png')
            img_part.add_header('Content-Disposition', 'inline', filename='report.png')
            img_part.add_header('Content-ID', '<report-image>')
            msg.attach(img_part)

            target = self._resolve_smtp_target(sender)
            server = self._open_smtp(target, 30)
            server.login(sender, password)
            server.send_message(msg)
            logger.info("Email (inline image) sent successfully to recipients: %s", receivers)
            return True
        except Exception as e:
            logger.error("Email (inline image) send failed: %s", e)
            return False
        finally:
            self._close_server(server)
