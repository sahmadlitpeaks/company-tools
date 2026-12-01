from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TeamsSummaryIn(StrictModel):
    source_type: Literal["chat", "channel"]
    chat_id: str | None = Field(default=None, min_length=1, max_length=1024)
    team_id: str | None = Field(default=None, min_length=1, max_length=1024)
    channel_id: str | None = Field(default=None, min_length=1, max_length=1024)
    date_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    question: str = Field(default="Summarize this conversation.", min_length=1, max_length=2000)
    include_attachments: bool = False
    attachment_selection_ids: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_source(self):
        if self.source_type == "chat":
            if not self.chat_id or self.team_id or self.channel_id:
                raise ValueError("A chat summary requires only chat_id")
        elif not self.team_id or not self.channel_id or self.chat_id:
            raise ValueError("A channel summary requires team_id and channel_id")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        if self.attachment_selection_ids and not self.include_attachments:
            raise ValueError("attachment_selection_ids requires include_attachments")
        if len(set(self.attachment_selection_ids)) != len(self.attachment_selection_ids):
            raise ValueError("attachment_selection_ids must be unique")
        if any(not value or len(value) > 4096 for value in self.attachment_selection_ids):
            raise ValueError("attachment_selection_ids contains an invalid selection")
        self.question = self.question.strip()
        return self


class TeamsAssistantResult(StrictModel):
    answer: str = Field(min_length=1, max_length=8000)
    key_decisions: list[str] = Field(default_factory=list, max_length=30)
    action_items: list[str] = Field(default_factory=list, max_length=30)
    participants: list[str] = Field(default_factory=list, max_length=100)
    important_dates: list[str] = Field(default_factory=list, max_length=30)
    cited_message_ids: list[str] = Field(default_factory=list, max_length=30)
