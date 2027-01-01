# ABOUTME: Human-gated promotion of a post-mortem learning to a reviewable skill/doc draft.
# ABOUTME: Story 16.1-002 — gates on the 16.1-001 confidence score; drafts are never installed.

"""Promote one candidate learning into a *draft* skill or best-practices note.

The input is a report ``sdlc postmortem`` stored at
``<store>/<repo>/<run>.json`` (Story 16.1-001). Promotion is a deliberate
operator action and nothing calls it automatically. It has two guards:

* **Confidence gate.** A learning whose ``confidence`` is below the threshold
  (:data:`PROMOTION_THRESHOLD` unless the operator passes another) is refused
  with the score and the threshold in the reason, so low-signal candidates stay
  out of the skill set.
* **Never installed.** The draft goes to ``<store>/<repo>/drafts/``, in the
  learnings store outside every working tree, so no agent loads it. It takes
  the normal authoring path: ``/create-skill <draft>`` (or a hand edit on a
  branch), then a merge request, review and CI.

A skill draft has the ``create-skill`` shape: a ``SKILL.md`` with the
generator's frontmatter, and ``disable-model-invocation: true`` so a draft
copied in unedited can never auto-trigger. The rule itself is left as a
``TODO`` because the evidence shows what recurred, not what to do about it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sdlc.postmortem import PostmortemError

__all__ = [
    "DRAFT_KINDS",
    "PROMOTION_THRESHOLD",
    "PromotionRefusedError",
    "draft_name",
    "drafts_dir",
    "load_learning",
    "promote_learning",
]

# The spike's "worth a look" bar: 15 of 62 real candidates reached it.
PROMOTION_THRESHOLD = 0.5
DRAFT_KINDS = ("skill", "doc")
# Evidence rows copied into a draft; the stored report keeps all of them.
_EVIDENCE_SHOWN = 10
_MAX_NAME = 64
_MAX_DESCRIPTION = 200
_NON_SLUG = re.compile(r"[^a-z0-9]+")


class PromotionRefusedError(PostmortemError):
    """The learning is below the confidence threshold and cannot be promoted."""


def drafts_dir(store_dir: Path, repo: str) -> Path:
    """Where drafts for ``repo`` are written: beside its reports, never in a repo."""
    return Path(store_dir) / repo / "drafts"


def _slug(text: str) -> str:
    return _NON_SLUG.sub("-", text.lower()).strip("-")[:_MAX_NAME].rstrip("-")


def draft_name(learning_id: str) -> str:
    """A kebab-case skill/doc name derived from a learning id."""
    return _slug(f"learning-{learning_id}")


def load_learning(
    store_dir: Path, repo: str, run_id: str, learning_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the stored report for ``run_id`` and the learning ``learning_id`` in it."""
    path = Path(store_dir) / repo / f"{run_id}.json"
    if not path.is_file():
        raise PostmortemError(
            f"no stored post-mortem for run '{run_id}' at {path} — "
            f"run `sdlc postmortem {run_id}` first"
        )
    try:
        report: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PostmortemError(f"unreadable post-mortem report {path}: {exc}") from exc
    learnings: list[dict[str, Any]] = report.get("learnings") or []
    for learning in learnings:
        if learning.get("id") == learning_id:
            return report, learning
    known = ", ".join(str(ln.get("id")) for ln in learnings) or "none"
    raise PostmortemError(
        f"no learning '{learning_id}' in run '{run_id}' (known: {known})"
    )


def _check_gate(learning: dict[str, Any], threshold: float) -> None:
    confidence = float(learning.get("confidence") or 0.0)
    if confidence < threshold:
        raise PromotionRefusedError(
            f"learning '{learning['id']}' has confidence {confidence:.2f}, below the "
            f"promotion threshold {threshold:.2f} (frequency "
            f"{float(learning.get('frequency') or 0):.2f} × consistency "
            f"{float(learning.get('consistency') or 0):.2f}); promotion keeps "
            f"low-signal candidates out of the skill set"
        )


def _evidence_lines(learning: dict[str, Any]) -> list[str]:
    evidence: list[dict[str, Any]] = learning.get("evidence") or []
    lines = [
        "- " + ", ".join(f"{k}={v}" for k, v in row.items() if v is not None)
        for row in evidence[:_EVIDENCE_SHOWN]
    ]
    if len(evidence) > _EVIDENCE_SHOWN:
        lines.append(
            f"- … and {len(evidence) - _EVIDENCE_SHOWN} more in the stored report"
        )
    return lines or ["- (none recorded)"]


