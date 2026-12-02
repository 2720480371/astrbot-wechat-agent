from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path
import ssl
import sys
import types
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


class FakeMessageChain:
    def __init__(self, chain: list[str] | None = None) -> None:
        self.chain = chain or []

    def message(self, text: str) -> FakeMessageChain:
        self.chain.append(str(text))
        return self

    def text_content(self) -> str:
        return "".join(self.chain)


@dataclass
class FakeFunctionTool:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


class FakeToolSet:
    def __init__(self, tool_names: list[str] | None = None) -> None:
        self.tools: list[FakeFunctionTool] = [
            FakeFunctionTool(name=n) for n in (tool_names or [])
        ]

    def add_tool(self, tool: FakeFunctionTool) -> None:
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        self.tools = [t for t in self.tools if t.name != name]

    def get_tool(self, name: str) -> FakeFunctionTool | None:
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def names(self) -> list[str]:
        return [t.name for t in self.tools]


@dataclass
class FakeProviderRequest:
    prompt: str | None = ""
    session_id: str | None = ""
    func_tool: FakeToolSet | None = None
    system_prompt: str = ""
    contexts: list[dict[str, Any]] = field(default_factory=list)
    model: str | None = None


class FakeStar:
    def __init__(self, context: Any, config: dict[str, Any] | None = None) -> None:
        self.context = context
        self.logger = types.SimpleNamespace(
            info=lambda *a, **kw: None,
            warning=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
            debug=lambda *a, **kw: None,
        )


class FakeStarTools:
    data_root: Path | None = None

    @classmethod
    def get_data_dir(cls, plugin_name: str = "astrbot_plugin_api_ops") -> Path:
        if cls.data_root is not None:
            return cls.data_root / plugin_name
        return Path.cwd() / ".test_plugin_data" / plugin_name


class FakeEventMessageType:
    ALL = "ALL"


class FakeFilter:
    EventMessageType = FakeEventMessageType

    @staticmethod
    def command(name: str | None = None, **kwargs: Any):
        def decorator(func):
            func._astrbot_command = name
            return func

        return decorator

    @staticmethod
    def llm_tool(name: str | None = None, **kwargs: Any):
        def decorator(func):
            func._astrbot_llm_tool = name or func.__name__
            return func

        return decorator

    @staticmethod
    def on_llm_request(**kwargs: Any):
        def decorator(func):
            func._astrbot_on_llm_request = True
            return func

        return decorator

    @staticmethod
    def event_message_type(event_message_type: Any = None):
        def decorator(func):
            func._astrbot_event_message_type = event_message_type
            return func

        return decorator


class FakeEvent:
    def __init__(
        self,
        *,
        platform: str = "wechat_desktop",
        sender_id: str = "wxid_user_1",
        group_id: str = "",
        is_admin: bool = False,
        unified_msg_origin: str | None = None,
        session_id: str = "",
        message_str: str = "",
    ) -> None:
        self._platform = platform
        self._sender_id = sender_id
        self._group_id = group_id
        self._is_admin = is_admin
        self._session_id = session_id or (group_id if group_id else sender_id)
        if unified_msg_origin is not None:
            self.unified_msg_origin = unified_msg_origin
        else:
            msg_type = "GroupMessage" if group_id else "FriendMessage"
            self.unified_msg_origin = f"{platform}:{msg_type}:{self._session_id}"
        self.message_str = message_str

    def get_platform_name(self) -> str:
        return self._platform

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_session_id(self) -> str:
        return self._session_id

    def is_admin(self) -> bool:
        return self._is_admin

    def plain_result(self, text: str) -> str:
        return str(text)

    def stop_event(self) -> None:
        self._stopped = True


class FakeContext:
    def __init__(self) -> None:
        self.sent_messages: list[tuple[str, FakeMessageChain]] = []

    async def send_message(self, session: str, message_chain: FakeMessageChain) -> bool:
        self.sent_messages.append((session, message_chain))
        return True


def install_astrbot_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    star = types.ModuleType("astrbot.api.star")
    provider = types.ModuleType("astrbot.api.provider")

    event.AstrMessageEvent = FakeEvent
    event.MessageChain = FakeMessageChain
    event.filter = FakeFilter()
    star.Context = FakeContext
    star.Star = FakeStar
    star.StarTools = FakeStarTools
    provider.ProviderRequest = FakeProviderRequest

    astrbot.api = api
    api.event = event
    api.star = star
    api.provider = provider

    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.star": star,
            "astrbot.api.provider": provider,
        }
    )


def create_ephemeral_tls_contexts(cert_dir: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Generate a self-signed localhost TLS cert/key pair and return (server_ssl, client_ssl)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]
    )
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    x509.DNSName("localhost"),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    cert_path = cert_dir / "localhost.crt"
    key_path = cert_dir / "localhost.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    client_ctx = ssl.create_default_context(cafile=str(cert_path))
    return server_ctx, client_ctx
