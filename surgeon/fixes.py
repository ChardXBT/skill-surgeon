"""Turn findings + semantic results into concrete, reviewable Fix objects.

Every replace_text fix carries the exact `find`/`replace` strings so applying
it is mechanical and the operator reviews a precise diff - never a vague idea.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from pathlib import Path, PurePosixPath, PureWindowsPath

from .frontmatter import description_block
from .model import Finding, Fix, Skill
from .rules_structural import (DATE_SUFFIX_RE, DENYLIST_CONTEXT_RE,  # noqa: F401
                               NAME_RE, closest_existing, in_denylist_context)
from .semantic import OllamaClient, condense_description, draft_description

logger = logging.getLogger(__name__)

_ctr = [0]


def _id() -> str:
    _ctr[0] += 1
    return f"F-{_ctr[0]:03d}"


# Shared with the structural rules: a literal inside a "never include /
# banned / out of scope" section is a denylist entry, not a path to port.
_denylist_context = in_denylist_context


def _dedup(fixes: list[Fix]) -> list[Fix]:
    seen: set[tuple] = set()
    out: list[Fix] = []
    for fx in fixes:
        key = (fx.file, fx.find, fx.replace, fx.rule)
        if key in seen:
            continue
        seen.add(key)
        out.append(fx)
    return out


def _skill_lines(skill: Skill) -> list[str]:
    return skill.raw.split("\n")


_YAML_UNSAFE_START = tuple("-?:,[]{}#&*!|>'\"%@`")


def _yaml_scalar(text: str) -> str:
    """A one-line YAML value for model-written text. Plain when that parses
    back verbatim, else a double-quoted (JSON) string: an unquoted
    `Use when: ...` would turn the description into a parse error."""
    text = " ".join(str(text).split())
    if (not text or text.startswith(_YAML_UNSAFE_START) or ": " in text
            or " #" in text or text.endswith(":")
            or text.lower() in ("true", "false", "null", "yes", "no", "~")):
        return json.dumps(text, ensure_ascii=False)
    return text


def _ref_token(line: str, dead: str, close: str) -> tuple[str, str] | None:
    """The exact (find, replace) pair for a dead ref as written on `line`.

    The finding's ref is normalized (`\\` -> `/`, `#anchor` and `:LINE`
    stripped), so the raw text may differ: a markdown link `](ref)`, a
    backslash path, or a cited line `ref:12`. Returns None when the token
    can't be located - better no fix than a find string that never matches.
    """
    for ref in (dead, dead.replace("/", "\\")):
        if f"`{ref}`" in line:
            return f"`{ref}`", f"`{close}`"
        for opener in ("](", "`"):
            for closer in (")", "#", ":", " "):
                tok = f"{opener}{ref}{closer}"
                if tok in line:
                    return tok, f"{opener}{close}{closer}"
    return None


def _desc_span(skill: Skill) -> tuple[int, int] | None:
    if skill.fm_start == -1 or skill.fm_end == -1:
        return None
    return description_block(skill.fm_raw, skill.fm_start)


def _replace_line_fix(skill: Skill, rule: str, span: tuple[int, int],
                      new_text: str, rationale: str, auto: bool = True,
                      confidence: str = "safe") -> Fix:
    lines = _skill_lines(skill)
    start, end = span
    return Fix(id=_id(), skill=skill.slug, rule=rule, kind="replace_text",
               file=str(skill.path), find="\n".join(lines[start:end]),
               replace=new_text, rationale=rationale, auto=auto,
               confidence=confidence)


def _set_frontmatter_field_fix(skill: Skill, rule: str, key: str,
                               value: str, rationale: str) -> Fix | None:
    """Replace an existing `key: ...` block (with continuations) in frontmatter."""
    if skill.fm_start == -1:
        return None
    lines = _skill_lines(skill)
    for i in range(skill.fm_start + 1, skill.fm_end):
        line = lines[i]
        if line[:1] in " \t" or ":" not in line:
            continue
        if line.split(":", 1)[0].strip() == key:
            j = i + 1
            while j < skill.fm_end and lines[j][:1] in " \t" and lines[j].strip():
                j += 1
            return _replace_line_fix(skill, rule, (i, j), f"{key}: {value}", rationale)
    return None


def _insert_frontmatter_field_fix(skill: Skill, rule: str, key: str,
                                  value: str, rationale: str) -> Fix | None:
    """Insert `key: value` as a new frontmatter line (after `name:` if present)."""
    if skill.fm_start == -1:
        return None
    lines = _skill_lines(skill)
    anchor = skill.fm_start  # default: right after opening ---
    for i in range(skill.fm_start + 1, skill.fm_end):
        if lines[i].startswith("name:"):
            anchor = i
    return Fix(id=_id(), skill=skill.slug, rule=rule, kind="replace_text",
               file=str(skill.path), find=lines[anchor],
               replace=f"{lines[anchor]}\n{key}: {value}", rationale=rationale)


def fixes_for_findings(skills: list[Skill], findings: list[Finding],
                       client: OllamaClient | None) -> list[Fix]:
    _ctr[0] = 0
    # Variants share a skill name, so slug maps collapse them onto one file.
    # Findings carry the file path - key on that first, fall back to slug.
    by_path = {str(s.path): s for s in skills}
    by_slug = {s.slug: s for s in skills}
    fixes: list[Fix] = []
    s009_done: set[str | None] = set()
    redacted: set[str] = set()

    for f in findings:
        s = by_path.get(str(f.file)) or by_slug.get(f.skill)
        if s is None or not f.fixable:
            continue

        if f.rule == "S003":  # name != dir
            if NAME_RE.match(s.dir.name):  # else the "fix" creates an S002 violation
                fix = _set_frontmatter_field_fix(
                    s, "S003", "name", s.dir.name,
                    f"rename field to match directory `{s.dir.name}` (alternative: rename the dir)")
                if fix:
                    # Either side could be canonical (dir names are often
                    # arbitrary clone names) - the operator picks the
                    # direction, never auto.
                    fix.auto = False
                    fix.confidence = "review"
                    fixes.append(fix)

        elif f.rule == "S004":  # missing description
            drafted = draft_description(client, s) if client else None
            if drafted:
                fix = _insert_frontmatter_field_fix(
                    s, "S004", "description", _yaml_scalar(drafted),
                    "drafted by local model from skill body - review before applying")
                if fix:
                    fix.confidence = "review"
                    fixes.append(fix)

        elif f.rule == "S005":  # description too long
            if client:
                short = condense_description(client, s.description or "")
                span = _desc_span(s)
                if short and span:
                    fixes.append(_replace_line_fix(
                        s, "S005", span, f"description: {_yaml_scalar(short)}",
                        f"condensed {len(s.description or '')} -> {len(short)} chars by local model",
                        confidence="review"))

        elif f.rule == "S007":  # dead reference -> closest real file
            m = re.search(r"`([^`]+)`", f.message)
            if m:
                dead = m.group(1)
                close, quality = closest_existing(dead, s)
                if close:
                    try:
                        raw_at = s.raw.split("\n")[f.line - 1]
                    except IndexError:
                        continue
                    pair = _ref_token(raw_at, dead, close)
                    if not pair:
                        continue  # can't locate the exact token - no blind edit
                    fuzzy = quality != "exact"
                    safe = not fuzzy and not _denylist_context(s, f.line)
                    fixes.append(Fix(
                        id=_id(), skill=s.slug, rule="S007",
                        kind="replace_text",
                        file=str(s.path), find=pair[0], replace=pair[1],
                        replace_all=True,
                        rationale=(f"dead ref `{dead}` -> "
                                   f"{'same-named file' if not fuzzy else quality + ' guess'} "
                                   f"`{close}` (line: {raw_at.strip()[:80]})"),
                        auto=safe, confidence="safe" if safe else "review"))

        elif f.rule == "S008":  # absolute path -> relative or placeholder
            m = re.search(r"`([^`]+)`", f.message)
            if m:
                frag = m.group(1).rstrip("\\/")
                is_win_abs = bool(re.match(r"^[A-Za-z]:[\\/]", frag))
                is_posix_abs = frag.startswith("/")
                foreign_abs = (
                    (is_win_abs and os.name != "nt")
                    or (is_posix_abs and os.name == "nt")
                )
                p = PureWindowsPath(frag) if (is_win_abs and os.name != "nt") else (
                    PurePosixPath(frag) if (is_posix_abs and os.name == "nt") else Path(frag)
                )
                rel = None
                resolution_failed = False
                if not foreign_abs:
                    try:
                        resolved_target = p.resolve()
                        resolved_dir = s.dir.resolve()
                    except (OSError, RuntimeError, ValueError) as exc:
                        logger.warning("S008 path resolution failed (%s)", type(exc).__name__)
                        resolution_failed = True
                    else:
                        try:
                            rel = resolved_target.relative_to(resolved_dir)
                        except ValueError:
                            # Routine out-of-tree path: fall back to ~/ or placeholder.
                            rel = None
                if rel is not None:
                    newref = str(rel).replace("\\", "/")
                else:
                    parts = p.parts
                    anchor = next((i for i, x in enumerate(parts)
                                   if x.lower() in ("users", "home")), None)
                    newref = ("~/" + "/".join(parts[anchor + 2:])) \
                        if anchor is not None and len(parts) > anchor + 2 \
                        else f"<path-to-{p.name}>"
                deny = _denylist_context(s, f.line)
                review_only = deny or resolution_failed
                notes = []
                if resolution_failed:
                    notes.append("path resolution failed, verify")
                if deny:
                    notes.append("may be an intentional denylist literal, verify")
                rationale = f"portable replacement for machine-specific path `{frag}`"
                if notes:
                    rationale += " - " + "; ".join(notes)
                fixes.append(Fix(
                    id=_id(), skill=s.slug, rule="S008", kind="replace_text",
                    file=str(s.path), find=frag, replace=newref,
                    rationale=rationale,
                    auto=not review_only, confidence="review" if review_only else "safe"))

        elif f.rule == "S010":  # secret -> redact (literal never enters the report)
            from .rules_structural import SECRET_PATTERNS, PLACEHOLDER_HINTS
            literal = ""
            # Take the literal from the finding's own line, so a skill with
            # two secrets gets two redactions instead of the first one twice.
            lines = s.raw.split("\n")
            scope = lines[f.line - 1] if 0 < f.line <= len(lines) else s.raw
            for rx, _label in SECRET_PATTERNS:
                for m in rx.finditer(scope):
                    val = m.group(1) if m.lastindex else m.group(0)
                    if any(h in val.lower() for h in PLACEHOLDER_HINTS):
                        continue
                    if val not in redacted:   # pick the literal THIS finding is about
                        literal = val
                        break
                if literal:
                    break
            if literal:
                redacted.add(literal)
                fixes.append(Fix(
                    id=_id(), skill=s.slug, rule="S010", kind="replace_text",
                    file=str(s.path), find=literal, replace="<redacted>",
                    rationale="redact credential literal - rotate it if real"))

        elif f.rule == "S012":  # dated name
            if s.name:
                new_name = DATE_SUFFIX_RE.sub("", s.name)
                if new_name and NAME_RE.match(new_name):
                    note = (f"; NOTE: also rename the directory `{s.dir.name}` -> "
                            f"`{new_name}` to stay spec-consistent"
                            if s.dir.name != new_name else "")
                    fix = _set_frontmatter_field_fix(
                        s, "S012", "name", new_name,
                        f"strip date suffix -> `{new_name}`{note}. Renaming changes "
                        "the skill's invocation name - callers using the old "
                        "name break, so the operator decides")
                    if fix:
                        # a rename is an identity change, not a mechanical
                        # repair: never part of `apply --all`/`--safe-only`
                        fix.auto = False
                        fix.confidence = "review"
                        fixes.append(fix)

        elif f.rule == "S009":  # duplicates -> one manual merge proposal per name
            if s.name in s009_done:
                continue
            s009_done.add(s.name)
            # Locations come from the discovered skills, not by parsing the
            # finding message: Windows paths carry backslashes and drive
            # colons that a string split cannot separate reliably.
            group = [x for x in skills if x.name == s.name]
            locs = "; ".join(str(x.path) for x in group)
            fixes.append(Fix(
                id=_id(), skill=s.slug, rule="S009", kind="manual",
                file=str(s.path), auto=False, confidence="review",
                rationale=f"duplicate name `{s.slug}` in {len(group)} locations with "
                          f"differing content. Pick one canonical copy, merge any "
                          f"unique content into it, then retire or re-sync the "
                          f"others. Locations: {locs}"))
    return _dedup(fixes)


def fixes_for_semantic(skills: list[Skill], analysis: dict,
                       start_after: int = 0) -> tuple[list[Fix], list[Finding]]:
    """Collision + weak-description findings, and rewrite fixes.

    `start_after` is accepted for callers that want semantic ids to continue
    an existing structural-fix numbering; ids are global via `_ctr` so it is
    informational only."""
    by_slug = {s.slug: s for s in skills}
    # Variants share a name: a slug that maps to >1 file is ambiguous, so any
    # rewrite for it is review-only (an auto fix could hit the wrong variant).
    slug_counts = Counter(s.slug for s in skills)
    fixes: list[Fix] = []
    findings: list[Finding] = []

    for col in analysis.get("collisions", []):
        a, b = col.get("a"), col.get("b")
        if a not in by_slug or b not in by_slug:
            continue
        conf = col.get("confidence", "medium")
        findings.append(Finding("Q001", "warn" if conf != "high" else "error",
                                a, by_slug[a].path,
                                f"trigger collision with `{b}` ({conf}): {col.get('reason','')}"))
        findings.append(Finding("Q001", "warn" if conf != "high" else "error",
                                b, by_slug[b].path,
                                f"trigger collision with `{a}` ({conf}): {col.get('reason','')}"))
        for key, sugkey in (("a", "suggest_a"), ("b", "suggest_b")):
            sk = by_slug[col[key]]
            other = by_slug[col["b" if key == "a" else "a"]]
            sug = col.get(sugkey)
            span = _desc_span(sk)
            if sug and span:
                fix = _replace_line_fix(
                    sk, "Q001", span, f"description: {_yaml_scalar(sug)}",
                    f"sharpened to remove overlap with `{other.slug}`",
                    confidence="review")
                fix.auto = slug_counts.get(sk.slug, 0) == 1
                fixes.append(fix)

    for d in analysis.get("descriptions", []):
        sk = by_slug.get(d.get("name"))
        if not sk:
            continue
        issues = "; ".join(d.get("issues", [])) or "weak description"
        findings.append(Finding("Q002", "warn", sk.slug, sk.path,
                                f"description quality {d.get('quality','?')}/10: {issues}"))
        sug, span = d.get("suggested"), _desc_span(sk)
        if sug and span:
            fix = _replace_line_fix(
                sk, "Q002", span,
                f"description: {_yaml_scalar(sug)}",
                f"local-model rewrite (quality {d.get('quality','?')}/10): {issues}",
                confidence="review")
            fix.auto = slug_counts.get(sk.slug, 0) == 1
            fixes.append(fix)

    return fixes, findings
