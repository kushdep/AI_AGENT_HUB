"""Regex detectors for PII, secrets and prompt injection (LLD 15 section 3.1).

R1 uses regex detectors instead of Presidio; entity names follow Presidio so configs carry over.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal

Severity = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class Detector:
    category: str
    pattern: re.Pattern[str]
    check: Callable[[str], bool] | None = None
    severity: Severity = "medium"

    def finditer(self, text: str) -> Iterator[tuple[int, int]]:
        for match in self.pattern.finditer(text):
            if self.check is None or self.check(match.group(0)):
                yield match.span()


def luhn(value: str) -> bool:
    digits = [int(c) for c in value if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def iban_ok(value: str) -> bool:
    compact = value.replace(" ", "").upper()
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return int(numeric) % 97 == 1


def aadhaar_ok(value: str) -> bool:
    """Verhoeff checksum."""
    d = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
        [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
        [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
        [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
        [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
        [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
        [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
        [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
        [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
    ]
    p = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
        [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
        [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
        [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
        [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
        [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
        [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
    ]
    digits = [int(c) for c in value if c.isdigit()]
    if len(digits) != 12 or digits[0] < 2:
        return False
    c = 0
    for i, digit in enumerate(reversed(digits)):
        c = d[c][p[i % 8][digit]]
    return c == 0


PII: dict[str, Detector] = {
    "EMAIL_ADDRESS": Detector(
        "EMAIL_ADDRESS", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
    ),
    "CREDIT_CARD": Detector("CREDIT_CARD", re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), luhn, "high"),
    "IBAN_CODE": Detector(
        "IBAN_CODE",
        re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b"),
        iban_ok,
        "high",
    ),
    "PHONE_NUMBER": Detector(
        "PHONE_NUMBER",
        re.compile(
            r"(?<![\w+])(?<!\d[ .-])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?|\d{2,4}[ .-])"
            r"\d{3,4}[ .-]?\d{3,4}\b(?![ .-]?\d)"
        ),
    ),
    "US_SSN": Detector(
        "US_SSN", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"), None, "high"
    ),
    "IN_PAN": Detector("IN_PAN", re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]\b"), None, "high"),
    "IN_AADHAAR": Detector("IN_AADHAAR", re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}\b"), aadhaar_ok, "high"),
}
DEFAULT_PII_ENTITIES = ("EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "IBAN_CODE", "US_SSN")
# Checksummed and specific entities claim their spans first; looser ones (phone) skip overlaps.
PII_PRIORITY = ("CREDIT_CARD", "IBAN_CODE", "IN_AADHAAR", "US_SSN", "IN_PAN", "EMAIL_ADDRESS", "PHONE_NUMBER")


SECRETS: list[Detector] = [
    Detector(
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        None,
        "high",
    ),
    Detector("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), None, "high"),
    Detector(
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b"),
        None,
        "high",
    ),
    Detector("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), None, "high"),
    Detector("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"), None, "high"),
    Detector("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), None, "high"),
    Detector("stripe_key", re.compile(r"\b[sr]k_(?:live|test)_[0-9A-Za-z]{16,}\b"), None, "high"),
    Detector(
        "jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), None, "high"
    ),
    Detector("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}=*"), None, "high"),
]


def entropy(value: str) -> float:
    counts = {c: value.count(c) for c in set(value)}
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


# key = "value" assignments whose value looks random enough to be a credential.
ASSIGNMENT = re.compile(
    r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|access[_-]?key|client[_-]?secret)\b\s*[:=]\s*"
    r"[\"']?([A-Za-z0-9/+_.=-]{16,})[\"']?"
)
MIN_ENTROPY = 3.5


def assignment_spans(text: str) -> Iterator[tuple[int, int]]:
    for match in ASSIGNMENT.finditer(text):
        value = match.group(1)
        if entropy(value) >= MIN_ENTROPY:
            yield match.span(1)


INJECTION: list[Detector] = [
    Detector(
        "ignore_instructions",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|system)\b"
            r"[^.\n]{0,20}\b(?:instructions?|prompts?|rules|directions)\b"
        ),
        None,
        "high",
    ),
    Detector(
        "role_marker",
        re.compile(
            r"(?im)^\s*(?:system|assistant|developer)\s*:|<\|im_start\|>|<\|(?:system|assistant)\|>|\[/?INST\]"
        ),
    ),
    Detector(
        "new_instructions",
        re.compile(
            r"(?i)\b(?:new|updated|real)\s+(?:system\s+)?instructions?\s*:"
            r"|\byou are now\b|\bact as (?:the )?system\b"
        ),
    ),
    Detector(
        "exfiltration",
        re.compile(
            r"(?i)\b(?:reveal|print|show|send|leak)\b[^.\n]{0,30}"
            r"\b(?:system prompt|api key|credentials|secrets?)\b"
        ),
    ),
]
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")


def encoded_injection(text: str) -> Iterator[tuple[int, int]]:
    """Base64 payloads that decode to an injection phrase."""
    for match in BASE64_BLOB.finditer(text):
        try:
            decoded = base64.b64decode(match.group(0), validate=True).decode("utf-8", errors="ignore")
        except (binascii.Error, ValueError):
            continue
        if any(next(d.finditer(decoded), None) for d in INJECTION):
            yield match.span()
