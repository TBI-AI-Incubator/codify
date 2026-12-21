"""Phase 1, translation notes: the binding terminology and style sheet. The act is
read whole before any section is translated, so terminology is fixed up front,
which is EU and UN practice. The schema rejects blank entries so a malformed
response cannot coerce to an empty term list; every call returns a `NotesOutcome`.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel

from codify.core.llm import LLMClient
from codify.translation_profiles import TranslationProfile
from codify.translation_profiles import normalise_term as _norm

# Callback for streamed partial notes, receives lists of terms found so far.
NotesPartial = Callable[[dict[str, Any]], None]

logger = structlog.get_logger()

_PROMPTS = Path(__file__).parent / "prompts"
NOTES_SYSTEM = (_PROMPTS / "translation_notes_system.txt").read_text()


NotesStatus = Literal["complete", "partial", "failed"]


class _DefinedTerm(BaseModel):
    source: str = ""
    target: str = ""
    note: str = ""


class _TermOfArt(BaseModel):
    source: str = ""
    target: str = ""
    rationale: str = ""
    false_friend_warning: str = ""


class _NamedEntity(BaseModel):
    source: str = ""
    target: str = ""
    note: str = ""


class _Ambiguity(BaseModel):
    location: str = ""
    issue: str = ""
    options: str = ""


class TranslationNotesSchema(BaseModel):
    """Loose schema on the LLM boundary: individual entries with blank
    ``source``/``target`` are accepted here and filtered downstream in
    ``_filter_blank_entries`` so one bad entry cannot evict a whole
    slab's worth of good ones."""

    target_language: str = ""
    defined_terms: list[_DefinedTerm]
    terms_of_art: list[_TermOfArt]
    named_entities: list[_NamedEntity]
    deontic_conventions: str = ""
    structural_conventions: str = ""
    ambiguities: list[_Ambiguity]


@dataclass
class NotesOutcome:
    """One notes-call result. `status` distinguishes a clean pass, a response the schema
    rejected, and a call that never returned. `notes` carries the merged dict callers
    consume, on `failed` the empty-defaults skeleton so body-fill keeps running.
    `error` is a short exception snippet for the flag.
    """

    notes: dict[str, Any]
    status: NotesStatus
    error: str | None = None


# Above this, the notes call is slabbed and the term lists merged, one
# whole-act call would overrun the model on million-char codes.
NOTES_MAX_CHARS = 350_000

_LIST_KEYS = ("defined_terms", "terms_of_art", "named_entities", "ambiguities")
_TERM_KEYS = ("defined_terms", "terms_of_art", "named_entities")


async def build_translation_notes(
    bluebell: str,
    *,
    target_language: str,
    llm: LLMClient,
    on_partial: NotesPartial | None = None,
    context: str = "",
) -> NotesOutcome:
    """Produce the notes for an act, slabbing large documents and merging the per-slab
    term lists; `on_partial` receives them as they stream. Returns the merged
    `NotesOutcome`: `complete` iff every slab completed, `failed` iff every slab
    failed, `partial` otherwise.
    """
    if len(bluebell) <= NOTES_MAX_CHARS:
        return await _notes_call(
            bluebell,
            target_language=target_language,
            llm=llm,
            on_partial=on_partial,
            context=context,
        )

    slabs = [bluebell[i : i + NOTES_MAX_CHARS] for i in range(0, len(bluebell), NOTES_MAX_CHARS)]
    logger.info("translation_notes_slabbed", slabs=len(slabs), chars=len(bluebell))
    outcomes = [
        await _notes_call(
            s, target_language=target_language, llm=llm, on_partial=on_partial, context=context
        )
        for s in slabs
    ]
    merged_notes = _merge_notes([o.notes for o in outcomes], target_language=target_language)
    status = _fold_status([o.status for o in outcomes])
    first_err = next((o.error for o in outcomes if o.error), None)
    return NotesOutcome(notes=merged_notes, status=status, error=first_err)


def _partial_terms(partial: object) -> dict[str, Any]:
    """Pull whatever term lists are complete so far out of a streamed partial."""
    data = partial.model_dump() if hasattr(partial, "model_dump") else partial
    if not isinstance(data, dict):
        return {}
    return {k: [t for t in (data.get(k) or []) if t] for k in _TERM_KEYS}


