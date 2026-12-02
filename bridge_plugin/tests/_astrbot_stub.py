from __future__ import annotations

from dataclasses import dataclass, field
import sys
import time
import types
from typing import Any


class StubPlain:
    type = "Plain"

    def __init__(self, text: str, convert: bool = True) -> None:
        self.text = text
        self.convert = convert


class StubAt:
    type = "At"

    def __init__(self, qq: int | str, name: str | None = "") -> None:
        self.qq = qq
        self.name = name


class StubImage:
    type = "Image"

    def __init__(self, data: bytes) -> None:
        self.data = data

    @classmethod
    def fromBytes(cls, data: bytes) -> StubImage:
        return cls(data)


class StubMessageChain:
    def __init__(self, chain: list | None = None) -> None:
        self.chain = list(chain) if chain is not None else []

    def base64_image(self, data: str) -> StubMessageChain:
        import base64

        self.chain.append(StubImage(base64.b64decode(data)))
        return self

    def message(self, text: str) -> StubMessageChain:
        self.chain.append(StubPlain(text))
        return self


class StubMessageType:
    GROUP_MESSAGE = "GroupMessage"
    FRIEND_MESSAGE = "FriendMessage"
    OTHER_MESSAGE = "OtherMessage"


@dataclass
class StubMessageMember:
    user_id: str
    nickname: str | None = None


@dataclass
class StubGroup:
    group_id: str
    group_name: str | None = None


@dataclass
class StubPlatformMetadata:
    name: str
    description: str
    id: str
    default_config_tmpl: dict | None = None
    adapter_display_name: str | None = None
    logo_path: str | None = None
    support_streaming_message: bool = True
    support_proactive_message: bool = True


@dataclass
class StubMessageSession:
    platform_name: str
    message_type: str
    session_id: str
    platform_id: str = field(init=False)

    def __post_init__(self) -> None:
        self.platform_id = self.platform_name

    def __str__(self) -> str:
        return f"{self.platform_id}:{self.message_type}:{self.session_id}"


class StubAstrBotMessage:
    def __init__(self) -> None:
        self.type = StubMessageType.FRIEND_MESSAGE
        self.self_id = ""
        self.session_id = ""
        self.message_id = ""
        self.group: StubGroup | None = None
        self.sender: StubMessageMember | None = None
        self.message: list[Any] = []
        self.message_str = ""
        self.raw_message: Any = None
        self.timestamp = int(time.time())

    @property
    def group_id(self) -> str:
        return self.group.group_id if self.group is not None else ""

    @group_id.setter
    def group_id(self, value: str) -> None:
        if self.group is None:
            self.group = StubGroup(group_id=value)
        else:
            self.group.group_id = value


class StubAstrMessageEvent:
    def __init__(
        self,
        message_str: str,
        message_obj: Any,
        platform_meta: StubPlatformMetadata,
        session_id: str,
    ) -> None:
        self.message_str = message_str
        self.message_obj = message_obj
        self.platform_meta = platform_meta
        self.session_id = session_id
        self.role = "member"
        self.is_wake = False
        self.is_at_or_wake_command = False
        self._has_send_oper = False
        self.super_send_calls: list[Any] = []
        self.super_streaming_calls: list[tuple[Any, bool]] = []
        self.session = StubMessageSession(
            platform_name=platform_meta.id,
            message_type=getattr(message_obj, "type", StubMessageType.FRIEND_MESSAGE),
            session_id=session_id,
        )

    def get_platform_name(self) -> str:
        return self.platform_meta.name

    def get_platform_id(self) -> str:
        return self.platform_meta.id

    def get_sender_id(self) -> str:
        return self.message_obj.sender.user_id

    def get_sender_name(self) -> str:
        return self.message_obj.sender.nickname or ""

    def get_group_id(self) -> str:
        return getattr(self.message_obj, "group_id", "")

    def get_self_id(self) -> str:
        return self.message_obj.self_id

    def is_private_chat(self) -> bool:
        return self.message_obj.type == StubMessageType.FRIEND_MESSAGE

    def is_admin(self) -> bool:
        return self.role == "admin"

    def plain_result(self, text: str) -> str:
        return text

    async def send(self, message: Any) -> None:
        self._has_send_oper = True
        self.super_send_calls.append(message)

    async def send_streaming(self, generator: Any, use_fallback: bool = False) -> None:
        self._has_send_oper = True
        self.super_streaming_calls.append((generator, use_fallback))


class StubPlatform:
    def __init__(self, config: dict, event_queue: Any) -> None:
        self.config = config
        self._event_queue = event_queue
        self.super_sent_sessions: list[tuple[Any, Any]] = []

    def commit_event(self, event: Any) -> None:
        self._event_queue.put_nowait(event)

    async def send_by_session(self, session: Any, message_chain: Any) -> None:
        self.super_sent_sessions.append((session, message_chain))