def _provenance_lines(report: dict[str, Any], learning: dict[str, Any]) -> list[str]:
    return [
        f"- Learning: `{learning['id']}` ({learning.get('kind', '?')})",
        (f"- Run: `{report.get('run_id')}` ({report.get('scope') or '-'}, "
        f"{report.get('run_status') or '-'}) in repo `{report.get('repo')}`"),
        (f"- Confidence: {float(learning.get('confidence') or 0):.2f} = frequency "
        f"{float(learning.get('frequency') or 0):.2f} × consistency "
        f"{float(learning.get('consistency') or 0):.2f}; "
        f"{learning.get('occurrences')} occurrence(s) in "
        f"{len(learning.get('stories') or [])} story(ies)"),
        f"- Post-mortem generated: {report.get('generated_at') or '-'}",
    ]


def _description(learning: dict[str, Any]) -> str:
    """The frontmatter description, as a double-quoted YAML scalar within the budget."""
    text = " ".join(f"Draft lesson from sdlc post-mortems: {learning.get('description', '')}".split())
    budget = _MAX_DESCRIPTION - 2  # the surrounding quotes count against the budget
    if len(text) > budget:
        text = text[: budget - 1].rstrip() + "…"
    # A JSON string is a valid YAML double-quoted scalar, so ':' and quotes are safe.
    return json.dumps(text, ensure_ascii=False)


def _render_skill(name: str, report: dict[str, Any], learning: dict[str, Any]) -> str:
    return "\n".join(
        [
            "---",
            f"name: {name}",
            f"description: {_description(learning)}",
            "user-invocable: true",
            "disable-model-invocation: true",
            "---",
            "",
            ("<!-- DRAFT generated by `sdlc promote-learning` (Story 16.1-002). It is not "
            "installed: review it, then hand it to `/create-skill <this file>` or copy it "
            "into skills/ on a branch and open a merge request. -->"),
            "",
            "You apply a lesson learned from recurring failures in past sdlc runs.",
            "",
            "## Lesson",
            "",
            str(learning.get("description", "")),
            "",
            "## What to do",
            "",
            ("TODO: write the rule this evidence supports: when it applies and the "
            "concrete step that prevents the failure."),
            "",
            "## Evidence",
            "",
            *_evidence_lines(learning),
            "",
            "## Provenance",
            "",
            *_provenance_lines(report, learning),
            "",
        ]
    )


def _render_doc(name: str, report: dict[str, Any], learning: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"# {name}",
            "",
            ("<!-- DRAFT generated by `sdlc promote-learning` (Story 16.1-002). Not linked "
            "from any index: review it, move it into docs/ on a branch and open a merge "
            "request (or pull request) so review and CI gate it. -->"),
            "",
            "**Status**: draft best-practices note.",
            "",
            "## Lesson",
            "",
            str(learning.get("description", "")),
            "",
            "## Guidance",
            "",
            "TODO: state the practice this evidence supports and how to check it.",
            "",
            "## Evidence",
            "",
            *_evidence_lines(learning),
            "",
            "## Provenance",
            "",
            *_provenance_lines(report, learning),
            "",
        ]
    )


def promote_learning(
    store_dir: Path,
    repo: str,
    run_id: str,
    learning_id: str,
    *,
    kind: str = "skill",
    threshold: float = PROMOTION_THRESHOLD,
    name: str | None = None,
    force: bool = False,
) -> Path:
    """Write a draft for one learning and return its path.

    Raises :class:`PromotionRefusedError` below the threshold (nothing written),
    :class:`PostmortemError` for a missing report, unknown learning or an existing
    draft (unless ``force``), and :class:`ValueError` for a bad kind, threshold
    or name.
    """
    if kind not in DRAFT_KINDS:
        raise ValueError(f"unknown draft kind '{kind}' (expected one of {', '.join(DRAFT_KINDS)})")
    if not 0.0 <= threshold <= 1.0:
        raise ValueError(f"threshold {threshold} must be between 0 and 1")
    slug = _slug(name) if name is not None else None
    if slug == "":
        raise ValueError(f"draft name '{name}' has no usable characters")

    report, learning = load_learning(store_dir, repo, run_id, learning_id)
    _check_gate(learning, threshold)

    final_name = slug or draft_name(learning_id)
    root = drafts_dir(store_dir, repo)
    if kind == "skill":
        path = root / final_name / "SKILL.md"
        content = _render_skill(final_name, report, learning)
    else:
        path = root / f"{final_name}.md"
        content = _render_doc(final_name, report, learning)

    if path.exists() and not force:
        raise PostmortemError(f"draft already exists at {path} — pass --force to overwrite it")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    return path
