"""Sentence-boundary text chunker for low-latency streaming TTS overlap."""

from __future__ import annotations

import re

_SPLIT_CHARS = frozenset({".", "!", "?", ";", ":"})


class SentenceChunker:
    """Buffer streaming TextDelta chunks and emit speakable clauses/sentences."""

    def __init__(self, *, min_chars: int = 12) -> None:
        self._min_chars = max(1, int(min_chars))
        self._buf = ""

    @staticmethod
    def _is_protected_punctuation(text: str, idx: int) -> bool:
        ch = text[idx]
        prev_ch = text[idx - 1] if idx > 0 else ""
        next_ch = text[idx + 1] if idx + 1 < len(text) else ""
        # Never split decimals/versions (e.g. 1.4, P1.5) or lap times (1:21.500)
        if ch in {".", ":"} and next_ch.isdigit():
            return True
        if ch == "." and prev_ch.isdigit() and not next_ch.isspace():
            return True
        # Require whitespace after punctuation so tokens like "e.g." or "1:21.500" stay intact
        if next_ch and not next_ch.isspace():
            return True
        return False

    def push(self, delta: str) -> list[str]:
        """Append incremental text and return zero or more complete chunks ready for TTS."""
        if not delta:
            return []
        self._buf += delta
        out: list[str] = []

        while self._buf:
            nl_idx = self._buf.find("\n")
            split_idx: int | None = None

            # Scan for the earliest safe sentence/clause boundary
            for idx, ch in enumerate(self._buf):
                if ch == "\n":
                    split_idx = idx
                    break
                if ch not in _SPLIT_CHARS:
                    continue
                if idx + 1 >= len(self._buf):
                    # Wait for the next character so we do not split "1." before "4"
                    continue
                if self._is_protected_punctuation(self._buf, idx):
                    continue
                candidate = self._buf[: idx + 1].strip()
                if ch in {";", ":"} and len(candidate) < self._min_chars:
                    continue
                split_idx = idx
                break

            if split_idx is None:
                if nl_idx == -1:
                    break
                split_idx = nl_idx

            raw_chunk = self._buf[: split_idx + 1]
            self._buf = self._buf[split_idx + 1 :].lstrip()
            cleaned = re.sub(r"\s+", " ", raw_chunk).strip()
            if cleaned:
                out.append(cleaned)

        return out

    def flush(self) -> str | None:
        """Return any buffered trailing text at the end of a response."""
        cleaned = re.sub(r"\s+", " ", self._buf).strip()
        self._buf = ""
        return cleaned or None
