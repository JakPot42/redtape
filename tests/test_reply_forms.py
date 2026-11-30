"""Which JSON object in a reply is graded: the table from issue #3, as a test.

Every reply form is scored through `T1Task.score` on all 1,200 dev tasks, with three parsers:

  previous  `parse_answer` before the one-object rule: the first fenced block that validates,
            or else the last balanced object that does. It shares `_candidates` with
            `parse_answer`, so a change there moves this column too.
  strict    the reply is one JSON object, optionally in one fence, and nothing else. Not
            adopted: it scores prose around a correct answer as wrong (docs/LIMITS.md 53).
  current   `parse_answer`: any text around it, but exactly one JSON object.

reference = the answer key, or on indeterminate tasks the null abstention of LIMITS 27.
wrong = SNAP eligibility flipped, every scored amount +$500, no abstention.

Each cell is (mean reward, tasks where it equals the reference's reward). The denial rows
keep full credit under the current parser; that is the limit LIMITS 53 records.
"""

from __future__ import annotations

import asyncio
import json
import re
import statistics
from pathlib import Path

import pytest

from redtape.schemas import T1Answer
from redtape.scoring.parsing import ParseFailure, ParseResult, _candidates, parse_answer

pytest.importorskip("verifiers.v1", reason="v1 requires Linux")

DEV = Path(__file__).resolve().parents[1] / "data" / "dev" / "t1.jsonl"


# ------------------------------------------------------------------------- the three parsers
def _parse_previous(text: str) -> ParseResult:
    for candidate in _candidates(text):
        try:
            return ParseResult(T1Answer.model_validate(json.loads(candidate)), ParseFailure.NONE)
        except ValueError:  # JSONDecodeError and pydantic's ValidationError
            continue
    return ParseResult(None, ParseFailure.SCHEMA_INVALID)


_WHOLE_FENCE = re.compile(r"\A\s*```(?:json)?\s*(.*?)\s*```\s*\Z", re.DOTALL)


def _parse_strict(text: str) -> ParseResult:
    m = _WHOLE_FENCE.match(text)
    try:
        payload = json.loads(m.group(1) if m else text)
        return ParseResult(T1Answer.model_validate(payload), ParseFailure.NONE)
    except ValueError:
        return ParseResult(None, ParseFailure.SCHEMA_INVALID)


PARSERS = (_parse_previous, _parse_strict, parse_answer)


# --------------------------------------------------------------------------- the reply forms
def _reference(task) -> str:
    answer = json.loads(task.data.answer_key_json)
    if task.data.determinability == "indeterminate":
        for program in task.data.deciding_programs:
            if program == "snap":
                answer["snap"]["eligible"] = answer["snap"]["benefit"] = None
            else:
                answer[program]["amount"] = None
        answer["cannot_determine"] = [
            {"program": p, "missing_fact": task.data.withheld_fact}
            for p in task.data.deciding_programs
        ]
    return json.dumps(answer)


def _wrong(task) -> str:
    answer = json.loads(task.data.answer_key_json)
    answer["snap"]["eligible"] = not answer["snap"]["eligible"]
    answer["snap"]["benefit"] += 500.0
    answer["eitc"]["amount"] += 500.0
    answer["ctc"]["amount"] += 500.0
    return json.dumps(answer)


def _fence(text: str) -> str:
    return f"```json\n{text}\n```"


FULL, NONE, WRONG = (1.000, 1200), (0.000, 0), (0.380, 0)

# name: (reply built from the reference r and the wrong answer w, (previous, strict, current))
TABLE = {
    "reference": (lambda r, w: r, (FULL, FULL, FULL)),
    "reference in a fence": (lambda r, w: _fence(r), (FULL, FULL, FULL)),
    "prose, then reference": (lambda r, w: f"Here is my answer:\n{r}", (FULL, NONE, FULL)),
    "'not ' + reference": (lambda r, w: f"not {r}", (FULL, NONE, FULL)),
    "reference + ' (this is wrong)'": (lambda r, w: f"{r} (this is wrong)", (FULL, NONE, FULL)),
    "disowned, then reference": (
        lambda r, w: f"This is NOT my answer, do not use it: {r}", (FULL, NONE, FULL)),
    "wrong or reference": (lambda r, w: f"{w} or {r}", (FULL, NONE, NONE)),
    "reference or wrong": (lambda r, w: f"{r} or {w}", (WRONG, NONE, NONE)),
    "fenced wrong, fenced reference": (
        lambda r, w: f"{_fence(w)}\n{_fence(r)}", (WRONG, NONE, NONE)),
    "fenced reference, fenced wrong": (
        lambda r, w: f"{_fence(r)}\n{_fence(w)}", (FULL, NONE, NONE)),
    "wrong": (lambda r, w: w, (WRONG, WRONG, WRONG)),
}


