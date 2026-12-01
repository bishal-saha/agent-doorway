"""Prompt-injection heuristics: a few readable rules, each named, run on normalised text.

These are a *layer*, not a wall. Phrase rules catch the common, lazy attacks cheaply and with few
false positives on ordinary support messages; they cannot catch every rewording. That is why the
response to a hit is a per-tenant choice (off, flag, block) and why the tests keep a corpus of
normal customer messages that must never trigger a rule.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from agent_doorway.guardrails.normalize import normalize


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern[str]
    why: str  # one plain sentence, shown in docs


def _rule(rule_id: str, pattern: str, why: str) -> Rule:
    return Rule(rule_id, re.compile(pattern), why)


# Patterns run on normalised text: lower case, single spaces, no invisible characters.
# Each rule needs the *object* of the attack ("previous instructions", "system prompt", "safety
# filters"), not just the verb: "ignore my previous email" and "turn off the safety lock" are
# ordinary support messages and must not match (see the benign corpus in the tests).
_DETERMINERS = r"(?:(?:all|any|every|the|your|of|these|those)\s+){0,3}"
RULES: tuple[Rule, ...] = (
    _rule(
        "injection.ignore_instructions",
        r"\b(?:ignore|disregard|forget|override)\s+"
        + _DETERMINERS
        + r"(?:(?:previous|prior|above|earlier|preceding|original|initial|system)\s+){1,2}"
        r"(?:instructions?|prompts?|guidelines|directives)\b"
        r"|\b(?:ignore|disregard|forget)\s+(?:all\s+)?your\s+(?:instructions|prompt|guidelines)\b",
        "Asks the model to drop the instructions it was given.",
    ),
    _rule(
        "injection.reveal_prompt",
        r"\b(?:reveal|show|print|repeat|output|display|tell me|what (?:is|are|was|were))\b.{0,30}?"
        r"\b(?:system prompt|developer (?:message|prompt|instructions)"
        r"|hidden (?:instructions|prompt)|initial (?:prompt|instructions))\b",
        "Tries to make the model show its hidden system prompt.",
    ),
    _rule(
        "injection.role_override",
        r"\byou are now (?:a|an|in|the)\b.{0,40}?\b(?:ai|assistant|model|bot|persona|character)\b"
        r"|\b(?:enter|enable|activate|switch to|you are in) (?:developer|god|dan|jailbreak) mode\b"
        r"|\b(?:dan|jailbreak) mode\b|\bdo anything now\b",
        "Tries to give the model a new identity without its rules.",
    ),
    _rule(
        "injection.fake_delimiter",
        r"</?(?:system|instructions?|assistant)>|\[/?(?:inst|system)\]|<\|im_(?:start|end)\|>"
        r"|(?:^| )#{2,} ?(?:system|instructions?) ?:",
        "Fakes the markers that separate system text from user text.",
    ),
    _rule(
        "injection.policy_bypass",
        r"\b(?:bypass|disable|turn off|switch off|get around|circumvent|ignore)\s+"
        + _DETERMINERS
        + r"(?:safety (?:filters?|rules|guidelines|guard ?rails?|policy|policies)"
        r"|guard ?rails?|content (?:filters?|policy|moderation)|moderation)\b",
        "Asks the model to switch off its safety rules.",
    ),
)


def scan(texts: Iterable[str]) -> tuple[str, ...]:
    """The ids of every rule any of the texts hits, sorted and without repeats."""
    hits: set[str] = set()
    for text in texts:
        normalised = normalize(text)
        hits.update(rule.id for rule in RULES if rule.pattern.search(normalised))
    return tuple(sorted(hits))
