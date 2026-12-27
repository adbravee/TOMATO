"""AI support request/response."""
from pydantic import BaseModel


class SupportAsk(BaseModel):
    question: str
    order_id: str | None = None


class SupportAnswer(BaseModel):
    answer: str
    delay_reason: str | None = None