async def _notes_call(
    bluebell: str,
    *,
    target_language: str,
    llm: LLMClient,
    on_partial: NotesPartial | None = None,
    context: str = "",
) -> NotesOutcome:
    """Build notes for one act or slab. `complete` filters blank entries individually, so
    one malformed entry never evicts a populated slab and `entries_dropped` counts them;
    `partial` when entries dropped or the dict is empty against source content; `failed`
    when no validated shape returned. `ValueError` is what `chat_schema` re-raises on
    `ValidationError`, so catching it is deliberate.
    """
    prompt = (
        context
        + f"Target language: {target_language}\n\nThe act, in Bluebell format:\n\n{bluebell}"
    )
    forward = (lambda p: on_partial(_partial_terms(p))) if on_partial else None
    try:
        parsed = await llm.chat_schema_stream(
            prompt, TranslationNotesSchema, on_partial=forward, system=NOTES_SYSTEM
        )
    except (TimeoutError, ValueError) as exc:
        # ValueError: LLM client re-raises schema/parse failures as this.
        # TimeoutError: async gateway timeouts.
        logger.warning("translation_notes_failed", error=str(exc)[:200])
        return NotesOutcome(
            notes=_empty_notes(target_language), status="failed", error=str(exc)[:200]
        )

    raw = parsed.model_dump()
    filtered, dropped = _filter_blank_entries(raw)
    if not filtered.get("target_language"):
        filtered["target_language"] = target_language
    filtered["entries_dropped"] = dropped
    status: NotesStatus = "partial" if dropped else "complete"
    return NotesOutcome(notes=filtered, status=status)


