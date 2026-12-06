"""Dựng notebooks/legal_case_bench_pipeline_v2.ipynb:  python scripts/build_notebook_v2.py
Notebook là bản tự chứa: mã nguồn các module v2 được nhúng trong một ô (tự ghi đè vào repo đã clone), nên không cần commit gì trước."""
import sys
from pathlib import Path
import nbformat as nbf

ROOT = Path(__file__).resolve().parent.parent
EMBED = ["anlebench/judgment_sources.py", "anlebench/anle_retrieval.py", "anlebench/llm_extract.py", "anlebench/citations_v2.py",
         "anlebench/pipeline.py", "anlebench/schemas_ext.py", "anlebench/validate_outputs.py"]
C = []
md = lambda s: C.append(("md", s.strip("\n")))
code = lambda s, hide=False: C.append(("code", s.strip("\n"), hide))

md("""
# legal_case_bench_ds v2 — Nạp bản án (3 dạng) + trích dẫn án lệ bằng LLM nhỏ (Colab T4, chạy tiếp được)

Notebook này **nối tiếp notebook cũ**: dùng cùng thư mục Drive, cùng file `PROGRESS`, cùng shard `outputs/judgments/shards/`. Chạy lại từ đầu bất cứ lúc nào — bước nào xong sẽ tự bỏ qua.

| # | Giai đoạn | Ghi chú | Output (Drive) |
|---|-----------|---------|----------------|
| 1–2 | cấu hình, repo, **nạp bản vá v2** | | — |
| 3 | dựng schema (thêm `method/confidence/evidence/resolution` cho `citations_precedent`) | | `repo/schemas/` |
| 4 | nạp án lệ thô `NN_YYYY.json` | như cũ | `outputs/precedents/` |
| 5 | **nạp bản án 3 dạng** `detail.html` · `full_text.txt` · `judgment_N.pdf` | **mới** (thay `judgments_unzip`) | `work/judgments_extracted/` |
| 6 | xem thử kết quả nạp | **mới** | — |
| 7 | xử lý bản án theo luật (làm sạch, chia đoạn, điều luật, án lệ nêu số) | như cũ, chạy tiếp từ shard cũ | `outputs/judgments/shards/` |
| 8–9 | **LLM nhỏ** + BM25: tìm mọi chỗ nhắc án lệ, ai nói, áp dụng hay không | **mới**, có cache, chạy tiếp được | `outputs/judgments/llm_cache/` |
| 10 | **gộp** vào `judgments.jsonl`, `cited_by` cho án lệ, `review_queue.csv` | **mới** | `outputs/judgments/`, `outputs/precedents/` |
| 11–12 | kiểm tra schema + báo cáo | | `outputs/validation_report.json` |

**Cách chống LLM bịa:** mã án lệ chỉ được chọn trong danh sách ứng viên (số nêu rõ trong bản án + gợi ý của cổng + BM25 top-k), và phần `evidence` LLM trích phải có **nguyên văn** trong bản án; không đạt thì hạ độ tin cậy hoặc bỏ. Mọi mục `needs_review` / `review_queue.csv` vẫn cần người kiểm tra.

**Chuẩn bị:** bật GPU T4 (*Runtime → Change runtime type → T4 GPU*) nếu dùng LLM (`LLM_MODE = "hybrid"`/`"llm"`); `"rules"` chạy được trên CPU, không cần mô hình.
Đặt vào `MyDrive/LEGAL/legal_case_bench_ds_data/inputs/`: zip **hoặc** thư mục chứa các vụ án (`details/<case_id>/detail.html|full_text.txt|judgment_N.pdf`). Án lệ thô `NN_YYYY.json` như cũ (`ANLE_SOURCE`).
""")

