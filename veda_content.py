"""Read immutable project files without executing or rendering their contents."""

import io
import os
import posixpath
import re
import stat
import zipfile
from bisect import bisect_right
from pathlib import Path
from unicodedata import normalize
from xml.etree import ElementTree

from veda_store import StoreError


MAX_FILE_BYTES = 16 * 1024 * 1024
# Total decompressed XML bytes read from one Office archive (Zip-bomb guard).
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_EXTRACTED_LINES = 50_000
TEXT_TYPES = {
    ".csv", ".css", ".html", ".htm", ".ini", ".js", ".json", ".jsonl",
    ".log", ".markdown", ".md", ".py", ".rst", ".sql", ".toml", ".ts",
    ".tsv", ".txt", ".xml", ".yaml", ".yml",
}
WORD_TAG = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DRAWING_TAG = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PPT_TAG = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
XLS_TAG = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
OFFICE_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PKG_REL_TAG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
NOTES_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"
_SLIDE_FALLBACK = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_SHEET_FALLBACK = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")


def load_local_file(path):
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise StoreError("请选择一个本机文件的绝对路径。")
    file = Path(path).expanduser()
    if not file.is_absolute():
        raise StoreError("登记文件需要绝对路径。")
    try:
        nonblocking = getattr(os, "O_NONBLOCK", 0)
        if not nonblocking and not stat.S_ISREG(file.stat().st_mode):
            raise StoreError("只能登记普通文件。")
        fd = os.open(file, os.O_RDONLY | nonblocking | getattr(os, "O_BINARY", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise StoreError("只能登记普通文件。")
            if info.st_size > MAX_FILE_BYTES:
                raise StoreError("本地首版单个文件上限为 16 MiB。", 413)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                content = stream.read(MAX_FILE_BYTES + 1)
            if len(content) > MAX_FILE_BYTES:
                raise StoreError("文件超过 16 MiB。", 413)
        finally:
            os.close(fd)
    except OSError as error:
        raise StoreError(f"无法打开本机文件：{file.name}", 404) from error
    return file.name, content


def _resolve_zip_target(base_dir, target):
    if not target or target.startswith("#") or "://" in target:
        return None
    joined = target.lstrip("/") if target.startswith("/") else posixpath.join(base_dir, target)
    normalized = posixpath.normpath(joined)
    if normalized in ("", ".") or normalized.startswith("../") or normalized == "..":
        return None
    return normalized


def _read_zip_xml(archive, member_name, budget, oversized_message):
    info = archive.getinfo(member_name)
    if info.file_size > budget[0]:
        raise StoreError(oversized_message, 422)
    with archive.open(info, "r") as stream:
        raw = stream.read(budget[0] + 1)
    if len(raw) > budget[0]:
        raise StoreError(oversized_message, 422)
    budget[0] -= len(raw)
    return ElementTree.fromstring(raw)


def _read_relationships(archive, rels_path, base_dir, budget, oversized_message):
    if rels_path not in archive.namelist():
        return {}
    root = _read_zip_xml(archive, rels_path, budget, oversized_message)
    mapping = {}
    for rel in root.iter(PKG_REL_TAG + "Relationship"):
        rel_id = rel.attrib.get("Id")
        target = rel.attrib.get("Target")
        if rel_id and target and rel.attrib.get("TargetMode", "").lower() != "external":
            resolved = _resolve_zip_target(base_dir, target)
            if resolved:
                mapping[rel_id] = (resolved, rel.attrib.get("Type", ""))
    return mapping


def _extract_docx(content):
    oversized = "文档正文过大，可下载原件查看。"
    try:
        budget = [MAX_FILE_BYTES]
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            root = _read_zip_xml(archive, "word/document.xml", budget, oversized)
        paragraphs = []
        for paragraph in root.iter(WORD_TAG + "p"):
            parts = []
            for element in paragraph.iter():
                if element.tag == WORD_TAG + "t":
                    parts.append(element.text or "")
                elif element.tag in (WORD_TAG + "br", WORD_TAG + "tab"):
                    parts.append(" ")
            paragraphs.append("".join(parts))
            if len(paragraphs) > MAX_EXTRACTED_LINES:
                raise StoreError(oversized, 422)
        return paragraphs
    except (KeyError, RuntimeError, ElementTree.ParseError, zipfile.BadZipFile, ValueError) as error:
        raise StoreError("无法提取该 Word 文件的正文，可下载原件查看。", 422) from error


def _drawing_paragraph_text(paragraph):
    parts = []
    for element in paragraph.iter():
        if element.tag == DRAWING_TAG + "t":
            parts.append(element.text or "")
        elif element.tag in (DRAWING_TAG + "br", DRAWING_TAG + "tab"):
            parts.append(" ")
    return "".join(parts).strip()


def _collect_drawing_lines(element, lines, oversized_message, *, skip_slide_num=False):
    if skip_slide_num and element.tag == PPT_TAG + "sp":
        placeholder = element.find(f".//{PPT_TAG}ph")
        if placeholder is not None and placeholder.attrib.get("type") == "sldNum":
            return
    if element.tag == DRAWING_TAG + "tbl":
        for row in element.findall(DRAWING_TAG + "tr"):
            cells = []
            for cell in row.findall(DRAWING_TAG + "tc"):
                cell_lines = [
                    text for paragraph in cell.iter(DRAWING_TAG + "p")
                    if (text := _drawing_paragraph_text(paragraph))
                ]
                cells.append(" / ".join(cell_lines))
            if any(cells):
                lines.append(" | ".join(cells))
                if len(lines) > MAX_EXTRACTED_LINES:
                    raise StoreError(oversized_message, 422)
        return
    if element.tag == DRAWING_TAG + "p":
        text = _drawing_paragraph_text(element)
        if text:
            lines.append(text)
            if len(lines) > MAX_EXTRACTED_LINES:
                raise StoreError(oversized_message, 422)
        return
    for child in element:
        _collect_drawing_lines(child, lines, oversized_message, skip_slide_num=skip_slide_num)


def _extract_pptx(content, sections):
    oversized = "演示文稿正文过大，可下载原件查看。"
    try:
        budget = [MAX_XML_BYTES]
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
            slide_paths = []
            if "ppt/presentation.xml" in names:
                pres = _read_zip_xml(archive, "ppt/presentation.xml", budget, oversized)
                rels = _read_relationships(archive, "ppt/_rels/presentation.xml.rels", "ppt", budget, oversized)
                for slide_id in pres.iter(PPT_TAG + "sldId"):
                    rel_id = slide_id.attrib.get(OFFICE_REL_ID)
                    if rel_id and rel_id in rels:
                        target = rels[rel_id][0]
                        if target in names and target not in slide_paths:
                            slide_paths.append(target)
            if not slide_paths:
                numbered = [
                    (int(match.group(1)), name)
                    for name in names
                    if (match := _SLIDE_FALLBACK.match(name))
                ]
                numbered.sort()
                slide_paths = [name for _, name in numbered]
            if not slide_paths:
                raise ValueError("no slides")

            lines = []
            for index, slide_path in enumerate(slide_paths, 1):
                sections.append((len(lines) + 1, f"Slide {index}", index))
                lines.append(f"[Slide {index}]")
                slide_root = _read_zip_xml(archive, slide_path, budget, oversized)
                _collect_drawing_lines(slide_root, lines, oversized)
                slide_dir, slide_file = posixpath.split(slide_path)
                rels_path = posixpath.join(slide_dir, "_rels", f"{slide_file}.rels")
                slide_rels = _read_relationships(archive, rels_path, slide_dir, budget, oversized)
                for target, rel_type in slide_rels.values():
                    if rel_type == NOTES_REL_TYPE and target in names:
                        notes_root = _read_zip_xml(archive, target, budget, oversized)
                        note_lines = []
                        _collect_drawing_lines(notes_root, note_lines, oversized, skip_slide_num=True)
                        if note_lines:
                            lines.append(f"[Slide {index} 备注]")
                            lines.extend(note_lines)
                        break
                if len(lines) > MAX_EXTRACTED_LINES:
                    raise StoreError(oversized, 422)
            return lines
    except (KeyError, RuntimeError, ElementTree.ParseError, zipfile.BadZipFile, ValueError) as error:
        raise StoreError("无法提取该 PowerPoint 文件的正文，可下载原件查看。", 422) from error


def _extract_xlsx(content, sections, cells_by_position=None):
    oversized = "表格正文过大，可下载原件查看。"
    try:
        budget = [MAX_XML_BYTES]
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
            shared_strings = []
            if "xl/sharedStrings.xml" in names:
                sst = _read_zip_xml(archive, "xl/sharedStrings.xml", budget, oversized)
                for item in sst.findall(XLS_TAG + "si"):
                    shared_strings.append("".join(text.text or "" for text in item.iter(XLS_TAG + "t")))

            sheets = []
            if "xl/workbook.xml" in names:
                workbook = _read_zip_xml(archive, "xl/workbook.xml", budget, oversized)
                rels = _read_relationships(archive, "xl/_rels/workbook.xml.rels", "xl", budget, oversized)
                for sheet in workbook.iter(XLS_TAG + "sheet"):
                    name = sheet.attrib.get("name") or "Sheet"
                    rel_id = sheet.attrib.get(OFFICE_REL_ID)
                    if rel_id and rel_id in rels:
                        target = rels[rel_id][0]
                        if target in names:
                            sheets.append((name, target))
            if not sheets:
                numbered = [
                    (int(match.group(1)), name)
                    for name in names
                    if (match := _SHEET_FALLBACK.match(name))
                ]
                numbered.sort()
                sheets = [(f"Sheet{index}", name) for index, name in numbered]
            if not sheets:
                raise ValueError("no sheets")

            lines = []
            for sheet_name, sheet_path in sheets:
                sections.append((len(lines) + 1, sheet_name, None))
                lines.append(f"[Sheet: {sheet_name}]")
                root = _read_zip_xml(archive, sheet_path, budget, oversized)
                for row in root.iter(XLS_TAG + "row"):
                    cells = []
                    for cell in row.findall(XLS_TAG + "c"):
                        cell_type = cell.attrib.get("t", "")
                        if cell_type == "inlineStr":
                            inline = cell.find(XLS_TAG + "is")
                            value = "".join(t.text or "" for t in inline.iter(XLS_TAG + "t")) if inline is not None else ""
                        else:
                            raw_value = cell.find(XLS_TAG + "v")
                            text = raw_value.text if raw_value is not None and raw_value.text is not None else ""
                            if cell_type == "s":
                                try:
                                    value = shared_strings[int(text)]
                                except (ValueError, IndexError):
                                    value = text
                            elif cell_type == "b":
                                value = "TRUE" if text == "1" else "FALSE"
                            else:
                                value = text
                        cleaned = " ".join(value.splitlines()).strip()
                        if cleaned:
                            ref = cell.attrib.get("r", "").strip()
                            cells.append(f"{ref}: {cleaned}" if ref else cleaned)
                            if ref and cells_by_position is not None:
                                cells_by_position.setdefault((sheet_name, ref), []).append((len(lines) + 1, cleaned))
                    if cells:
                        lines.append(" | ".join(cells))
                        if len(lines) > MAX_EXTRACTED_LINES:
                            raise StoreError(oversized, 422)
            return lines
    except (KeyError, RuntimeError, ElementTree.ParseError, zipfile.BadZipFile, ValueError) as error:
        raise StoreError("无法提取该 Excel 文件的正文，可下载原件查看。", 422) from error


def _search_terms(query):
    if query is None:
        return None
    if not isinstance(query, str) or len(query) > 500 or "\x00" in query:
        raise StoreError("搜索关键词无效，最多 500 个字符。")
    terms = [part for part in normalize("NFKC", query).casefold().split() if part]
    return terms or None


def _is_section_header(file_format, line):
    if file_format == "pptx":
        return line.startswith("[Slide ") and line.endswith("]")
    if file_format == "xlsx":
        return line.startswith("[Sheet: ") and line.endswith("]")
    return False


_TEXT_PAGE = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\[Page\s+([0-9]{1,7})\]|第\s*([0-9]{1,7})\s*页)(?:[\s：:]+.*)?$", re.I)


def extract_text(meta, content, *, cells_by_position=None):
    """Extract fixed text once, preserving its original pagination coordinates."""
    sections = []
    suffix = Path(meta["name"]).suffix.lower()
    if suffix == ".docx":
        lines = _extract_docx(content)
        file_format, coverage = "docx", "按正文段落编号，含表格文字。图片、批注及页眉页脚未提取。"
    elif suffix == ".pptx":
        lines = _extract_pptx(content, sections)
        file_format, coverage = "pptx", "按幻灯片顺序编号，含文本框、表格与演讲者备注。图片、图表样式及批注未提取。"
    elif suffix == ".xlsx":
        lines = _extract_xlsx(content, sections, cells_by_position)
        file_format, coverage = "xlsx", "按工作表与非空行编号，含文本与缓存数值。公式逻辑、图表、批注及隐藏格式未提取。"
    elif suffix in TEXT_TYPES or not suffix:
        enc = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            value = content.decode(enc)
            if "\x00" in value:
                raise ValueError
        except (UnicodeError, ValueError) as error:
            raise StoreError("该文件不是可预览的 UTF-8 或 UTF-16 文本，可下载原件。", 422) from error
        lines = value.splitlines()
        file_format = suffix.lstrip(".") or "text"
        coverage = "按固定版本的源文件行号读取。"
        for number, line in enumerate(lines, 1):
            if match := _TEXT_PAGE.match(line):
                page = int(match[1] or match[2])
                sections.append((number, f"Page {page}", page))
    else:
        raise StoreError("此格式已保存原件，暂不支持文本预览。", 422)
    return lines, file_format, coverage, sections


_CITATION_LINE = re.compile(
    r"(?:第\s*)?(?:(?<![\w.])L\s*(\d{1,7})(?:\s*[-–至]\s*L?\s*(\d{1,7}))?\b|"
    r"(\d{1,7})\s*(?:行|段))", re.I
)
_CITATION_PAGE = re.compile(r"(?:第\s*(\d{1,7})\s*(?:页|张)|\b(?:Page|Slide)\s+(\d{1,7})\b)", re.I)
_CITATION_CELL = re.compile(r"(?P<sheet>[^!]+)!(?P<cell>\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6})$", re.I)


def _quote_pattern(quote):
    needle = " ".join(quote.split())
    if not needle:
        return None
    pattern = re.escape(needle)
    if needle[0].isascii() and needle[0].isalnum():
        pattern = r"(?<![0-9A-Za-z])" + pattern
    if needle[0].isdigit():
        pattern = r"(?<![0-9][.,，．])(?<![+−－-])" + pattern
    if needle[-1].isascii() and needle[-1].isalnum():
        pattern += r"(?![0-9A-Za-z])"
    if needle[-1].isdigit():
        pattern += r"(?![.,，．][0-9])"
    # A fragment immediately following a negation can reverse the meaning of a quote.
    return re.compile(r"(?<![不未无勿非莫])(?<!不得)(?<!禁止)"
                      r"(?<![不未无勿非莫] )(?<!不得 )(?<!禁止 )" + pattern)


def _quote_lines(lines, pattern, start, stop):
    """Find a verbatim excerpt and map it back to the fixed file's lines."""
    text = []
    # Map normalized text back to the original lines without storing a map per character.
    offsets = []
    end = 0
    for number in range(start, stop + 1):
        line = " ".join(lines[number - 1].split())
        if not line:
            continue
        offsets.append((end, number))
        text.append(line)
        end += len(line) + 1
    if match := pattern.search(" ".join(text)):
        return [offsets[bisect_right(offsets, (index, stop)) - 1][1]
                for index in (match.start(), match.end() - 1)]
    return None


def extract_citation_text(meta, content):
    cells = {}
    try:
        lines, file_format, _, sections = extract_text(meta, content, cells_by_position=cells)
    except StoreError as error:
        if error.status != 422:
            raise
        return None
    return lines, file_format, sections, cells


def verify_asset_quote(meta, extracted, source, quote):
    """Verify wording and position against the fixed file, independent of business approval."""
    result = {"asset_id": meta["id"], "sha256": meta["sha256"], "source": source,
              "status": "unverifiable", "matched_lines": None}
    pattern = _quote_pattern(quote)
    if pattern is None or extracted is None:
        return result
    lines, file_format, sections, cells = extracted
    source = source.strip()
    if source.startswith(meta["name"]):
        source = source[len(meta["name"]):].strip()
    start, stop = 1, len(lines)
    is_located = False
    supported = True
    line_match = _CITATION_LINE.search(source)
    if page := (_CITATION_PAGE.search(source) if file_format != "xlsx" else None):
        page_number = int(page[1] or page[2])
        matching = [i for i, section in enumerate(sections) if section[2] == page_number]
        if len(matching) == 1:
            index = matching[0]
            start = sections[index][0] + 1
            stop = sections[index + 1][0] - 1 if index + 1 < len(sections) else len(lines)
            is_located = True
        else:
            supported = False
    if line_match:
        first = int(line_match[1] or line_match[3])
        last = int(line_match[2] or first)
        supported = supported and start <= first <= last <= stop
        start, stop = first, last
        is_located = True

    match = None
    if file_format == "xlsx":
        if cell := _CITATION_CELL.fullmatch(source):
            sheet = cell["sheet"].strip()
            if sheet.startswith("'") and sheet.endswith("'"):
                sheet = sheet[1:-1].replace("''", "'")
            coordinate = (sheet, cell["cell"].replace("$", "").upper())
            values = cells.get(coordinate, [])
            if len(values) == 1 and pattern.search(" ".join(values[0][1].split())):
                return {**result, "status": "matched", "matched_lines": [values[0][0], values[0][0]]}
            is_located, supported = True, False
        # Match cells independently. Joining displays can falsely cite a neighbouring cell.
        other = None
        for values in cells.values():
            for number, value in values:
                if pattern.search(" ".join(value.split())):
                    other = other or [number, number]
                    if is_located and supported and start <= number <= stop:
                        return {**result, "status": "matched", "matched_lines": [number, number]}
    else:
        other = None
        if is_located and supported:
            match = _quote_lines(lines, pattern, start, stop)
        if not match:
            other = _quote_lines(lines, pattern, 1, len(lines))
    if match:
        return {**result, "status": "matched", "matched_lines": match}
    if other:
        return {**result, "status": "elsewhere" if is_located else "unverifiable", "matched_lines": other}
    return {**result, "status": "not_found"}


def read_page(meta, content, start_line=1, limit=80, query=None):
    if type(start_line) is not int or start_line < 1 or type(limit) is not int or not 1 <= limit <= 200:
        raise StoreError("起始行应大于 0，每次可读取 1 至 200 行。")
    terms = _search_terms(query)
    lines, file_format, coverage, _ = extract_text(meta, content)
    if start_line > max(1, len(lines)):
        raise StoreError("起始行超出了此版本的正文范围。", 416)

    if terms is not None:
        all_matches = []
        current_header = None
        for number, line in enumerate(lines, 1):
            if _is_section_header(file_format, line):
                current_header = (number, line)
            folded = normalize("NFKC", line).casefold()
            if all(term in folded for term in terms):
                all_matches.append((number, line, current_header))
        after_start = [item for item in all_matches if item[0] >= start_line]
        text_rows, clipped, matched_lines = [], [], []
        size = 0
        last_header = None
        next_match_line = None
        for index, (number, line, header) in enumerate(after_start):
            if len(matched_lines) >= limit:
                next_match_line = number
                break
            display = line if len(line) <= 3000 else line[:3000] + "…"
            row = f"L{number}  {display}"
            header_row = None
            if header is not None and header[0] != number and header != last_header:
                header_row = f"L{header[0]}  {header[1]}"
            added = len(row) + 1 + (len(header_row) + 1 if header_row else 0)
            if size + added > 24000 and matched_lines:
                next_match_line = number
                break
            if header_row:
                text_rows.append(header_row)
                last_header = header
            elif header is not None and header[0] == number:
                last_header = header
            text_rows.append(row)
            matched_lines.append(number)
            if len(line) > 3000:
                clipped.append(number)
            size += added
        return {
            "asset_id": meta["id"], "name": meta["name"], "sha256": meta["sha256"],
            "format": file_format, "coverage": coverage, "total_lines": len(lines),
            "start_line": start_line,
            "end_line": matched_lines[-1] if matched_lines else start_line,
            "next_line": next_match_line,
            "clipped_lines": clipped,
            "query": query.strip(),
            "match_count": len(all_matches),
            "matched_lines": matched_lines,
            "text": "\n".join(text_rows),
        }

    text_rows, clipped = [], []
    size = 0
    for number in range(start_line, min(start_line + limit, len(lines) + 1)):
        line = lines[number - 1]
        display = line if len(line) <= 3000 else line[:3000] + "…"
        row = f"L{number}  {display}"
        if size + len(row) > 24000 and text_rows:
            break
        text_rows.append(row)
        if len(line) > 3000:
            clipped.append(number)
        size += len(row) + 1
    end = start_line + len(text_rows) - 1
    return {
        "asset_id": meta["id"], "name": meta["name"], "sha256": meta["sha256"],
        "format": file_format, "coverage": coverage, "total_lines": len(lines),
        "start_line": start_line, "end_line": end, "next_line": end + 1 if end < len(lines) else None,
        "clipped_lines": clipped, "text": "\n".join(text_rows),
    }
