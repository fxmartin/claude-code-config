# ABOUTME: Tests for human-gated promotion of a post-mortem learning to a draft (Story 16.1-002).
# ABOUTME: Covers the confidence gate, skill/doc draft shape, never-installed location and the CLI.

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sdlc.cli import app
from sdlc.postmortem import PostmortemError
from sdlc.promote import (
    PROMOTION_THRESHOLD,
    PromotionRefusedError,
    draft_name,
    drafts_dir,
    load_learning,
    promote_learning,
)
from typer.testing import CliRunner

RUN = "run-aaaa"
REPO = "demo-repo"
HIGH = "recurring-failure:review/review-error"
LOW = "chronic-stall:rate_limit_event"
runner = CliRunner()


def _report() -> dict[str, Any]:
    return {
        "schema": "sdlc-learnings/1",
        "run_id": RUN,
        "scope": "epic-99",
        "run_status": "DONE",
        "repo": REPO,
        "generated_at": "2027-01-01T12:00:00+00:00",
        "learnings": [
            {
                "id": HIGH,
                "kind": "recurring-failure",
                "description": "'review' failed with 'review-error' 5 times across 3 story(ies)",
                "occurrences": 5,
                "stories": ["99.1-001", "99.1-002", "99.1-003"],
                "frequency": 1.0,
                "consistency": 0.75,
                "confidence": 0.75,
                "evidence": [
                    {"story_id": "99.1-001", "stage_name": "review", "attempt": n,
                     "failure_category": "review-error",
                     "output_path": f"/logs/99.1-001-review-{n}.log"}
                    for n in range(1, 13)
                ],
            },
            {
                "id": LOW,
                "kind": "chronic-stall",
                "description": "2 'rate_limit_event' stalls held the run for 900s in all",
                "occurrences": 2,
                "stories": ["99.1-001"],
                "frequency": 0.4,
                "consistency": 0.25,
                "confidence": 0.1,
                "evidence": [{"story_id": "99.1-001", "waited_s": 600}],
            },
        ],
    }


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    root = tmp_path / "learnings"
    (root / REPO).mkdir(parents=True)
    (root / REPO / f"{RUN}.json").write_text(json.dumps(_report()), encoding="utf-8")
    return root


# --- lookup -----------------------------------------------------------------


def test_load_learning_finds_the_candidate_by_id(store: Path) -> None:
    report, learning = load_learning(store, REPO, RUN, HIGH)
    assert report["run_id"] == RUN
    assert learning["id"] == HIGH


def test_load_learning_missing_report_says_run_postmortem_first(store: Path) -> None:
    with pytest.raises(PostmortemError, match="sdlc postmortem"):
        load_learning(store, REPO, "run-nope", HIGH)


def test_load_learning_unknown_id_lists_the_known_ones(store: Path) -> None:
    with pytest.raises(PostmortemError, match="no learning 'nope'") as exc:
        load_learning(store, REPO, RUN, "nope")
    assert HIGH in str(exc.value)


# --- the confidence gate ----------------------------------------------------


def test_sub_threshold_learning_is_refused_with_the_reason(store: Path) -> None:
    with pytest.raises(PromotionRefusedError) as exc:
        promote_learning(store, REPO, RUN, LOW)
    reason = str(exc.value)
    assert "0.10" in reason and f"{PROMOTION_THRESHOLD:.2f}" in reason
    assert "below" in reason
    # Nothing is written for a refused promotion.
    assert not drafts_dir(store, REPO).exists()


def test_threshold_is_inclusive_and_overridable(store: Path) -> None:
    assert promote_learning(store, REPO, RUN, LOW, threshold=0.1).is_file()
    with pytest.raises(PromotionRefusedError):
        promote_learning(store, REPO, RUN, HIGH, threshold=0.9)


def test_threshold_outside_unit_interval_is_rejected(store: Path) -> None:
    with pytest.raises(ValueError, match="between 0 and 1"):
        promote_learning(store, REPO, RUN, HIGH, threshold=1.5)


# --- skill draft --------------------------------------------------------------


def test_skill_draft_has_the_create_skill_shape(store: Path) -> None:
    path = promote_learning(store, REPO, RUN, HIGH)
    assert path.name == "SKILL.md"
    text = path.read_text(encoding="utf-8")
    front, body = text.split("---\n", 2)[1:]
    fields = dict(line.split(": ", 1) for line in front.strip().splitlines())
    assert fields["name"] == draft_name(HIGH) == path.parent.name
    assert len(fields["description"]) <= 200
    assert fields["user-invocable"] == "true"
    # A draft must never auto-trigger, even if someone copies it in unedited.
    assert fields["disable-model-invocation"] == "true"
    assert "DRAFT" in body and "/create-skill" in body
    assert "'review' failed with 'review-error'" in body
    assert "TODO" in body  # the rule itself is left for the human reviewer