code('''
# ===== CELL 1: CẤU HÌNH + DRIVE + REPO =====
import os, sys, json, subprocess, shutil, zipfile, importlib.util
from pathlib import Path

# --- cấu hình chung (giữ như notebook cũ) ---
DRIVE_SUBDIR   = "legal_case_bench_ds_data"
REPO_URL       = "https://github.com/TPPKN2000/legal_case_bench_ds.git"   # để "" nếu dùng zip trên Drive
EXPECTED_ANLE  = int(os.environ.get("ANLE_EXPECTED", 90))
TIME_BUDGET_MIN_JUDGMENTS = 50     # phút tối đa cho bước xử lý bản án theo luật trong 1 phiên (None = không giới hạn)
REQUIRE_ANLE   = True
BATCH          = 200
ANLE_SOURCE    = "/content/drive/MyDrive/LEGAL/anle_json"   # thư mục/zip chứa NN_YYYY.json; None = tự tìm trong inputs/

# --- MỚI: nạp 3 dạng ---
JUDGMENT_SOURCE = None     # None = tự tìm zip/thư mục vụ án trong inputs/ ; hoặc đường dẫn cụ thể
PDF_MODE        = "fallback"   # "fallback" (chỉ đọc PDF khi full_text thiếu/kém) | "always" | "never"
OCR             = False        # True: OCR PDF quét (cần: apt-get install tesseract-ocr tesseract-ocr-vie + pip install pytesseract)
INGEST_BUDGET_MIN = 40

# --- MỚI: LLM ---
LLM_MODE       = "hybrid"      # "rules" (không LLM, CPU) | "hybrid" (khuyên dùng) | "llm" (mọi đoạn có chữ 'án lệ')
LLM_BACKEND    = "hf"          # "hf" (Qwen trên Colab) | "mock" (thử luồng, không cần GPU)
LLM_PRESET     = "balanced"    # "fast" Qwen2.5-1.5B | "balanced" Qwen2.5-3B | "quality" Qwen2.5-7B 4-bit
LLM_MODEL      = None          # ghi đè: vd "Qwen/Qwen2.5-3B-Instruct"
LLM_TIME_BUDGET_MIN = 60       # phút tối đa cho bước LLM trong 1 phiên
MIN_CONFIDENCE = 0.55          # dưới ngưỡng: không đưa vào citations_precedent, chỉ vào review_queue.csv
CHUNK          = 6             # số bản án mỗi lần ghi cache

try:
    from google.colab import drive
    drive.mount("/content/drive")
    DRIVE_ROOT = Path("/content/drive/MyDrive/LEGAL") / DRIVE_SUBDIR
    IN_COLAB = True
except ImportError:
    DRIVE_ROOT = Path(os.environ.get("LOCAL_DRIVE_ROOT", "./drive_local")) / DRIVE_SUBDIR
    IN_COLAB = False
DRIVE_ROOT.mkdir(parents=True, exist_ok=True)
(DRIVE_ROOT / "inputs").mkdir(exist_ok=True); (DRIVE_ROOT / "repo").mkdir(exist_ok=True)

REPO_DIR = Path(os.environ.get("REPO_DIR", "/content/legal_case_bench_ds" if IN_COLAB else "./legal_case_bench_ds"))
if not (REPO_DIR / "build_schemas.py").exists():
    zr = DRIVE_ROOT / "repo" / "legal_case_bench_ds.zip"
    if zr.exists():
        with zipfile.ZipFile(zr) as z: z.extractall(REPO_DIR.parent)
    elif REPO_URL:
        subprocess.run(["git", "clone", "--depth", "1", REPO_URL, str(REPO_DIR)], check=True)
    if not (REPO_DIR / "build_schemas.py").exists() and REPO_DIR.parent.joinpath("legal_case_bench_ds-main", "build_schemas.py").exists():
        shutil.move(str(REPO_DIR.parent / "legal_case_bench_ds-main"), str(REPO_DIR))
if not (REPO_DIR / "anlebench" / "anle_json.py").exists():      # repo chưa có package xử lý bản cũ → phủ bản vá cũ từ Drive
    pz = DRIVE_ROOT / "repo" / "legal_case_bench_ds_patch.zip"
    if not pz.exists():
        raise FileNotFoundError(f"Repo thiếu anlebench/anle_json.py. Commit bản vá cũ vào repo, hoặc đặt legal_case_bench_ds_patch.zip vào {pz.parent}")
    with zipfile.ZipFile(pz) as z: z.extractall(REPO_DIR)
print("Drive root:", DRIVE_ROOT); print("Repo      :", REPO_DIR)
''')

# --- ô nhúng mã nguồn ---
src = ["#@title CELL 2a: Mã nguồn bản vá v2 (7 file; tự ghi đè vào repo — không cần sửa)", "import hashlib", "V2 = {}"]
for rel in EMBED:
    t = (ROOT / rel).read_text(encoding="utf-8")
    assert "'''" not in t, f"{rel} chứa ''' (không nhúng được)"
    assert not t.rstrip().endswith("\\"), rel
    src.append(f"V2[{rel!r}] = r'''{t}'''")