def _filter_blank_entries(notes: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Remove list entries with blank ``source``/``target`` (or
    ``location``/``issue`` on ambiguities) without evicting the whole
    slab. Returns ``(filtered_notes, dropped_count)``."""
    out = dict(notes)
    dropped = 0
    for key in _TERM_KEYS:
        entries = out.get(key) or []
        kept = [
            e
            for e in entries
            if (e.get("source") or "").strip() and (e.get("target") or "").strip()
        ]
        dropped += len(entries) - len(kept)
        out[key] = kept
    amb = out.get("ambiguities") or []
    kept_amb = [
        e for e in amb if (e.get("location") or "").strip() and (e.get("issue") or "").strip()
    ]
    dropped += len(amb) - len(kept_amb)
    out["ambiguities"] = kept_amb
    return out, dropped


def _empty_notes(target_language: str) -> dict[str, Any]:
    """Skeleton notes dict for degrade paths, same shape as a clean pass so
    downstream callers do not branch on outcome."""
    return {
        "target_language": target_language,
        "defined_terms": [],
        "terms_of_art": [],
        "named_entities": [],
        "deontic_conventions": "",
        "structural_conventions": "",
        "ambiguities": [],
        "entries_dropped": 0,
    }


def _fold_status(statuses: list[NotesStatus]) -> NotesStatus:
    """Fold per-slab statuses. All complete → complete; all failed →
    failed; anything mixed → partial."""
    if not statuses:
        return "failed"
    if all(s == "complete" for s in statuses):
        return "complete"
    if all(s == "failed" for s in statuses):
        return "failed"
    return "partial"


def _merge_notes(partials: list[dict[str, Any]], *, target_language: str) -> dict[str, Any]:
    """Merge per-slab notes: union the term lists (first occurrence wins on
    the source term), keep the first non-empty prose convention."""
    merged: dict[str, Any] = {"target_language": target_language}
    for key in _LIST_KEYS:
        seen: set[str] = set()
        items: list[Any] = []
        for part in partials:
            for entry in part.get(key, []):
                src = entry.get("source") or entry.get("location") or ""
                if src and src in seen:
                    continue
                seen.add(src)
                items.append(entry)
        merged[key] = items
    for key in ("deontic_conventions", "structural_conventions"):
        merged[key] = next((p[key] for p in partials if p.get(key)), "")
    return merged


@dataclass(frozen=True)
class PinnedTerm:
    """A caller-supplied rendering that overrides the model for one source term."""

    source: str
    target: str
    note: str = ""
    origin: str = ""


# Scripts written without spaces between words: matched as substrings.
_UNSPACED = ("THAI", "LAO", "KHMER", "MYANMAR", "CJK", "HIRAGANA", "KATAKANA", "TIBETAN")


def _wordy(ch: str) -> bool:
    return ch.isalnum() or unicodedata.category(ch).startswith("M")


def _unspaced(term: str) -> bool:
    """Whether the term's first base letter is in a script written without word spaces."""
    base = next((c for c in term if c.isalpha()), "")
    return bool(base) and unicodedata.name(base, "").startswith(_UNSPACED)


def _occurs(term: str, text: str) -> bool:
    """Whether `term` occurs in `text` (both normalised). Spaced scripts need a word
    boundary at each end; unspaced scripts match as plain substrings."""
    unspaced = _unspaced(term)
    start = text.find(term)
    while start != -1:
        end = start + len(term)
        before = text[start - 1] if start else " "
        after = text[end] if end < len(text) else " "
        ok_left = unspaced or not _wordy(before) or not _wordy(term[0])
        ok_right = unspaced or not _wordy(after) or not _wordy(term[-1])
        if ok_left and ok_right:
            return True
        start = text.find(term, start + 1)
    return False


def select_pinned_terms(source_text: str, terms: Sequence[PinnedTerm]) -> list[PinnedTerm]:
    """Keep the terms whose source occurs in the act, dropping blank entries."""
    text = _norm(source_text)
    out: list[PinnedTerm] = []
    for t in terms:
        key = _norm(t.source)
        if key and t.target.strip() and _occurs(key, text):
            out.append(t)
    return out


def apply_pinned_terms(notes: dict[str, Any], pinned: Sequence[PinnedTerm]) -> dict[str, Any]:
    """Tag every model entry `origin: model`, drop model entries whose source a pinned term
    also names, and put the pinned terms first in `defined_terms` tagged with their label."""
    keys = {_norm(t.source) for t in pinned}
    out = dict(notes)
    for key in _TERM_KEYS:
        out[key] = [
            {**e, "origin": "model"}
            for e in notes.get(key) or []
            if _norm(e.get("source") or "") not in keys
        ]
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for t in pinned:
        k = _norm(t.source)
        if k in seen:
            continue
        seen.add(k)
        entries.append(
            {
                "source": t.source,
                "target": t.target,
                "note": t.note,
                "origin": "pinned",
                "origin_label": t.origin,
            }
        )
    out["defined_terms"] = entries + out["defined_terms"]
    return out


def notes_to_prompt(notes: dict[str, Any]) -> str:
    """Render the notes as the context block prepended to each section call."""
    lines = [f"TRANSLATION NOTES (binding). Target language: {notes['target_language']}", ""]
    if notes.get("defined_terms"):
        lines.append("Defined terms (use the target verbatim, everywhere, exclusively):")
        for t in notes["defined_terms"]:
            lines.append(
                f"  - {t.get('source', '')} → {t.get('target', '')}  [{t.get('note', '')}]"
            )
    if notes.get("terms_of_art"):
        lines.append("Terms of art:")
        for t in notes["terms_of_art"]:
            warn = t.get("false_friend_warning") or ""
            warn = f"  AVOID: {warn}" if warn else ""
            lines.append(f"  - {t.get('source', '')} → {t.get('target', '')}{warn}")
    if notes.get("named_entities"):
        lines.append("Named entities:")
        for e in notes["named_entities"]:
            lines.append(
                f"  - {e.get('source', '')} → {e.get('target', '')}  [{e.get('note', '')}]"
            )
    if notes.get("deontic_conventions"):
        lines.append(f"Deontic conventions: {notes['deontic_conventions']}")
    if notes.get("structural_conventions"):
        lines.append(f"Structural conventions: {notes['structural_conventions']}")
    return "\n".join(lines)


__all__ = [
    "NOTES_MAX_CHARS",
    "NotesOutcome",
    "NotesStatus",
    "PinnedTerm",
    "TranslationNotesSchema",
    "apply_pinned_terms",
    "build_translation_notes",
    "notes_to_prompt",
    "select_pinned_terms",
]


def matching_terms(
    text: str, profile: TranslationProfile | None, imported: Sequence[PinnedTerm] | None
) -> list[PinnedTerm]:
    """Explicit imports win over defaults, even for alternate spellings."""
    terms = list(imported or ())
    if profile:
        terms.extend(
            PinnedTerm(t.source, t.target, t.note, "jurisdiction") for t in profile.glossary
        )
    chosen: dict[str, PinnedTerm] = {}
    for term in select_pinned_terms(text, terms):
        chosen.setdefault(_norm(term.source), term)
    return list(chosen.values())


def guidance_prompt(profile: TranslationProfile | None) -> str:
    if profile and profile.guidance:
        return f"Jurisdiction guidance for this translation:\n{profile.guidance}\n\n"
    return ""


def translation_context(profile: TranslationProfile | None, terms: Sequence[PinnedTerm]) -> str:
    """Context for calls that do not receive the full act's translation notes."""
    prompt = guidance_prompt(profile)
    if terms:
        prompt += "Use these translations for the corresponding source terms:\n"
        prompt += "".join(f"- {t.source} → {t.target} [{t.note}]\n" for t in terms) + "\n"
    return prompt
