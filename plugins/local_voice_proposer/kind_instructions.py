from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from voice_note_intake.writer import slugify

PROJECT_PLACEHOLDER = "<vault-relative path of the project note you updated>"


@dataclass(frozen=True, slots=True)
class KindFolders:
    research_notes: Path
    learning_material: Path
    projects: Path


class KindInstructions(NamedTuple):
    write_boundary: str
    task: str
    report_path: str


def _one_folder(value: str, setting: str) -> Path:
    folder = Path(value)
    if (
        not value.strip()
        or folder.is_absolute()
        or len(folder.parts) != 1
        or any(part in {"", ".", ".."} for part in folder.parts)
    ):
        raise ValueError(f"{setting} must be one vault-relative folder name")
    return folder


def configured_folders() -> KindFolders:
    return KindFolders(
        research_notes=_one_folder(
            os.environ.get("VOICE_PROPOSAL_NOTES_DIR", "Research Notes"),
            "VOICE_PROPOSAL_NOTES_DIR",
        ),
        learning_material=_one_folder(
            os.environ.get("VOICE_PROPOSAL_LEARNING_DIR", "Learning Materials"),
            "VOICE_PROPOSAL_LEARNING_DIR",
        ),
        projects=_one_folder(
            os.environ.get("VOICE_PROPOSAL_PROJECTS_DIR", "projects"),
            "VOICE_PROPOSAL_PROJECTS_DIR",
        ),
    )


def kind_label(kind: object) -> str:
    labels = {
        "research_note": "Research note",
        "learning_material": "Learning material",
        "project_update": "Project update",
    }
    if not isinstance(kind, str) or kind not in labels:
        raise ValueError(f"unsupported proposal runner kind: {kind!r}")
    return labels[kind]


def result_note_path(
    kind: str, title: str, proposal_id: str, folders: KindFolders
) -> str | None:
    """New result note for research and learning; None when a project note is edited."""
    if kind == "research_note":
        folder = folders.research_notes
    elif kind == "learning_material":
        folder = folders.learning_material
    elif kind == "project_update":
        return None
    else:
        raise ValueError(f"unsupported proposal runner kind: {kind!r}")
    stem = slugify(f"{kind_label(kind)} - {title} - {proposal_id[:8]}")
    return (folder / f"{stem}.md").as_posix()


def instructions_for_kind(
    kind: str,
    *,
    proposal_id: str,
    capture_note_path: str,
    result_path: str | None,
    folders: KindFolders,
) -> KindInstructions:
    capture_link = PurePosixPath(capture_note_path).with_suffix("").as_posix()
    search = 'run `voice-vault-search search "<specific topic>" --json`'
    if kind in {"research_note", "learning_material"}:
        if result_path is None:
            raise ValueError(f"{kind} instructions need a result note path")
        if kind == "research_note":
            return KindInstructions(
                f"You may create or edit only the research result note {result_path} inside that agent vault.",
                f"""To find related notes, {search} and read the most relevant results before researching.

Write a useful, sourced research note at exactly `{result_path}`. Use frontmatter `proposal_id: {proposal_id}` so the intake's linted vault sync can publish it. Include a clear title, findings, source links and a link back to the capture `[[{capture_link}]]`.""",
                result_path,
            )
        return KindInstructions(
            f"You may create or edit only the learning-material result note {result_path} inside that agent vault.",
            f"""To find related notes, {search} and read the most relevant results before writing.

Write clear learning material at exactly `{result_path}`: an accessible explainer of the approved topic with concrete examples, followed by exercises or a short quiz with an answer key. Use frontmatter `proposal_id: {proposal_id}` so the intake's linted vault sync can publish it. Add source links where you relied on any, and a link back to the capture `[[{capture_link}]]`.""",
            result_path,
        )
    if kind == "project_update":
        if result_path is not None:
            raise ValueError("project-update runs choose an existing project note")
        projects = folders.projects.as_posix()
        return KindInstructions(
            f"You may edit exactly one existing project note under `{projects}/` inside that agent vault. Do not create, move, rename or delete any note, and do not change any other note.",
            f"""Find the right existing project note with vault search, for example `voice-vault-search search "<specific project and idea>" --kind {projects} --json`; the kind is the top-level folder `{projects}`. Read the likely notes and confirm the project before editing. Do not guess: if no existing project note clearly matches, report failure instead of editing anything.

Add this capture's idea, drawn from the owner's own words and the approved proposal, to that one project note as a concise addition that preserves its existing content, and link back to the capture `[[{capture_link}]]`. Do not write a separate result note. The capture links to the project note when you report its exact vault-relative path as the result; the proposal id is `{proposal_id}`.""",
            PROJECT_PLACEHOLDER,
        )
    raise ValueError(f"unsupported proposal runner kind: {kind!r}")
