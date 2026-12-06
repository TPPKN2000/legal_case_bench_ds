"""Kiểm thử v2 (không cần GPU/mạng; LLM = MockLLM):  python -m unittest tests.test_v2 -v"""
import json, shutil, tempfile, unittest, zipfile
from pathlib import Path

from anlebench import pipeline, judgment_sources as js, citations_v2 as cv, llm_extract as lx
from anlebench.anle_retrieval import PrecedentIndex
from anlebench.common import read_jsonl
from anlebench.progress import Progress

REPO = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

HEAD = """CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM
Độc lập - Tự do - Hạnh phúc
TÒA ÁN NHÂN DÂN HUYỆN A
Bản án số: {num}/2017/HNGĐ-ST
Ngày: 22/09/2017
NỘI DUNG VỤ ÁN:
{facts}
NHẬN ĐỊNH CỦA TÒA ÁN:
{reason}
QUYẾT ĐỊNH:
Căn cứ khoản 1 Điều 51 Luật Hôn nhân và gia đình năm 2014. Chấp nhận yêu cầu khởi kiện.
Nơi nhận:"""

TEXTS = {
    "2001": ("Nguyên đơn trình bày vợ chồng sống chung từ năm 1980.", "[1] Hội đồng xét xử áp dụng án lệ số 08/2016/AL để giải quyết vụ án vì tình tiết tương tự."),
    "2002": ("Các bên tranh chấp việc đòi bồi thường theo hợp đồng bảo hiểm nhân thọ.", "[1] Hội đồng xét xử áp dụng án lệ về xác định hợp đồng bảo hiểm có hiệu lực khi người mua bảo hiểm đã đóng phí ñầy ñủ."),
    "2003": ("Bị đơn đề nghị áp dụng án lệ số 04/2016/AL.", "[1] Bị đơn đề nghị áp dụng án lệ số 04/2016/AL. [2] Hội đồng xét xử không áp dụng án lệ này vì tình tiết khác."),
    "2004": ("Nguyên đơn yêu cầu ly hôn.", "[1] Hội đồng xét xử áp dụng án lệ số 04/2016/AL."),
    "2005": ("Nguyên đơn yêu cầu ly hôn.", "[1] Yêu cầu của nguyên đơn có căn cứ."),
    "2006": ("Nguyên đơn yêu cầu chia tài sản.", "[1] Hội đồng xét xử nhận định yêu cầu có căn cứ."),
}


def txt(cid): f, r = TEXTS[cid]; return HEAD.format(num=cid, facts=f, reason=r)


def make_pdf(path, text):
    import pymupdf
    doc = pymupdf.open(); page = doc.new_page(); y = 40
    for line in text.split("\n"):
        if y > 800: page = doc.new_page(); y = 40
        page.insert_text((40, y), line, fontname="dj", fontfile=FONT, fontsize=8); y += 11
    doc.save(str(path)); doc.close()


def html(cid, applied=None, body=False):
    ap = f"<div><strong>Áp dụng án lệ:</strong> {applied}</div>" if applied else ""
    return (f'<html><head><title>Bản án {cid}</title><link rel="canonical" href="https://x.vn/{cid}"></head><body><nav>TRANG CHỦ</nav>'
            f"<h2>Bản án số {cid}/2017/HNGĐ-ST ngày 22/09/2017 của Tòa án nhân dân huyện A</h2>"
            f"<dl><dt>Cấp xét xử</dt><dd>Sơ thẩm</dd><dt>Loại vụ/việc</dt><dd>Hôn nhân và gia đình</dd><dt>Tòa án xét xử</dt><dd>Tòa án nhân dân huyện A, tỉnh B</dd></dl>"
            f"<table><tr><td>Số bản án/quyết định</td><td>{cid}/2017/HNGĐ-ST</td></tr><tr><td>Ngày tuyên án</td><td>22/09/2017</td></tr></table>{ap}"
            + (f"<div id='content'>{txt(cid).replace(chr(10), '<br>')}</div>" if body else "") + "</body></html>")


