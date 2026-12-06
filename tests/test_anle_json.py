"""Án lệ thô NN_YYYY.json → precedents:  python -m unittest tests.test_anle_json -v"""
import copy, json, subprocess, sys, tempfile, unittest, zipfile
from pathlib import Path
from jsonschema import Draft202012Validator

from anlebench import anle_json, schemas_ext

REPO = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
REC = json.loads((FIX / "1_2016.json").read_text(encoding="utf-8"))[0]


def _schemas():
    subprocess.run([sys.executable, "build_schemas.py"], cwd=REPO, check=True, capture_output=True); schemas_ext.apply(REPO / "schemas")
    return REPO / "schemas"


class T(unittest.TestCase):
    def test_adapter_on_real_sample(self):
        p, issues, info = anle_json.to_precedent(copy.deepcopy(REC), "1_2016.json")
        self.assertEqual(issues, []); self.assertEqual((p["precedent_id"], p["so_hieu"]), ("AL-01/2016", "01/2016/AL"))
        self.assertEqual(p["ngay_thong_qua"], "2016-04-06"); self.assertEqual(p["quyet_dinh_cong_bo"], {"ngay": "2016-04-06"})
        self.assertEqual(p["source_judgment"], {"so_hieu": "04/2014/HS-GĐT", "loai": "giam_doc_tham"}); self.assertEqual(p["linh_vuc"], "hinh_su")
        self.assertEqual(p["ten"], ""); self.assertIsNone(p["ngay_hieu_luc"])                                  # không bịa dữ liệu thiếu
        self.assertEqual([x["prov_id"] for x in p["provisions_cited"]], ["15/1999/QH10#d93.k1.m", "15/1999/QH10#d93.k1.n", "15/1999/QH10#d104.k3"])
        h = p["holdings"][0]; self.assertIn("abstract", h); self.assertNotIn("tinh_huong", h)               # abstract 2016 không tách được
        self.assertEqual(h["provisions"], [x["prov_id"] for x in p["provisions_cited"]])
        ts = p["text_sections"]; self.assertEqual(ts["nhan_dinh"][0]["text"], REC["content"]["precedent_content"])
        self.assertTrue(ts["nhan_dinh"][0]["in_an_le_content"]); self.assertEqual(p["vi_tri_noi_dung"]["doan"], [1])
        self.assertEqual(ts["noi_dung_vu_an"], REC["content"]["case_content"]); self.assertTrue(ts["quyet_dinh"].startswith("1. "))
        self.assertEqual(info["unmapped_laws"], []); self.assertEqual(info["unknown_keys"], [])

    def test_output_validates_against_schemas(self):
        sd = _schemas(); p, _, _ = anle_json.to_precedent(copy.deepcopy(REC), "1_2016.json")
        for name, obj in (("precedents", p), ("anle_json", REC)):
            v = Draft202012Validator(json.loads((sd / f"{name}.schema.json").read_text(encoding="utf-8")))
            self.assertEqual([e.message[:100] for e in v.iter_errors(obj)], [], name)

    def test_split_abstract(self):
        self.assertEqual(anle_json.split_abstract("Tình huống án lệ: A bị kiện.\nGiải pháp pháp lý: Tòa phải xử B."), ("A bị kiện.", "Tòa phải xử B."))
        self.assertEqual(anle_json.split_abstract("- Tình huống án lệ 1: X\n- Giải pháp pháp lý 1: Y"), ("X", "Y"))
        self.assertIsNone(anle_json.split_abstract("Chỉ có một câu khái quát không có nhãn."))
        r = copy.deepcopy(REC); r["abstract"] = "Tình huống án lệ: Hai bên tranh chấp.\nGiải pháp pháp lý: Tòa xác định hợp đồng vô hiệu."
        p, _, _ = anle_json.to_precedent(r, "1_2016.json"); h = p["holdings"][0]
        self.assertEqual((h["tinh_huong"], h["giai_phap_phap_ly"]), ("Hai bên tranh chấp.", "Tòa xác định hợp đồng vô hiệu.")); self.assertNotIn("abstract", h)

    def test_law_to_prov(self):
        f = anle_json.law_to_prov
        self.assertEqual(f({"name": "Bộ luật Hình sự", "year": 1999, "article": 93, "clause": 1, "point": "m"}, "2016-04-06")["prov_id"], "15/1999/QH10#d93.k1.m")
        self.assertEqual(f({"name": "Bộ luật Hình sự", "year": 2015, "article": 134}, "2020-01-01")["prov_id"], "100/2015/QH13#d134")
        self.assertEqual(f({"name": "Bộ luật dân sự", "article": 357, "clause": 2}, "2018-05-01")["prov_id"], "91/2015/QH13#d357.k2")      # chọn bản theo ngày thông qua
        self.assertEqual(f({"name": "Luật Đất đai năm 2013", "article": 12, "point": "đ", "clause": 1}, None)["prov_id"], "45/2013/QH13#d12.k1.dd")
        self.assertIsNone(f({"name": "Văn bản lạ không có trong bảng", "article": 1}, None)["prov_id"])
        self.assertEqual(f({"name": "Nghị quyết số 03/2012/NQ-HĐTP", "article": 2}, None)["prov_id"], "03/2012/NQ-HĐTP#d2")
        self.assertEqual(f({"name": "Bộ luật Hình sự", "year": 1999, "article": 93, "clause": 1, "point": "m"}, None)["ref"], "Điểm m khoản 1 Điều 93 Bộ luật Hình sự năm 1999")

    def test_missing_required_fields_go_to_incomplete_not_invented(self):
        for field in ("adoption_date", "publication_date", "precedent_source"):
            r = copy.deepcopy(REC); r.pop(field); p, issues, _ = anle_json.to_precedent(r, "1_2016.json")
            self.assertIsNone(p, field); self.assertIn(field, issues[0])
        r = copy.deepcopy(REC); r["content"]["precedent_content"] = ""; self.assertIsNone(anle_json.to_precedent(r, "1_2016.json")[0])
        r = copy.deepcopy(REC); r["keywords"] = []; self.assertIsNone(anle_json.to_precedent(r, "1_2016.json")[0])
        r = copy.deepcopy(REC); r["id"] = "abc"; self.assertIsNone(anle_json.to_precedent(r, "x.json")[0])

    def test_filename_vs_id_mismatch_is_reported_and_id_wins(self):
        p, issues, _ = anle_json.to_precedent(copy.deepcopy(REC), "2_2016.json")
        self.assertEqual(p["precedent_id"], "AL-01/2016"); self.assertTrue(any("khác id" in i for i in issues))

    def test_unknown_keys_and_unmapped_laws_are_reported(self):
        r = copy.deepcopy(REC); r["extra"] = 1; r["content"]["note"] = "x"; r["law_citation"].append({"type": "resolution", "name": "Nghị quyết lạ", "article": 3})
        p, _, info = anle_json.to_precedent(r, "1_2016.json")
        self.assertEqual(info["unknown_keys"], ["extra", "content.note"]); self.assertEqual(len(info["unmapped_laws"]), 1)
        self.assertIsNone(p["provisions_cited"][-1]["prov_id"])

    def test_find_source_zip_dir_loose_and_missing(self):
        d = Path(tempfile.mkdtemp()); (d / "inputs").mkdir()
        with self.assertRaises(FileNotFoundError): anle_json.find_source(d / "inputs")
        with zipfile.ZipFile(d / "inputs" / "judgments.zip", "w") as z: z.writestr("details/1/full_text.txt", "x")        # zip bản án không bị nhầm
        with self.assertRaises(FileNotFoundError): anle_json.find_source(d / "inputs")
        with zipfile.ZipFile(d / "inputs" / "anle.zip", "w") as z:
            z.writestr("__MACOSX/._1_2016.json", "x"); z.writestr("data/1_2016.json", json.dumps([REC]))
        s = anle_json.find_source(d / "inputs"); self.assertEqual(s["kind"], "zip")
        items, errs = anle_json.load_records(s); self.assertEqual((len(items), errs), (1, []))
        (d / "in2").mkdir(); (d / "in2" / "sub").mkdir(); (d / "in2" / "sub" / "12_2017.json").write_text(json.dumps([REC]), encoding="utf-8")
        self.assertEqual(anle_json.find_source(d / "in2")["kind"], "dir")
        (d / "in3").mkdir(); (d / "in3" / "5_2016.json").write_text(json.dumps(REC), encoding="utf-8")                   # object (không phải mảng) cũng được
        items, _ = anle_json.load_records(anle_json.find_source(d / "in3")); self.assertEqual(len(items), 1)

    def test_load_records_reports_bad_files_and_sorts(self):
        d = Path(tempfile.mkdtemp())
        for n, c in (("10_2017.json", json.dumps([REC])), ("2_2016.json", json.dumps([REC])), ("3_2016.json", "{không phải json"), ("4_2016.json", "[1, 2]")):
            (d / n).write_text(c, encoding="utf-8")
        items, errs = anle_json.load_records({"kind": "dir", "path": d})
        self.assertEqual([i["file"] for i in items], ["2_2016.json", "10_2017.json"]); self.assertEqual(sorted(e["file"] for e in errs), ["3_2016.json", "4_2016.json"])

    def test_build_precedents_duplicates_coverage_report(self):
        d = Path(tempfile.mkdtemp()); r2 = copy.deepcopy(REC); r2["id"] = "03/2016/AL"; bad = copy.deepcopy(REC); bad["id"] = "05/2016/AL"; bad.pop("keywords")
        items = [{"file": "1_2016.json", "record": REC}, {"file": "1b_2016.json", "record": REC}, {"file": "3_2016.json", "record": r2}, {"file": "5_2016.json", "record": bad}]
        rep = anle_json.build_precedents(items, d / "p.jsonl", d / "inc.jsonl", d / "rep.json")
        self.assertEqual((rep["n_precedents"], rep["n_incomplete"], rep["n_duplicates"]), (2, 1, 1))
        self.assertEqual(rep["coverage"]["missing_numbers"], [2]); self.assertEqual(rep["incomplete"][0]["id"], "05/2016/AL")
        self.assertEqual([json.loads(l)["precedent_id"] for l in (d / "p.jsonl").read_text(encoding="utf-8").splitlines()], ["AL-01/2016", "AL-03/2016"])


if __name__ == "__main__":
    unittest.main()