src += ["", "changed = []", "for rel, text in V2.items():", "    dst = REPO_DIR / rel; dst.parent.mkdir(parents=True, exist_ok=True)",
        "    if not dst.exists() or dst.read_text(encoding='utf-8') != text:", "        dst.write_text(text, encoding='utf-8'); changed.append(rel)",
        "print('Đã cập nhật:', changed if changed else '(không đổi, đã là bản v2)')"]
code("\n".join(src), hide=True)

code('''
# ===== CELL 2b: CÀI THƯ VIỆN + NẠP PACKAGE =====
def _pip(*pkgs):
    cmd = [sys.executable, "-m", "pip", "install", "-q", *pkgs]
    if subprocess.run(cmd).returncode != 0: subprocess.run(cmd + ["--break-system-packages"], check=True)

_need = {"jsonschema": "jsonschema", "bs4": "beautifulsoup4", "lxml": "lxml", "pymupdf": "pymupdf"}
_missing = [pip for mod, pip in _need.items() if importlib.util.find_spec(mod) is None]
if LLM_MODE != "rules" and LLM_BACKEND == "hf":
    _missing += [pip for mod, pip in {"transformers": "transformers", "accelerate": "accelerate", "bitsandbytes": "bitsandbytes"}.items() if importlib.util.find_spec(mod) is None]
if _missing: _pip(*_missing)
sys.path.insert(0, str(REPO_DIR))
for m in [m for m in list(sys.modules) if m == "anlebench" or m.startswith("anlebench.")]: del sys.modules[m]    # nạp lại sau khi ghi đè

from anlebench import pipeline, anle_json, judgment_ingest, judgment_sources, llm_extract, citations_v2
from anlebench.progress import Progress
anle_json.EXPECTED_COUNT = EXPECTED_ANLE
P = pipeline.make_paths(DRIVE_ROOT)
prog = Progress(P.progress)                               # ← file PROGRESS trên Drive (dùng chung với notebook cũ)
for _old in ("anle_crawl", "anle_dataset", "anle_unzip", "anle_parse"):
    if _old in prog.data["stages"]: prog.reset(_old)
print(prog.summary())
''')

code('''
# ===== CELL 3: DỰNG SCHEMA =====
pipeline.stage_schemas(REPO_DIR, P, prog)
''')

md("## Giai đoạn 4 — Án lệ thô `NN_YYYY.json` (như notebook cũ)")
code('''
# ===== CELL 4: NẠP ÁN LỆ THÔ → precedents.jsonl =====
try:
    rep = pipeline.stage_anle_json(P, prog, repo_dir=REPO_DIR, source=ANLE_SOURCE)
except FileNotFoundError as e:
    if REQUIRE_ANLE: raise
    print("[CẢNH BÁO]", e); rep = None
if rep:
    print("Bao phủ:", rep["coverage"])
    if rep["n_incomplete"]: print("Thiếu trường bắt buộc:", [(x["file"], x["issues"]) for x in rep["incomplete"]][:10])
    if rep["load_errors"]: print("File không đọc được:", rep["load_errors"][:10])
    if rep["duplicates"]: print("Trùng id:", rep["duplicates"][:10])
    print("Điều luật chưa map được prov_id:", list(rep["unmapped_laws"].items())[:15])
''')

