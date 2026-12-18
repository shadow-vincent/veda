import base64
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from veda_app import SheetHandler, backup
from veda_content import read_page
from veda_store import Store, StoreError


class QuietHandler(SheetHandler):
    def log_message(self, fmt, *args):
        pass


class LocalAppTests(unittest.TestCase):
    def test_project_download_respects_preview_and_opens_as_an_independent_library(self):
        from veda_vault import bootstrap_vault, vault_info

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            library = bootstrap_vault(root / "source", Path(__file__).resolve().parents[1])
            store = Store(library)
            project = store.create_project("交接示例")
            sibling = store.create_project("另一项目")
            data = "已确认的蓝图".encode()
            saved = store.save_asset(project["id"], project["version"], "design", "蓝图.md", data, [])
            store.save_asset(sibling["id"], sibling["version"], "private", "其他原件", b"other-project-content", [])
            with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
                server.store = store
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                base = f"http://127.0.0.1:{server.server_port}"
                url = base + "/api/projects/" + project["id"] + "/export-project"
                client = build_opener(ProxyHandler({}))

                def download(snapshot):
                    return client.open(Request(url, data=json.dumps({"snapshot": snapshot}).encode(),
                                               headers={"Origin": base, "Content-Type": "application/json"}))

                try:
                    with client.open(base + "/api/deployment") as response:
                        config = json.load(response)
                    self.assertEqual(config["vault_id"], vault_info(library)["vault_id"])
                    self.assertIn(json.dumps(str(library), ensure_ascii=False), config["stdio"]["codex"])
                    self.assertIsNone(config["mcp_port"])
                    with client.open(url) as response:
                        first = json.load(response)
                    store.save_checkpoint(project["id"], saved["version"], "finish", "已核查", "续改蓝图",
                                          asset_ids=[saved["id"]])
                    with self.assertRaises(HTTPError) as stale:
                        download(first["snapshot"])
                    self.assertEqual(stale.exception.code, 409)
                    stale.exception.close()
                    with client.open(url) as response:
                        preview = json.load(response)
                    with download(preview["snapshot"]) as response:
                        self.assertEqual(response.headers.get_content_type(), "application/zip")
                        with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                            archive.extractall(root / "receive")
                finally:
                    server.shutdown()
                    worker.join()
            received = Store(root / "receive" / "Veda", create=False)
            self.assertNotEqual(received.vault_metadata["vault_id"], vault_info(library)["vault_id"])
            self.assertEqual([p["id"] for p in received.projects()], [project["id"]])
            self.assertEqual(received.asset(project["id"], saved["id"])[1], data)
            self.assertEqual(received.context(project["id"])["checkpoint"]["next_step"], "续改蓝图")

    def test_task_method_routes_and_relative_snapshot_download(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            project = store.create_project("源项目", "核对报价依据")
            target = store.create_project("目标项目")
            project_id = project["id"]
            record = store.save_record(project_id, project["version"], "scope", {"title": "采购明细"})
            original = b"archived example"
            asset = store.save_asset(project_id, record["version"], "file", "报价格式.xlsx", original, [record["id"]])
            old_design = store.save_asset(project_id, asset["version"], "design-old", "货架工艺蓝图.md", b"old layout", [])
            new_design = store.save_asset(project_id, old_design["version"], "design-new", "货架工艺蓝图.md", b"new layout", [])

            with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
                server.store = store
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                client = build_opener(ProxyHandler({}))
                path = f"/api/projects/{project_id}"
                target_path = f"/api/projects/{target['id']}"

                def call(route, data=None, *, raw=False):
                    body = json.dumps(data).encode() if data is not None else None
                    request = Request(origin + route, data=body, headers={"Origin": origin, "Content-Type": "application/json"})
                    with client.open(request, timeout=3) as response:
                        return response.read() if raw else json.load(response)

                try:
                    with self.assertRaises(HTTPError) as missing_task:
                        call(path + "/task-context", {"purpose": "meeting"})
                    self.assertEqual(missing_task.exception.code, 400)
                    missing_task.exception.close()
                    result = call(path + "/task-context", {"task": "核对采购明细", "purpose": "delivery"})
                    self.assertEqual(result["project"]["version"], new_design["version"])
                    self.assertIn("核对报价依据", result["brief"])
                    self.assertEqual(call(result["items"][0]["sources"][0]["download_url"], raw=True), original)

                    design = call(path + "/task-context", {"task": "找回货架工艺蓝图"})
                    self.assertEqual(design["items"], [])
                    self.assertEqual([source["id"] for source in design["sources"]], [new_design["id"], old_design["id"]])
                    self.assertEqual([source["selection"] for source in design["sources"]], ["unresolved", "unresolved"])
                    self.assertEqual(design["delivery_assets"], [])
                    self.assertEqual([source["id"] for source in design["asset_choices"][0]["candidates"]],
                                     [new_design["id"], old_design["id"]])
                    self.assertIn(f"登记版本 {old_design['version']}", design["brief"])
                    self.assertIn("待选版本", design["brief"])
                    self.assertEqual(call(design["sources"][0]["download_url"], raw=True), b"new layout")
                    manual = call(path + "/task-context", {"task": "找回货架工艺蓝图", "record_ids": [record["id"]]})
                    self.assertEqual(manual["sources"], [])
                    self.assertNotIn("货架工艺蓝图.md", manual["brief"])

                    base = {"expected_version": new_design["version"], "request_id": "extract",
                            "record_id": record["id"], "record_revision": record["revision"]}
                    method = {"title": "成本核对", "steps": "抽样复算", "applies_when": "供应商新增", "recheck": "单价更新"}
                    saved = call(path + "/methods", {**base, "method": method})
                    self.assertTrue(call(path + "/knowledge")["items"][0]["method_current"])
                    with self.assertRaises(HTTPError) as missing_method:
                        call(path + "/methods", {**base, "expected_version": saved["version"], "request_id": "missing"})
                    self.assertEqual(missing_method.exception.code, 400)
                    missing_method.exception.close()
                    self.assertTrue(call(path + "/knowledge")["items"][0]["method_current"])

                    reused = call(target_path + "/reuse", {
                        "expected_version": target["version"], "request_id": "reuse", "task": "复核目标项目报价",
                        "source_project_id": project_id, "source_record_id": record["id"],
                        "source_revision": record["revision"], "method_version": saved["version"],
                    })
                    item = call(target_path + "/knowledge")["items"][0]
                    self.assertEqual(item["record"]["id"], reused["id"])
                    self.assertEqual(item["record"]["confirmation"], "none")
                    self.assertEqual(item["assets"], [])
                finally:
                    server.shutdown()
                    worker.join()

    def test_browser_upload_page_download_and_restore(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
                server.store = store
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                client = build_opener(ProxyHandler({}))

                def call(route, data=None):
                    body = json.dumps(data).encode() if data is not None else None
                    req = Request(origin + route, data=body, headers={"Origin": origin, "Content-Type": "application/json"})
                    with client.open(req, timeout=3) as response:
                        return response.read()

                try:
                    project = json.loads(call("/api/projects", {"name": "本机核查"}))
                    path = "/api/projects/" + project["id"]
                    raw = "第一行\n旧稿的原句\n第三行\n".encode()
                    saved = json.loads(call(path + "/assets", {
                        "expected_version": project["version"], "request_id": "snapshot-test",
                        "name": "核查.md", "content_base64": base64.b64encode(raw).decode(),
                        "record_ids": [], "location": "本机核查稿",
                    }))
                    asset = path + "/assets/" + saved["id"]
                    page = json.loads(call(asset + "/text?start_line=2&limit=1"))
                    self.assertEqual(page["text"], "L2  旧稿的原句")
                    self.assertEqual(page["next_line"], 3)
                    self.assertEqual(page["sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertEqual(call(asset + "/download"), raw)
                    with self.assertRaises(HTTPError) as failure:
                        call(asset + "/text?start_line=5")
                    self.assertEqual(failure.exception.code, 416)
                    failure.exception.close()
                finally:
                    server.shutdown()
                    worker.join()

            restore = Path(folder) / "restored"
            restore.mkdir()
            snapshot = restore / "veda.sqlite3"
            with patch.dict(os.environ, {"VEDA_DATA_DIR": folder}):
                backup(snapshot)
                with self.assertRaises(FileExistsError):
                    backup(snapshot)
            reopened = Store(restore)
            self.assertEqual(reopened.asset(project["id"], saved["id"])[1], raw)
            with closing(sqlite3.connect(snapshot)) as conn:
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_docx_counts_body_paragraphs_and_binary_requires_original(self):
        document = io.BytesIO()
        with zipfile.ZipFile(document, "w") as archive:
            archive.writestr("word/document.xml", (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>范围</w:t></w:r></w:p><w:tbl><w:tr><w:tc>'
                '<w:p><w:r><w:t>待核</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
            ))
        meta = {"id": "a", "name": "来源.docx", "sha256": "docx-test"}
        page = read_page(meta, document.getvalue(), 2, 1)
        self.assertEqual(page["text"], "L2  待核")
        self.assertIn("段落", page["coverage"])
        with self.assertRaises(StoreError) as failure:
            read_page({**meta, "name": "截图.png"}, b"binary")
        self.assertEqual(failure.exception.status, 422)

    def test_pptx_extracts_slides_tables_and_notes_in_presentation_order(self):
        presentation = io.BytesIO()
        with zipfile.ZipFile(presentation, "w") as archive:
            archive.writestr("ppt/presentation.xml", (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/></p:sldIdLst>'
                '</p:presentation>'
            ))
            archive.writestr("ppt/_rels/presentation.xml.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
                '</Relationships>'
            ))
            archive.writestr("ppt/slides/slide2.xml", (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:sp><p:txBody><a:p><a:r><a:t>封面：费用蓝图 V2.4</a:t></a:r></a:p></p:txBody></p:sp>'
                '<p:graphicFrame><a:graphic><a:graphicData><a:tbl>'
                '<a:tr><a:tc><a:txBody><a:p><a:r><a:t>科目</a:t></a:r></a:p></a:txBody></a:tc>'
                '<a:tc><a:txBody><a:p><a:r><a:t>待确认</a:t></a:r></a:p></a:txBody></a:tc></a:tr>'
                '</a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
                '</p:spTree></p:cSld></p:sld>'
            ))
            archive.writestr("ppt/slides/slide1.xml", (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:sp><p:txBody><a:p><a:r><a:t>第 4.2 节 手工退款</a:t></a:r></a:p></p:txBody></p:sp>'
                '</p:spTree></p:cSld></p:sld>'
            ))
            archive.writestr("ppt/slides/_rels/slide1.xml.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rIdN" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
                '</Relationships>'
            ))
            archive.writestr("ppt/notesSlides/notesSlide1.xml", (
                '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
                '<p:txBody><a:p><a:r><a:t>2</a:t></a:r></a:p></p:txBody></p:sp>'
                '<p:sp><p:txBody><a:p><a:r><a:t>财务待书面确认余额校准</a:t></a:r></a:p></p:txBody></p:sp>'
                '</p:spTree></p:cSld></p:notes>'
            ))
        meta = {"id": "p1", "name": "费用蓝图.pptx", "sha256": "pptx-test"}
        page = read_page(meta, presentation.getvalue(), 1, 20)
        self.assertEqual(page["format"], "pptx")
        self.assertEqual(page["text"].splitlines(), [
            "L1  [Slide 1]",
            "L2  封面：费用蓝图 V2.4",
            "L3  科目 | 待确认",
            "L4  [Slide 2]",
            "L5  第 4.2 节 手工退款",
            "L6  [Slide 2 备注]",
            "L7  财务待书面确认余额校准",
        ])
        with self.assertRaises(StoreError) as broken:
            read_page(meta, b"not a zip")
        self.assertEqual(broken.exception.status, 422)

    def test_xlsx_extracts_sheets_cell_coords_and_guards_oversized_xml(self):
        workbook = io.BytesIO()
        with zipfile.ZipFile(workbook, "w") as archive:
            archive.writestr("xl/workbook.xml", (
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="报价表" sheetId="1" r:id="rId1"/>'
                '<sheet name="例外说明" sheetId="2" r:id="rId2"/></sheets></workbook>'
            ))
            archive.writestr("xl/_rels/workbook.xml.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                '</Relationships>'
            ))
            archive.writestr("xl/sharedStrings.xml", (
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<si><t>项目</t></si><si><r><t>本次报价</t></r><r><t>不含附加费</t></r></si></sst>'
            ))
            archive.writestr("xl/worksheets/sheet1.xml", (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>1200</v></c><c r="C1" t="b"><v>1</v></c></row>'
                '<row r="14"><c r="D14" t="s"><v>1</v></c></row>'
                '</sheetData></worksheet>'
            ))
            archive.writestr("xl/worksheets/sheet2.xml", (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>财务未签认</t></is></c></row>'
                '</sheetData></worksheet>'
            ))
        meta = {"id": "x1", "name": "供货报价.xlsx", "sha256": "xlsx-test"}
        page = read_page(meta, workbook.getvalue(), 1, 20)
        self.assertEqual(page["format"], "xlsx")
        self.assertEqual(page["text"].splitlines(), [
            "L1  [Sheet: 报价表]",
            "L2  A1: 项目 | B1: 1200 | C1: TRUE",
            "L3  D14: 本次报价不含附加费",
            "L4  [Sheet: 例外说明]",
            "L5  A1: 财务未签认",
        ])

        bomb = io.BytesIO()
        with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", " " * (17 * 1024 * 1024))
        with self.assertRaises(StoreError) as oversized:
            read_page({"id": "b1", "name": "膨胀.docx", "sha256": "bomb"}, bomb.getvalue())
        self.assertEqual(oversized.exception.status, 422)

    def test_asset_text_query_locates_lines_and_section_headers_over_http(self):
        presentation = io.BytesIO()
        with zipfile.ZipFile(presentation, "w") as archive:
            archive.writestr("ppt/slides/slide1.xml", (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>封面总览</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
            ))
            archive.writestr("ppt/slides/slide2.xml", (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree><p:sp><p:txBody>'
                '<a:p><a:r><a:t>余额校准规则 V2.4</a:t></a:r></a:p>'
                '<a:p><a:r><a:t>余额校准暂按只读提示</a:t></a:r></a:p>'
                '</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
            ))
        meta = {"id": "p2", "name": "蓝图.pptx", "sha256": "pptx-q"}
        first = read_page(meta, presentation.getvalue(), start_line=1, limit=1, query="余额校准")
        self.assertEqual(first["match_count"], 2)
        self.assertEqual(first["matched_lines"], [4])
        self.assertEqual(first["next_line"], 5)
        self.assertEqual(first["text"].splitlines(), ["L3  [Slide 2]", "L4  余额校准规则 V2.4"])
        second = read_page(meta, presentation.getvalue(), start_line=first["next_line"], limit=5, query="余额校准")
        self.assertEqual(second["matched_lines"], [5])
        self.assertIsNone(second["next_line"])
        empty = read_page(meta, presentation.getvalue(), start_line=1, limit=5, query="不存在的词")
        self.assertEqual(empty["match_count"], 0)
        self.assertEqual(empty["text"], "")

        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            project = store.create_project("搜索测试")
            asset = store.save_asset(project["id"], project["version"], "deck", "蓝图.pptx", presentation.getvalue(), [])
            with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
                server.store = store
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                client = build_opener(ProxyHandler({}))
                try:
                    route = f"/api/projects/{project['id']}/assets/{asset['id']}/text?query=%E4%BD%99%E9%A2%9D%E6%A0%A1%E5%87%86%20v2.4"
                    with client.open(origin + route, timeout=3) as response:
                        payload = json.load(response)
                    self.assertEqual(payload["match_count"], 1)
                    self.assertEqual(payload["matched_lines"], [4])
                    self.assertIn("[Slide 2]", payload["text"])
                finally:
                    server.shutdown()
                    worker.join()

    def test_native_es_modules_are_served_with_javascript_mime(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
                server.store = store
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                client = build_opener(ProxyHandler({}))
                try:
                    with client.open(origin + "/", timeout=3) as index_resp:
                        html = index_resp.read().decode("utf-8")
                        self.assertIn('type="module"', html)
                        self.assertEqual(index_resp.headers.get_content_type(), "text/html")
                    for path in (
                        "/app.js",
                        "/modules/state.js",
                        "/modules/dom.js",
                        "/modules/assets.js",
                        "/modules/records.js",
                        "/modules/workflows.js",
                        "/modules/gateway.js",
                        "/modules/context-pack.js",
                    ):
                        with client.open(origin + path, timeout=3) as resp:
                            self.assertEqual(resp.headers.get_content_type(), "text/javascript")
                            self.assertTrue(resp.read())
                finally:
                    server.shutdown()
                    worker.join()
