"""Request/response models for the adjuster portal API."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

ShortText = Annotated[str, StringConstraints(max_length=100)]


class DecisionRequest(BaseModel):
    action: Literal["approve", "deny"]
    amount: float | None = None
    reason: str = Field(default="", max_length=2000)


class PolicyCreateRequest(BaseModel):
    policyholder_name: ShortText
    vin: str = Field(max_length=32)
    listed_drivers: list[ShortText] = Field(max_length=10)
    collision: bool
    comprehensive: bool
    deductible: float
    limits: float
    effective_date: str = Field(max_length=10)
    expiration_date: str = Field(max_length=10)
    exclusions: list[str] = Field(max_length=10)