def build_cases(root: Path):
    d = root / "details"
    for cid, ap in (("2001", "Có áp dụng - Án lệ số 08/2016/AL"), ("2002", "Có áp dụng"), ("2003", "Không"), ("2005", None), ("2006", "Có áp dụng - Án lệ số 04/2016/AL")):
        (d / cid).mkdir(parents=True)
        (d / cid / "detail.html").write_text(html(cid, ap), encoding="utf-8")
    (d / "2001" / "full_text.txt").write_text("TRANG CHỦ\nBẢN ÁN\n" + txt("2001") + "\nBản quyền thuộc TANDTC", encoding="utf-8")
    make_pdf(d / "2001" / "judgment_0.pdf", txt("2001"))
    make_pdf(d / "2002" / "judgment_0.pdf", txt("2002"))                       # chỉ có PDF (có lỗi font ñ)
    (d / "2003" / "fulltext.txt").write_text(txt("2003"), encoding="utf-8")     # tên fulltext.txt
    (d / "2005" / "full_text.txt").write_text(txt("2005"), encoding="utf-8")
    (d / "2006" / "full_text.txt").write_text(txt("2006"), encoding="utf-8")
    (d / "2004").mkdir(); (d / "2004" / "detail.html").write_text(html("2004", body=True), encoding="utf-8")      # chỉ có HTML


def build_precedents(inputs: Path):
    base = json.loads((FIX / "1_2016.json").read_text(encoding="utf-8"))[0]
    def mk(i, y, kws, abstract, src):
        r = json.loads(json.dumps(base)); r["id"] = f"{i:02d}/{y}/AL"; r["keywords"] = kws; r["abstract"] = abstract; r["precedent_source"] = src
        r["content"]["precedent_content"] = abstract; return r
    recs = {"1_2016.json": base,
            "4_2016.json": mk(4, 2016, ["Hợp đồng bảo hiểm", "Bảo hiểm nhân thọ", "Đóng phí bảo hiểm"], "Hợp đồng bảo hiểm có hiệu lực khi người mua bảo hiểm đã đóng phí bảo hiểm đầy đủ theo thỏa thuận.", "02/2014/DS-GĐT"),
            "8_2016.json": mk(8, 2016, ["Hôn nhân thực tế", "Chung sống như vợ chồng"], "Quan hệ chung sống như vợ chồng trước năm 1987 được công nhận là hôn nhân thực tế.", "03/2014/HNGĐ-GĐT")}
    with zipfile.ZipFile(inputs / "anle_json.zip", "w") as z:
        for n, r in recs.items(): z.writestr(f"an_le/{n}", json.dumps([r], ensure_ascii=False))


def setup(self_):
    root = Path(tempfile.mkdtemp()); P = pipeline.make_paths(root); prog = Progress(P.progress)
    build_cases(P.inputs / "cases"); build_precedents(P.inputs)
    pipeline.stage_schemas(REPO, P, prog, log=lambda *a: None); pipeline.stage_anle_json(P, prog, repo_dir=REPO, log=lambda *a: None)
    return root, P, prog


