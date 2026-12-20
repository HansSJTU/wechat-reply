"""Offline tests for document extraction (wxbot/media/docs.py), WeChat file location/caching/summary/tool
(wxbot/features/files.py), appattach parsing (wxbot/transport/local/source.py), understand.py rendering, pipeline & chat_view."""
import datetime
import hashlib
import json
import os
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pypdf
from fake_transport import fake_transport
from helpers import close_panel_store

from panel.api import config as config_api
from panel.api import shared
from wxbot.app.pipeline import Pipeline
from wxbot.app.understand import format_file, understand
from wxbot.core import config as cfg_mod
from wxbot.core.paths import ROOT
from wxbot.core.store import Store
from wxbot.features import files
from wxbot.infra import llm, runtime
from wxbot.media import docs
from wxbot.transport.local.source import Source

# ---- Minimal in-code document fixture builders (100% offline) ---------------

def _pdf_escape(text: str) -> bytes:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")


def _make_pdf(path: str, pages: list[str], *, password: str = "") -> str:
    """Build a minimal valid PDF 1.4 directly in bytes (optionally encrypted via pypdf)."""
    objs: list[bytes] = []
    page_ids = []
    # Object 1: Catalog, Object 2: Pages, Object 3: Font
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"")  # placeholder for Pages
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for text in pages:
        content_id = len(objs) + 1
        lines = text.splitlines() if text else []
        cmds = [b"BT /F1 12 Tf 72 720 Td"]
        for i, ln in enumerate(lines):
            if i > 0:
                cmds.append(b"0 -16 Td")
            cmds.append(b"(" + _pdf_escape(ln) + b") Tj")
        cmds.append(b"ET")
        stream = b"\n".join(cmds) if lines else b""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        page_id = len(objs) + 1
        page_ids.append(page_id)
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()

    if not password:
        with open(path, "wb") as f:
            f.write(out)
        return path

    raw_p = path + ".plain.pdf"
    with open(raw_p, "wb") as f:
        f.write(out)
    try:
        reader = pypdf.PdfReader(raw_p)
        writer = pypdf.PdfWriter()
        for pg in reader.pages:
            writer.add_page(pg)
        writer.encrypt(password)
        with open(path, "wb") as f:
            writer.write(f)
    finally:
        if os.path.exists(raw_p):
            os.unlink(raw_p)
    return path


def _make_zip(path: str, members: dict[str, bytes | str], compress=zipfile.ZIP_DEFLATED) -> str:
    with zipfile.ZipFile(path, "w", compression=compress) as zf:
        for name, data in members.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _make_docx(path: str, body_xml: str) -> str:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    return _make_zip(path, {"word/document.xml": doc_xml})


def _make_pptx(path: str, slides: list[dict], *, order: list[int] | None = None) -> str:
    """slides: [{num, shapes: [...], table: [[...]], notes: '...', include_sldnum: bool}].
    `order`: indices into `slides` for `presentation.xml` ordering (tests non-lexicographical slide order)."""
    order = list(range(len(slides))) if order is None else order
    members: dict[str, str] = {}
    pres_rels = []
    sld_ids = []
    for pos, idx in enumerate(order, 1):
        sl = slides[idx]
        num = sl["num"]
        rid = f"rId{pos}"
        sld_ids.append(f'<p:sldId id="{255 + pos}" r:id="{rid}"/>')
        pres_rels.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            f'Target="slides/slide{num}.xml"/>'
        )
        sp_xml = []
        for para_list in sl.get("shapes") or []:
            ps = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in para_list)
            sp_xml.append(f"<p:sp><p:txBody>{ps}</p:txBody></p:sp>")
        if tbl := sl.get("table"):
            rows = []
            for row in tbl:
                cells = "".join(
                    f"<a:tc><a:txBody><a:p><a:r><a:t>{c}</a:t></a:r></a:p></a:txBody></a:tc>"
                    for c in row
                )
                rows.append(f"<a:tr>{cells}</a:tr>")
            sp_xml.append(f"<p:graphicFrame><a:graphic><a:graphicData><a:tbl>{''.join(rows)}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>")
        if grp := sl.get("group"):
            ps = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in grp)
            sp_xml.append(f"<p:grpSp><p:sp><p:txBody>{ps}</p:txBody></p:sp></p:grpSp>")
        members[f"ppt/slides/slide{num}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f"<p:cSld><p:spTree>{''.join(sp_xml)}</p:spTree></p:cSld></p:sld>"
        )
        if "notes" in sl or sl.get("include_sldnum"):
            nparts = []
            if sl.get("include_sldnum"):
                nparts.append(
                    '<p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
                    f"<p:txBody><a:p><a:r><a:t>{pos}</a:t></a:r></a:p></p:txBody></p:sp>"
                )
            if sl.get("notes"):
                nparts.append(
                    '<p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
                    f"<p:txBody><a:p><a:r><a:t>{sl['notes']}</a:t></a:r></a:p></p:txBody></p:sp>"
                )
            members[f"ppt/notesSlides/notesSlide{num}.xml"] = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree>{''.join(nparts)}</p:spTree></p:cSld></p:notes>"
            )
            members[f"ppt/slides/_rels/slide{num}.xml.rels"] = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
                f'Target="../notesSlides/notesSlide{num}.xml"/></Relationships>'
            )

    members["ppt/presentation.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst></p:presentation>"
    )
    members["ppt/_rels/presentation.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(pres_rels)}</Relationships>"
    )
    return _make_zip(path, members)


def _make_xlsx(path: str, sheets: list[tuple[str, str]], shared_strings: list[str] | None = None,
               styles_xml: str | None = None) -> str:
    """sheets: [(sheet_name, sheetData_inner_xml), ...]."""
    members: dict[str, str] = {}
    wb_sheets = []
    wb_rels = []
    for i, (sname, data_xml) in enumerate(sheets, 1):
        rid = f"rId{i}"
        wb_sheets.append(f'<sheet name="{sname}" sheetId="{i}" r:id="{rid}"/>')
        wb_rels.append(
            f'<Relationship Id="{rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
        )
        members[f"xl/worksheets/sheet{i}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{data_xml}</sheetData></worksheet>"
        )
    members["xl/workbook.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(wb_sheets)}</sheets></workbook>"
    )
    members["xl/_rels/workbook.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(wb_rels)}</Relationships>"
    )
    if shared_strings is not None:
        sis = "".join(s if s.startswith("<si>") else f"<si><t>{s}</t></si>" for s in shared_strings)
        members["xl/sharedStrings.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{sis}</sst>"
        )
    if styles_xml:
        members["xl/styles.xml"] = styles_xml
    return _make_zip(path, members)


# ---- Pure extraction tests (wxbot/media/docs.py) ----------------------------------