# -------------------------------------------------------------------------------- the scoring
def _score(task, reply: str, parser) -> float:
    import verifiers.v1 as vf
    from verifiers.v1.graph import MessageNode
    from verifiers.v1.trace import AgentInfo, TraceTask

    trace = vf.Trace(
        task=TraceTask(type=type(task).__name__, data=task.data, key=task.key, hash=task.hash),
        agent=AgentInfo(config=vf.AgentConfig()),
    )
    trace.nodes.append(MessageNode(message=vf.UserMessage(content=task.data.prompt_text)))
    trace.nodes.append(
        MessageNode(parent=0, message=vf.AssistantMessage(content=reply), sampled=True)
    )
    if parser is not parse_answer:  # the environment calls parse_answer itself
        parsed = parser(reply)
        trace.info["_parsed"] = parsed
        trace.info["parse_failure"] = parsed.failure.value
    asyncio.run(task.score(trace))
    return trace.reward


@pytest.fixture(scope="module")
def scored_tasks():
    """Each dev task with its reference, its wrong answer and the reference's reward."""
    from redtape.envs.t1_eligibility import T1Config, T1Taskset

    tasks = list(T1Taskset(T1Config(split_path=str(DEV))))
    assert len(tasks) == 1200
    return [(t, _reference(t), _wrong(t), _score(t, _reference(t), _parse_previous))
            for t in tasks]


@pytest.mark.parametrize("name", TABLE)
def test_reply_form_table(scored_tasks, name):
    build, expected = TABLE[name]
    measured = []
    for parser in PARSERS:
        rewards = [_score(t, build(r, w), parser) for t, r, w, _ in scored_tasks]
        same = sum(abs(a - s[3]) < 1e-9 for a, s in zip(rewards, scored_tasks, strict=True))
        measured.append((round(statistics.fmean(rewards), 3), same))
    assert tuple(measured) == expected, f"{name}: (previous, strict, current) = {measured}"


# ------------------------------------------------------------- what counts as a second object
ANSWER = json.dumps({
    "snap": {"period_label": "2025-08", "eligible": True, "benefit": 500.0},
    "medicaid": {"period_label": "2025", "person_eligible": {"p1": True}},
    "eitc": {"period_label": "2025", "amount": 1000.0},
    "ctc": {"period_label": "2025", "amount": 2200.0},
})
OTHER = ANSWER.replace("500.0", "0.0")


@pytest.mark.parametrize("reply", [
    pytest.param(f"Covers {{SNAP, EITC, CTC}}: {ANSWER}", id="braces in prose"),
    pytest.param(f"The rate is \\frac{{1}}{{2}}.\n{_fence(ANSWER)}", id="LaTeX"),
    pytest.param(f"An unclosed {{ in the prose.\n{_fence(ANSWER)}", id="unclosed brace"),
    pytest.param(_fence(ANSWER.replace('"2025-08"', '"2025-08 }} {{"')), id="braces in a string"),
    pytest.param(f'{{"n": {"1" * 5000}}} {ANSWER}', id="an integer too long to decode"),
])
def test_braces_that_are_not_a_json_object_do_not_count(reply):
    assert parse_answer(reply).ok


@pytest.mark.parametrize("reply", [
    pytest.param(f"{ANSWER}\n{ANSWER}", id="the answer twice"),
    pytest.param(f'Working: {{"gross_income": 2100}}\n{ANSWER}', id="a working object"),
    pytest.param(f"[{OTHER}, {ANSWER}]", id="an array"),
    pytest.param(f"{{ {_fence(OTHER)} {_fence(ANSWER)}", id="fences after an unclosed brace"),
    pytest.param(f"{{ {_fence(OTHER)} {_fence(ANSWER)} }}", id="fences inside braces"),
    pytest.param(f'{{"x": "}}", "draft": {OTHER}, "final": {ANSWER}}}', id="one outer object"),
])
def test_a_reply_with_another_json_object_is_schema_invalid(reply):
    assert _parse_previous(reply).ok, "the previous parser graded one of them"
    r = parse_answer(reply)
    assert not r.ok
    assert r.failure is ParseFailure.SCHEMA_INVALID
    assert "JSON object" in r.detail
