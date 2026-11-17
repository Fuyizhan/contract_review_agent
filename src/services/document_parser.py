from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any

from charset_normalizer import from_bytes
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from fastapi import HTTPException


# 模块内常量：OCR、清洗与编码识别参数均不抽离到配置文件。
PDF_MIN_TEXT_CHARS = 10
PDF_MARGIN_RATIO = 0.06
OCR_DPI = 180
OCR_LANGUAGE = "ch"
TXT_LOW_CONFIDENCE_CHAOS = 0.25
TXT_LOW_CONFIDENCE_COHERENCE = 0.45
TXT_FALLBACK_ENCODINGS = ("utf-8-sig", "gb18030", "gb2312", "utf-16")
TXT_TRUSTED_ENCODINGS = {
    "ascii",
    "big5",
    "gb18030",
    "gb2312",
    "gbk",
    "utf_16",
    "utf_16_be",
    "utf_16_le",
    "utf_8",
    "utf_8_sig",
}

PAGE_NUMBER_PATTERN = re.compile(
    r"^(?:"
    r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?"
    r"|\d+\s*/\s*\d+"
    r"|\d+\s*页"
    r"|page\s*\d+(?:\s*(?:of|/)\s*\d+)?"
    r"|[-—–]\s*\d+\s*[-—–]"
    r")$",
    re.IGNORECASE,
)
BARE_PAGE_NUMBER_PATTERN = re.compile(r"^\d{1,5}$")
WATERMARK_PATTERN = re.compile(
    r"^(?:"
    r"内部资料|内部文件|仅供内部(?:使用|参考)|严禁外传|"
    r"机密|绝密|作废|草稿|样本|样张|试印|复印无效|"
    r"confidential|draft|sample|copy"
    r")(?:\s*[：:].*)?$",
    re.IGNORECASE,
)
CLAUSE_NUMBER_LINEBREAK_PATTERN = re.compile(
    r"第[ \t]*([0-9一二三四五六七八九十百千万零〇两]+)[ \t]*\n+[ \t]*条"
)
MULTI_LEVEL_LINEBREAK_PATTERN = re.compile(r"(?<=\d)[ \t]*\.[ \t]*\n+[ \t]*(?=\d)")
MULTI_LEVEL_TAIL_LINEBREAK_PATTERN = re.compile(r"(?<=\d)[ \t]*\n+[ \t]*(?=\.\d)")
MULTIPLE_SPACE_PATTERN = re.compile(r"[ \t]{2,}")


@dataclass
class _ParsedDocument:
    text: str
    warnings: list[str] = field(default_factory=list)
    tables: list[list[list[str]]] = field(default_factory=list)
    original_text: str = ""


@dataclass
class _PdfPageText:
    original_text: str
    cleaned_text: str
    tables: list[list[list[str]]] = field(default_factory=list)
    removed_header_footer: int = 0
    removed_page_number: int = 0
    removed_watermark: int = 0
    table_extraction_failed: bool = False


_OCR_ENGINE: Any | None = None
_OCR_INIT_FAILED = False