md("""## Giai đoạn 5 — Nạp bản án 3 dạng
Mỗi vụ nằm trong một thư mục (tên = `case_id`) gồm `detail.html`, `full_text.txt` (hoặc `fulltext.txt`) và `judgment_N.pdf`. Zip được đọc trực tiếp, **không giải nén cả zip**.
- Văn bản được chọn theo **điểm "giống bản án"** (độ dài, có NHẬN ĐỊNH/QUYẾT ĐỊNH, ít lỗi font): `full_text` → PDF → HTML. Mặc định PDF chỉ được đọc khi `full_text` thiếu/kém.
- `detail.html`: lấy metadata (số bản án, ngày, toà, cấp xét xử…) và nhãn **"Áp dụng án lệ"** của cổng (dùng làm gợi ý ứng viên và để đối chiếu).
- **Chạy tiếp được:** kết quả ghi nối tiếp vào `work/judgments_extracted/ingest_v2.jsonl`; vụ đã nạp được bỏ qua.
- `judgments.jsonl` cũ (nếu có) được giữ cho các vụ lần này không có; vụ trùng → bản mới thắng.
""")
code('''
# ===== CELL 5: NẠP BẢN ÁN 3 DẠNG =====
try:
    ing = pipeline.stage_judgments_ingest(P, prog, source=JUDGMENT_SOURCE, pdf_mode=PDF_MODE, ocr=OCR,
                                          time_budget_s=INGEST_BUDGET_MIN * 60 if INGEST_BUDGET_MIN else None)
    print({k: v for k, v in ing.items() if k != "generated_at"})
    print("Hoàn tất." if ing["complete"] else "CHƯA XONG → chạy lại ô này để tiếp tục.")
except FileNotFoundError as e:
    print("[Không thấy thư mục vụ án]", e)
    zp = next((z for z in sorted(P.inputs.glob("*.zip")) if "judgments.jsonl" in " ".join(zipfile.ZipFile(z).namelist())), None)
    if zp:
        print("→ Dùng đường cũ: zip có judgments.jsonl:", zp.name); pipeline.stage_judgments_unzip(P, prog, zip_path=str(zp))
    else:
        raise
''')
code('''
# ===== CELL 6: XEM THỬ KẾT QUẢ NẠP (kiểm tra parser HTML/PDF trên dữ liệu thật) =====
import random, itertools
recs = list(pipeline.read_jsonl(P.extracted / "judgments.jsonl"))
print(f"{len(recs)} vụ")
bad = [r["case_id"] for r in recs if not (r.get("full_text") or "").strip()]
print("Không có văn bản:", len(bad), bad[:10])
print("Nguồn văn bản:", {k: sum(1 for r in recs if r.get("text_source") == k) for k in ("fulltext", "pdf", "html", None)})
print("Đọc được detail.html:", sum(1 for r in recs if r.get("html_parsed")), "| có nhãn cổng 'Áp dụng án lệ':", sum(1 for r in recs if r.get("portal_applied") is not None),
      "| có mã án lệ trong nhãn cổng:", sum(1 for r in recs if r.get("portal_anle_ids")))
if recs and not any(r.get("html_parsed") for r in recs):
    print("⚠ Không đọc được detail.html nào: parser HTML là heuristic, hãy gửi 1 file detail.html thật để chỉnh judgment_sources.parse_detail_html.")
for r in random.Random(0).sample(recs, min(3, len(recs))):
    print("\\n---", r["case_id"], "| nguồn:", r.get("text_source"), "| điểm:", {k: v.get("score") for k, v in (r.get("text_sources") or {}).items() if isinstance(v, dict)})
    print("  số:", r.get("judgment_number"), "| ngày:", r.get("judgment_date"), "| toà:", r.get("court"))
    print("  fields:", list((r.get("fields") or {}).items())[:8])
    print("  cổng:", r.get("portal_applied"), r.get("portal_anle_ids"), (r.get("portal_anle_raw") or "")[:120])
    print("  văn bản:", (r.get("full_text") or "")[:300].replace("\\n", " ⏎ "))
''')

code('''
# ===== CELL 6b: CHẨN ĐOÁN + KHÔI PHỤC (chạy khi ô 7 báo nhiều bản án lỗi) =====
d = pipeline.diagnose(P)
for k, v in d.items(): print(f"{k:<24}", v)
# Có lỗi cũ trong shard (vd 'văn bản quá ngắn' vì full_text của crawler kém) hoặc chưa có bản sao judgments gốc → khôi phục một lần:
if d["error_reasons"] or not d["legacy_backup_exists"]:
    d = pipeline.rebuild_after_fix(P, prog, source=JUDGMENT_SOURCE, pdf_mode=PDF_MODE, ocr=OCR)
    print("→ giờ chạy ô 7 để xử lý lại các bản án")
''')

md("""## Giai đoạn 7 — Xử lý bản án theo luật (như cũ)
Làm sạch, chia đoạn (NỘI DUNG VỤ ÁN / NHẬN ĐỊNH / QUYẾT ĐỊNH), điều luật → `prov_id`, án lệ có **số nêu rõ**. Shard cũ được giữ; chỉ vụ mới được xử lý.
Nếu bạn **đổi nguồn văn bản** cho các vụ đã xử lý (vd bật `PDF_MODE="always"`) thì chạy `pipeline.reset_judgment_shards(P, prog)` rồi chạy lại ô này (shard và cache cũ được chuyển sang `backup_<giờ>`).
""")
code('''
# ===== CELL 7: XỬ LÝ BẢN ÁN THEO LUẬT (shard + checkpoint; chạy lại để tiếp tục) =====
budget = TIME_BUDGET_MIN_JUDGMENTS * 60 if TIME_BUDGET_MIN_JUDGMENTS else None
LIMIT = None        # đặt số nhỏ (vd 20) để chạy thử
r = pipeline.stage_judgments_process(P, prog, batch=BATCH, time_budget_s=budget, limit=LIMIT)
print({k: v for k, v in r.items() if k != "report"})
print("Hoàn tất toàn bộ." if r["complete"] else "CHƯA XONG → chạy lại ô này để tiếp tục.")
''')