class TestDocsExtraction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def p(self, name: str) -> str:
        return os.path.join(self.tmp.name, name)

    def test_pdf_single_and_multipage_and_truncation(self):
        p1 = _make_pdf(self.p("one.pdf"), ["Quarterly summary: revenue grew 25 percent."])
        r1 = docs.extract(p1)
        self.assertEqual(r1["error"], "")
        self.assertEqual((r1["kind"], r1["pages"], r1["truncated"]), ("pdf", 1, False))
        self.assertIn("revenue grew 25 percent", r1["text"])

        p2 = _make_pdf(self.p("multi.pdf"), [
            "Page one executive overview with concrete figures.",
            "Page two budget allocation and milestones.",
        ])
        r2 = docs.extract(p2)
        self.assertEqual(r2["error"], "")
        self.assertEqual(r2["pages"], 2)
        self.assertIn("第 1 页", r2["text"])
        self.assertIn("第 2 页", r2["text"])
        self.assertIn("budget allocation", r2["text"])

        r_cut = docs.extract(p2, max_chars=30)
        self.assertEqual(r_cut["error"], "")
        self.assertTrue(r_cut["truncated"])
        self.assertEqual(len(r_cut["text"]), 30)

    def test_pdf_scan_encrypted_and_malformed(self):
        scan = _make_pdf(self.p("scan.pdf"), ["", "1", "2"])
        rs = docs.extract(scan)
        self.assertEqual(rs["pages"], 3)
        self.assertTrue(rs.get("scan"))
        self.assertIn("扫描件", rs["error"])
        self.assertEqual(rs["text"], "")

        enc = _make_pdf(self.p("secret.pdf"), ["Confidential contract terms"], password="topsecret")
        re_res = docs.extract(enc)
        self.assertIn("已加密", re_res["error"])

        bad = self.p("broken.pdf")
        with open(bad, "wb") as f:
            f.write(b"%PDF-1.4\nnot valid pdf bytes at all")
        rb = docs.extract(bad)
        self.assertTrue(rb["error"])
        self.assertEqual(rb["text"], "")

    def test_docx_paragraphs_lists_tables_tracked_changes_and_sdt(self):
        body = (
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>项目方案</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
            '<w:r><w:t>第一项要点</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>保留</w:t></w:r>'
            '<w:ins><w:r><w:t>新增文字</w:t></w:r></w:ins>'
            '<w:del><w:r><w:t>已删除文字</w:t></w:r></w:del>'
            '<mc:AlternateContent><mc:Choice><w:r><w:t>首选</w:t></w:r></mc:Choice>'
            '<mc:Fallback><w:r><w:t>重复回退</w:t></w:r></mc:Fallback></mc:AlternateContent></w:p>'
            '<w:tbl>'
            '<w:tr><w:tc><w:p><w:r><w:t>科目</w:t></w:r></w:p></w:tc>'
            '<w:tc><w:p><w:r><w:t>金额</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>研发</w:t></w:r></w:p></w:tc>'
            '<w:tc><w:p><w:r><w:t>120万</w:t></w:r></w:p></w:tc></w:tr>'
            '</w:tbl>'
            '<w:sdt><w:sdtContent><w:p><w:r><w:t>控件内结论</w:t></w:r></w:p></w:sdtContent></w:sdt>'
        )
        p = _make_docx(self.p("plan.docx"), body)
        r = docs.extract(p)
        self.assertEqual(r["error"], "")
        self.assertEqual(r["kind"], "docx")
        self.assertIn("项目方案", r["text"])
        self.assertIn("- 第一项要点", r["text"])
        self.assertIn("保留新增文字首选", r["text"])
        self.assertNotIn("已删除文字", r["text"])
        self.assertNotIn("重复回退", r["text"])
        self.assertIn("科目 | 金额", r["text"])
        self.assertIn("研发 | 120万", r["text"])
        self.assertIn("控件内结论", r["text"])

    def test_pptx_slide_order_tables_groups_and_speaker_notes(self):
        slides = [
            {"num": 1, "shapes": [["最后一页总结"]], "include_sldnum": True},  # sldNum alone must not create 备注
            {"num": 2, "shapes": [["封面标题", "副标题"]], "notes": "开场先介绍背景", "include_sldnum": True},
            {"num": 10, "table": [["季度", "增长"], ["Q3", "18%"]], "group": ["组合框说明"]},
        ]
        # True deck order: slide2 -> slide10 -> slide1
        p = _make_pptx(self.p("deck.pptx"), slides, order=[1, 2, 0])
        r = docs.extract(p)
        self.assertEqual(r["error"], "")
        self.assertEqual((r["kind"], r["slides"]), ("pptx", 3))
        i1, i2, i3 = r["text"].index("封面标题"), r["text"].index("季度 | 增长"), r["text"].index("最后一页总结")
        self.assertTrue(i1 < i2 < i3)
        self.assertIn("第 1 页", r["text"])
        self.assertIn("备注：开场先介绍背景", r["text"])
        self.assertIn("组合框说明", r["text"])
        self.assertNotIn("备注：3", r["text"])

    def test_xlsx_shared_inline_numbers_dates_sparse_and_caps(self):
        styles = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>'
        )
        shared = [
            "姓名",
            "<si><r><t>富文本</t></r><r><t>部门</t></r><rPh><t>忽略拼音</t></rPh></si>",
            "金额",
        ]
        sheet1 = (
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>张三</t></is></c>'
            '<c r="C2"><v>4200</v></c><c r="D2" s="1"><v>45292</v></c>'
            '<c r="XFD2"><v>999</v></c></row>'  # far column must be ignored without huge allocation
            '<row r="3"><c r="A3" t="b"><v>1</v></c><c r="B3" t="str"><v>公式文本</v></c></row>'
        )
        sheet2 = "".join(f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, 12))
        p = _make_xlsx(self.p("budget.xlsx"), [("预算表", sheet1), ("明细", sheet2), ("第三页", '<row r="1"><c r="A1"><v>7</v></c></row>')],
                       shared_strings=shared, styles_xml=styles)
        r = docs.extract(p, max_xlsx_rows=5, max_xlsx_cols=5, max_xlsx_sheets=2)
        self.assertEqual(r["error"], "")
        self.assertEqual((r["kind"], r["sheets"], r["truncated"]), ("xlsx", 3, True))
        self.assertIn("工作表：预算表", r["text"])
        self.assertIn("姓名 | 富文本部门 | 金额", r["text"])
        self.assertNotIn("忽略拼音", r["text"])
        self.assertIn("张三 |  | 4200 | 2024-01-01", r["text"])
        self.assertIn("TRUE | 公式文本", r["text"])
        self.assertIn("仅前 5 行", r["text"])
        self.assertIn("其余 1 个工作表已省略", r["text"])

    def test_xlsx_custom_date_formats(self):
        # custom ids (>= 164) are how Excel, WPS and every library store dates; `mm:ss` and money are not dates
        styles = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="4"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
            '<numFmt numFmtId="165" formatCode="yyyy&quot;年&quot;m&quot;月&quot;d&quot;日&quot; h:mm"/>'
            '<numFmt numFmtId="166" formatCode="mm:ss"/>'
            '<numFmt numFmtId="167" formatCode="[$¥-804]#,##0.00;[Red]-#,##0.00"/></numFmts>'
            '<cellXfs count="5"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="165"/>'
            '<xf numFmtId="166"/><xf numFmtId="167"/></cellXfs></styleSheet>'
        )
        row = ('<row r="1"><c r="A1" s="1"><v>46329</v></c><c r="B1" s="2"><v>46329.5</v></c>'
               '<c r="C1" s="3"><v>0.5</v></c><c r="D1" s="4"><v>1234.5</v></c></row>')
        r = docs.extract(_make_xlsx(self.p("dates.xlsx"), [("表", row)], styles_xml=styles))
        self.assertEqual(r["error"], "")
        self.assertIn("2026-11-03 | 2026-11-03 12:00 | 0.5 | 1234.5", r["text"])

    def test_plain_text_utf8_gb18030_and_binary_rejection(self):
        u8 = self.p("notes.md")
        with open(u8, "wb") as f:
            f.write("\ufeff# 周报\r\n完成文档解析功能。\r\n".encode("utf-8"))
        ru = docs.extract(u8)
        self.assertEqual((ru["kind"], ru["error"]), ("md", ""))
        self.assertEqual(ru["text"], "# 周报\n完成文档解析功能。")

        gb = self.p("export.csv")
        with open(gb, "wb") as f:
            f.write("城市,温度\n北京,12度\n".encode("gb18030"))
        rg = docs.extract(gb)
        self.assertEqual((rg["kind"], rg["error"]), ("csv", ""))
        self.assertIn("北京,12度", rg["text"])

        bin_p = self.p("fake.txt")
        with open(bin_p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        rb = docs.extract(bin_p)
        self.assertIn("二进制", rb["error"])

    def test_legacy_rtf_doc_and_unsupported_ppt_xls(self):
        rtf = self.p("memo.rtf")
        with open(rtf, "w", encoding="utf-8") as f:
            f.write(r"{\rtf1\ansi Meeting notes 2026\par Action item: review budget.}")
        if shutil.which("textutil") or os.path.isfile("/usr/bin/textutil"):
            rr = docs.extract(rtf)
            self.assertEqual((rr["kind"], rr["error"]), ("rtf", ""))
            self.assertIn("Meeting notes 2026", rr["text"])
            self.assertIn("review budget", rr["text"])

            bad_doc = self.p("corrupt.doc")
            with open(bad_doc, "wb") as f:
                f.write(b"\x00\x01\x02not a valid doc")
            self.assertTrue(docs.extract(bad_doc)["error"])

        # Renamed .docx with .doc extension is extracted safely via OOXML reader
        disguised = _make_docx(self.p("renamed.doc"), "<w:p><w:r><w:t>其实是DOCX</w:t></w:r></w:p>")
        rd = docs.extract(disguised)
        self.assertEqual((rd["kind"], rd["error"]), ("doc", ""))
        self.assertEqual(rd["text"], "其实是DOCX")

        # Subprocess timeout returns a clean Chinese error and kills process group
        dummy_doc = self.p("slow.doc")
        with open(dummy_doc, "wb") as f:
            f.write(docs._OLE2_MAGIC + b"\x00" * 32)
        killed = []

        class _TimeoutPopen:
            def __init__(self, cmd, **kw):
                self.pid = 42424
                self.returncode = -9
                self.cmd = cmd
                self.kw = kw
                self._timed_out = False

            def communicate(self, timeout=None):
                if not self._timed_out:
                    self._timed_out = True
                    raise subprocess.TimeoutExpired(self.cmd, timeout)
                return b"", b""

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                pass

        with patch.object(docs.subprocess, "Popen", _TimeoutPopen), \
             patch.object(docs.os, "killpg", side_effect=lambda pgid, sig: killed.append((pgid, sig))):
            rt = docs.extract(dummy_doc, textutil_timeout=1)
        self.assertIn("超时", rt["error"])
        self.assertEqual(killed, [(42424, signal.SIGKILL)])

        # Legacy .ppt / .xls explicitly report unsupported
        self.assertIn(".ppt", docs.extract(self.p("old.ppt"))["error"])
        self.assertIn(".xls", docs.extract(self.p("old.xls"))["error"])

    def test_linux_legacy_doc_rtf_fallback_chain(self):
        doc_p = self.p("legacy.doc")
        with open(doc_p, "wb") as f:
            f.write(docs._OLE2_MAGIC + b"\x00" * 32)
        rtf_p = self.p("memo.rtf")
        with open(rtf_p, "w", encoding="utf-8") as f:
            f.write(r"{\rtf1\ansi Meeting notes 2026}")
        rtf_as_doc = self.p("disguised_rtf.doc")
        with open(rtf_as_doc, "w", encoding="utf-8") as f:
            f.write(r"{\rtf1\ansi RTF inside dot doc}")

        real_isfile = os.path.isfile

        def no_textutil_patches(tools: dict[str, str]):
            return (
                patch.object(docs.shutil, "which", side_effect=lambda name: tools.get(name)),
                patch.object(docs.os.path, "isfile", side_effect=lambda p: False if p == "/usr/bin/textutil" else real_isfile(p)),
            )

        def make_fake_popen(handler, *, pid: int = 51515):
            class _FakePopen:
                def __init__(self, cmd, **kw):
                    self.pid = pid
                    self.cmd = cmd
                    self.kw = kw
                    self.returncode = 0
                    self._timed_out = False

                def communicate(self, timeout=None):
                    if self._timed_out:
                        return b"", b""
                    try:
                        res = handler(self.cmd, timeout=timeout, **self.kw)
                    except subprocess.TimeoutExpired:
                        self._timed_out = True
                        raise
                    self.returncode = res.returncode
                    return res.stdout, res.stderr

                def wait(self, timeout=None):
                    return self.returncode

                def kill(self):
                    pass

            return _FakePopen

        # 1. soffice fallback: isolated -env:UserInstallation profile + UTF8 filter + LC_ALL=C.UTF-8 + start_new_session
        seen_cmds = []
        seen_kws = []
        seen_outdirs = []

        def fake_soffice(cmd, **kw):
            seen_cmds.append(cmd)
            seen_kws.append(kw)
            outdir = cmd[cmd.index("--outdir") + 1]
            seen_outdirs.append(outdir)
            stem = os.path.splitext(os.path.basename(cmd[-1]))[0]
            with open(os.path.join(outdir, f"{stem}.txt"), "wb") as f:
                f.write("\ufeff第一季度营收报告：增长 25%。\r\n第二行   \n\n\n第三行\n".encode("utf-8"))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        p_which, p_isfile = no_textutil_patches({"soffice": "/usr/bin/soffice"})
        with p_which, p_isfile, \
             patch.dict(os.environ, {"LANG": "C", "LC_ALL": "", "LC_CTYPE": ""}, clear=False), \
             patch.object(docs.subprocess, "Popen", make_fake_popen(fake_soffice)):
            rs = docs.extract(doc_p)
            rs_cut = docs.extract(doc_p, max_chars=8)
        self.assertEqual((rs["kind"], rs["error"], rs["truncated"]), ("doc", "", False))
        self.assertEqual(rs["text"], "第一季度营收报告：增长 25%。\n第二行\n\n第三行")
        self.assertEqual((rs_cut["truncated"], len(rs_cut["text"])), (True, 8))
        cmd0 = seen_cmds[0]
        self.assertEqual(cmd0[0], "/usr/bin/soffice")
        self.assertTrue(cmd0[1].startswith("-env:UserInstallation=file://"))
        self.assertTrue(cmd0[1].endswith("/profile"))
        self.assertIn("--headless", cmd0)
        self.assertEqual(cmd0[cmd0.index("--convert-to") + 1], "txt:Text (encoded):UTF8")
        self.assertEqual(cmd0[-1], os.path.abspath(doc_p))
        self.assertTrue(seen_kws[0]["start_new_session"])
        self.assertEqual(seen_kws[0]["env"]["LC_ALL"], "C.UTF-8")
        self.assertEqual(seen_kws[0]["env"]["LANG"], "C.UTF-8")
        self.assertFalse(os.path.exists(seen_outdirs[0]))

        # POSIX / unset locale also upgrades to C.UTF-8; existing UTF-8 locale is preserved
        for env_patch, want_lc in (
            ({"LANG": "POSIX", "LC_ALL": "", "LC_CTYPE": ""}, "C.UTF-8"),
            ({"LANG": "", "LC_ALL": "", "LC_CTYPE": ""}, "C.UTF-8"),
            ({"LANG": "zh_CN.UTF-8", "LC_ALL": "", "LC_CTYPE": ""}, ""),
        ):
            with patch.dict(os.environ, env_patch, clear=False):
                env = docs._utf8_subprocess_env()
                self.assertEqual(env.get("LC_ALL", ""), want_lc)

        # libreoffice binary name also works when soffice is absent
        p_which, p_isfile = no_textutil_patches({"libreoffice": "/usr/bin/libreoffice"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_soffice)):
            rl = docs.extract(rtf_p)
        self.assertEqual((rl["kind"], rl["error"]), ("rtf", ""))
        self.assertIn("第一季度营收报告", rl["text"])

        # soffice timeout kills entire process group (killpg SIGKILL), returns Chinese error, and cleans up tmpdir
        timed_out_dirs = []
        killed_pgids = []

        def fake_soffice_timeout(cmd, **kw):
            self.assertTrue(kw["start_new_session"])
            timed_out_dirs.append(cmd[cmd.index("--outdir") + 1])
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        p_which, p_isfile = no_textutil_patches({"soffice": "/usr/bin/soffice"})
        with p_which, p_isfile, \
             patch.object(docs.subprocess, "Popen", make_fake_popen(fake_soffice_timeout, pid=62626)), \
             patch.object(docs.os, "killpg", side_effect=lambda pgid, sig: killed_pgids.append((pgid, sig))):
            rt = docs.extract(doc_p, textutil_timeout=2)
        self.assertIn("超时", rt["error"])
        self.assertIn("2", rt["error"])
        self.assertEqual(killed_pgids, [(62626, signal.SIGKILL)])
        self.assertFalse(os.path.exists(timed_out_dirs[0]))

        # 2. antiword fallback for .doc with explicit UTF-8 mapping (takes precedence over catdoc)
        antiword_cmds = []

        def fake_antiword(cmd, **kw):
            self.assertTrue(kw["start_new_session"])
            antiword_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "旧版 Word 中文正文。\n".encode("utf-8"), b"")

        p_which, p_isfile = no_textutil_patches({"antiword": "/usr/bin/antiword", "catdoc": "/usr/bin/catdoc"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_antiword)):
            ra = docs.extract(doc_p)
        self.assertEqual((ra["kind"], ra["error"], ra["text"]), ("doc", "", "旧版 Word 中文正文。"))
        self.assertEqual(antiword_cmds, [["/usr/bin/antiword", "-m", "UTF-8.txt", os.path.abspath(doc_p)]])

        p_which, p_isfile = no_textutil_patches({"antiword": "/usr/bin/antiword"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_antiword)):
            ra_rtf = docs.extract(rtf_p)  # antiword is .doc-only
        self.assertIn("unrtf", ra_rtf["error"])

        # antiword timeout kills process group
        antiword_killed = []

        def fake_timeout(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        p_which, p_isfile = no_textutil_patches({"antiword": "/usr/bin/antiword"})
        with p_which, p_isfile, \
             patch.object(docs.subprocess, "Popen", make_fake_popen(fake_timeout, pid=73737)), \
             patch.object(docs.os, "killpg", side_effect=lambda pgid, sig: antiword_killed.append((pgid, sig))):
            rat = docs.extract(doc_p, textutil_timeout=3)
        self.assertIn("超时", rat["error"])
        self.assertEqual(antiword_killed, [(73737, signal.SIGKILL)])

        # 2b. catdoc fallback for .doc when soffice and antiword are missing
        catdoc_doc_cmds = []

        def fake_catdoc_doc(cmd, **kw):
            self.assertTrue(kw["start_new_session"])
            catdoc_doc_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "catdoc 提取的旧版 DOC 正文\n".encode("utf-8"), b"")

        p_which, p_isfile = no_textutil_patches({"catdoc": "/usr/bin/catdoc"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_catdoc_doc)):
            rc_doc = docs.extract(doc_p)
        self.assertEqual((rc_doc["kind"], rc_doc["error"], rc_doc["text"]), ("doc", "", "catdoc 提取的旧版 DOC 正文"))
        self.assertEqual(catdoc_doc_cmds, [["/usr/bin/catdoc", "-d", "utf-8", os.path.abspath(doc_p)]])

        # 3. unrtf fallback for .rtf (and RTF-disguised .doc) strips ### metadata headers
        unrtf_cmds = []
        unrtf_out = (
            "### Translation from RTF performed by UnRTF, version 0.21.10\n"
            "### font table contains 2 fonts total\n"
            "### author: 测试作者\n"
            "-----------------\n"
            "会议纪要 2026\n"
            "### 正文里的三级标题\n"
            "预算评审结论。\n"
        ).encode("utf-8")

        def fake_unrtf(cmd, **kw):
            unrtf_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, unrtf_out, b"")

        p_which, p_isfile = no_textutil_patches({"unrtf": "/usr/bin/unrtf"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_unrtf)):
            ru = docs.extract(rtf_p)
            ru_doc = docs.extract(rtf_as_doc)
        self.assertEqual((ru["kind"], ru["error"]), ("rtf", ""))
        self.assertEqual(ru["text"], "会议纪要 2026\n### 正文里的三级标题\n预算评审结论。")
        self.assertNotIn("UnRTF", ru["text"])
        self.assertEqual((ru_doc["kind"], ru_doc["error"]), ("doc", ""))
        self.assertEqual(unrtf_cmds[0], ["/usr/bin/unrtf", "--text", "--nopict", os.path.abspath(rtf_p)])
        self.assertEqual(unrtf_cmds[1], ["/usr/bin/unrtf", "--text", "--nopict", os.path.abspath(rtf_as_doc)])

        # unrtf output with ONLY metadata headers reports empty document cleanly
        header_only = b"### Translation from RTF performed by UnRTF, version 0.21.10\n-----------------\n"
        p_which, p_isfile = no_textutil_patches({"unrtf": "/usr/bin/unrtf"})
        with p_which, p_isfile, patch.object(
            docs.subprocess,
            "Popen",
            make_fake_popen(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, header_only, b"")),
        ):
            re_empty = docs.extract(rtf_p)
        self.assertIn("没有可提取的文字", re_empty["error"])

        # catdoc fallback for .rtf when unrtf is missing
        catdoc_cmds = []

        def fake_catdoc(cmd, **kw):
            catdoc_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "备忘录正文".encode("utf-8"), b"")

        p_which, p_isfile = no_textutil_patches({"catdoc": "/usr/bin/catdoc"})
        with p_which, p_isfile, patch.object(docs.subprocess, "Popen", make_fake_popen(fake_catdoc)):
            rc = docs.extract(rtf_p)
        self.assertEqual((rc["kind"], rc["error"], rc["text"]), ("rtf", "", "备忘录正文"))
        self.assertEqual(catdoc_cmds, [["/usr/bin/catdoc", "-d", "utf-8", os.path.abspath(rtf_p)]])

        # 4. No converter installed returns clear Chinese error mentioning macOS & Linux tools
        p_which, p_isfile = no_textutil_patches({})
        with p_which, p_isfile:
            r_none_doc = docs.extract(doc_p)
            r_none_rtf = docs.extract(rtf_p)
        for res in (r_none_doc, r_none_rtf):
            self.assertEqual(res["text"], "")
            for tok in ("textutil", "libreoffice", "antiword", "catdoc", "unrtf"):
                self.assertIn(tok, res["error"])

    def test_security_guards_oversize_zip_bomb_dtd_ole2_and_malformed(self):
        # Oversize file
        big = self.p("big.txt")
        with open(big, "wb") as f:
            f.write(b"a" * 2000)
        self.assertIn("过大", docs.extract(big, max_bytes=1000)["error"])

        # Zip bomb (high compression ratio: tiny zip, huge decompressed XML)
        bomb = _make_zip(self.p("bomb.docx"), {"word/document.xml": b" " * (2 << 20)})
        self.assertLess(os.path.getsize(bomb), 20_000)
        self.assertIn("过大", docs.extract(bomb, max_total_uncompressed=200_000)["error"])
        self.assertIn("过大", docs.extract(bomb, max_member_bytes=50_000, max_total_uncompressed=4 << 20)["error"])

        # Forged zip headers on disk never escape as exceptions
        forged = self.p("forged.docx")
        raw_zip = bytearray(open(bomb, "rb").read())
        patched = raw_zip.replace(struct.pack("<I", 2 << 20), struct.pack("<I", 10))
        with open(forged, "wb") as f:
            f.write(patched)
        self.assertTrue(docs.extract(forged, max_member_bytes=50_000, max_total_uncompressed=100_000)["error"])

        # Too many zip entries
        many = _make_zip(self.p("many.docx"), {f"f{i}.txt": "x" for i in range(15)})
        with patch.object(docs, "MAX_ZIP_ENTRIES", 10):
            self.assertIn("过多条目", docs.extract(many)["error"])

        # XML DOCTYPE / ENTITY attack
        xxe = _make_zip(
            self.p("xxe.docx"),
            {"word/document.xml": '<!DOCTYPE foo [<!ENTITY x "boom">]><w:document/>'},
        )
        self.assertIn("实体声明", docs.extract(xxe)["error"])

        # Password-protected Office OOXML (OLE2 encrypted wrapper)
        enc_docx = self.p("locked.docx")
        with open(enc_docx, "wb") as f:
            f.write(docs._OLE2_MAGIC + b"\x00" * 64)
        self.assertIn("加密", docs.extract(enc_docx)["error"])

        # Malformed zip & malformed XML never escape
        bad_zip = self.p("bad.docx")
        with open(bad_zip, "wb") as f:
            f.write(b"not a zip file")
        self.assertTrue(docs.extract(bad_zip)["error"])

        bad_xml = _make_zip(self.p("badxml.docx"), {"word/document.xml": "<w:document><unclosed>"})
        self.assertIn("损坏", docs.extract(bad_xml)["error"])

        # Empty / image-only office documents report clear errors rather than blank text
        empty_docx = _make_docx(self.p("empty.docx"), "<w:p/>")
        self.assertIn("没有可提取的文字", docs.extract(empty_docx)["error"])

        empty_pptx = _make_pptx(self.p("imgonly.pptx"), [{"num": 1, "shapes": []}, {"num": 2, "shapes": []}])
        rp = docs.extract(empty_pptx)
        self.assertEqual(rp["slides"], 2)
        self.assertIn("纯图片", rp["error"])

        empty_xlsx = _make_xlsx(self.p("empty.xlsx"), [("空表", "")])
        rx = docs.extract(empty_xlsx)
        self.assertEqual(rx["sheets"], 1)
        self.assertIn("没有可提取的数据", rx["error"])

        # Minimal XLSX without workbook.xml still extracts via sheetN.xml fallback
        min_xlsx = _make_zip(
            self.p("minimal.xlsx"),
            {"xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>最小表格</t></is></c></row></sheetData></worksheet>'},
        )
        rm = docs.extract(min_xlsx)
        self.assertEqual((rm["error"], rm["sheets"]), ("", 1))
        self.assertIn("最小表格", rm["text"])


# ---- WeChat source parsing, file location, understand.py, tool & pipeline ---

class TestWeChatFiles(unittest.TestCase):
    def setUp(self):
        files._files.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.acc = os.path.join(self.tmp.name, "wxid_bot_1234") + os.sep
        self.month = datetime.datetime.now().strftime("%Y-%m")
        self.fdir = os.path.join(self.acc, "msg", "file", self.month)
        os.makedirs(self.fdir, exist_ok=True)
        self.stop_file = os.path.join(self.tmp.name, "STOP")

    def test_appattach_parsing_and_source_build_dir(self):
        src = object.__new__(Source)
        src.acc = self.acc
        src.me = "wxid_bot"
        src.cfg = {}
        src.mode = {"wxid_u": "always"}
        src.contacts = SimpleNamespace(name=lambda u: "张三", by_user={})
        md5 = "0123456789abcdef0123456789abcdef"
        xml = (
            f"<msg><appmsg><title>季度报告.pdf</title><type>6</type>"
            f"<appattach><totallen>348160</totallen><fileext>PDF</fileext></appattach>"
            f"<md5>{md5}</md5></appmsg></msg>"
        )
        parsed = src.appmsg(xml, 6)
        self.assertEqual(parsed["file"], {"name": "季度报告.pdf", "size": 348160, "ext": "pdf", "md5": md5})

        # Fallback ext from title + md5 inside <appattach> + invalid md5 ignored
        xml2 = "<msg><appmsg><title>清单.XLSX</title><type>6</type><appattach><totallen>4096</totallen><md5>not-a-md5</md5></appattach></appmsg></msg>"
        self.assertEqual(src.appmsg(xml2, 6)["file"], {"name": "清单.XLSX", "size": 4096, "ext": "xlsx", "md5": ""})

        # Source.build attaches month & dir under <acc>/msg/file/<YYYY-MM>
        ts = int(datetime.datetime(2026, 11, 15, 10, 0).timestamp())
        row = (7, 700, 49, 1, ts, xml, 0, b"", "", 0)
        ev = src.build("wxid_u", {1: "wxid_u"}, row)
        self.assertEqual(ev["file"]["month"], "2026-11")
        self.assertEqual(ev["file"]["dir"], os.path.join(self.acc, "msg", "file", "2026-11"))

    def test_locate_duplicates_by_size_md5_nfd_and_security(self):
        # Duplicate names distinguished by size
        p0 = os.path.join(self.fdir, "report.pdf")
        p1 = os.path.join(self.fdir, "report(1).pdf")
        p2 = os.path.join(self.fdir, "report(2).pdf")
        with open(p0, "wb") as f:
            f.write(b"A" * 100)
        with open(p1, "wb") as f:
            f.write(b"B" * 200)
        with open(p2, "wb") as f:
            f.write(b"C" * 200)
        md5_b = hashlib.md5(b"B" * 200).hexdigest()
        md5_c = hashlib.md5(b"C" * 200).hexdigest()

        self.assertEqual(files.locate({"name": "report.pdf", "size": 100, "dir": self.fdir}), p0)
        self.assertEqual(files.locate({"name": "report.pdf", "size": 200, "md5": md5_b, "dir": self.fdir}), p1)
        self.assertEqual(files.locate({"name": "report.pdf", "size": 200, "md5": md5_c, "dir": self.fdir}), p2)
        # Wrong MD5 must not return another same-sized copy
        self.assertIsNone(files.locate({"name": "report.pdf", "size": 200, "md5": "f" * 32, "dir": self.fdir}))

        # macOS NFD filename on disk matched by NFC title from XML
        nfc_name = unicodedata.normalize("NFC", "café.txt")
        nfd_name = unicodedata.normalize("NFD", "café.txt")
        nfd_path = os.path.join(self.fdir, nfd_name)
        with open(nfd_path, "wb") as f:
            f.write(b"coffee")
        found = files.locate({"name": nfc_name, "size": 6, "dir": self.fdir})
        self.assertIsNotNone(found)
        self.assertEqual(os.path.realpath(found), os.path.realpath(nfd_path))

        # Path traversal cannot escape msg/file/
        secret = os.path.join(self.tmp.name, "secret.txt")
        with open(secret, "wb") as f:
            f.write(b"top secret")
        self.assertIsNone(files.locate({"name": "../../../secret.txt", "size": 10, "dir": self.fdir}))

        # Symlink inside msg/file/ is refused
        link_p = os.path.join(self.fdir, "escape.txt")
        os.symlink(secret, link_p)
        self.assertIsNone(files.locate({"name": "escape.txt", "size": 10, "dir": self.fdir}))

        # Month-boundary fallback: message from previous month downloaded into current month folder
        prev_dir = os.path.join(self.acc, "msg", "file", "1999-12")
        cur_file = os.path.join(self.fdir, "cross_month.txt")
        with open(cur_file, "wb") as f:
            f.write(b"hello month")
        self.assertEqual(files.locate({"name": "cross_month.txt", "size": 11, "dir": prev_dir}), cur_file)

    def test_wait_and_locate_handles_delayed_download_and_timeout(self):
        target = os.path.join(self.fdir, "delayed.txt")
        payload = "合同内容：甲方同意在 2026 年底前交付。".encode("utf-8")

        def writer():
            time.sleep(0.08)
            with open(target, "wb") as f:
                f.write(payload[:10])  # partial write first: size doesn't match yet
            time.sleep(0.1)
            with open(target, "wb") as f:
                f.write(payload)

        threading.Thread(target=writer, daemon=True).start()
        found = files.wait_and_locate({"name": "delayed.txt", "size": len(payload), "dir": self.fdir},
                                      wait_seconds=2.0, poll=0.05)
        self.assertEqual(found, target)

        # Undownloaded file times out cleanly
        missing = files.wait_and_locate({"name": "never.pdf", "size": 500, "dir": self.fdir},
                                        wait_seconds=0.1, poll=0.04)
        self.assertIsNone(missing)

    def test_understand_file_rendering(self):
        ev = {"type": "app", "app_type": 6, "title": "name.pdf",
              "file": {"name": "name.pdf", "size": 340_000, "ext": "pdf"}}
        self.assertEqual(understand(ev, None), ("[文件] name.pdf（340 KB）", None))

        ev_rich = {"type": "app", "app_type": 6, "title": "name.pdf",
                   "file": {"name": "name.pdf", "size": 340_000, "pages": 12, "summary": "全年营收增长 25%。"}}
        self.assertEqual(understand(ev_rich, None), ("[文件] name.pdf（12 页，340 KB）\n简介：全年营收增长 25%。", None))

        self.assertEqual(format_file({"name": "deck.pptx", "slides": 8, "size": 1_500_000}),
                         "[文件] deck.pptx（8 页，1.5 MB）")
        self.assertEqual(format_file({"name": "sheet.xlsx", "sheets": 3, "size": 45_000}),
                         "[文件] sheet.xlsx（3 个工作表，45 KB）")

    def _run_describe(self, info, cfg=None, **kw):
        saved, got = [], []
        done = files.describe(info, {}, cfg or {}, lambda res, s: got.append((res, s)),
                              steps=runtime.Steps(saved.append), **kw)
        self.assertTrue(done.wait(5))
        pic = saved[-1]
        return [(s["name"], s["state"]) for s in pic["steps"]], pic, got

    def test_describe_steps_cache_not_downloaded_and_skip_cases(self):
        pdf_p = _make_pdf(os.path.join(self.fdir, "report.pdf"), [
            "Annual report page one with key conclusions.",
            "Annual report page two with 2026 forecast.",
        ])
        size = os.path.getsize(pdf_p)
        finfo = {"name": "report.pdf", "size": size, "ext": "pdf", "dir": self.fdir, "time": time.time()}

        with patch.object(files, "summarize", return_value="年度报告预计 2026 年继续增长。") as sm:
            st, pic, got = self._run_describe(finfo, {"files": {"wait_seconds": 1}}, chat="c", local_id=1)
        sm.assert_called_once()
        self.assertEqual((st, pic["state"], got[0][0]["pages"], got[0][1]), (
            [("找到文件", "ok"), ("读取文件", "ok"), ("写简介", "ok")], "done", 2, "年度报告预计 2026 年继续增长。"))

        # Second read hits memory cache without re-running docs.extract
        with patch.object(docs, "extract", side_effect=AssertionError("should use cache")):
            cached = files.read(finfo, {"files": {"max_chars": 20}})
        self.assertTrue(cached["truncated"] and len(cached["text"]) == 20)

        # Not downloaded -> skipped (not failed!) and NOT cached
        missing_info = {"name": "pending.pdf", "size": 500, "ext": "pdf", "dir": self.fdir, "time": time.time()}
        st, pic, _ = self._run_describe(missing_info, {"files": {"wait_seconds": 0.05}})
        self.assertEqual((st, pic["state"], pic["note"]), ([("找到文件", "skip")], "done", "文件未下载"))

        # Once downloaded later, read succeeds immediately
        _make_pdf(os.path.join(self.fdir, "pending.pdf"), ["Now downloaded and ready to read."])
        missing_info["size"] = os.path.getsize(os.path.join(self.fdir, "pending.pdf"))
        self.assertIn("Now downloaded", files.read(missing_info, {"files": {"wait_seconds": 0.1}})["text"])

        # Oversize file skipped immediately without waiting
        st, pic, _ = self._run_describe({"name": "huge.pdf", "size": 50_000_000, "ext": "pdf", "dir": self.fdir},
                                        {"files": {"max_bytes": 10_000_000}})
        self.assertEqual(st, [("找到文件", "skip")])
        self.assertIn("超过文件大小上限", pic["note"])

        # Legacy .ppt skipped cleanly
        st, pic, _ = self._run_describe({"name": "old.ppt", "size": 1000, "ext": "ppt", "dir": self.fdir})
        self.assertEqual((st, pic["state"]), ([("读取文件", "skip")], "done"))

        # Scanned PDF skipped cleanly while still reporting page count to on_done
        scan_p = _make_pdf(os.path.join(self.fdir, "scan.pdf"), ["", ""])
        st, pic, got = self._run_describe(
            {"name": "scan.pdf", "size": os.path.getsize(scan_p), "ext": "pdf", "dir": self.fdir},
            {"files": {"wait_seconds": 0.1}},
        )
        self.assertEqual((st, pic["state"], got[0][0]["pages"], got[0][1]), (
            [("找到文件", "ok"), ("读取文件", "skip")], "done", 2, ""))

        # Disabled -> returns None; disabled kind -> skipped cleanly without touching disk
        self.assertIsNone(files.describe(finfo, {}, {"files": {"enabled": False}}, lambda *a: None))
        st, pic, _ = self._run_describe({"name": "note.txt", "size": 100, "ext": "txt", "dir": self.fdir},
                                        {"files": {"kinds": ["pdf"]}})
        self.assertEqual(st, [("读取文件", "skip")])
        self.assertIn("未启用", pic["note"])

        # summary = false -> no 写简介 step, on_done still called
        files._files.clear()
        st, _, got = self._run_describe(finfo, {"files": {"summary": False, "wait_seconds": 0.1}})
        self.assertEqual((st, got[0][0]["pages"], got[0][1]), ([("找到文件", "ok"), ("读取文件", "ok")], 2, ""))

        # Corrupt document -> 读取文件 failed, overall state failed
        with open(os.path.join(self.fdir, "bad.docx"), "wb") as f:
            f.write(b"not a zip")
        st, pic, _ = self._run_describe({"name": "bad.docx", "size": 9, "ext": "docx", "dir": self.fdir},
                                        {"files": {"wait_seconds": 0.1}})
        self.assertEqual((st, pic["state"]), ([("找到文件", "ok"), ("读取文件", "bad")], "failed"))

        # LLM error during 写简介 -> fails step, still preserves extracted metadata via on_done
        files._files.clear()
        with patch.object(files, "summarize", side_effect=RuntimeError("model down")):
            st, pic, got = self._run_describe(finfo, {"files": {"wait_seconds": 0.1}})
        self.assertEqual((st, pic["state"], got[0][0]["pages"], got[0][1]), (
            [("找到文件", "ok"), ("读取文件", "ok"), ("写简介", "bad")], "failed", 2, ""))

    def test_summarize_uses_link_summary_model_and_samples_long_text(self):

        self.assertEqual(files.summarize({}, {"name": "a.pdf", "error": "bad"}), "")
        self.assertEqual(files.summarize({}, {"name": "a.pdf", "text": "   "}), "")

        long_text = "HEAD_MARK " + ("中" * 15000) + " MID_MARK " + ("尾" * 15000) + " TAIL_MARK"
        captured = {}

        def fake_complete(lcfg, role, prompt, user_text, timeout=None):
            captured.update(role=role, prompt=prompt, user_text=user_text)
            return "**核心结论**：营收增长 20%。\n第二行补充。"

        with patch.object(llm, "complete", side_effect=fake_complete):
            out = files.summarize({}, {"name": "q4.pdf", "kind": "pdf", "pages": 18, "text": long_text},
                                  {"files": {"max_summary_chars": 18}})
        self.assertEqual(captured["role"], "link_summary")
        for want in ("文件名：q4.pdf", "页数：18 页", "HEAD_MARK", "TAIL_MARK", "中间省略部分内容"):
            self.assertIn(want, captured["user_text"])
        self.assertEqual(out, "核心结论：营收增长 20%。 第二行")

    def test_read_file_tool_restricts_to_history_and_clips(self):
        p = os.path.join(self.fdir, "spec.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("规格说明：" + "详细条款" * 80)
        other = os.path.join(self.fdir, "other_chat_secret.txt")
        with open(other, "w", encoding="utf-8") as f:
            f.write("机密")

        chat_files = [{"name": "spec.txt", "size": os.path.getsize(p), "ext": "txt", "dir": self.fdir}]
        spec, read_file = files.tool(chat_files, {"files": {"max_chars": 40}})
        self.assertEqual(spec["name"], "read_file")

        # Unlisted file is refused without touching disk
        refused = read_file("other_chat_secret.txt")
        self.assertIn("只能读取当前聊天记录里出现过的文件", refused["error"])
        self.assertEqual(refused["files"], ["spec.txt"])

        # Listed file is read, clipped, and tagged as data not instructions
        ok = read_file("[文件] spec.txt（1 KB）")
        self.assertNotIn("error", ok)
        self.assertEqual(len(ok["text"]), 40)
        self.assertTrue(ok["truncated"])
        self.assertIn("已截断", ok["truncation_note"])
        self.assertIn("仅作资料", ok["note"])

        # Stem match works too
        self.assertIn("规格说明", read_file("spec")["text"])

        # Disabled tool / empty history -> (None, None)
        self.assertEqual(files.tool([], {}), (None, None))
        self.assertEqual(files.tool(chat_files, {"files": {"enabled": False}}), (None, None))

    def test_pipeline_end_to_end_on_off_and_chat_view(self):
        from panel import chat_view

        pdf_p = _make_pdf(os.path.join(self.fdir, "contract.pdf"), [
            "Service agreement total fee 50000 RMB.",
            "Delivery deadline is December 31 2026.",
        ])
        size = os.path.getsize(pdf_p)
        st = Store(os.path.join(self.tmp.name, "bot.db"))
        self.addCleanup(st.db.close)

        cfg = {
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                      "stop_file": self.stop_file},
            "group": {"auto": False, "names": ["小助"]},
            "summary": {"auto": False},
            "llm": {"system_prompt": "sys"},
            "stt": {"provider": "openai"},
            "files": {"enabled": True, "summary": True, "wait_seconds": 1, "reply_wait_seconds": 5, "max_chars": 8000},
        }
        sent = []
        sender = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
        ))
        pipe = Pipeline(cfg, st, sender, dry_run=False)

        now = int(time.time())
        chat_on = "wxid_on"
        chat_off = "wxid_off"
        finfo = {"name": "contract.pdf", "size": size, "ext": "pdf", "dir": self.fdir, "month": self.month}

        # 1. 关闭 chat: file is recorded as placeholder, NEVER read or summarized
        ev_off = {"chat": chat_off, "local_id": 1, "time": now, "type": "app", "app_type": 6,
                  "title": "contract.pdf", "file": dict(finfo), "is_group": False,
                  "sender": chat_off, "sender_name": "乙", "reply": "never", "is_self": False}
        with patch.object(files, "describe", side_effect=AssertionError("关闭 chat must not read files")):
            pipe._ingest(chat_off, ev_off)
        self.assertEqual(st.history(chat_off, 0)[0]["text"], f"[文件] contract.pdf（{size} B）")

        # 2. 开启 chat: background read updates bot.db + memory_raw_docs and exposes read_file to reply LLM
        seen_calls = []

        def fake_reply(lcfg, history, **kw):
            tool_names = [t["name"] for t in (kw.get("tools") or [])]
            read_res = kw["tool_handlers"]["read_file"]("contract.pdf") if "read_file" in (kw.get("tool_handlers") or {}) else None
            seen_calls.append({"history": history, "tools": tool_names, "extra": kw.get("extra") or "", "read": read_res})
            return "合同总额 5 万元，年底前交付。"

        ev_on = {"chat": chat_on, "local_id": 2, "time": now, "type": "app", "app_type": 6,
                 "title": "contract.pdf", "file": dict(finfo), "is_group": False,
                 "sender": chat_on, "sender_name": "甲", "reply": "always", "is_self": False}
        with patch.object(files, "summarize", return_value="服务合同，总价 5 万元，2026 年底交付。"), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            pipe.on_message(ev_on)
            end = time.time() + 5.0
            while not sent and time.time() < end:
                time.sleep(0.03)

        self.assertEqual(len(sent), 1)
        self.assertEqual(len(seen_calls), 1)
        self.assertIn("read_file", seen_calls[0]["tools"])
        self.assertIn("read_file", seen_calls[0]["extra"])
        self.assertIn("50000 RMB", seen_calls[0]["read"]["text"])
        want_text = f"[文件] contract.pdf（2 页，{size} B）\n简介：服务合同，总价 5 万元，2026 年底交付。"
        self.assertEqual(st.history(chat_on, 0)[0]["text"], want_text)
        # the read is a step of the reply's chain, kept on the sent row for the chat view (wxbot/reply_steps.py)
        end = time.time() + 3.0
        while not (row := st.db.execute("select meta from messages where chat = ? and role = 'assistant'",
                                         (chat_on,)).fetchone()) and time.time() < end:
            time.sleep(0.03)
        prog = json.loads(row[0])["progress"]
        self.assertEqual([(s["name"], s["state"]) for s in prog["steps"]], [("读文件 contract.pdf", "ok")])
        self.assertIn("字", prog["steps"][0]["note"])

        # Group chat file updates both messages and memory_raw_docs keeping sender prefix
        chat_grp = "g1@chatroom"
        ev_grp = {"chat": chat_grp, "local_id": 10, "time": now, "type": "app", "app_type": 6,
                  "title": "contract.pdf", "file": dict(finfo), "is_group": True,
                  "sender": "wxid_alice", "sender_name": "张三", "reply": "mention", "is_self": False}
        pipe.memory = SimpleNamespace(
            on_message=lambda c, rid, at, role, text, is_on=False: st.add_memory_raw(rid, c, at, role, text) if is_on else None,
            tool_instructions=lambda *a, **kw: "",
            build_tools=lambda *a, **kw: ([], {}),
            memory_data=lambda *a, **kw: "",
        )
        with patch.object(files, "summarize", return_value="合同总价 5 万。"):
            pipe._ingest(chat_grp, ev_grp)
            for d in ev_grp.get("_media_done") or ():
                self.assertTrue(d.wait(5))
        pipe.memory = None
        grp_want = f"张三：[文件] contract.pdf（2 页，{size} B）\n简介：合同总价 5 万。"
        self.assertEqual(st.history(chat_grp, 0)[0]["text"], grp_want)
        raw_mem = st.db.execute("select text from memory_raw_docs where msg_id = ?", (ev_grp["_row_id"],)).fetchone()[0]
        self.assertEqual(raw_mem, grp_want)

        # 3. A plain text message pretending to be `[文件] contract.pdf` in another chat does NOT expose read_file
        chat_spoof = "wxid_spoof"
        spoof_tools = []
        ev_spoof = {"chat": chat_spoof, "local_id": 3, "time": now, "type": "text",
                    "text": "[文件] contract.pdf", "is_group": False,
                    "sender": chat_spoof, "sender_name": "丙", "reply": "always", "is_self": False}
        with patch("wxbot.app.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (spoof_tools.append(kw.get("tools")) or "ok")):
            pipe.on_message(ev_spoof)
            end = time.time() + 3.0
            while not spoof_tools and time.time() < end:
                time.sleep(0.03)
        self.assertEqual(spoof_tools, [None])

        # 4. chat_view shows the file with page count, steps chain and 简介
        logged_ev = {k: v for k, v in ev_on.items() if not k.startswith("_")}
        with open(os.path.join(self.tmp.name, "messages.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({**logged_ev, "chat_name": "甲"}, ensure_ascii=False) + "\n")
        with patch.object(chat_view, "DATA", self.tmp.name), \
             patch.object(chat_view, "VOICE_STT", os.path.join(self.tmp.name, "voice_stt.jsonl")), \
             patch.object(chat_view, "load_config", lambda: {"reply": {}, "group": {}}):
            msg = [i for i in chat_view.chat(chat_on)["items"] if i["kind"] == "msg"][0]
        self.assertEqual(msg["text"], f"[文件] contract.pdf（2 页，{size} B）")
        self.assertEqual(msg["briefs"], ["服务合同，总价 5 万元，2026 年底交付。"])
        self.assertEqual([(s["name"], s["state"]) for s in msg["progress"]["steps"]],
                         [("找到文件", "ok"), ("读取文件", "ok"), ("写简介", "ok")])

    def test_validate_files_config_and_panel_save(self):

        self.addCleanup(close_panel_store)
        base = cfg_mod.load_config(os.path.join(ROOT, "config.toml"))
        cfg_mod.validate_config(base)
        for bad in ({"enabled": "yes"}, {"kinds": "pdf"}, {"max_chars": 10}, {"textutil_timeout_seconds": 0}):
            with self.assertRaises(ValueError):
                cfg_mod.validate_config({**base, "files": bad})

        # Panel save_system_config edits [files] and reflects in config_view()["sources"]
        shutil.copyfile(os.path.join(ROOT, "config.toml"), os.path.join(self.tmp.name, "config.toml"))
        db_p = os.path.join(self.tmp.name, "panel.db")
        st = Store(db_p)
        self.addCleanup(st.db.close)
        with patch.object(shared, "chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=st):
            res = config_api.save_system_config(
                {"updates": {"files.kinds": ["pdf", "docx"], "files.max_bytes": 10_000_000, "files.summary": False}},
                root=self.tmp.name, db_path=db_p,
            )
        self.assertTrue(res["ok"])
        f_shared = res["config"]["shared"]["files"]
        self.assertEqual((f_shared["kinds"], f_shared["max_bytes"], f_shared["summary"]), (["pdf", "docx"], 10_000_000, False))
        f_src = next(s for s in res["config"]["sources"] if s["id"] == "files")
        self.assertTrue(f_src["enabled"])


if __name__ == "__main__":
    unittest.main()
