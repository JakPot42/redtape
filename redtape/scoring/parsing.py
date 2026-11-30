"""Answer parsing, with malformed JSON kept strictly separate from a wrong answer.

SPEC.md 4: malformed JSON scores zero and is logged separately. The distinction matters
because the two failures mean different things - a model that cannot emit JSON has not
been measured on benefits reasoning at all, and averaging the two together would hide
that.

This module imports nothing from `verifiers`. It takes a string and returns a result.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum

from pydantic import ValidationError

from redtape.schemas import T1Answer

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


class ParseFailure(str, Enum):
    NONE = "none"
    NO_JSON_FOUND = "no_json_found"
    MALFORMED_JSON = "malformed_json"
    SCHEMA_INVALID = "schema_invalid"


@dataclass(frozen=True)
class ParseResult:
    answer: T1Answer | None
    failure: ParseFailure
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.answer is not None


def _candidates(text: str):
    """JSON candidates, most likely first: fenced blocks, then the last balanced object.

    Models routinely wrap JSON in prose or a code fence. Accepting those is not
    leniency about the answer - the schema is still strict - it is refusing to score
    formatting as if it were reasoning.
    """
    for m in _FENCE.finditer(text):
        yield m.group(1).strip()

    depth, start = 0, None
    spans = []
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start is not None:
                    spans.append(text[start : i + 1])
    yield from reversed(spans)


def _json_objects(text: str) -> list[str]:
    """The JSON objects in the text, as written, in order, without those nested in another.

    Only text that decodes counts, so braces in prose (`{SNAP, EITC}`, `\\frac{1}{2}`) and
    braces inside a JSON string are not objects. `{}` is one, and so is a valid object inside
    a larger one that does not decode.
    """
    decoder = json.JSONDecoder()
    found = []
    start = text.find("{")
    while start != -1:
        try:
            _, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):  # ValueError: also an integer too long to decode
            end = start + 1
        else:
            found.append(text[start:end])
        start = text.find("{", end)
    return found


def parse_answer(text: str) -> ParseResult:
    """Extract a T1Answer, or say precisely how the output failed.

    Text around the answer is ignored, but the answer must be the only JSON object in the
    output. With two, which one the model meant is not for the parser to choose.
    """
    if not text or not text.strip():
        return ParseResult(None, ParseFailure.NO_JSON_FOUND, "empty output")

    saw_json = False
    last_detail = ""
    for candidate in _candidates(text):
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_detail = f"{type(exc).__name__}: {exc}"
            continue
        saw_json = True
        if not isinstance(payload, dict):
            last_detail = f"top-level JSON is {type(payload).__name__}, not an object"
            continue
        try:
            answer = T1Answer.model_validate(payload)
        except ValidationError as exc:
            errs = exc.errors()[:3]
            last_detail = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in errs
            )
            continue
        objects = _json_objects(text)
        if objects != [candidate]:
            return ParseResult(
                None,
                ParseFailure.SCHEMA_INVALID,
                f"the answer must be the output's only JSON object, not inside another "
                f"({len(objects)} found)",
            )
        return ParseResult(answer, ParseFailure.NONE)

    if saw_json:
        return ParseResult(None, ParseFailure.SCHEMA_INVALID, last_detail)
    return ParseResult(
        None,
        ParseFailure.MALFORMED_JSON if last_detail else ParseFailure.NO_JSON_FOUND,
        last_detail or "no JSON object found in output",
    )