md("""## Giai đoạn 8–9 — Trích dẫn án lệ bằng LLM nhỏ + BM25
Với mỗi chỗ có chữ *"án lệ"* (hoặc `08/2016/AL`) hệ thống cắt một **cửa sổ** vài câu, lập danh sách ứng viên (số nêu rõ + gợi ý cổng + BM25 top-4), rồi hỏi LLM: ai nói (Hội đồng xét xử / đương sự / VKS), áp dụng hay không áp dụng, tình tiết tương tự, và trích nguyên văn bằng chứng.
- `rules`: không LLM (CPU) — chỉ số nêu rõ + BM25 gợi ý (độ tin cậy thấp → vào `review_queue.csv`, không tự thêm).
- `hybrid`: LLM cho đoạn thuộc lời Hội đồng xét xử hoặc đoạn không nêu số; còn lại dùng luật.
- `llm`: LLM cho mọi đoạn.
- **Cache:** `outputs/judgments/llm_cache/`, khoá = `judgment_id` + `text_sha256` + cấu hình (chế độ, mô hình, prompt, tham số). Bị ngắt → chạy lại ô 9, vụ đã có được bỏ qua. Đổi mô hình/chế độ → khoá khác, cache cũ không bị xoá.
- Tốc độ phụ thuộc số bản án và mô hình; **chưa đo trên dữ liệu của bạn** — thử `LIMIT = 20` ở ô 9 để ước lượng thời gian trước khi chạy hết.
""")
code('''
# ===== CELL 8: NẠP MÔ HÌNH (bỏ qua nếu LLM_MODE="rules") =====
llm = None
cfg = {"mode": LLM_MODE, "min_confidence": MIN_CONFIDENCE, "chunk": CHUNK}
if LLM_MODE != "rules":
    if LLM_BACKEND == "mock":
        llm = llm_extract.MockLLM(); print("Dùng MockLLM (chỉ để thử luồng, KHÔNG phải kết quả thật)")
    else:
        import torch
        if not torch.cuda.is_available(): raise RuntimeError("Không thấy GPU: bật T4 (Runtime → Change runtime type) hoặc đặt LLM_MODE='rules'")
        mid, q4, bs = llm_extract.MODEL_PRESETS[LLM_PRESET]
        mid = LLM_MODEL or mid
        print(f"Nạp {mid} (4-bit={q4}, batch={bs}) …")
        llm = llm_extract.HFChatLLM(mid, load_in_4bit=q4, batch_size=bs)
print("LLM:", llm.name if llm else "(không dùng)", "| cfg:", cfg, "| cfg_hash:", citations_v2.cfg_hash({**citations_v2.DEFAULT_CFG, **cfg}, llm.name if llm else None))
''')
code('''
# ===== CELL 9: CHẠY TRÍCH DẪN (cache + chạy tiếp; chạy lại ô này để tiếp tục) =====
LLM_LIMIT = None     # vd 20 để thử và đo tốc độ
budget = LLM_TIME_BUDGET_MIN * 60 if LLM_TIME_BUDGET_MIN else None
res = pipeline.stage_citations_llm(P, prog, cfg=cfg, llm=llm, time_budget_s=budget, limit=LLM_LIMIT)
print(res); print("Hoàn tất." if res["complete"] else "CHƯA XONG → chạy lại ô này (hoặc cả notebook) để tiếp tục.")
''')

md("""## Giai đoạn 10 — Gộp kết quả
Ghi đè `outputs/judgments/judgments.jsonl` bằng bản **luật + LLM đã kiểm chứng**, cập nhật `citations_flat.csv`, `review_queue.csv`, `extraction_report(.json|_v2.json)` và `precedents.jsonl` (`cited_by` = các bản án mà Hội đồng xét xử **áp dụng** án lệ đó).
Ô này **idempotent** và phải chạy lại sau mỗi lần chạy ô xử lý bản án theo luật (finalize cũ ghi đè `judgments.jsonl` bằng kết quả theo luật). Vụ chưa có cache vẫn giữ kết quả theo luật.
""")
code('''
# ===== CELL 10: GỘP =====
rep2 = pipeline.stage_citations_merge(P, prog, cfg=cfg, llm_name=llm.name if llm else None)
for k in ("n_judgments", "n_with_llm_cache", "n_without_llm_cache", "n_rule_based_citations_before", "n_final_citations", "citation_methods", "precedent_usage",
          "review_issues", "portal", "n_precedents_with_cited_by"):
    print(f"{k:<34}", rep2[k])
''')

