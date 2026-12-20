"""Pure document text extraction for PDF, OOXML (.docx/.pptx/.xlsx), legacy .doc/.rtf and plain text.

Zero WeChat or network knowledge: takes a local file path and returns a plain dict
`{name, kind, [pages|slides|sheets], text, truncated, error}`. Every failure (corrupt archive,
oversize file, zip bomb, encrypted file, subprocess timeout) becomes a Chinese `error` string —
no exception escapes `extract()`.
"""
import datetime
import os
import pathlib
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import traceback
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ..core.log import log
from ..infra.textutil import format_size  # noqa: F401  (docs.format_size: callers and tests)

SUPPORTED_KINDS = ("pdf", "docx", "pptx", "xlsx", "doc", "rtf", "txt", "md", "csv")
UNSUPPORTED_LEGACY = {
    "ppt": "暂不支持旧版 .ppt 格式（仅支持 .pptx）",
    "xls": "暂不支持旧版 .xls 格式（仅支持 .xlsx）",
}
EXT_TO_KIND = {
    "pdf": "pdf", "docx": "docx", "pptx": "pptx", "xlsx": "xlsx",
    "doc": "doc", "rtf": "rtf",
    "txt": "txt", "md": "md", "markdown": "md", "csv": "csv",
    "ppt": "ppt", "xls": "xls",
}

MAX_ZIP_ENTRIES = 2000
_CHUNK = 65536
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"
_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.I)
_COL_RE = re.compile(r"^([A-Za-z]+)")
_SLIDE_NUM_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$", re.I)
_SHEET_NUM_RE = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$", re.I)
# Built-in Excel date/datetime numFmtIds (ECMA-376 §18.8.30)
_DATE_FMT_IDS = {14, 15, 16, 17, 22, 27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 55, 56, 57, 58}
_DATETIME_FMT_IDS = {22}
_SKIP_NOTES_PH = {"sldNum", "sldImg", "hdr", "ftr", "dt"}


class _ExtractError(RuntimeError):
    """Expected document error (zip bomb, encrypted, corrupt, DTD) surfaced as `error`."""


def normalize_kind(ext: str) -> str:
    """Normalize a file extension or kind token (e.g. '.Markdown' -> 'md')."""
    e = (ext or "").strip().lower().lstrip(".")
    return EXT_TO_KIND.get(e, e)


def kind_for(name: str = "", ext: str = "") -> str:
    """Canonical kind for a filename and/or explicit extension."""
    if ext:
        k = normalize_kind(ext)
        if k:
            return k
    if name:
        _, suf = os.path.splitext(name.strip())
        if suf:
            return normalize_kind(suf)
    return ""


def _local(tag: str) -> str:
    """Strip XML `{namespace}` prefix so both transitional and strict OOXML work identically."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _attr(elem: ET.Element, local_name: str, default: str = "") -> str:
    """Attribute lookup by local name, regardless of namespace prefix."""
    if local_name in elem.attrib:
        return elem.attrib[local_name]
    suffix = "}" + local_name
    for k, v in elem.attrib.items():
        if k.endswith(suffix):
            return v
    return default


def _rel_id(elem: ET.Element) -> str:
    """Lookup namespaced relationship `r:id` (e.g. `<p:sldId id="256" r:id="rId1"/>` has both)."""
    for k, v in elem.attrib.items():
        if k.endswith("}id"):
            return v
    return elem.attrib.get("id", "")


def _clean_text(text: str) -> str:
    """Normalize line breaks, trim trailing spaces per line, and collapse runs of blank lines."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _clip_text(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def _res(name: str, kind: str, *, text: str = "", truncated: bool = False, error: str = "", **extra) -> dict:
    return {"name": name, "kind": kind, **extra, "text": text, "truncated": truncated, "error": error}


# ---- safe OOXML zip reading ------------------------------------------------

def _check_ooxml_header(path: str) -> None:
    """Give a clearer error when a password-protected Office file (OLE2 wrapper) masquerades as OOXML."""
    with open(path, "rb") as f:
        head = f.read(8)
    if head.startswith(_OLE2_MAGIC):
        raise _ExtractError("文件已加密或不是有效的 OOXML 格式，无法读取")


def _open_safe_zip(path: str, *, max_total_uncompressed: int) -> zipfile.ZipFile:
    """Open an OOXML zip while rejecting entry-count bombs and oversized declared contents up front."""
    _check_ooxml_header(path)
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as e:
        raise _ExtractError("文件损坏或不是有效的压缩文档格式") from e
    try:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise _ExtractError("压缩文档包含过多条目，已中止读取")
        declared_total = sum(max(0, i.file_size) for i in infos)
        if max_total_uncompressed > 0 and declared_total > max_total_uncompressed:
            raise _ExtractError("压缩文档解压体积过大，已中止读取")
    except Exception:
        zf.close()
        raise
    return zf


