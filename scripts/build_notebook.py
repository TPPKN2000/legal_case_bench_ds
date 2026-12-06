"""Dựng notebooks/legal_case_bench_pipeline.ipynb (Colab / Jupyter) bằng nbformat:  python scripts/build_notebook.py"""
import ast, sys
from pathlib import Path
import nbformat as nbf

ROOT = Path(__file__).resolve().parent.parent
C = []   # (kind, source)
md = lambda s: C.append(("md", s.strip("\n")))
code = lambda s: C.append(("code", s.strip("\n")))

md("""
# legal_case_bench_ds — Nạp án lệ (NN_YYYY.json) + xử lý trích dẫn án lệ trong bản án (chạy tiếp được)

**Luồng (mọi bước idempotent; bị ngắt thì chạy lại notebook từ đầu, các bước đã xong tự bỏ qua):**

| # | Giai đoạn | Output trên Drive |
|---|-----------|-------------------|
| 1 | cài đặt repo + dựng schema | — |
| 2 | **nạp án lệ thô `NN_YYYY.json`** (vd `1_2016.json`) → chuẩn hoá thành `precedents.jsonl` | `outputs/precedents/` |
| 3 | giải nén zip bản án (từ `congbobanan_anle_crawler.ipynb`) | `work/judgments_extracted/` |
| 4 | xử lý bản án: làm sạch, chia đoạn, **trích dẫn án lệ / điều luật** | `outputs/judgments/` (shard + gộp) |
| 5 | kiểm tra schema + nhất quán chéo | `outputs/validation_report.json` |

Tiến trình ghi ở file **`PROGRESS`** (JSON) ngay trong thư mục gốc trên Drive. Giai đoạn 2 chạy **trước** và ghi lên Drive ngay.

**Chuẩn bị trên Drive** (`MyDrive/LEGAL/legal_case_bench_ds_data/inputs/`, **cùng một thư mục**): `anle_judgments.zip` (bản án) và dữ liệu án lệ —
một file `.zip` chứa các `NN_YYYY.json` (hoặc một thư mục chứa chúng). Tuỳ chọn: `repo/legal_case_bench_ds_patch.zip`.
""")