code('''
# ===== CELL 11: KIỂM TRA SCHEMA + NHẤT QUÁN =====
v = pipeline.stage_validate(P, prog, REPO_DIR)
rep = json.loads((P.judg_dir / "extraction_report.json").read_text(encoding="utf-8"))
for k in ("n_judgments", "n_errors", "with_court_voice_precedent_citation", "n_no_court_voice_citation", "n_zero_mentions", "unresolved_precedent_mentions",
          "unresolved_law_refs", "mentions_outside_court_voice", "segmentation", "n_distinct_precedents_cited"):
    print(f"{k:<40}", rep[k])
print("Top án lệ được viện dẫn:", rep["top_precedents"][:10]); print(); print(prog.summary())
''')
code('''
# ===== CELL 12: XEM NHANH =====
import csv, itertools
J = list(pipeline.read_jsonl(P.judg_dir / "judgments.jsonl"))
shown = 0
for j in J:
    cs = j["citations_precedent"]
    if any(c.get("method") in ("llm", "rule+llm") for c in cs):
        print(json.dumps({"judgment_id": j["judgment_id"], "meta": {k: j["meta"][k] for k in ("so_hieu", "ngay_xu", "toa_an")}, "precedent_usage": j["precedent_usage"],
                          "citations_precedent": cs}, ensure_ascii=False, indent=1)[:1800]); shown += 1
    if shown >= 2: break
if not shown: print("(chưa có trích dẫn nào do LLM xác nhận/thêm — kiểm tra LLM_MODE, cache và nhãn cổng ở ô 6)")
rq = list(csv.DictReader(open(P.judg_dir / "review_queue.csv", encoding="utf-8-sig")))
print("\\nreview_queue.csv:", len(rq), "dòng; vấn đề:", {k: sum(1 for r in rq if r["issue"] == k) for k in sorted({r["issue"] for r in rq})})
for r in rq[:5]: print(" ", r["judgment_id"], r["issue"], r["precedent_id"], "|", r["detail"], "|", r["sentence"][:160])
print("\\nPROGRESS:", P.progress)
''')

md("""## Khi gặp sự cố
| Hiện tượng | Cách xử lý |
|---|---|
| `CUDA out of memory` | `LLM_PRESET="fast"` hoặc giảm `CHUNK`; mã tự giảm batch khi hết VRAM nhưng mô hình lớn có thể không vừa |
| LLM trả JSON hỏng nhiều | xem `raw` trong `llm_cache/part-*.jsonl`; thử `LLM_PRESET="quality"`; các đoạn lỗi tự rơi về kết quả theo luật (cờ `llm_parse_failed`) |
| Ô 6 báo không đọc được `detail.html` | gửi 1 file `detail.html` thật để chỉnh `judgment_sources.parse_detail_html` |
| PDF quét (ảnh) ra rỗng | `OCR=True` + `apt-get install -y tesseract-ocr tesseract-ocr-vie` + `pip install pytesseract` rồi `pipeline.reset_judgment_shards` nếu vụ đã được xử lý |
| Muốn thử luật nhanh không GPU | `LLM_MODE="rules"` |
| Đã sửa bước nạp mà vụ cũ không đổi | `pipeline.reset_judgment_shards(P, prog)` (sao lưu rồi xử lý lại) |
| Chạy ô xử lý bản án theo luật xong mà kết quả LLM biến mất | chạy lại ô 10 (gộp) — cache LLM vẫn còn |
""")


def build(path):
    nb = nbf.v4.new_notebook(); nb.metadata = {"colab": {"provenance": []}, "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}}
    for item in C:
        if item[0] == "md": nb.cells.append(nbf.v4.new_markdown_cell(item[1]))
        else:
            c = nbf.v4.new_code_cell(item[1])
            if item[2]: c.metadata = {"cellView": "form", "jupyter": {"source_hidden": True}}
            nb.cells.append(c)
    nbf.validate(nb); path.parent.mkdir(parents=True, exist_ok=True); nbf.write(nb, str(path)); return len(nb.cells)


if __name__ == "__main__":
    out = ROOT / "notebooks" / "legal_case_bench_pipeline_v2.ipynb"
    print("cells:", build(out), "->", out)
