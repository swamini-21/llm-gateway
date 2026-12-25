"""Request format. It follows the OpenAI chat format, which most client libraries can speak."""
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

MAX_INPUT_CHARS = 300_000  # roughly 100K tokens, where Claude Haiku 5.5 moves to a higher price


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    # Unsupported fields (stream, tools, temperature...) are rejected, not silently ignored.
    model_config = ConfigDict(extra="forbid")
    model: str = "default"  # a route name from gateway.yaml, not a provider's model id
    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(2048, ge=1, le=8192,
                            validation_alias=AliasChoices("max_tokens", "max_completion_tokens"))
    stream: Literal[False] = False

    @model_validator(mode="after")
    def check_messages(self):
        turns = [m.role for m in self.messages if m.role != "system"]
        if not turns or turns[0] != "user" or turns[-1] != "user":
            raise ValueError("the conversation must start and end with a user message")
        if self.input_chars > MAX_INPUT_CHARS:
            raise ValueError(f"messages are longer than {MAX_INPUT_CHARS} characters")
        return self

    @property
    def input_chars(self) -> int:
        return sum(len(m.content) for m in self.messages)

    @property
    def input_bytes(self) -> int:
        return sum(len(m.content.encode()) for m in self.messages)

    @property
    def system(self) -> str:
        return "\n\n".join(m.content for m in self.messages if m.role == "system")

    @property
    def turns(self) -> list[dict]:
        return [m.model_dump() for m in self.messages if m.role != "system"]