PLATFORM_REGISTRY: dict[str, dict[str, Any]] = {}


def stub_register_platform_adapter(
    adapter_name: str,
    desc: str,
    default_config_tmpl: dict | None = None,
    **kwargs: Any,
):
    def decorator(cls):
        PLATFORM_REGISTRY[adapter_name] = {
            "cls": cls,
            "desc": desc,
            "default_config_tmpl": default_config_tmpl,
            "kwargs": kwargs,
        }
        return cls

    return decorator


class _StubStar:
    def __init__(self, context: Any, config: dict | None = None) -> None:
        self.context = context
        self.config = config


class _StubFilter:
    @staticmethod
    def command(name=None):
        return _StubFilter.llm_tool(name)

    @staticmethod
    def llm_tool(name=None):
        def decorator(fn):
            return fn

        return decorator


class _StubCallToolResult:
    def __init__(self, *, content: list) -> None:
        self.content = content


class _StubImageContent:
    def __init__(self, *, type: str, data: str, mimeType: str) -> None:
        self.type = type
        self.data = data
        self.mimeType = mimeType


def ensure_astrbot_stubs() -> None:
    """Non-destructively install or augment AstrBot/MCP test stubs."""
    astrbot = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api = sys.modules.setdefault("astrbot.api", types.ModuleType("astrbot.api"))
    event = sys.modules.setdefault("astrbot.api.event", types.ModuleType("astrbot.api.event"))
    components = sys.modules.setdefault(
        "astrbot.api.message_components",
        types.ModuleType("astrbot.api.message_components"),
    )
    star = sys.modules.setdefault("astrbot.api.star", types.ModuleType("astrbot.api.star"))
    platform = sys.modules.setdefault(
        "astrbot.api.platform",
        types.ModuleType("astrbot.api.platform"),
    )
    core = sys.modules.setdefault("astrbot.core", types.ModuleType("astrbot.core"))
    core_platform = sys.modules.setdefault(
        "astrbot.core.platform",
        types.ModuleType("astrbot.core.platform"),
    )
    core_abm = sys.modules.setdefault(
        "astrbot.core.platform.astrbot_message",
        types.ModuleType("astrbot.core.platform.astrbot_message"),
    )
    core_session = sys.modules.setdefault(
        "astrbot.core.platform.message_session",
        types.ModuleType("astrbot.core.platform.message_session"),
    )

    if getattr(event, "AstrMessageEvent", object) is object:
        event.AstrMessageEvent = StubAstrMessageEvent
    if not hasattr(event, "MessageChain"):
        event.MessageChain = StubMessageChain
    if not hasattr(event, "filter"):
        event.filter = _StubFilter()

    if not hasattr(components, "Image"):
        components.Image = StubImage
    if not hasattr(components, "Plain"):
        components.Plain = StubPlain
    if not hasattr(components, "At"):
        components.At = StubAt

    if not hasattr(star, "Context"):
        star.Context = object
    if not hasattr(star, "Star"):
        star.Star = _StubStar

    if not hasattr(platform, "AstrBotMessage"):
        platform.AstrBotMessage = StubAstrBotMessage
    if not hasattr(platform, "AstrMessageEvent"):
        platform.AstrMessageEvent = event.AstrMessageEvent
    if not hasattr(platform, "Group"):
        platform.Group = StubGroup
    if not hasattr(platform, "MessageMember"):
        platform.MessageMember = StubMessageMember
    if not hasattr(platform, "MessageType"):
        platform.MessageType = StubMessageType
    if not hasattr(platform, "Platform"):
        platform.Platform = StubPlatform
    if not hasattr(platform, "PlatformMetadata"):
        platform.PlatformMetadata = StubPlatformMetadata
    if not hasattr(platform, "register_platform_adapter"):
        platform.register_platform_adapter = stub_register_platform_adapter

    core_abm.Group = platform.Group
    core_abm.AstrBotMessage = platform.AstrBotMessage
    core_session.MessageSession = StubMessageSession
    core_session.MessageSesion = StubMessageSession

    astrbot.api = api
    astrbot.core = core
    api.event = event
    api.message_components = components
    api.star = star
    api.platform = platform
    core.platform = core_platform
    core_platform.astrbot_message = core_abm
    core_platform.message_session = core_session

    mcp = sys.modules.setdefault("mcp", types.ModuleType("mcp"))
    mcp_types = sys.modules.setdefault("mcp.types", types.ModuleType("mcp.types"))
    if not hasattr(mcp_types, "CallToolResult"):
        mcp_types.CallToolResult = _StubCallToolResult
    if not hasattr(mcp_types, "ImageContent"):
        mcp_types.ImageContent = _StubImageContent
    mcp.types = mcp_types
