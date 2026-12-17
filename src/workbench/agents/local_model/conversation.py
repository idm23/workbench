"""One run's conversation with its model, kept on disk as it goes."""

from dataclasses import dataclass

from workbench.agents.local_model.context import save_transcript
from workbench.agents.local_model.messages import ChatMessage, tell
from workbench.agents.local_model.streaming import AssistantReply


@dataclass
class Conversation:
    """The messages so far, and the session they are saved under."""

    messages: list[ChatMessage]
    token: str

    def save(self) -> None:
        """Write it down, so a run killed by a deploy can still be continued."""
        save_transcript(self.token, self.messages)

    def say(self, text: str) -> None:
        """Say something to the model as its user, which starts a new chain of thought.

        Parameters
        ----------
        text : str
            What to say.
        """
        self.messages.append({"role": "user", "content": text})
        self.save()

    def remind(self, note: str) -> None:
        """Tell the model something without ending its chain of thought.

        Parameters
        ----------
        note : str
            What to tell it.
        """
        tell(self.messages, note)

    def hear(self, reply: AssistantReply) -> None:
        """Add the model's own turn.

        Parameters
        ----------
        reply : AssistantReply
            What it said.
        """
        self.messages.append(reply.as_message())
        self.save()

    def answer(self, call_id: str, text: str) -> None:
        """Add the result of a tool call.

        Parameters
        ----------
        call_id : str
            The call.
        text : str
            Its result.
        """
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