class T(unittest.TestCase):
    def test_html_parser_and_portal(self):
        r = js.parse_detail_html(html("2001", "Có áp dụng - Án lệ số 08/2016/AL"))
        self.assertEqual(r["fields"]["Cấp xét xử"], "Sơ thẩm"); self.assertEqual(r["fields"]["Số bản án/quyết định"], "2001/2017/HNGĐ-ST")
        h = js.portal_anle_hint(r["fields"], r["anle_links"]); self.assertTrue(h["applied"]); self.assertEqual(h["ids"], ["AL-08/2016"])
        self.assertFalse(js.portal_anle_hint({"Áp dụng án lệ": "Không"}, [])["applied"])

    def test_ingest_three_forms(self):
        root, P, prog = setup(self)
        rep = pipeline.stage_judgments_ingest(P, prog, log=lambda *a: None, good_score=0.5)
        self.assertEqual(rep["n_ingested"], 6); self.assertEqual(rep["no_text"], 0)
        recs = {r["case_id"]: r for r in read_jsonl(P.extracted / "judgments.jsonl")}
        self.assertEqual(recs["2001"]["text_source"], "fulltext"); self.assertNotIn("pdf", recs["2001"]["text_sources"])       # fallback: không đọc PDF khi txt tốt
        self.assertEqual(recs["2002"]["text_source"], "pdf"); self.assertIn("đầy đủ", recs["2002"]["full_text"].replace("ñ", "đ"))
        self.assertEqual(recs["2003"]["text_source"], "fulltext"); self.assertEqual(recs["2004"]["text_source"], "html")
        self.assertEqual(recs["2001"]["portal_anle_ids"], ["AL-08/2016"]); self.assertEqual(recs["2001"]["judgment_number"], "2001/2017/HNGĐ-ST")
        self.assertEqual(recs["2001"]["url"], "https://x.vn/2001")
        rep2 = pipeline.stage_judgments_ingest(P, prog, pdf_mode="always", log=lambda *a: None)       # chạy lại: không đọc lại vụ đã có
        self.assertEqual(rep2["n_new"], 0)

    def test_e2e_mock_llm_resume_merge_validate(self):
        root, P, prog = setup(self); q = lambda *a: None
        pipeline.stage_judgments_ingest(P, prog, log=q); pipeline.stage_judgments_process(P, prog, batch=2, log=q)
        base = {j["source"]["case_id"]: j for j in read_jsonl(P.judg_dir / "judgments.jsonl")}
        self.assertEqual(base["2002"]["precedent_usage"], "none")            # luật không bắt được mô tả không nêu số
        llm = lx.MockLLM(); cfg = {"mode": "hybrid", "chunk": 2}
        r1 = pipeline.stage_citations_llm(P, prog, cfg=cfg, llm=llm, limit=2, log=q)
        self.assertFalse(r1["complete"]); self.assertEqual(prog.status("citations_llm"), "paused")
        calls1 = llm.calls
        r2 = pipeline.stage_citations_llm(P, prog, cfg=cfg, llm=llm, log=q)
        self.assertTrue(r2["complete"]); self.assertEqual(r2["n_cached_before"], 2)                 # chạy tiếp, không làm lại
        r3 = pipeline.stage_citations_llm(P, prog, cfg=cfg, llm=llm, log=q); self.assertEqual(r3["n_new"], 0)
        rep = pipeline.stage_citations_merge(P, prog, cfg=cfg, llm_name=llm.name, log=q)
        J = {j["source"]["case_id"]: j for j in read_jsonl(P.judg_dir / "judgments.jsonl")}
        ids = lambda c: sorted((x["precedent_id"], x["usage"]) for x in J[c]["citations_precedent"])
        self.assertEqual(ids("2001"), [("AL-08/2016", "applied")])
        self.assertEqual(J["2001"]["citations_precedent"][0]["method"], "rule+llm")
        self.assertEqual(ids("2002"), [("AL-04/2016", "applied")])                                   # mô tả → chọn trong ứng viên BM25
        self.assertEqual(J["2002"]["citations_precedent"][0]["resolution"], "retrieval_llm"); self.assertTrue(J["2002"]["citations_precedent"][0].get("needs_review"))
        self.assertEqual(ids("2003"), [("AL-04/2016", "considered_not_applied")])                    # đương sự đề nghị ≠ Toà áp dụng
        self.assertTrue(any(m.get("who") == "party" for m in J["2003"]["quality"]["citation_extraction"]["party_or_other_mentions"]))
        self.assertEqual(ids("2004"), [("AL-04/2016", "applied")]); self.assertEqual(ids("2005"), [])
        self.assertEqual(ids("2006"), []); self.assertIn("AL-04/2016", J["2006"]["quality"]["citation_extraction"]["llm"]["portal_ids"] or [])
        self.assertTrue(J["2006"]["quality"]["citation_extraction"]["llm"]["portal_missing"])                  # cổng ghi áp dụng nhưng văn bản không có → review
        review = (P.judg_dir / "review_queue.csv").read_text(encoding="utf-8-sig"); self.assertIn("portal_missing", review)
        precs = {p["precedent_id"]: p for p in read_jsonl(P.precedents)}
        self.assertEqual(precs["AL-08/2016"]["cited_by"], [J["2001"]["judgment_id"]]); self.assertEqual(rep["portal"]["n_judgments_with_portal_ids"], 2)
        v = pipeline.stage_validate(P, prog, REPO, log=q); self.assertTrue(v["ok"], v)
        self.assertEqual(pipeline.stage_citations_merge(P, prog, cfg=cfg, llm_name=llm.name, log=q)["n_final_citations"], rep["n_final_citations"])   # idempotent

    def test_hallucination_is_rejected(self):
        root, P, prog = setup(self); q = lambda *a: None
        pipeline.stage_judgments_ingest(P, prog, log=q); pipeline.stage_judgments_process(P, prog, log=q)
        cfg = {"mode": "llm", "chunk": 3}; llm = lx.HallucinatingMock()
        pipeline.stage_citations_llm(P, prog, cfg=cfg, llm=llm, log=q); pipeline.stage_citations_merge(P, prog, cfg=cfg, llm_name=llm.name, log=q)
        J = {j["source"]["case_id"]: j for j in read_jsonl(P.judg_dir / "judgments.jsonl")}
        for j in J.values(): self.assertNotIn("AL-99/2099", [c["precedent_id"] for c in j["citations_precedent"]])
        self.assertEqual([c["precedent_id"] for c in J["2001"]["citations_precedent"]], ["AL-08/2016"])    # kết quả luật vẫn còn, LLM không phá được
        self.assertTrue(all(c["method"] == "rule" for c in J["2001"]["citations_precedent"]))
        v = pipeline.stage_validate(P, prog, REPO, log=q); self.assertTrue(v["ok"], v)

    def test_rules_mode_and_cache_invalidation(self):
        root, P, prog = setup(self); q = lambda *a: None
        pipeline.stage_judgments_ingest(P, prog, log=q); pipeline.stage_judgments_process(P, prog, log=q)
        r = pipeline.stage_citations_llm(P, prog, cfg={"mode": "rules"}, log=q); self.assertTrue(r["complete"])
        r_same = pipeline.stage_citations_llm(P, prog, cfg={"mode": "rules"}, log=q); self.assertEqual(r_same["n_new"], 0)
        r_other = pipeline.stage_citations_llm(P, prog, cfg={"mode": "rules", "max_windows": 3}, log=q); self.assertGreater(r_other["n_new"], 0)   # đổi cấu hình → khoá khác
        with self.assertRaises(ValueError): pipeline.stage_citations_llm(P, prog, cfg={"mode": "hybrid"}, llm=None, log=q)

    def test_rules_mode_merge_is_conservative(self):
        root, P, prog = setup(self); q = lambda *a: None; cfg = {"mode": "rules"}
        pipeline.stage_judgments_ingest(P, prog, log=q); pipeline.stage_judgments_process(P, prog, log=q)
        pipeline.stage_citations_llm(P, prog, cfg=cfg, log=q); pipeline.stage_citations_merge(P, prog, cfg=cfg, log=q)
        J = {j["source"]["case_id"]: j for j in read_jsonl(P.judg_dir / "judgments.jsonl")}
        self.assertEqual([c["precedent_id"] for c in J["2001"]["citations_precedent"]], ["AL-08/2016"])
        self.assertEqual(J["2002"]["citations_precedent"], [])                        # gợi ý BM25 (độ tin cậy 0.4) không tự thêm, chỉ vào review
        self.assertEqual(J["2003"]["citations_precedent"], [])        # lời đề nghị của bị đơn bị hạ xuống 'đương sự'; 'án lệ này' (không số) cần LLM mới nối được
        self.assertTrue(any(m.get("who") == "party" for m in J["2003"]["quality"]["citation_extraction"]["party_or_other_mentions"]))
        v = pipeline.stage_validate(P, prog, REPO, log=q); self.assertTrue(v["ok"], v)

    def test_hf_batching_logic_with_stub_torch(self):
        import contextlib
        class OOM(Exception): pass
        class Cuda:
            OutOfMemoryError = OOM
            @staticmethod
            def empty_cache(): pass
        class Torch:
            cuda = Cuda
            @staticmethod
            def inference_mode(): return contextlib.nullcontext()
        class Arr(list):
            @property
            def shape(self): return (len(self), len(self[0]) if self else 0)
        class Enc(dict):
            def to(self, d): return self
        class Tok:
            pad_token_id = 0
            def apply_chat_template(self, msgs, tokenize=False, add_generation_prompt=True): return msgs[-1]["content"]
            def __call__(self, texts, **kw):
                L = max(len(t) for t in texts); return Enc(input_ids=Arr([[1] * L for _ in texts]), texts=texts)
            def decode(self, ids, skip_special_tokens=True): return "".join(chr(i) for i in ids)
        class Model:
            device = "cpu"; calls = []
            def generate(self, texts=None, input_ids=None, **kw):
                self.calls.append(len(texts))
                if len(texts) > 2: raise OOM()
                return [list(r) + [ord(t[0])] for r, t in zip(input_ids, texts)]
        h = object.__new__(lx.HFChatLLM); h.tok, h.model, h.torch, h.bs, h.max_in = Tok(), Model(), Torch, 6, 100
        prompts = ["a" * 5, "b" * 9, "c" * 7, "d" * 3, "e" * 8]
        self.assertEqual(h.generate(prompts), ["a", "b", "c", "d", "e"])         # đúng thứ tự dù sắp theo độ dài + tự giảm batch khi OOM
        self.assertIn(1, set(Model.calls) | {2}); self.assertTrue(max(Model.calls[-3:]) <= 2)

    def test_ingest_does_not_clobber_legacy_metadata(self):
        """Lỗi thực tế: HTML không đọc được trường → bản ghi mới rỗng không được ghi đè metadata của judgments.jsonl cũ."""
        root = Path(tempfile.mkdtemp()); P = pipeline.make_paths(root); prog = Progress(P.progress); q = lambda *a: None
        for cid in ("2001", "2002"):
            d = P.inputs / "cases" / "details" / cid; d.mkdir(parents=True)
            (d / "detail.html").write_text("<html><body><p>không có trường nào</p></body></html>", encoding="utf-8")
            (d / "full_text.txt").write_text(txt(cid) + "\n" + "Nội dung bổ sung dài. " * 20, encoding="utf-8")
        legacy = [{"case_id": c, "url": f"u{c}", "kind": "Bản án", "judgment_number": f"{c}/2017/HNGĐ-ST", "judgment_date": "22/09/2017", "court": "Tòa án nhân dân huyện A, tỉnh B",
                   "fields": {"Cấp xét xử": "Sơ thẩm", "Loại vụ/việc": "Hôn nhân và gia đình"}, "full_text": ""} for c in ("2001", "2002")]
        P.extracted.mkdir(parents=True, exist_ok=True)
        (P.extracted / "judgments.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in legacy), encoding="utf-8")
        pipeline.stage_judgments_ingest(P, prog, log=q)
        self.assertTrue((P.extracted / "judgments.legacy.jsonl").exists())
        recs = {r["case_id"]: r for r in read_jsonl(P.extracted / "judgments.jsonl")}
        self.assertEqual(recs["2001"]["court"], "Tòa án nhân dân huyện A, tỉnh B"); self.assertEqual(recs["2001"]["fields"]["Cấp xét xử"], "Sơ thẩm"); self.assertTrue(recs["2001"]["full_text"].strip())
        pipeline.stage_judgments_ingest(P, prog, log=q)                                       # chạy lại: vẫn không mất metadata
        pipeline.stage_judgments_process(P, prog, log=q)
        d = pipeline.diagnose(P); self.assertEqual(d["error_reasons"], []); self.assertEqual(d["empty_court"], 0)
        # giả lập sự cố đã xảy ra: shard toàn lỗi → retry_judgment_errors xoá lỗi để xử lý lại
        for f in (P.judg_dir / "shards").glob("part-*.jsonl"): f.write_text(json.dumps({"case_id": "2001", "error": "văn bản quá ngắn (0 ký tự)"}) + "\n", encoding="utf-8")
        self.assertEqual(pipeline.diagnose(P)["error_reasons"][0][1], 1)
        self.assertEqual(pipeline.retry_judgment_errors(P, prog, log=q), 1)
        pipeline.stage_judgments_process(P, prog, log=q); self.assertEqual(pipeline.diagnose(P)["error_reasons"], [])

    def test_user_scenario_short_fulltext_junk_html_rebuild(self):
        """Dữ liệu thật: full_text.txt của crawler quá ngắn (chỉ PDF có nội dung), detail.html có menu rác 'Thẩm phán: Điều tra viên'."""
        root = Path(tempfile.mkdtemp()); P = pipeline.make_paths(root); prog = Progress(P.progress); q = lambda *a: None
        pipeline.stage_schemas(REPO, P, prog, log=q); build_precedents(P.inputs); pipeline.stage_anle_json(P, prog, repo_dir=REPO, log=q)
        junk = "<dl><dt>Thẩm phán</dt><dd>Điều tra viên</dd><dt>Luật sư</dt><dd>Khác ...</dd></dl>"
        legacy = []
        for cid in ("2001", "2002"):
            d = P.inputs / "cases" / "details" / cid; d.mkdir(parents=True)
            (d / "detail.html").write_text(html(cid, "Có áp dụng | 0 | 08/2016/AL").replace("<dl>", junk + "<dl>", 1), encoding="utf-8")
            (d / "full_text.txt").write_text("TRANG CHỦ\nBản án", encoding="utf-8"); make_pdf(d / "judgment_0.pdf", txt(cid))
            legacy.append({"case_id": cid, "url": f"u{cid}", "kind": "Bản án", "judgment_number": f"{cid}/2017/HNGĐ-ST", "judgment_date": "22/09/2017",
                           "court": "Tòa án nhân dân huyện A, tỉnh B", "fields": {"Cấp xét xử": "Sơ thẩm", "Loại vụ/việc": "Hôn nhân và gia đình"}, "full_text": "TRANG CHỦ\nBản án"})
        with zipfile.ZipFile(P.inputs / "old.zip", "w") as z: z.writestr("x/judgments.jsonl", "\n".join(json.dumps(r, ensure_ascii=False) for r in legacy))
        P.extracted.mkdir(parents=True, exist_ok=True); (P.extracted / "judgments.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in legacy), encoding="utf-8")
        pipeline.stage_judgments_process(P, prog, log=q)                                  # như notebook cũ: toàn lỗi 'quá ngắn'
        self.assertEqual(len(pipeline.diagnose(P)["error_reasons"]), 1)
        pipeline.stage_judgments_ingest(P, prog, log=q)                                   # ingest kiểu cũ làm hỏng (không có bản sao legacy)
        (P.extracted / "judgments.legacy.jsonl").unlink(missing_ok=True)
        after = pipeline.rebuild_after_fix(P, prog, log=q)
        self.assertTrue(after["legacy_backup_exists"]); self.assertEqual(after["short_text_<200"], 0)
        rec = {r["case_id"]: r for r in read_jsonl(P.extracted / "judgments.jsonl")}["2001"]
        self.assertEqual(rec["text_source"], "pdf"); self.assertNotIn("Thẩm phán", rec["fields"]); self.assertIn("Thẩm phán", rec["fields_extra"]); self.assertEqual(rec["fields"]["Cấp xét xử"], "Sơ thẩm")
        pipeline.stage_judgments_process(P, prog, log=q)
        self.assertEqual(pipeline.diagnose(P)["error_reasons"], [])
        self.assertEqual(sum(1 for _ in read_jsonl(P.judg_dir / "judgments.jsonl")), 2)

    def test_recover_legacy_from_old_zip(self):
        root = Path(tempfile.mkdtemp()); P = pipeline.make_paths(root); P.inputs.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(P.inputs / "old.zip", "w") as z: z.writestr("x/judgments.jsonl", json.dumps({"case_id": "9", "court": "T"}) + "\n")
        pipeline.recover_legacy(P, Progress(P.progress), log=lambda *a: None)
        self.assertEqual(next(read_jsonl(P.extracted / "judgments.legacy.jsonl"))["court"], "T")

    def test_windows_and_verify(self):
        text = "Mở đầu.\nNHẬN ĐỊNH CỦA TÒA ÁN:\n[1] Hội đồng xét xử áp dụng Án lệ số 08/2016/AL. Tiếp theo là câu khác.\nQUYẾT ĐỊNH:\nXong."
        from anlebench.judgment_ingest import segment
        secs, _ = segment(text); ws = lx.find_windows(text, secs, {8: 2016})
        self.assertEqual(len(ws), 1); self.assertTrue(ws[0]["court_section"]); self.assertEqual(ws[0]["explicit"][0]["precedent_id"], "AL-08/2016")
        good = [{"precedent": "08/2016/AL", "who": "Hội đồng xét xử", "usage": "áp dụng", "evidence": "Hội đồng xét xử áp dụng Án lệ số 08/2016/AL"}]
        v = lx.verify_window(good, ws[0], {"AL-08/2016"}); self.assertEqual((v[0]["who"], v[0]["usage"], v[0]["confidence"]), ("court", "applied", 0.95))
        bad = [{"precedent": "AL-77/2020", "who": "court", "usage": "applied", "evidence": "không có trong văn bản đâu nhé"}]
        v = lx.verify_window(bad, ws[0], {"AL-08/2016"}); self.assertIsNone(v[0]["precedent_id"]); self.assertEqual(v[0]["confidence"], 0.0)
        self.assertIsNone(lx.parse_mentions("xin lỗi tôi không biết")); self.assertEqual(lx.parse_mentions('```json\n{"mentions": []}\n```'), [])

    def test_retrieval(self):
        root, P, prog = setup(self)
        idx = PrecedentIndex(list(read_jsonl(P.precedents)))
        self.assertEqual(idx.search("tranh chấp hợp đồng bảo hiểm nhân thọ, đóng phí", 1)[0][0], "AL-04/2016")
        self.assertEqual(idx.search("chung sống như vợ chồng, hôn nhân thực tế", 1)[0][0], "AL-08/2016")


if __name__ == "__main__":
    unittest.main()