def _read_member(zf: zipfile.ZipFile, member: str, *, max_member_bytes: int, budget: list[int]) -> bytes:
    """Decompress one zip member in chunks, enforcing real byte limits even if ZipInfo.file_size lies."""
    try:
        info = zf.getinfo(member)
    except KeyError as e:
        raise _ExtractError(f"文档缺少必要部分（{member}）") from e
    if info.flag_bits & 0x1:
        raise _ExtractError("文件已加密，无法读取")
    if max_member_bytes > 0 and info.file_size > max_member_bytes:
        raise _ExtractError("文档内部内容过大，已中止读取")
    if budget[0] >= 0 and info.file_size > budget[0]:
        raise _ExtractError("文档解压总大小超限，已中止读取")
    buf = bytearray()
    try:
        with zf.open(info, "r") as fp:
            while True:
                chunk = fp.read(_CHUNK)
                if not chunk:
                    break
                buf += chunk
                if max_member_bytes > 0 and len(buf) > max_member_bytes:
                    raise _ExtractError("文档内部内容过大，已中止读取")
                if budget[0] >= 0:
                    budget[0] -= len(chunk)
                    if budget[0] < 0:
                        raise _ExtractError("文档解压总大小超限，已中止读取")
    except _ExtractError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError) as e:
        raise _ExtractError("文档压缩数据损坏，无法解析") from e
    return bytes(buf)


def _parse_xml(raw: bytes) -> ET.Element:
    """Parse OOXML bytes, refusing DOCTYPE / ENTITY declarations that ECMA-376 forbids."""
    if _DTD_RE.search(raw):
        raise _ExtractError("文档 XML 包含不允许的实体声明，已中止读取")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as e:
        raise _ExtractError("文档 XML 结构损坏，无法解析") from e


def _resolve_rel(base_dir: str, target: str) -> str:
    """Resolve an OOXML relationship target relative to `base_dir` inside the zip archive."""
    t = (target or "").strip().replace("\\", "/")
    if t.startswith("/"):
        return posixpath.normpath(t.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, t)).lstrip("/")


def _read_rels(zf: zipfile.ZipFile, rels_path: str, base_dir: str, *, max_member_bytes: int,
               budget: list[int]) -> dict[str, tuple[str, str]]:
    """Return `{rId: (type_uri, resolved_target)}` for a `.rels` file, or `{}` if absent."""
    if rels_path not in zf.namelist():
        return {}
    root = _parse_xml(_read_member(zf, rels_path, max_member_bytes=max_member_bytes, budget=budget))
    out: dict[str, tuple[str, str]] = {}
    for el in root:
        if _local(el.tag) != "Relationship":
            continue
        rid = _attr(el, "Id")
        target = _attr(el, "Target")
        if rid and target and _attr(el, "TargetMode").lower() != "external":
            out[rid] = (_attr(el, "Type"), _resolve_rel(base_dir, target))
    return out


# ---- PDF -------------------------------------------------------------------

def _extract_pdf(path: str, name: str, *, max_chars: int, max_pdf_pages: int) -> dict:
    import pypdf

    try:  # pypdf raises all kinds of errors on a malformed file: each is "this PDF is bad"
        reader = pypdf.PdfReader(path)
    except Exception as e:
        return _res(name, "pdf", error=f"PDF 文件损坏或无法解析（{type(e).__name__}）")

    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                return _res(name, "pdf", error="PDF 已加密，无法读取")
        except Exception:
            return _res(name, "pdf", error="PDF 已加密，无法读取")

    try:
        n_pages = len(reader.pages)
    except Exception as e:
        return _res(name, "pdf", error=f"PDF 文件损坏或无法解析（{type(e).__name__}）")

    if n_pages == 0:
        return _res(name, "pdf", pages=0, error="PDF 没有页面内容")

    limit_pages = min(n_pages, max_pdf_pages) if max_pdf_pages > 0 else n_pages
    chunks: list[str] = []
    acc_len = 0
    non_ws = 0
    page_errors = 0
    truncated = n_pages > limit_pages
    cut_early = False

    for idx in range(limit_pages):
        try:
            raw_page = reader.pages[idx].extract_text() or ""
        except Exception:
            page_errors += 1
            continue
        cleaned = _clean_text(raw_page)
        if cleaned:
            non_ws += len(re.sub(r"\s+", "", cleaned))
            part = f"第 {idx + 1} 页\n{cleaned}" if n_pages > 1 else cleaned
            chunks.append(part)
            acc_len += len(part) + 2
            if max_chars > 0 and acc_len >= max_chars + 256:
                truncated = True
                cut_early = True
                break

    if page_errors == limit_pages and not chunks:
        return _res(name, "pdf", pages=n_pages, error="PDF 页面内容无法解析")

    n_read = min(limit_pages, n_pages)
    is_scan = not cut_early and (non_ws == 0 or non_ws < max(5, n_read * 6))
    if is_scan:
        return _res(
            name, "pdf", pages=n_pages, scan=True,
            error=f"PDF 共 {n_pages} 页，几乎没有可提取文字（可能是扫描件或纯图片，暂不支持 OCR）",
        )

    text = "\n\n".join(chunks)
    text, cut = _clip_text(text, max_chars)
    return _res(name, "pdf", pages=n_pages, text=text, truncated=truncated or cut)


