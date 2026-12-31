from dataclasses import dataclass

from ..delimiters import split_by_delimiters
from ..token_utils import num_tokens_from_string, split_characters, split_chunk_text

DEFAULT_TEXT_SEPARATORS = ["\n\n", "\n", "。", "；", " ", ""]


@dataclass(frozen=True)
class TextSplitUnit:
    text: str
    prefix: str = ""


class TextMerger:
    def __init__(self, separators: list[str] | None = None, *, characters: bool = False):
        self.characters = characters
        self.measure = len if characters else num_tokens_from_string
        self.split = split_characters if characters else split_chunk_text
        self.separators = separators or DEFAULT_TEXT_SEPARATORS

    def merge(
        self,
        value: str | list,
        chunk_num: int,
        delimiter: str | None = None,
        overlap: int | None = 0,
    ) -> list[str]:
        limit = max(int(chunk_num), 1)
        overlap_tokens = self._normalize_overlap(overlap, limit)
        chunks: list[str] = []
        for text in self._extract_strings(value):
            for segment in self._split_by_custom_delimiter(text, delimiter):
                if not segment or not segment.strip():
                    continue
                if self._within_limit(segment, limit):
                    chunks.append(segment)
                    continue
                if self.characters and overlap_tokens:
                    chunks.extend(split_characters(segment, limit, overlap_tokens))
                    continue
                split_units = self._split_recursive(segment, limit, 0)
                chunks.extend(self._merge_split_units(split_units, limit, overlap_tokens))
        return chunks

    def split_recursive(self, text: str, token_num: int) -> list[str]:
        limit = max(int(token_num), 1)
        units = self.split_recursive_units(text, limit)
        chunks = self._merge_split_units(units, limit, 0)
        return chunks

    def split_recursive_units(
        self,
        text: str,
        token_num: int,
        *,
        split_top_level: bool = False,
    ) -> list[TextSplitUnit]:
        """Return recursive split units without packing or overlap."""
        limit = max(int(token_num), 1)
        if not split_top_level or not self.separators:
            return self._split_recursive(text, limit, 0)

        separator = self.separators[0]
        if not separator:
            return self._split_recursive(text, limit, 0)

        parts = self._split_with_separator(text, separator)
        if len(parts) <= 1:
            return self._split_recursive(text, limit, 0)

        units: list[TextSplitUnit] = []
        for index, part in enumerate(parts):
            prefix = "" if index == 0 else part.prefix
            units.extend(
                self._split_recursive(
                    part.text,
                    limit,
                    1,
                    prefix,
                )
            )
        return units

    def hard_split(self, text: str, token_num: int) -> list[str]:
        return self.split(text, max(int(token_num), 1))

    def _extract_strings(self, value: str | list) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [item for item in value if isinstance(item, str)]
        return []

    def _split_by_custom_delimiter(self, text: str, delimiter: str | None) -> list[str]:
        return split_by_delimiters(text, delimiter)

    def _split_recursive(
        self,
        text: str,
        limit: int,
        separator_index: int,
        prefix: str = "",
    ) -> list[TextSplitUnit]:
        if not text or not text.strip():
            return []
        if self._within_limit(text, limit):
            return [TextSplitUnit(text=text, prefix=prefix)]

        separator = (
            self.separators[separator_index] if separator_index < len(self.separators) else ""
        )
        if separator == "":
            return [
                TextSplitUnit(text=chunk, prefix=prefix if index == 0 else "")
                for index, chunk in enumerate(self.split(text, limit))
            ]

        parts = self._split_with_separator(text, separator)
        if len(parts) <= 1:
            return self._split_recursive(
                text,
                limit,
                separator_index + 1,
                prefix,
            )

        result: list[TextSplitUnit] = []
        for index, part in enumerate(parts):
            if not part or not part.text.strip():
                continue
            unit_prefix = prefix if index == 0 else part.prefix
            result.extend(
                self._split_recursive(
                    part.text,
                    limit,
                    separator_index + 1,
                    unit_prefix,
                )
            )
        return result

    def _split_with_separator(
        self,
        text: str,
        separator: str,
    ) -> list[TextSplitUnit]:
        raw_parts = text.split(separator)
        if separator in {"。", "；"}:
            return [
                TextSplitUnit(text=part + (separator if index < len(raw_parts) - 1 else ""))
                for index, part in enumerate(raw_parts)
                if part
            ]
        return [
            TextSplitUnit(text=part, prefix="" if index == 0 else separator)
            for index, part in enumerate(raw_parts)
            if part
        ]

    def _merge_split_units(
        self,
        split_units: list[TextSplitUnit],
        limit: int,
        overlap: int,
    ) -> list[str]:
        docs: list[str] = []
        current_doc: list[TextSplitUnit] = []
        total = 0

        for split_unit in split_units:
            if current_doc and not self._within_limit(
                self._join_units([*current_doc, split_unit]), limit
            ):
                docs.append(self._join_units(current_doc))

                while current_doc and (
                    total > overlap
                    or not self._within_limit(self._join_units([*current_doc, split_unit]), limit)
                ):
                    total -= self.measure(current_doc[0].text)
                    current_doc = current_doc[1:]

            current_doc.append(split_unit)
            total += self.measure(split_unit.text)

        if current_doc:
            docs.append(self._join_units(current_doc))
        return docs

    @staticmethod
    def _join_units(split_units: list[TextSplitUnit]) -> str:
        if not split_units:
            return ""
        return "".join(
            split_unit.text if index == 0 else f"{split_unit.prefix}{split_unit.text}"
            for index, split_unit in enumerate(split_units)
        )

    @staticmethod
    def _normalize_overlap(overlap: int | None, limit: int) -> int:
        try:
            value = int(overlap or 0)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            return 0
        return min(value, max(limit - 1, 0))

    def _within_limit(self, text: str, limit: int) -> bool:
        return self.measure(text) <= limit