code('''
# ===== CELL 1: CẤU HÌNH + DRIVE + REPO =====
import os, sys, json, subprocess, shutil, zipfile
from pathlib import Path

# --- cấu hình ---
DRIVE_SUBDIR   = "legal_case_bench_ds_data"       # thư mục gốc dữ liệu trên Drive
REPO_URL       = "https://github.com/TPPKN2000/legal_case_bench_ds.git"   # chỉnh nếu repo ở nơi khác; để "" nếu dùng zip trên Drive
EXPECTED_ANLE  = int(os.environ.get("ANLE_EXPECTED", 90))     # số án lệ dự kiến (chỉ dùng cho báo cáo bao phủ)
TIME_BUDGET_MIN_JUDGMENTS = 50     # phút tối đa cho bước xử lý bản án trong 1 phiên (None = không giới hạn)
REQUIRE_ANLE   = True              # True: dừng nếu không có dữ liệu án lệ; False: vẫn xử lý bản án (năm án lệ sẽ không suy ra được)
BATCH          = 200               # số bản án mỗi shard

# --- Drive ---
try:
    from google.colab import drive
    drive.mount("/content/drive")
    DRIVE_ROOT = Path("/content/drive/MyDrive/LEGAL") / DRIVE_SUBDIR
    IN_COLAB = True
except ImportError:                                  # chạy cục bộ (không phải Colab)
    DRIVE_ROOT = Path(os.environ.get("LOCAL_DRIVE_ROOT", "./drive_local")) / DRIVE_SUBDIR
    IN_COLAB = False
DRIVE_ROOT.mkdir(parents=True, exist_ok=True)
(DRIVE_ROOT / "inputs").mkdir(exist_ok=True); (DRIVE_ROOT / "repo").mkdir(exist_ok=True)

# --- repo ---
REPO_DIR = Path(os.environ.get("REPO_DIR", "/content/legal_case_bench_ds" if IN_COLAB else "./legal_case_bench_ds"))
if not (REPO_DIR / "build_schemas.py").exists():
    zr = DRIVE_ROOT / "repo" / "legal_case_bench_ds.zip"
    if zr.exists():
        with zipfile.ZipFile(zr) as z: z.extractall(REPO_DIR.parent)
    elif REPO_URL:
        subprocess.run(["git", "clone", "--depth", "1", REPO_URL, str(REPO_DIR)], check=True)
    if not (REPO_DIR / "build_schemas.py").exists() and REPO_DIR.parent.joinpath("legal_case_bench_ds-main", "build_schemas.py").exists():
        shutil.move(str(REPO_DIR.parent / "legal_case_bench_ds-main"), str(REPO_DIR))
if not (REPO_DIR / "anlebench" / "anle_json.py").exists():        # repo chưa có bản mới của package xử lý → phủ bản vá từ Drive
    pz = DRIVE_ROOT / "repo" / "legal_case_bench_ds_patch.zip"
    if not pz.exists():
        raise FileNotFoundError(f"Repo thiếu anlebench/anle_json.py. Commit bản vá vào repo, hoặc đặt legal_case_bench_ds_patch.zip vào {pz.parent}")
    with zipfile.ZipFile(pz) as z: z.extractall(REPO_DIR)
import importlib.util
_missing = [p for p, m in {"jsonschema": "jsonschema"}.items() if importlib.util.find_spec(m) is None]
if _missing:
    _cmd = [sys.executable, "-m", "pip", "install", "-q", *_missing]
    if subprocess.run(_cmd).returncode != 0:
        subprocess.run(_cmd + ["--break-system-packages"], check=True)
sys.path.insert(0, str(REPO_DIR))

from anlebench import pipeline, anle_json, judgment_ingest
from anlebench.progress import Progress
anle_json.EXPECTED_COUNT = EXPECTED_ANLE
P = pipeline.make_paths(DRIVE_ROOT)
prog = Progress(P.progress)                               # ← file PROGRESS trên Drive
for _old in ("anle_crawl", "anle_dataset", "anle_unzip", "anle_parse"):      # giai đoạn của hướng crawl/PDF đã bỏ
    if _old in prog.data["stages"]: prog.reset(_old)
print("Drive root :", DRIVE_ROOT); print("Repo       :", REPO_DIR); print(prog.summary())
''')

code('''
# ===== CELL 2: DỰNG SCHEMA (build_schemas.py + schemas_ext) =====
pipeline.stage_schemas(REPO_DIR, P, prog)
''')

md("""
## Giai đoạn 2 — Nạp án lệ thô `NN_YYYY.json`
- Tự tìm trong `inputs/`: một `.zip` chứa các `NN_YYYY.json` (zip bản án không bị nhầm), hoặc một thư mục chứa chúng. Có thể chỉ rõ bằng `ANLE_SOURCE`.
- Kết quả: `outputs/precedents/anle_json_raw.jsonl` (bản gốc), `precedents.jsonl|.json` (đã chuẩn hoá theo schema), `precedents_incomplete.jsonl`
  (thiếu trường bắt buộc — **không bị bịa giá trị**), `anle_json_report.json`.
- Trường dữ liệu thô **không có** (tên án lệ, số QĐ công bố, ngày hiệu lực, ngày/cơ quan bản án nguồn, số đoạn nhận định chính thức) được để trống và ghi ở `curation.note`.
""")
code('''
# ===== CELL 3: NẠP ÁN LỆ THÔ → precedents.jsonl =====
ANLE_SOURCE = None     # None = tự tìm trong inputs/ ; hoặc "/content/drive/MyDrive/LEGAL/.../inputs/anle_json.zip" (hoặc thư mục)
try:
    rep = pipeline.stage_anle_json(P, prog, repo_dir=REPO_DIR, source=ANLE_SOURCE)
except FileNotFoundError as e:
    if REQUIRE_ANLE: raise
    print("[CẢNH BÁO]", e); rep = None
if rep:
    cov = rep["coverage"]
    print("Bao phủ:", cov)
    if rep["n_incomplete"]: print("Thiếu trường bắt buộc (xem precedents_incomplete.jsonl):", [(x["file"], x["issues"]) for x in rep["incomplete"]][:10])
    if rep["load_errors"]: print("File không đọc được:", rep["load_errors"][:10])
    if rep["duplicates"]: print("Trùng id:", rep["duplicates"][:10])
    if rep["unknown_keys"]: print("Khoá lạ trong dữ liệu thô (có thể lệch định dạng):", rep["unknown_keys"])
    if rep["n_raw_schema_errors"]: print("Lỗi định dạng thô (schemas/anle_json):", rep["raw_schema_errors"][:10])
    print("Điều luật chưa map được prov_id (thêm vào vnlegal.LAW_FAMILIES nếu cần):", list(rep["unmapped_laws"].items())[:15])
    print(f"abstract tách được tình huống/giải pháp: {rep['n_with_abstract_split']} | giữ nguyên dạng abstract: {rep['n_with_abstract_only']}")
''')

