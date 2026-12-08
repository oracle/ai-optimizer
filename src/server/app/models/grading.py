"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Typed relevance outcomes shared by the MCP tool and chat runtime.
"""

from typing import Literal, Self

from pydantic import BaseModel, Field, StrictBool, model_validator

GradeErrorCode = Literal[
    "invalid_documents",
    "missing_prompt",
    "invalid_prompt",
    "invalid_response",
    "service_error",
    "configuration_error",
    "internal_error",
    "invalid_result",
]

ERROR_MESSAGES: dict[GradeErrorCode, str] = {
    "invalid_documents": "Grading requires a list of documents with string page_content fields.",
    "missing_prompt": "The relevance grading prompt is unavailable.",
    "invalid_prompt": "The relevance grading prompt could not be formatted.",
    "invalid_response": "The grading model did not return exactly yes or no.",
    "service_error": "The grading model request did not complete successfully.",
    "configuration_error": "The relevance grading configuration is unavailable.",
    "internal_error": "Relevance grading could not be completed.",
    "invalid_result": "The relevance grading result is missing or malformed.",
}


class GradeOutcome(BaseModel):
    """A decision, an explicit bypass, or a sanitized failure; never a default yes."""

    status: Literal["success", "skipped", "error"]
    relevant: Literal["yes", "no"] | None = None
    grading_performed: StrictBool = False
    error_code: GradeErrorCode | None = None
    skip_reason: Literal["grading_disabled", "empty_documents"] | None = None
    error: str | None = None

    @model_validator(mode="after")
    def consistent_outcome(self) -> Self:
        if self.status == "success":
            valid = (
                self.relevant is not None
                and self.grading_performed
                and not (self.error_code or self.error or self.skip_reason)
            )
        elif self.status == "error":
            valid = self.relevant is None and not self.grading_performed and self.error_code is not None
            valid = valid and self.skip_reason is None
            if valid and self.error_code is not None:
                self.error = ERROR_MESSAGES[self.error_code]
        else:
            valid = self.relevant is None and not self.grading_performed and self.skip_reason is not None
            valid = valid and self.error_code is None and self.error is None
        if not valid:
            raise ValueError("Inconsistent relevance grading outcome")
        return self

    @property
    def allows_documents(self) -> bool:
        return (self.status == "success" and self.relevant == "yes") or (
            self.status == "skipped" and self.skip_reason == "grading_disabled"
        )


class VectorGradeResponse(GradeOutcome):
    """MCP grade result. Only successful decisions and disabled grading can retain text."""

    formatted_documents: str
    num_documents: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def consistent_documents(self) -> Self:
        if not self.allows_documents and self.formatted_documents:
            raise ValueError("This grading outcome cannot forward documents")
        return self


def grade_error(code: GradeErrorCode, num_documents: int = 0) -> VectorGradeResponse:
    """Create an error without reflecting model output, documents or exception text."""
    return VectorGradeResponse(status="error", error_code=code, formatted_documents="", num_documents=num_documents)
