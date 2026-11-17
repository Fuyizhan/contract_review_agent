# src/agents/chunking.py

import re


MAX_CHARS = 3000
OVERLAP = 200

# 匹配行首的常见合同条款编号：第X条、X.X、X.X.X、1.、一、等。
CLAUSE_BOUNDARY_PATTERN = re.compile(
    r"^[ \t]*(?:"
    r"第[ \t]*[0-9一二三四五六七八九十百千万零〇两]+[ \t]*条"
    r"|[0-9]+(?:\.[0-9]+){1,6}(?=[^0-9]|$)"
    r"|[0-9]+[、.．](?=[ \t]|[^\d])"
    r"|[一二三四五六七八九十百千万零〇两]+、"
    r"|[（(][0-9一二三四五六七八九十百千万零〇两]+[）)]"
    r")",
    re.MULTILINE,
)


def chunk_text(text: str, max_chars: int = MAX_CHARS, overlap: int = OVERLAP) -> list[str]:
    """
    优先按合同条款边界切分长文本。

    max_chars: 每个块的最大字符数
    overlap: 超长单条条款兜底切分时，相邻块之间的重叠字符数
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    overlap = max(0, min(overlap, max_chars - 1))
    boundaries = list(CLAUSE_BOUNDARY_PATTERN.finditer(text))
    if not boundaries:
        return _split_by_length(text, max_chars, overlap)

    chunks: list[str] = []
    buffer = ""

    preface = text[: boundaries[0].start()]
    if preface:
        if len(preface) <= max_chars:
            buffer = preface
        else:
            chunks.extend(_split_by_length(preface, max_chars, overlap))

    for index, boundary in enumerate(boundaries):
        clause_start = boundary.start()
        clause_end = boundaries[index + 1].start() if index + 1 < len(boundaries) else len(text)
        clause = text[clause_start:clause_end]

        if len(clause) > max_chars:
            if buffer.strip():
                chunks.append(buffer.strip())
                buffer = ""
            chunks.extend(_split_by_length(clause, max_chars, overlap))
            continue

        if buffer and len(buffer) + len(clause) > max_chars:
            chunks.append(buffer.strip())
            buffer = clause
        else:
            buffer += clause

    if buffer.strip():
        chunks.append(buffer.strip())

    return [chunk for chunk in chunks if chunk]


def _split_by_length(text: str, max_chars: int, overlap: int) -> list[str]:
    chunks: list[str] = []
    start = 0

    while start < len(text):
        if len(text) - start <= max_chars:
            chunks.append(text[start:].strip())
            break

        candidate_end = _avoid_clause_number_cut(text, start, start + max_chars)
        end = _prefer_readable_cut(text, start, candidate_end)

        if end <= start:
            end = min(start + max_chars, len(text))

        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)

        if end >= len(text):
            break

        next_start = max(start + 1, end - overlap)
        next_start = _avoid_clause_number_start(text, start, next_start, end)
        start = min(next_start, end)

    return [chunk for chunk in chunks if chunk]


def _prefer_readable_cut(text: str, start: int, max_end: int) -> int:
    minimum_cut = start + max(1, (max_end - start) // 2)
    for delimiter in ("\n\n", "\n", "。", "；", ";", "，", ","):
        position = text.rfind(delimiter, minimum_cut, max_end)
        if position != -1:
            proposed_end = position + len(delimiter)
            safe_end = _avoid_clause_number_cut(text, start, proposed_end)
            if safe_end > minimum_cut:
                return safe_end
    return max_end


def _avoid_clause_number_cut(text: str, start: int, candidate: int) -> int:
    for match in CLAUSE_BOUNDARY_PATTERN.finditer(text, start, min(len(text), candidate + 1)):
        if match.start() < candidate < match.end():
            return match.start()
    return candidate


def _avoid_clause_number_start(text: str, chunk_start: int, candidate: int, chunk_end: int) -> int:
    for match in CLAUSE_BOUNDARY_PATTERN.finditer(text, chunk_start, chunk_end):
        if match.start() < candidate < match.end():
            return match.start()
    return candidate