class DocumentParserService:
    def __init__(self) -> None:
        self.last_warnings: list[str] = []
        self.last_tables: list[list[list[str]]] = []
        self._original_text = ""

    @property
    def original_text(self) -> str:
        """仅供内部排查使用，不向下游暴露。"""
        return self._original_text

    @property
    def warnings(self) -> list[str]:
        """最近一次解析的人类可读告警。"""
        return list(self.last_warnings)

    async def parse(self, file_bytes: bytes, filename: str) -> str:
        """根据文件类型解析文本，返回下游可直接使用的纯文本。"""
        self.last_warnings = []
        self.last_tables = []
        self._original_text = ""
        lower_name = filename.lower()

        try:
            if lower_name.endswith(".txt"):
                parsed = self._parse_txt(file_bytes)
            elif lower_name.endswith(".pdf"):
                parsed = self._parse_pdf(file_bytes)
            elif lower_name.endswith(".docx"):
                parsed = self._parse_docx(file_bytes)
            else:
                raise HTTPException(status_code=400, detail="仅支持 TXT, PDF, DOCX 格式")
        except HTTPException:
            raise
        except Exception as exc:
            label = "PDF" if lower_name.endswith(".pdf") else "Word" if lower_name.endswith(".docx") else "TXT"
            raise HTTPException(status_code=400, detail=f"{label} 解析失败: {exc}") from exc

        self._original_text = parsed.original_text or parsed.text
        cleaned_text, cleaning_warnings = self._clean_text(parsed.text)
        parsed.warnings.extend(cleaning_warnings)

        if not cleaned_text.strip():
            parsed.warnings.append("文档未提取到有效正文内容。")

        self.last_warnings = list(dict.fromkeys(parsed.warnings))
        self.last_tables = parsed.tables
        return cleaned_text

    def _parse_txt(self, file_bytes: bytes) -> _ParsedDocument:
        warnings: list[str] = []
        text = self._decode_text(file_bytes, warnings)
        return _ParsedDocument(text=text, warnings=warnings, original_text=text)

    @staticmethod
    def _decode_text(file_bytes: bytes, warnings: list[str]) -> str:
        best_match = from_bytes(file_bytes).best()
        if best_match is not None and best_match.encoding:
            chaos = float(getattr(best_match, "chaos", 0.0) or 0.0)
            coherence = float(getattr(best_match, "coherence", 1.0) or 0.0)
            encoding_key = best_match.encoding.lower().replace("-", "_")
            low_confidence = chaos >= TXT_LOW_CONFIDENCE_CHAOS or (
                coherence <= TXT_LOW_CONFIDENCE_COHERENCE
                and encoding_key not in TXT_TRUSTED_ENCODINGS
            )
            if not low_confidence:
                try:
                    return file_bytes.decode(best_match.encoding)
                except (LookupError, UnicodeDecodeError):
                    pass

        warnings.append("TXT 文件编码识别置信度较低，已使用兼容编码回退解码。")
        for encoding in TXT_FALLBACK_ENCODINGS:
            try:
                return file_bytes.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue

        warnings.append("TXT 文件无法严格解码，已替换无法识别的字符。")
        return file_bytes.decode("utf-8", errors="replace")

    def _parse_docx(self, file_bytes: bytes) -> _ParsedDocument:
        document = Document(io.BytesIO(file_bytes))
        parts: list[str] = []
        warnings: list[str] = []
        structured_tables: list[list[list[str]]] = []
        table_state = {"count": 0}

        self._collect_docx_container(
            document.element.body,
            document,
            parts,
            warnings,
            structured_tables,
            table_state,
        )

        try:
            if self._docx_has_header_or_footer_text(document):
                warnings.append("已忽略 Word 页眉和页脚内容。")
        except Exception:
            warnings.append("Word 页眉页脚检查失败，已跳过该检查。")
        if structured_tables:
            warnings.append(f"文档包含表格 {len(structured_tables)} 个，已并入正文。")

        text = "\n".join(part for part in parts if part.strip())
        return _ParsedDocument(
            text=text,
            warnings=warnings,
            tables=structured_tables,
            original_text=text,
        )

    def _collect_docx_container(
        self,
        container: Any,
        document: Any,
        parts: list[str],
        warnings: list[str],
        structured_tables: list[list[list[str]]],
        table_state: dict[str, int],
    ) -> None:
        for child in container.iterchildren():
            try:
                if child.tag == qn("w:p"):
                    paragraph = Paragraph(child, document)
                    paragraph_text = paragraph.text.strip()
                    if paragraph_text:
                        parts.append(paragraph_text)
                    self._collect_docx_textboxes(
                        child, document, parts, warnings, structured_tables, table_state
                    )
                elif child.tag == qn("w:tbl"):
                    self._collect_docx_table(
                        Table(child, document),
                        document,
                        parts,
                        warnings,
                        structured_tables,
                        table_state,
                    )
                elif child.tag == qn("w:sdt"):
                    sdt_content = child.find(qn("w:sdtContent"))
                    if sdt_content is not None:
                        self._collect_docx_container(
                            sdt_content,
                            document,
                            parts,
                            warnings,
                            structured_tables,
                            table_state,
                        )
            except Exception:
                warnings.append("Word 文档中有一段内容解析失败，已跳过该段。")

    def _collect_docx_textboxes(
        self,
        paragraph_element: Any,
        document: Any,
        parts: list[str],
        warnings: list[str],
        structured_tables: list[list[list[str]]],
        table_state: dict[str, int],
    ) -> None:
        for textbox in paragraph_element.iter(qn("w:txbxContent")):
            self._collect_docx_container(
                textbox,
                document,
                parts,
                warnings,
                structured_tables,
                table_state,
            )

    def _collect_docx_table(
        self,
        table: Table,
        document: Any,
        parts: list[str],
        warnings: list[str],
        structured_tables: list[list[list[str]]],
        table_state: dict[str, int],
    ) -> None:
        table_state["count"] += 1
        table_number = table_state["count"]
        structured_rows: list[list[str]] = []
        table_lines: list[str] = []

        for row in table.rows:
            seen_cells: set[int] = set()
            cell_values: list[str] = []
            for cell in row.cells:
                cell_id = id(cell._tc)
                if cell_id in seen_cells:
                    continue
                seen_cells.add(cell_id)

                try:
                    cell_parts: list[str] = []
                    self._collect_docx_container(
                        cell._tc,
                        document,
                        cell_parts,
                        warnings,
                        structured_tables,
                        table_state,
                    )
                    cell_text = " ".join(
                        part.strip() for part in cell_parts if part.strip()
                    )
                except Exception:
                    cell_text = ""
                    warnings.append("Word 表格中有单元格解析失败，已跳过该单元格。")
                cell_values.append(cell_text)

            if any(value for value in cell_values):
                structured_rows.append(cell_values)
                table_lines.append(" | ".join(cell_values))

        if structured_rows:
            parts.append(f"【表格 {table_number}】")
            parts.extend(table_lines)
            structured_tables.append(structured_rows)

    @staticmethod
    def _docx_has_header_or_footer_text(document: Any) -> bool:
        for section in document.sections:
            for container in (section.header, section.footer):
                if any(paragraph.text.strip() for paragraph in container.paragraphs):
                    return True
                for table in container.tables:
                    for row in table.rows:
                        if any(cell.text.strip() for cell in row.cells):
                            return True
        return False

    def _parse_pdf(self, file_bytes: bytes) -> _ParsedDocument:
        try:
            import pymupdf as fitz
        except ImportError:
            try:
                import fitz  # type: ignore[no-redef]
            except ImportError as exc:
                raise RuntimeError("缺少 PyMuPDF 依赖，无法解析 PDF") from exc

        document = fitz.open(stream=file_bytes, filetype="pdf")
        warnings: list[str] = []
        page_texts: list[str] = []
        original_pages: list[str] = []
        all_tables: list[list[list[str]]] = []
        removed_header_footer = 0
        removed_page_numbers = 0
        removed_watermarks = 0

        try:
            page_count = len(document)
            for page_index in range(page_count):
                page_number = page_index + 1
                native_page = _PdfPageText(original_text="", cleaned_text="")

                try:
                    if hasattr(document, "load_page"):
                        page = document.load_page(page_index)
                    else:
                        page = document[page_index]
                    native_page = self._extract_pdf_page(page, page_number)
                except Exception:
                    warnings.append(f"第 {page_number} 页解析失败，已跳过该页原生文本。")

                removed_header_footer += native_page.removed_header_footer
                removed_page_numbers += native_page.removed_page_number
                removed_watermarks += native_page.removed_watermark
                all_tables.extend(native_page.tables)

                if native_page.table_extraction_failed:
                    warnings.append(f"第 {page_number} 页表格识别失败，已跳过该页表格。")

                page_text = native_page.cleaned_text
                if len(re.sub(r"\s+", "", page_text)) < PDF_MIN_TEXT_CHARS:
                    ocr_text = self._ocr_pdf_page(file_bytes, page_number, warnings)
                    if ocr_text:
                        page_text = self._merge_ocr_text(page_text, ocr_text)

                page_texts.append(page_text)
                original_pages.append(native_page.original_text or page_text)
        finally:
            document.close()

        if removed_header_footer:
            warnings.append("已清理 PDF 页眉或页脚内容。")
        if removed_page_numbers:
            warnings.append("已清理 PDF 页码。")
        if removed_watermarks:
            warnings.append("已清理 PDF 水印文本。")
        if all_tables:
            warnings.append(f"文档包含表格 {len(all_tables)} 个，已并入正文。")

        text = "\n\n".join(page for page in page_texts if page.strip())
        original_text = "\n\n".join(page for page in original_pages if page.strip())
        return _ParsedDocument(
            text=text,
            warnings=warnings,
            tables=all_tables,
            original_text=original_text,
        )

    def _extract_pdf_page(self, page: Any, page_number: int) -> _PdfPageText:
        page_height = float(page.rect.height)
        text_entries: list[tuple[float, float, str, dict[str, Any]]] = []
        table_entries: list[tuple[float, float, str, dict[str, Any]]] = []
        table_bboxes: list[tuple[float, float, float, float]] = []
        structured_tables: list[list[list[str]]] = []
        table_extraction_failed = False

        try:
            page_dict = page.get_text("dict", sort=True)
            blocks = page_dict.get("blocks", [])
        except Exception:
            blocks = []
            plain_text = page.get_text("text", sort=True)
            for line_number, line in enumerate(plain_text.splitlines()):
                if line.strip():
                    text_entries.append(
                        (
                            float(line_number),
                            0.0,
                            line.strip(),
                            {
                                "center_x": 0.0,
                                "center_y": page_height / 2,
                                "direction": (1.0, 0.0),
                            },
                        )
                    )

        try:
            if hasattr(page, "find_tables"):
                table_finder = page.find_tables()
                for table in getattr(table_finder, "tables", []):
                    rows = self._normalize_table_rows(table.extract())
                    if not rows:
                        continue
                    bbox = tuple(float(value) for value in table.bbox)
                    table_bboxes.append(bbox)
                    structured_tables.append(rows)
                    table_text = "\n".join(" | ".join(row) for row in rows)
                    table_entries.append(
                        (bbox[1], bbox[0], f"【表格内容】\n{table_text}", {"is_table": True})
                    )
        except Exception:
            table_extraction_failed = True

        for block in blocks:
            if block.get("type", 0) != 0:
                continue
            for line in block.get("lines", []):
                text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
                if not text:
                    continue
                bbox = line.get("bbox") or block.get("bbox")
                if not bbox or len(bbox) < 4:
                    bbox = (0.0, page_height / 2, 0.0, page_height / 2)
                center_y = (float(bbox[1]) + float(bbox[3])) / 2
                center_x = (float(bbox[0]) + float(bbox[2])) / 2
                metadata = {
                    "y0": float(bbox[1]),
                    "y1": float(bbox[3]),
                    "center_y": center_y,
                    "center_x": center_x,
                    "direction": line.get("dir", (1.0, 0.0)),
                }
                text_entries.append((float(bbox[1]), float(bbox[0]), text, metadata))

        original_entries = sorted(text_entries + table_entries, key=lambda item: (item[0], item[1]))
        original_text = "\n".join(entry[2] for entry in original_entries if entry[2].strip())

        cleaned_entries: list[tuple[float, float, str]] = []
        removed_header_footer = 0
        removed_page_number = 0
        removed_watermark = 0

        for entry in sorted(text_entries + table_entries, key=lambda item: (item[0], item[1])):
            y_pos, x_pos, text, metadata = entry
            if metadata.get("is_table"):
                cleaned_entries.append((y_pos, x_pos, text))
                continue

            if self._line_center_in_any_bbox(
                float(metadata.get("center_x", 0.0)),
                float(metadata.get("center_y", 0.0)),
                table_bboxes,
            ):
                continue

            in_margin = (
                float(metadata.get("center_y", 0.0)) <= page_height * PDF_MARGIN_RATIO
                or float(metadata.get("center_y", 0.0)) >= page_height * (1 - PDF_MARGIN_RATIO)
            )
            if self._is_page_number_line(text, allow_bare=in_margin):
                removed_page_number += 1
                continue
            if in_margin:
                removed_header_footer += 1
                continue
            if self._is_watermark_line(text) or self._is_rotated_line(metadata.get("direction")):
                removed_watermark += 1
                continue
            cleaned_entries.append((y_pos, x_pos, text))

        cleaned_text = "\n".join(text for _, _, text in cleaned_entries if text.strip())
        return _PdfPageText(
            original_text=original_text,
            cleaned_text=cleaned_text,
            tables=structured_tables,
            removed_header_footer=removed_header_footer,
            removed_page_number=removed_page_number,
            removed_watermark=removed_watermark,
            table_extraction_failed=table_extraction_failed,
        )

    @staticmethod
    def _normalize_table_rows(rows: Any) -> list[list[str]]:
        normalized: list[list[str]] = []
        for row in rows or []:
            values = [
                re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""
                for value in row
            ]
            if any(values):
                normalized.append(values)
        return normalized

    @staticmethod
    def _line_center_in_any_bbox(
        center_x: float,
        center_y: float,
        bboxes: list[tuple[float, float, float, float]],
    ) -> bool:
        for x0, y0, x1, y1 in bboxes:
            if x0 <= center_x <= x1 and y0 <= center_y <= y1:
                return True
        return False

    @staticmethod
    def _is_rotated_line(direction: Any) -> bool:
        if not isinstance(direction, (tuple, list)) or len(direction) < 2:
            return False
        try:
            return abs(float(direction[1])) > 0.12
        except (TypeError, ValueError):
            return False

    def _ocr_pdf_page(
        self,
        file_bytes: bytes,
        page_number: int,
        warnings: list[str],
    ) -> str:
        try:
            from pdf2image import convert_from_bytes

            images = convert_from_bytes(
                file_bytes,
                dpi=OCR_DPI,
                first_page=page_number,
                last_page=page_number,
                fmt="png",
                thread_count=1,
            )
            if not images:
                raise RuntimeError("未能生成页面图片")

            import numpy as np

            image = np.asarray(images[0].convert("RGB"))
            ocr_engine = self._get_ocr_engine()
            lines = self._run_ocr(ocr_engine, image)
            if not lines:
                warnings.append(f"第 {page_number} 页 OCR 未识别到文本。")
                return ""

            warnings.append(f"第 {page_number} 页文本过少，已使用本地 OCR 补充。")
            image_height = float(image.shape[0])
            kept_lines: list[str] = []
            for y0, y1, text in sorted(lines, key=lambda item: (item[0], item[1])):
                has_position = y0 >= 0 and y1 >= 0
                center_y = (y0 + y1) / 2
                in_margin = has_position and (
                    center_y <= image_height * PDF_MARGIN_RATIO
                    or center_y >= image_height * (1 - PDF_MARGIN_RATIO)
                )
                if in_margin:
                    continue
                if self._is_page_number_line(text, allow_bare=in_margin):
                    continue
                if self._is_watermark_line(text):
                    continue
                kept_lines.append(text)
            return "\n".join(kept_lines)
        except Exception:
            warnings.append(f"第 {page_number} 页 OCR 失败，未能提取该页文本。")
            return ""

    @staticmethod
    def _get_ocr_engine() -> Any:
        global _OCR_ENGINE, _OCR_INIT_FAILED
        if _OCR_ENGINE is not None:
            return _OCR_ENGINE
        if _OCR_INIT_FAILED:
            raise RuntimeError("OCR 引擎初始化失败")

        try:
            from paddleocr import PaddleOCR

            _OCR_ENGINE = PaddleOCR(lang=OCR_LANGUAGE)
            return _OCR_ENGINE
        except Exception:
            _OCR_INIT_FAILED = True
            raise

    @staticmethod
    def _run_ocr(ocr_engine: Any, image: Any) -> list[tuple[float, float, str]]:
        if hasattr(ocr_engine, "ocr"):
            try:
                result = ocr_engine.ocr(image, cls=True)
                return DocumentParserService._parse_paddle_result(result)
            except Exception:
                try:
                    result = ocr_engine.ocr(image)
                    return DocumentParserService._parse_paddle_result(result)
                except Exception:
                    pass

        result = ocr_engine.predict(input=image)
        return DocumentParserService._parse_paddle_result(result)

    @staticmethod
    def _parse_paddle_result(result: Any) -> list[tuple[float, float, str]]:
        lines: list[tuple[float, float, str]] = []

        def add_line(box: Any, text: Any) -> None:
            if not isinstance(text, str) or not text.strip():
                return
            if box is not None:
                try:
                    if len(box) == 4:
                        flat_box = [float(value) for value in box]
                        lines.append((flat_box[1], flat_box[3], text.strip()))
                        return
                except (TypeError, ValueError):
                    pass
                try:
                    y_values = [float(point[1]) for point in box]
                    if y_values:
                        lines.append((min(y_values), max(y_values), text.strip()))
                        return
                except (TypeError, ValueError, IndexError):
                    pass
            lines.append((-1.0, -1.0, text.strip()))

        if not result:
            return lines
        if isinstance(result, dict):
            result = [result]

        for item in result:
            if isinstance(item, dict):
                texts = item.get("rec_texts")
                boxes = item.get("rec_boxes")
                if boxes is None:
                    boxes = item.get("rec_polys")
                texts = [] if texts is None else texts
                boxes = [] if boxes is None else boxes
                for index, text in enumerate(texts):
                    box = boxes[index] if index < len(boxes) else None
                    add_line(box, text)
                continue
            if not isinstance(item, (list, tuple)):
                continue

            if (
                len(item) >= 2
                and isinstance(item[1], (list, tuple))
                and item[1]
                and isinstance(item[1][0], str)
            ):
                add_line(item[0], item[1][0])
                continue

            for line in item:
                if (
                    isinstance(line, (list, tuple))
                    and len(line) >= 2
                    and isinstance(line[1], (list, tuple))
                    and line[1]
                    and isinstance(line[1][0], str)
                ):
                    add_line(line[0], line[1][0])

        return lines

    @staticmethod
    def _merge_ocr_text(native_text: str, ocr_text: str) -> str:
        native_text = native_text.strip()
        ocr_text = ocr_text.strip()
        if not native_text:
            return ocr_text
        if not ocr_text or ocr_text in native_text:
            return native_text
        if native_text in ocr_text:
            return ocr_text
        return f"{native_text}\n\n{ocr_text}"

    def _clean_text(self, text: str) -> tuple[str, list[str]]:
        warnings: list[str] = []
        normalized = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u00a0", " ")
            .replace("\u3000", " ")
            .replace("\ufeff", "")
        )
        normalized = "".join(
            char for char in normalized if char == "\n" or char == "\t" or ord(char) >= 32
        )

        cleaned_lines: list[str] = []
        removed_page_numbers = 0
        removed_watermarks = 0
        removed_blank_lines = 0
        previous_blank = False

        for line in normalized.split("\n"):
            stripped = line.strip()
            if not stripped:
                if cleaned_lines and not previous_blank:
                    cleaned_lines.append("")
                else:
                    removed_blank_lines += 1
                previous_blank = True
                continue

            if self._is_page_number_line(stripped, allow_bare=False):
                removed_page_numbers += 1
                previous_blank = False
                continue
            if self._is_watermark_line(stripped):
                removed_watermarks += 1
                previous_blank = False
                continue

            cleaned_lines.append(stripped)
            previous_blank = False

        cleaned = "\n".join(cleaned_lines).strip()
        cleaned, clause_breaks = CLAUSE_NUMBER_LINEBREAK_PATTERN.subn(r"第\1条", cleaned)
        cleaned, level_breaks = MULTI_LEVEL_LINEBREAK_PATTERN.subn(".", cleaned)
        cleaned, tail_breaks = MULTI_LEVEL_TAIL_LINEBREAK_PATTERN.subn("", cleaned)
        cleaned, multiple_spaces = MULTIPLE_SPACE_PATTERN.subn(" ", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

        if removed_page_numbers:
            warnings.append("已清理页码。")
        if removed_watermarks:
            warnings.append("已清理水印文本。")
        if removed_blank_lines:
            warnings.append("已合并多余空行。")
        if multiple_spaces:
            warnings.append("已合并多余空格。")
        if clause_breaks + level_breaks + tail_breaks:
            warnings.append("已修复分页导致的条款编号断行。")
        return cleaned, warnings

    @staticmethod
    def _is_page_number_line(text: str, allow_bare: bool) -> bool:
        compact = re.sub(r"\s+", " ", text).strip()
        if PAGE_NUMBER_PATTERN.fullmatch(compact):
            return True
        return allow_bare and bool(BARE_PAGE_NUMBER_PATTERN.fullmatch(compact))

    @staticmethod
    def _is_watermark_line(text: str) -> bool:
        compact = re.sub(r"\s+", " ", text).strip()
        return bool(WATERMARK_PATTERN.fullmatch(compact))


document_parser = DocumentParserService()
