from contextlib import closing

from ..agent import Agent
from ..loop import AgentLoop
from ..utils.config import RunnerConfig
from ..utils.events import AgentEvent, AssistantContent, UserContent
from ..utils.session import InMemorySessionService


class Runner:
    def __init__(
        self,
        agent: Agent,
        config: RunnerConfig | None = None,
        session_service: InMemorySessionService | None = None,
    ) -> None:
        self.agent = agent
        self.config = config if config is not None else RunnerConfig.from_file()
        self.session_service = (
            session_service if session_service is not None else InMemorySessionService()
        )
        self._loop = AgentLoop(self.agent, self.config)

    def run(
        self,
        session_id: str,
        message: str | AgentEvent | None = None,
        *,
        user_id: str | None = None,
    ) -> list[AgentEvent]:
        """Return the newly generated events. Omit message to resume an unfinished turn."""
        if isinstance(message, str):
            message = AgentEvent(role="user", content=UserContent(text=message))
        if message is not None and message.role != "user":
            raise ValueError("Runner.run accepts a user event as its input message")

        with self.session_service.locked(session_id, user_id=user_id):
            history = self.session_service.get_events(session_id, user_id=user_id)
            if message is not None:
                if history:
                    previous = history[-1].content
                    if not isinstance(previous, AssistantContent) or previous.tool_call:
                        raise ValueError("Resume the unfinished turn by omitting the message")
                self.session_service.append_events(session_id, [message], user_id=user_id)
                history.append(message)

            generated: list[AgentEvent] = []
            with closing(self._loop.stream(history)) as batches:
                for events in batches:
                    self.session_service.append_events(session_id, events, user_id=user_id)
                    generated.extend(events)
            return generated
