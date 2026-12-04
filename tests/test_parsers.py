from dataclasses import dataclass

from agent_bridge.models import EventType, ProviderRun
from agent_bridge.parsers.codex import CodexParser


@dataclass
class AgentMessageThreadItem:
    text: str


@dataclass
class Root:
    root: AgentMessageThreadItem


@dataclass
class CodexResult:
    final_response: str
    usage: dict








def test_codex_parser_normalizes_assistant_message() -> None:
    parser = CodexParser()
    run = ProviderRun(
        (Root(AgentMessageThreadItem("done")),),
        CodexResult("done", {"tokens": 5}),
        "thread-1",
    )

    response = parser.parse_final(run)

    assert response.text == "done"
    assert response.events[0].type == EventType.ASSISTANT_MESSAGE
    assert response.events[0].content == "done"