md("## Giai đoạn 3–4 — Bản án: giải nén zip và trích dẫn án lệ\nZip được suy luận theo `congbobanan_anle_crawler.ipynb`: `listing.csv`, `judgments.jsonl` (đã chứa `full_text`), `details/<case_id>/…`. Chỉ 2 file đầu được giải nén ra Drive (bỏ PDF/HTML nặng).")
code('''
# ===== CELL 4: GIẢI NÉN ZIP BẢN ÁN LÊN DRIVE =====
ZIP_PATH = None     # None: tự tìm zip bản án trong inputs/ ; hoặc "/content/drive/MyDrive/.../anle_judgments.zip"
out = pipeline.stage_judgments_unzip(P, prog, zip_path=ZIP_PATH)
''')
code('''
# ===== CELL 5: XỬ LÝ BẢN ÁN (shard + checkpoint; chạy lại ô này để tiếp tục) =====
budget = TIME_BUDGET_MIN_JUDGMENTS * 60 if TIME_BUDGET_MIN_JUDGMENTS else None
LIMIT = None        # đặt số nhỏ (vd 20) để chạy thử
r = pipeline.stage_judgments_process(P, prog, batch=BATCH, time_budget_s=budget, limit=LIMIT)
print({k: v for k, v in r.items() if k != "report"})
print("Hoàn tất toàn bộ." if r["complete"] else "CHƯA XONG → chạy lại ô này (hoặc cả notebook) để tiếp tục.")
''')
code('''
# ===== CELL 6: KIỂM TRA + BÁO CÁO =====
v = pipeline.stage_validate(P, prog, REPO_DIR)
rep = json.loads((P.judg_dir / "extraction_report.json").read_text(encoding="utf-8"))
for k in ("n_judgments", "n_errors", "precedent_usage", "with_court_voice_precedent_citation", "n_no_court_voice_citation",
          "n_zero_mentions", "unresolved_precedent_mentions", "unresolved_law_refs", "mentions_outside_court_voice", "segmentation",
          "n_distinct_precedents_cited"):
    print(f"{k:<40}", rep[k])
print("Top án lệ được viện dẫn:", rep["top_precedents"][:10])
print(); print(prog.summary())
''')
code('''
# ===== CELL 7: XEM NHANH 1 ÁN LỆ + 1 BẢN ÁN + TIẾN TRÌNH =====
import itertools
p = next(itertools.islice(pipeline.read_jsonl(P.precedents), 0, 1), None)
if p: print(json.dumps({k: p[k] for k in ("precedent_id", "ngay_thong_qua", "quyet_dinh_cong_bo", "source_judgment", "keywords", "provisions_cited")}, ensure_ascii=False, indent=1)[:1500])
j = next(itertools.islice(pipeline.read_jsonl(P.judg_dir / "judgments.jsonl"), 0, 1), None)
if j: print(json.dumps({k: j[k] for k in ("judgment_id", "meta", "precedent_usage", "citations_precedent")}, ensure_ascii=False, indent=1)[:2000])
print("\\nPROGRESS:", P.progress)
print(P.progress.read_text(encoding="utf-8")[:1500])
''')

nb = nbf.v4.new_notebook(); nb.metadata["kernelspec"] = {"display_name": "Python 3", "language": "python", "name": "python3"}
nb.metadata["colab"] = {"provenance": [], "name": "legal_case_bench_pipeline"}
for k, s in C:
    if k == "code": ast.parse(s)
    nb.cells.append(nbf.v4.new_markdown_cell(s) if k == "md" else nbf.v4.new_code_cell(s))
out = ROOT / "notebooks" / "legal_case_bench_pipeline.ipynb"
nbf.write(nb, out); print("ok", out, len(nb.cells))
