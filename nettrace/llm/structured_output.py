"""Validated structured output, with exactly one repair attempt.

Every agent reply is parsed and validated against a Pydantic model before it reaches the
context fabric. A model that returns prose where a score was expected, or cites evidence
identifiers it invented, must not be able to write into the investigation.

**The repair policy is one attempt, then stop.** When validation fails, the error is sent
back to the same provider once, asking for a corrected reply. If that also fails, the step
is marked ``invalid_output`` and the investigation continues without it.

One attempt rather than several because the failure modes differ in kind. A model that
produced *nearly* valid output - a missing field, a number as a string - usually fixes it
when shown the error. A model that misunderstood the task produces the same wrong shape
however many times it is asked, and each retry costs real tokens and real latency while
making the investigation no better. Unbounded repair turns a malformed reply into a budget
leak.

An ``invalid_output`` step is recorded, not hidden: an investigation missing its log
analyst's findings should say so rather than quietly presenting a thinner conclusion as a
complete one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Final, TypeVar

from pydantic import BaseModel, ValidationError

from nettrace.llm.base import LLMProvider, LLMRequest, LLMResponse, TokenUsage

ModelT = TypeVar("ModelT", bound=BaseModel)

#: Matches a fenced code block, with or without a language tag. Models frequently wrap JSON
#: in markdown even when asked not to; stripping the fence is cheaper and more reliable than
#: another round trip to ask them to stop.
_FENCE = re.compile(r"^\s*```(?:json|JSON)?\s*(.*?)\s*```\s*$", re.DOTALL)

#: How many repair attempts are allowed. One, and the reasoning is in the module docstring.
MAX_REPAIR_ATTEMPTS: Final = 1


class StructuredOutputError(ValueError):
    """Raised when a reply cannot be validated even after a repair attempt.

    Carries the raw replies so a failure can be inspected rather than guessed at - which is
    the difference between diagnosing a prompt problem and re-running blindly.
    """

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        raw_replies: tuple[str, ...] = (),
        usage: TokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.raw_replies = raw_replies
        self.usage = usage or TokenUsage()


@dataclass(frozen=True, slots=True)
class StructuredResult[T: BaseModel]:
    """A validated reply plus what obtaining it cost."""

    value: T
    usage: TokenUsage
    model: str
    #: True when the first reply failed validation and the repair attempt succeeded. Worth
    #: recording: an agent whose output is routinely repaired has a prompt problem.
    repaired: bool = False


def extract_json(text: str) -> str:
    """Pull the JSON object out of a reply.

    Handles the two things models reliably do to JSON: wrap it in a markdown fence, and
    surround it with a sentence of explanation. Both are cosmetic, and correcting them
    locally is better than spending a round trip asking for neither.
    """
    stripped = text.strip()

    fenced = _FENCE.match(stripped)
    if fenced:
        stripped = fenced.group(1).strip()

    # Slice to the outermost braces whenever the text is not already exactly an object.
    # Checking only the prefix is not enough: a reply that opens with "{" and closes with
    # "Hope that helps!" starts like JSON and still will not parse.
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    if stripped.startswith("[") and stripped.endswith("]"):
        return stripped

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        return stripped[start : end + 1]
    return stripped


def _parse(text: str, model: type[ModelT]) -> ModelT:
    """Parse and validate *text* into *model*.

    Raises:
        ValidationError: If the content does not satisfy the model.
        ValueError: If the content is not JSON at all.
    """
    payload = extract_json(text)
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"reply is not valid JSON at position {exc.pos}: {exc.msg}") from exc
    return model.model_validate(data)


def _describe(error: Exception) -> str:
    """Render a validation failure into something a model can act on.

    Pydantic's own message is verbose and includes URLs. What helps a model correct itself
    is the field path and what was wrong with it, so that is what gets sent back.
    """
    if isinstance(error, ValidationError):
        lines = []
        for problem in error.errors():
            location = ".".join(str(part) for part in problem["loc"]) or "(root)"
            lines.append(f"- {location}: {problem['msg']}")
        return "\n".join(lines)
    return f"- {error}"


def _describe_fields(schema: type[BaseModel]) -> str:
    """Render *schema*'s fields as a short list the model can answer against."""
    lines = []
    for name, field in schema.model_fields.items():
        annotation = getattr(field.annotation, "__name__", str(field.annotation))
        requirement = "required" if field.is_required() else "optional"
        lines.append(f"- {name} ({annotation}, {requirement})")
    return "\n".join(lines)


def _repair_request(
    original: LLMRequest,
    bad_reply: str,
    problem: str,
    expected_fields: str,
) -> LLMRequest:
    """Build the single repair request.

    The original task is restated rather than referenced, because the provider interface is
    stateless - there is no conversation for the model to recall.

    The expected fields are restated too. When the first reply was prose rather than JSON
    there are no per-field validation errors to report, so without the shape the model is
    told only that it was wrong and not what right would look like.
    """
    prompt = (
        f"{original.prompt}\n\n"
        "--- YOUR PREVIOUS REPLY WAS REJECTED ---\n"
        f"Previous reply:\n{bad_reply[:2000]}\n\n"
        f"Problems:\n{problem}\n\n"
        f"The reply must be a JSON object with these fields:\n{expected_fields}\n\n"
        "Reply again with ONLY the corrected JSON object. No markdown fence, no commentary, "
        "no explanation. Every field listed above must be present and correctly typed."
    )
    return LLMRequest(
        system=original.system,
        prompt=prompt,
        response_schema=original.response_schema,
        max_tokens=original.max_tokens,
        effort=original.effort,
        agent=original.agent,
    )


async def complete_structured[T: BaseModel](
    provider: LLMProvider,
    request: LLMRequest,
    schema: type[T],
) -> StructuredResult[T]:
    """Send *request* and return a reply validated against *schema*.

    Makes at most two provider calls: the original, and one repair if the first reply fails
    validation.

    Raises:
        StructuredOutputError: If the reply is still invalid after the repair attempt. The
            caller records the step as ``invalid_output`` and carries on; it does not retry.
        LLMError: Propagated unchanged from the provider. Transport failures are the retry
            policy's business, not this module's.
    """
    first: LLMResponse = await provider.complete(request)
    usage = first.usage
    replies = [first.text]

    try:
        return StructuredResult(
            value=_parse(first.text, schema),
            usage=usage,
            model=first.model,
        )
    except (ValidationError, ValueError) as first_error:
        problem = _describe(first_error)

    repair = _repair_request(request, first.text, problem, _describe_fields(schema))
    second = await provider.complete(repair)
    usage = usage + second.usage
    replies.append(second.text)

    try:
        return StructuredResult(
            value=_parse(second.text, schema),
            usage=usage,
            model=second.model,
            repaired=True,
        )
    except (ValidationError, ValueError) as second_error:
        raise StructuredOutputError(
            f"{request.agent} produced invalid output twice; "
            f"last failure: {_describe(second_error)}",
            attempts=MAX_REPAIR_ATTEMPTS + 1,
            raw_replies=tuple(replies),
            usage=usage,
        ) from second_error