# ---- DOCX ------------------------------------------------------------------

def _docx_inline_text(node: ET.Element, out: list[str]) -> None:
    """Collect visible text from a Word paragraph or inline container (skipping deletions & field codes)."""
    for child in node:
        tag = _local(child.tag)
        if tag in ("del", "instrText", "pPr", "rPr", "Fallback", "fldChar", "bookmarkStart", "bookmarkEnd"):
            continue
        if tag == "t":
            if child.text:
                out.append(child.text)
        elif tag == "tab":
            out.append("\t")
        elif tag in ("br", "cr"):
            out.append("\n")
        elif tag == "AlternateContent":
            choice = next((c for c in child if _local(c.tag) == "Choice"), None)
            if choice is not None:
                _docx_inline_text(choice, out)
        else:
            _docx_inline_text(child, out)


def _docx_para_line(p: ET.Element) -> str:
    parts: list[str] = []
    _docx_inline_text(p, parts)
    raw = "".join(parts)
    text = "\n".join(ln.strip() for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    if not text:
        return ""
    ppr = next((c for c in p if _local(c.tag) == "pPr"), None)
    if ppr is not None and any(_local(c.tag) == "numPr" for c in ppr):
        if not re.match(r"^(?:[-•·*▪▸]|\d+[.、)）])\s*", text):
            text = f"- {text}"
    return text


def _docx_cell_text(tc: ET.Element) -> str:
    lines: list[str] = []
    for child in tc:
        tag = _local(child.tag)
        if tag == "p":
            ln = _docx_para_line(child)
            if ln:
                lines.append(" ".join(ln.split()))
        elif tag == "tbl":
            lines.extend(_docx_table_lines(child))
    return " ".join(lines).strip()


def _docx_table_lines(tbl: ET.Element) -> list[str]:
    rows: list[str] = []
    for child in tbl:
        if _local(child.tag) != "tr":
            continue
        cells = [_docx_cell_text(c) for c in child if _local(c.tag) == "tc"]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            rows.append(" | ".join(cells))
    return rows


def _docx_is_heading(p: ET.Element) -> bool:
    ppr = next((c for c in p if _local(c.tag) == "pPr"), None)
    if ppr is None:
        return False
    ps = next((c for c in ppr if _local(c.tag) == "pStyle"), None)
    val = (_attr(ps, "val") if ps is not None else "").lower()
    return "heading" in val or "title" in val or "标题" in val


def _docx_block_lines(container: ET.Element, out: list[str]) -> None:
    for child in container:
        tag = _local(child.tag)
        if tag == "p":
            ln = _docx_para_line(child)
            if ln:
                if _docx_is_heading(child) and out and out[-1] != "":
                    out.append("")
                out.append(ln)
        elif tag == "tbl":
            rows = _docx_table_lines(child)
            if rows:
                out.extend(rows)
        elif tag == "sdt":
            content = next((c for c in child if _local(c.tag) == "sdtContent"), None)
            if content is not None:
                _docx_block_lines(content, out)


def _extract_docx(path: str, name: str, *, max_chars: int, max_member_bytes: int,
                  max_total_uncompressed: int) -> dict:
    budget = [max_total_uncompressed]
    with _open_safe_zip(path, max_total_uncompressed=max_total_uncompressed) as zf:
        raw = _read_member(zf, "word/document.xml", max_member_bytes=max_member_bytes, budget=budget)
    root = _parse_xml(raw)
    body = next((c for c in root if _local(c.tag) == "body"), None)
    if body is None:
        return _res(name, "docx", error="无效的 .docx 文件（缺少正文节点）")
    lines: list[str] = []
    _docx_block_lines(body, lines)
    text = _clean_text("\n".join(lines))
    if not text:
        return _res(name, "docx", error="文档没有可提取的文字内容")
    text, cut = _clip_text(text, max_chars)
    return _res(name, "docx", text=text, truncated=cut)


# ---- PPTX ------------------------------------------------------------------

def _pptx_para_text(p: ET.Element) -> str:
    parts: list[str] = []
    for child in p:
        tag = _local(child.tag)
        if tag in ("r", "fld"):
            for sub in child:
                if _local(sub.tag) == "t" and sub.text:
                    parts.append(sub.text)
        elif tag == "br":
            parts.append("\n")
        elif tag == "t" and child.text:
            parts.append(child.text)
    return " ".join("".join(parts).split()).strip()


def _pptx_txbody_lines(txbody: ET.Element) -> list[str]:
    return [ln for c in txbody if _local(c.tag) == "p" and (ln := _pptx_para_text(c))]


def _pptx_table_lines(tbl: ET.Element) -> list[str]:
    rows: list[str] = []
    for tr in tbl:
        if _local(tr.tag) != "tr":
            continue
        cells = []
        for tc in tr:
            if _local(tc.tag) != "tc":
                continue
            tx = next((c for c in tc if _local(c.tag) == "txBody"), None)
            cells.append(" ".join(_pptx_txbody_lines(tx)) if tx is not None else "")
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            rows.append(" | ".join(cells))
    return rows


def _pptx_placeholder_type(sp: ET.Element) -> str:
    nv = next((c for c in sp if _local(c.tag) == "nvSpPr"), None)
    if nv is None:
        return ""
    nvpr = next((c for c in nv if _local(c.tag) == "nvPr"), None)
    if nvpr is None:
        return ""
    ph = next((c for c in nvpr if _local(c.tag) == "ph"), None)
    return _attr(ph, "type") if ph is not None else ""


def _pptx_tree_lines(node: ET.Element, out: list[str], *, notes: bool = False) -> None:
    for child in node:
        tag = _local(child.tag)
        if tag == "Fallback":
            continue
        if tag == "AlternateContent":
            choice = next((c for c in child if _local(c.tag) == "Choice"), None)
            if choice is not None:
                _pptx_tree_lines(choice, out, notes=notes)
        elif tag == "sp":
            if notes and _pptx_placeholder_type(child) in _SKIP_NOTES_PH:
                continue
            tx = next((c for c in child if _local(c.tag) == "txBody"), None)
            if tx is not None:
                out.extend(_pptx_txbody_lines(tx))
        elif tag == "grpSp":
            _pptx_tree_lines(child, out, notes=notes)
        elif tag == "graphicFrame":
            for el in child.iter():
                if _local(el.tag) == "tbl":
                    out.extend(_pptx_table_lines(el))


def _pptx_slide_paths(zf: zipfile.ZipFile, *, max_member_bytes: int, budget: list[int]) -> list[str]:
    """Slide XML paths in true presentation order (`presentation.xml`), falling back to slideN.xml order."""
    names = set(zf.namelist())
    ordered: list[str] = []
    if "ppt/presentation.xml" in names:
        pres = _parse_xml(_read_member(zf, "ppt/presentation.xml", max_member_bytes=max_member_bytes, budget=budget))
        rels = _read_rels(zf, "ppt/_rels/presentation.xml.rels", "ppt",
                          max_member_bytes=max_member_bytes, budget=budget)
        for el in pres.iter():
            if _local(el.tag) != "sldId":
                continue
            rid = _rel_id(el)
            if rid in rels and rels[rid][1] in names:
                ordered.append(rels[rid][1])
    if ordered:
        return ordered
    numbered = []
    for n in names:
        if m := _SLIDE_NUM_RE.match(n):
            numbered.append((int(m.group(1)), n))
    return [n for _, n in sorted(numbered)]


def _extract_pptx(path: str, name: str, *, max_chars: int, max_member_bytes: int,
                  max_total_uncompressed: int) -> dict:
    budget = [max_total_uncompressed]
    with _open_safe_zip(path, max_total_uncompressed=max_total_uncompressed) as zf:
        slide_paths = _pptx_slide_paths(zf, max_member_bytes=max_member_bytes, budget=budget)
        if not slide_paths:
            return _res(name, "pptx", slides=0, error="PPT 没有可读取的幻灯片")
        all_names = set(zf.namelist())
        sections: list[str] = []
        acc_len = 0
        truncated = False
        for i, spath in enumerate(slide_paths, 1):
            sroot = _parse_xml(_read_member(zf, spath, max_member_bytes=max_member_bytes, budget=budget))
            slide_lines: list[str] = []
            for el in sroot.iter():
                if _local(el.tag) == "spTree":
                    _pptx_tree_lines(el, slide_lines, notes=False)
                    break

            notes_lines: list[str] = []
            sdir, sfile = posixpath.split(spath)
            rels_path = posixpath.join(sdir, "_rels", sfile + ".rels")
            notes_target = ""
            if rels_path in all_names:
                rels = _read_rels(zf, rels_path, sdir, max_member_bytes=max_member_bytes, budget=budget)
                for rtype, target in rels.values():
                    if rtype.endswith("/notesSlide") and target in all_names:
                        notes_target = target
                        break
            if notes_target:
                nroot = _parse_xml(_read_member(zf, notes_target, max_member_bytes=max_member_bytes, budget=budget))
                for el in nroot.iter():
                    if _local(el.tag) == "spTree":
                        _pptx_tree_lines(el, notes_lines, notes=True)
                        break

            if slide_lines or notes_lines:
                body = list(slide_lines)
                if notes_lines:
                    notes_text = "\n".join(notes_lines)
                    body.append(f"备注：{notes_text}" if len(notes_lines) == 1 else f"备注：\n{notes_text}")
                sec = f"第 {i} 页\n" + "\n".join(body)
                sections.append(sec)
                acc_len += len(sec) + 2
                if max_chars > 0 and acc_len >= max_chars + 256:
                    truncated = True
                    break

    if not sections:
        return _res(name, "pptx", slides=len(slide_paths),
                    error=f"PPT 共 {len(slide_paths)} 页，没有可提取的文字内容（可能是纯图片）")
    text = _clean_text("\n\n".join(sections))
    text, cut = _clip_text(text, max_chars)
    return _res(name, "pptx", slides=len(slide_paths), text=text, truncated=truncated or cut)


# ---- XLSX ------------------------------------------------------------------

def _col_index(ref: str) -> int | None:
    """Convert an Excel cell reference like 'C5' or 'AA12' to a 0-based column index."""
    m = _COL_RE.match(ref or "")
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _xlsx_rich_text(elem: ET.Element) -> str:
    """Extract text from a `<si>` or `<is>` node (direct `<t>` or rich `<r><t>`, skipping `<rPh>`)."""
    parts: list[str] = []
    for child in elem:
        tag = _local(child.tag)
        if tag == "t" and child.text:
            parts.append(child.text)
        elif tag == "r":
            for sub in child:
                if _local(sub.tag) == "t" and sub.text:
                    parts.append(sub.text)
    return "".join(parts)


def _xlsx_shared_strings(zf: zipfile.ZipFile, *, max_member_bytes: int, budget: list[int]) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = _parse_xml(_read_member(zf, "xl/sharedStrings.xml", max_member_bytes=max_member_bytes, budget=budget))
    return [_xlsx_rich_text(el) for el in root if _local(el.tag) == "si"]


_FMT_LITERAL_RE = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')  # quoted text, escaped chars, [colors] / [$-locale]


def _custom_date_kind(code: str) -> bool | None:
    """A custom number format (`yyyy-mm-dd`, `m/d/yy h:mm`, `yyyy"年"m"月"d"日"`): True for date + time, False
    for a date, None when it is not a date. Most real files (and every library writer) store dates this way,
    not as the built-in ids."""
    bare = _FMT_LITERAL_RE.sub("", code or "").lower()
    if not re.search(r"[yd]", bare):  # `m` alone is ambiguous (minutes, or `mm:ss`): not a date
        return None
    return bool(re.search(r"[hs]", bare))


def _xlsx_date_styles(zf: zipfile.ZipFile, *, max_member_bytes: int, budget: list[int]) -> dict[int, bool]:
    """Map cell style index `s` -> True (datetime) / False (date) for date formats, built-in or custom."""
    if "xl/styles.xml" not in zf.namelist():
        return {}
    try:
        root = _parse_xml(_read_member(zf, "xl/styles.xml", max_member_bytes=max_member_bytes, budget=budget))
    except _ExtractError:
        return {}
    custom: dict[int, bool] = {}
    fmts = next((c for c in root if _local(c.tag) == "numFmts"), None)
    for nf in (c for c in (fmts if fmts is not None else ()) if _local(c.tag) == "numFmt"):
        try:
            fid = int(_attr(nf, "numFmtId", "-1"))
        except ValueError:
            continue
        if (kind := _custom_date_kind(_attr(nf, "formatCode", ""))) is not None:
            custom[fid] = kind
    xfs = next((c for c in root if _local(c.tag) == "cellXfs"), None)
    if xfs is None:
        return {}
    out: dict[int, bool] = {}
    for idx, xf in enumerate(c for c in xfs if _local(c.tag) == "xf"):
        try:
            fid = int(_attr(xf, "numFmtId", "-1"))
        except ValueError:
            continue
        if fid in custom:
            out[idx] = custom[fid]
        elif fid in _DATE_FMT_IDS:
            out[idx] = fid in _DATETIME_FMT_IDS
    return out


def _fmt_excel_date(raw_val: str, *, with_time: bool, date1904: bool) -> str | None:
    try:
        serial = float(raw_val)
    except ValueError:
        return None
    if not (1 <= serial <= 2958465):  # valid Excel date range (~1900..9999)
        return None
    base = datetime.datetime(1904, 1, 1) if date1904 else datetime.datetime(1899, 12, 30)
    dt = base + datetime.timedelta(days=serial)
    return dt.strftime("%Y-%m-%d %H:%M") if with_time else dt.strftime("%Y-%m-%d")


def _xlsx_sheets(zf: zipfile.ZipFile, *, max_member_bytes: int, budget: list[int]) -> tuple[list[tuple[str, str]], bool]:
    """Return `([(sheet_name, xml_path), ...], date1904)` in workbook order."""
    names = set(zf.namelist())
    date1904 = False
    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names:
        wb = _parse_xml(_read_member(zf, "xl/workbook.xml", max_member_bytes=max_member_bytes, budget=budget))
        rels = _read_rels(zf, "xl/_rels/workbook.xml.rels", "xl",
                          max_member_bytes=max_member_bytes, budget=budget)
        for el in wb.iter():
            tag = _local(el.tag)
            if tag == "workbookPr" and _attr(el, "date1904") in ("1", "true", "True"):
                date1904 = True
            elif tag == "sheet":
                sname = _attr(el, "name") or "Sheet"
                rid = _rel_id(el)
                if rid in rels and rels[rid][1] in names:
                    sheets.append((sname, rels[rid][1]))
    if sheets:
        return sheets, date1904
    numbered = []
    for n in names:
        if m := _SHEET_NUM_RE.match(n):
            numbered.append((int(m.group(1)), n))
    return [(f"Sheet{i}", p) for i, p in sorted(numbered)], date1904


def _xlsx_cell_value(cell: ET.Element, shared: list[str], date_styles: dict[int, bool], date1904: bool) -> str:
    ctype = _attr(cell, "t")
    if ctype == "inlineStr":
        is_node = next((c for c in cell if _local(c.tag) == "is"), None)
        val = _xlsx_rich_text(is_node) if is_node is not None else ""
    else:
        v_node = next((c for c in cell if _local(c.tag) == "v"), None)
        raw = v_node.text if v_node is not None and v_node.text is not None else ""
        if ctype == "s":
            try:
                idx = int(raw)
                val = shared[idx] if 0 <= idx < len(shared) else ""
            except ValueError:
                val = ""
        elif ctype == "b":
            val = "TRUE" if raw == "1" else "FALSE" if raw == "0" else raw
        elif ctype in ("str", "e"):
            val = raw
        else:
            val = raw
            style_s = _attr(cell, "s")
            if raw and style_s.isdigit() and int(style_s) in date_styles:
                if fmt := _fmt_excel_date(raw, with_time=date_styles[int(style_s)], date1904=date1904):
                    val = fmt
    return " ".join(val.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").split())


def _extract_xlsx(path: str, name: str, *, max_chars: int, max_member_bytes: int,
                  max_total_uncompressed: int, max_rows: int, max_cols: int, max_sheets: int) -> dict:
    budget = [max_total_uncompressed]
    with _open_safe_zip(path, max_total_uncompressed=max_total_uncompressed) as zf:
        sheets, date1904 = _xlsx_sheets(zf, max_member_bytes=max_member_bytes, budget=budget)
        if not sheets:
            return _res(name, "xlsx", sheets=0, error="表格没有可读取的工作表")
        shared = _xlsx_shared_strings(zf, max_member_bytes=max_member_bytes, budget=budget)
        date_styles = _xlsx_date_styles(zf, max_member_bytes=max_member_bytes, budget=budget)

        total_sheets = len(sheets)
        truncated = total_sheets > max_sheets > 0
        chosen = sheets[:max_sheets] if max_sheets > 0 else sheets
        sections: list[str] = []
        acc_len = 0

        for sname, spath in chosen:
            sroot = _parse_xml(_read_member(zf, spath, max_member_bytes=max_member_bytes, budget=budget))
            sdata = next((c for c in sroot if _local(c.tag) == "sheetData"), None)
            if sdata is None:
                continue
            row_lines: list[str] = []
            rows_cut = False
            cols_cut = False
            for row_el in sdata:
                if _local(row_el.tag) != "row":
                    continue
                vals: dict[int, str] = {}
                next_col = 0
                for cell in row_el:
                    if _local(cell.tag) != "c":
                        continue
                    cidx = _col_index(_attr(cell, "r"))
                    if cidx is None:
                        cidx = next_col
                    next_col = cidx + 1
                    if max_cols > 0 and cidx >= max_cols:
                        cols_cut = True
                        continue
                    v = _xlsx_cell_value(cell, shared, date_styles, date1904)
                    if v:
                        vals[cidx] = v
                if not vals:
                    continue
                if max_rows > 0 and len(row_lines) >= max_rows:
                    rows_cut = True
                    break
                width = max(vals) + 1
                row_lines.append(" | ".join(vals.get(i, "") for i in range(width)))
            if not row_lines:
                continue
            if rows_cut or cols_cut:
                truncated = True
            notes = []
            if cols_cut:
                notes.append(f"仅前 {max_cols} 列")
            if rows_cut:
                notes.append(f"仅前 {max_rows} 行")
            hdr = f"工作表：{sname}" + (f"（{'，'.join(notes)}）" if notes else "")
            sec = hdr + "\n" + "\n".join(row_lines)
            sections.append(sec)
            acc_len += len(sec) + 2
            if max_chars > 0 and acc_len >= max_chars + 256:
                truncated = True
                break

    if not sections:
        return _res(name, "xlsx", sheets=total_sheets, error="表格没有可提取的数据")
    if total_sheets > len(chosen):
        sections.append(f"（其余 {total_sheets - len(chosen)} 个工作表已省略）")
    text = _clean_text("\n\n".join(sections))
    text, cut = _clip_text(text, max_chars)
    return _res(name, "xlsx", sheets=total_sheets, text=text, truncated=truncated or cut)


# ---- Legacy .doc / .rtf (macOS textutil, Linux soffice / antiword / unrtf) -

_UNRTF_DIVIDER_RE = re.compile(r"^-{5,}$")


def _strip_unrtf_header(text: str) -> str:
    """Strip leading `### ...` metadata lines (and divider) emitted by `unrtf --text`."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    saw_meta = False
    while idx < len(lines):
        stripped = lines[idx].strip()
        if stripped.startswith("###"):
            saw_meta = True
            idx += 1
        elif saw_meta and not stripped:
            idx += 1
        elif saw_meta and _UNRTF_DIVIDER_RE.match(stripped):
            idx += 1
            break
        else:
            break
    return "\n".join(lines[idx:])


def _finalize_legacy_text(name: str, kind: str, raw_text: str, max_chars: int) -> dict:
    text = _clean_text(raw_text)
    if not text:
        return _res(name, kind, error="文档没有可提取的文字内容")
    text, cut = _clip_text(text, max_chars)
    return _res(name, kind, text=text, truncated=cut)


def _utf8_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    effective = (env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or "").strip()
    if not effective or effective.upper() in ("C", "POSIX"):
        env["LC_ALL"] = "C.UTF-8"
        env["LANG"] = "C.UTF-8"
    return env


def _run_legacy_cmd(
    cmd: list[str],
    name: str,
    kind: str,
    timeout: float,
    *,
    tool_label: str,
) -> tuple[subprocess.CompletedProcess | None, dict | None]:
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=_utf8_subprocess_env(),
        )
    except OSError as e:
        return None, _res(name, kind, error=f"调用 {tool_label} 失败：{e}")
    try:
        stdout, stderr = proc.communicate(timeout=float(timeout))
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            try:
                proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return None, _res(name, kind, error=f"转换 .{kind} 文档超时（超过 {timeout:g} 秒）")
    except OSError as e:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        return None, _res(name, kind, error=f"调用 {tool_label} 失败：{e}")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr), None


def _extract_via_soffice(
    tool: str,
    abspath: str,
    name: str,
    kind: str,
    *,
    max_chars: int,
    timeout: float,
) -> dict:
    with tempfile.TemporaryDirectory(prefix="wxbot_doc_") as tmpdir:
        profile_uri = pathlib.Path(tmpdir, "profile").as_uri()
        cmd = [
            tool,
            f"-env:UserInstallation={profile_uri}",
            "--headless",
            "--convert-to",
            "txt:Text (encoded):UTF8",
            "--outdir",
            tmpdir,
            abspath,
        ]
        proc, err_res = _run_legacy_cmd(cmd, name, kind, timeout, tool_label=os.path.basename(tool))
        if err_res is not None:
            return err_res
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            return _res(name, kind, error=f"无法解析 .{kind} 文档" + (f"（{err[:120]}）" if err else ""))
        stem = os.path.splitext(os.path.basename(abspath))[0]
        txt_path = os.path.join(tmpdir, f"{stem}.txt")
        if not os.path.isfile(txt_path):
            txts = sorted(
                os.path.join(tmpdir, fn)
                for fn in os.listdir(tmpdir)
                if fn.lower().endswith(".txt") and os.path.isfile(os.path.join(tmpdir, fn))
            )
            txt_path = txts[0] if txts else ""
        if not txt_path:
            detail = err or proc.stdout.decode("utf-8", errors="replace").strip()
            return _res(name, kind, error=f"无法解析 .{kind} 文档" + (f"（{detail[:120]}）" if detail else ""))
        with open(txt_path, "rb") as f:
            out = f.read().decode("utf-8-sig", errors="replace")
    return _finalize_legacy_text(name, kind, out, max_chars)


def _extract_via_stdout(
    cmd: list[str],
    name: str,
    kind: str,
    *,
    max_chars: int,
    timeout: float,
    tool_label: str,
    postprocess=None,
) -> dict:
    proc, err_res = _run_legacy_cmd(cmd, name, kind, timeout, tool_label=tool_label)
    if err_res is not None:
        return err_res
    out = proc.stdout.decode("utf-8-sig", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return _res(name, kind, error=f"无法解析 .{kind} 文档" + (f"（{err[:120]}）" if err else ""))
    if postprocess is not None:
        out = postprocess(out)
    if not out.strip() and err:
        return _res(name, kind, error=f"无法解析 .{kind} 文档（{err[:120]}）")
    return _finalize_legacy_text(name, kind, out, max_chars)


def _extract_textutil(path: str, name: str, kind: str, *, max_chars: int, max_member_bytes: int,
                      max_total_uncompressed: int, timeout: float) -> dict:
    # Real-world .doc exports are occasionally renamed .docx or .rtf; handle those cleanly first.
    with open(path, "rb") as f:
        head = f.read(16)
    if kind == "doc" and head.startswith(_ZIP_MAGIC):
        res = _extract_docx(path, name, max_chars=max_chars, max_member_bytes=max_member_bytes,
                            max_total_uncompressed=max_total_uncompressed)
        res["kind"] = "doc"
        return res
    fmt = "rtf" if kind == "rtf" or head.lstrip().startswith(b"{\\rtf") else "doc"
    abspath = os.path.abspath(path)

    tool = shutil.which("textutil") or ("/usr/bin/textutil" if os.path.isfile("/usr/bin/textutil") else None)
    if tool:
        return _extract_via_stdout(
            [tool, "-format", fmt, "-convert", "txt", "-stdout", abspath],
            name, kind, max_chars=max_chars, timeout=timeout, tool_label="textutil",
        )

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        return _extract_via_soffice(soffice, abspath, name, kind, max_chars=max_chars, timeout=timeout)

    if fmt == "doc":
        if antiword := shutil.which("antiword"):
            return _extract_via_stdout(
                [antiword, "-m", "UTF-8.txt", abspath],
                name, kind, max_chars=max_chars, timeout=timeout, tool_label="antiword",
            )
        if catdoc := shutil.which("catdoc"):
            return _extract_via_stdout(
                [catdoc, "-d", "utf-8", abspath],
                name, kind, max_chars=max_chars, timeout=timeout, tool_label="catdoc",
            )
    elif fmt == "rtf":
        if unrtf := shutil.which("unrtf"):
            return _extract_via_stdout(
                [unrtf, "--text", "--nopict", abspath],
                name, kind, max_chars=max_chars, timeout=timeout, tool_label="unrtf",
                postprocess=_strip_unrtf_header,
            )
        if catdoc := shutil.which("catdoc"):
            return _extract_via_stdout(
                [catdoc, "-d", "utf-8", abspath],
                name, kind, max_chars=max_chars, timeout=timeout, tool_label="catdoc",
            )

    return _res(
        name, kind,
        error="当前系统不支持读取旧版 .doc / .rtf（macOS 需要 textutil，Linux 请安装 libreoffice，或安装 antiword / catdoc / unrtf）",
    )


# ---- Plain text (.txt / .md / .csv) ----------------------------------------

def _decode_plain(raw: bytes) -> str:
    """Decode UTF-8 (with or without BOM), UTF-16 BOM, then GB18030; reject obvious binary files."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if b"\x00" in raw[:8192]:
        raise _ExtractError("文件内容像是二进制数据，无法按纯文本读取")
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_plain(path: str, name: str, kind: str, *, max_bytes: int, max_chars: int) -> dict:
    with open(path, "rb") as f:
        raw = f.read(max_bytes + 1 if max_bytes > 0 else -1)
    if max_bytes > 0 and len(raw) > max_bytes:
        return _res(name, kind, error=f"文件过大，超过上限 {format_size(max_bytes)}")
    if not raw:
        return _res(name, kind, error="文件内容为空")
    text = _clean_text(_decode_plain(raw))
    if not text:
        return _res(name, kind, error="文件内容为空")
    text, cut = _clip_text(text, max_chars)
    return _res(name, kind, text=text, truncated=cut)


# ---- public entry point ----------------------------------------------------

def extract(
    path: str,
    *,
    name: str | None = None,
    ext: str | None = None,
    max_bytes: int = 20_000_000,
    max_chars: int = 100_000,
    max_member_bytes: int = 30_000_000,
    max_total_uncompressed: int = 80_000_000,
    max_pdf_pages: int = 200,
    max_xlsx_rows: int = 200,
    max_xlsx_cols: int = 30,
    max_xlsx_sheets: int = 20,
    textutil_timeout: float = 15.0,
) -> dict:
    """Extract readable text from `path`. Never raises: errors return in `result['error']`."""
    display = (name or "").strip() or os.path.basename(path or "") or "未命名文件"
    kind = kind_for(display, ext or "")
    if not kind and path:
        kind = kind_for(os.path.basename(path))

    if kind in UNSUPPORTED_LEGACY:
        return _res(display, kind, error=UNSUPPORTED_LEGACY[kind])
    if kind not in SUPPORTED_KINDS:
        return _res(display, kind, error=f"暂不支持 .{kind} 文件格式" if kind else "未知文件格式")

    if not path or not os.path.isfile(path):
        return _res(display, kind, error="文件不存在或无法读取")
    try:
        size = os.path.getsize(path)
    except OSError:
        return _res(display, kind, error="文件无法访问")
    if max_bytes > 0 and size > max_bytes:
        return _res(display, kind, error=f"文件过大（{format_size(size)}，超过上限 {format_size(max_bytes)}）")

    try:
        if kind == "pdf":
            return _extract_pdf(path, display, max_chars=max_chars, max_pdf_pages=max_pdf_pages)
        if kind == "docx":
            return _extract_docx(path, display, max_chars=max_chars,
                                 max_member_bytes=max_member_bytes,
                                 max_total_uncompressed=max_total_uncompressed)
        if kind == "pptx":
            return _extract_pptx(path, display, max_chars=max_chars,
                                 max_member_bytes=max_member_bytes,
                                 max_total_uncompressed=max_total_uncompressed)
        if kind == "xlsx":
            return _extract_xlsx(path, display, max_chars=max_chars,
                                 max_member_bytes=max_member_bytes,
                                 max_total_uncompressed=max_total_uncompressed,
                                 max_rows=max_xlsx_rows, max_cols=max_xlsx_cols, max_sheets=max_xlsx_sheets)
        if kind in ("doc", "rtf"):
            return _extract_textutil(path, display, kind, max_chars=max_chars,
                                     max_member_bytes=max_member_bytes,
                                     max_total_uncompressed=max_total_uncompressed,
                                     timeout=textutil_timeout)
        return _extract_plain(path, display, kind, max_bytes=max_bytes, max_chars=max_chars)
    except _ExtractError as e:
        return _res(display, kind, error=str(e))
    except Exception as e:  # not a known way for a file to be bad: keep the trace, it may be a bug here
        log(f"docs: extract {display[:60]!r} failed:\n{traceback.format_exc().rstrip()}")
        return _res(display, kind, error=f"读取文件失败：{type(e).__name__}: {e}"[:200])