def test_draft_carries_evidence_and_provenance(store: Path) -> None:
    text = promote_learning(store, REPO, RUN, HIGH).read_text(encoding="utf-8")
    assert "/logs/99.1-001-review-1.log" in text
    assert "and 2 more" in text  # evidence is capped, with the overflow counted
    assert RUN in text and "epic-99" in text
    assert "0.75" in text and "frequency" in text and "consistency" in text


def test_draft_is_written_outside_any_working_tree_never_installed(store: Path) -> None:
    path = promote_learning(store, REPO, RUN, HIGH)
    assert path.is_relative_to(drafts_dir(store, REPO))
    assert drafts_dir(store, REPO) == store / REPO / "drafts"


def test_existing_draft_is_not_overwritten_without_force(store: Path) -> None:
    path = promote_learning(store, REPO, RUN, HIGH)
    path.write_text("FX edited this", encoding="utf-8")
    with pytest.raises(PostmortemError, match="already exists"):
        promote_learning(store, REPO, RUN, HIGH)
    assert path.read_text(encoding="utf-8") == "FX edited this"
    promote_learning(store, REPO, RUN, HIGH, force=True)
    assert "DRAFT" in path.read_text(encoding="utf-8")


def test_custom_name_is_slugged(store: Path) -> None:
    path = promote_learning(store, REPO, RUN, HIGH, name="Review Retry Lesson!")
    assert path.parent.name == "review-retry-lesson"


def test_draft_name_is_kebab_case_and_bounded() -> None:
    assert draft_name(HIGH) == "learning-recurring-failure-review-review-error"
    long = draft_name("recurring-error:" + "x " * 100)
    assert len(long) <= 64 and not long.endswith("-")


def test_name_that_slugs_to_nothing_is_rejected(store: Path) -> None:
    with pytest.raises(ValueError, match="name"):
        promote_learning(store, REPO, RUN, HIGH, name="!!!")


# --- doc draft ----------------------------------------------------------------


def test_doc_draft_is_a_best_practices_note(store: Path) -> None:
    path = promote_learning(store, REPO, RUN, HIGH, kind="doc")
    assert path.parent == drafts_dir(store, REPO)
    assert path.name == f"{draft_name(HIGH)}.md"
    text = path.read_text(encoding="utf-8")
    assert not text.startswith("---")  # a note, not a skill
    assert text.splitlines()[0].startswith("# ")
    assert "DRAFT" in text and "## Evidence" in text and "TODO" in text
    assert "pull request" in text or "merge request" in text


def test_unknown_kind_is_rejected(store: Path) -> None:
    with pytest.raises(ValueError, match="kind"):
        promote_learning(store, REPO, RUN, HIGH, kind="agent")


# --- CLI ----------------------------------------------------------------------


def _cli(store: Path, *args: str) -> Any:
    return runner.invoke(
        app, ["promote-learning", RUN, *args, "--store", str(store), "--repo-name", REPO]
    )


def test_cli_promotes_and_prints_the_next_step(store: Path) -> None:
    result = _cli(store, HIGH)
    assert result.exit_code == 0, result.output
    path = drafts_dir(store, REPO) / draft_name(HIGH) / "SKILL.md"
    assert path.is_file()
    assert str(path) in result.output
    assert "/create-skill" in result.output
    assert "not installed" in result.output


def test_cli_refuses_a_sub_threshold_learning(store: Path) -> None:
    result = _cli(store, LOW)
    assert result.exit_code == 2
    assert "refused" in result.output and "below" in result.output
    assert not drafts_dir(store, REPO).exists()


def test_cli_min_confidence_and_doc_kind(store: Path) -> None:
    result = _cli(store, LOW, "--min-confidence", "0.05", "--kind", "doc")
    assert result.exit_code == 0, result.output
    assert (drafts_dir(store, REPO) / f"{draft_name(LOW)}.md").is_file()


def test_cli_json(store: Path) -> None:
    result = _cli(store, HIGH, "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["learning_id"] == HIGH and data["kind"] == "skill"
    assert data["confidence"] == 0.75 and Path(data["draft"]).is_file()


def test_cli_unknown_learning_exits_2(store: Path) -> None:
    result = _cli(store, "nope")
    assert result.exit_code == 2
    assert "no learning" in result.output


def test_cli_bad_kind_exits_2(store: Path) -> None:
    result = _cli(store, HIGH, "--kind", "agent")
    assert result.exit_code == 2


# --- error paths / description budget ---------------------------------------


def test_load_learning_unreadable_report_is_a_postmortem_error(store: Path) -> None:
    (store / REPO / f"{RUN}.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(PostmortemError, match="unreadable post-mortem report"):
        load_learning(store, REPO, RUN, HIGH)


def test_long_description_is_truncated_within_the_budget(store: Path) -> None:
    report = _report()
    for learning in report["learnings"]:
        learning["description"] = "word " * 200
    (store / REPO / f"{RUN}.json").write_text(json.dumps(report), encoding="utf-8")
    path = promote_learning(store, REPO, RUN, HIGH)
    line = next(
        ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith("description:")
    )
    value = json.loads(line.split(":", 1)[1].strip())
    assert len(value) <= 198
    assert value.endswith("…")
