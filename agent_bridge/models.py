from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class ConversationType(str, Enum):
    PRIVATE = "private"
    GROUP = "group"




class ContentType(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    VOICE = "voice"
    VIDEO = "video"
    UNKNOWN = "unknown"


class EventType(str, Enum):
    USER_MESSAGE = "user_message"
    ASSISTANT_MESSAGE = "assistant_message"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    STATUS = "status"
    ERROR = "error"
    USAGE = "usage"
    ATTACHMENT = "attachment"
    UNKNOWN = "unknown"






@dataclass(slots=True, frozen=True)
class Attachment:
    kind: str
    name: str | None = None
    path: str | None = None
    url: str | None = None
    mime_type: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class UnifiedMessage:
    channel: str
    channel_account_id: str
    conversation_id: str
    conversation_type: ConversationType
    sender_id: str
    message_id: str
    content: str
    sender_name: str | None = None
    content_type: ContentType = ContentType.TEXT
    mentions: tuple[str, ...] = ()
    attachments: tuple[Attachment, ...] = ()
    reply_to: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def binding_key(self) -> tuple[str, str, str]:
        return self.channel, self.channel_account_id, self.conversation_id




@dataclass(slots=True)
class NativeSession:
    id: str
    unified_session_id: str
    provider: str
    native_session_id: str
    working_directory: str
    model: str | None = None
    status: str = "active"
    is_active: bool = True
    context_initialized: bool = False
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)


@dataclass(slots=True, frozen=True)
class UnifiedEvent:
    type: EventType
    content: Any = None
    provider: str | None = None
    raw: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)


@dataclass(slots=True, frozen=True)
class UnifiedResponse:
    text: str
    events: tuple[UnifiedEvent, ...] = ()
    native_session_id: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class AgentContext:
    summary: str
    recent_messages: tuple[dict[str, Any], ...]
    incoming: UnifiedMessage


@dataclass(slots=True, frozen=True)
class AgentRequest:
    prompt: str
    context: AgentContext
    job_id: str
    model: str | None = None
    include_context: bool = False
    transport_instructions: str = ""
    input_attachments: tuple[Attachment, ...] = ()


TextDeltaCallback = Callable[[str], Awaitable[None]]




@dataclass(slots=True, frozen=True)
class ProviderRun:
    raw_events: tuple[Any, ...]
    final_result: Any
    native_session_id: str


@dataclass(slots=True, frozen=True)
class HealthStatus:
    ok: bool
    detail: str = ""
