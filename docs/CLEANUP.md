# Cần loại bỏ sau khi bỏ hướng crawl án lệ / xử lý PDF thô

Hướng hiện tại: án lệ đến dưới dạng `NN_YYYY.json` đã xử lý (xem `docs/PIPELINE.md`). Tất cả những gì dưới đây thuộc hướng cũ và **không còn dùng**.

## 1. Repo `legal_case_bench_ds` — XOÁ các file
| File | Lý do |
|---|---|
| `anlebench/anle_crawl.py` | crawl anle.toaan.gov.vn (HTTP, Playwright, OCR) |
| `anlebench/anle_merge.py` | gộp bản ghi crawl với bản mẫu đã duyệt; thay bằng `anle_json.py` |
| `anlebench/anle_pdf.py` | nếu bạn có (hướng xử lý PDF `NN_YYYY_AL.pdf`) |
| `tests/test_anle_pdf.py` | test crawl/PDF/OCR/trình duyệt |
| `tests/fixtures/anle_53_2022.txt` | mẫu văn bản của parser crawl |
| `schemas/precedents_raw.schema.json` | schema bản ghi crawl; thay bằng `schemas/anle_json.schema.json` (`schemas_ext` tự xoá file này khi chạy) |

## 2. Repo — GHI ĐÈ bằng bản mới (có trong bản vá)
`anlebench/pipeline.py`, `anlebench/schemas_ext.py`, `tests/test_pipeline.py`, `scripts/build_notebook.py`, `notebooks/legal_case_bench_pipeline.ipynb`, `docs/PIPELINE.md`, `README.md`, `requirements.txt`.
File mới: `anlebench/anle_json.py`, `tests/test_anle_json.py`, `tests/fixtures/1_2016.json`, `docs/CLEANUP.md`, `schemas/anle_json.schema.json`.
`requirements.txt` mới chỉ còn `jsonschema` (+ `nbformat` để dựng notebook): **bỏ** `playwright`, `pymupdf`, `pillow`, `truststore`, `beautifulsoup4`, `lxml`, `requests` khỏi repo này.

## 3. Drive (`…/legal_case_bench_ds_data/`) — XOÁ
- `inputs/anle_urls.txt`, `inputs/anle_raw.jsonl`
- `work/anle_html_cache/` toàn bộ (HTML, `*.browser.pdf`, `ocr_*.json`, `debug_*`, `failed_text_*`, `crawl_errors.jsonl`, `tessdata/vie.traineddata` ≈ 12 MB)
- `outputs/precedents/precedents_raw.jsonl|.json`, `precedents_incomplete.jsonl`, `precedents_verbatim_report.json`, `precedents_seed.jsonl`, và `precedents.jsonl|.json` cũ
  (`precedents.jsonl|.json` sẽ được tạo lại từ `NN_YYYY.json`; các file còn lại được thay bằng `anle_json_raw.jsonl`, `anle_json_report.json`)
- `PROGRESS`: các mục `anle_crawl`, `anle_dataset` đã cũ — ô cấu hình đầu notebook tự gỡ chúng.
- **GIỮ** `inputs/anle_judgments.zip`, `work/judgments_extracted/`, `outputs/judgments/` (không liên quan đến hướng cũ).

## 4. Máy của bạn (chỉ khi không dùng cho việc khác)
- Biến môi trường: `ANLE_BROWSER`, `ANLE_HEADFUL`, `ANLE_CHROMIUM_PATH`, `ANLE_CHROMIUM_ARGS`, `ANLE_OCR`, `ANLE_OCR_DPI`, `ANLE_OCR_WORKERS`, `ANLE_OCR_MODEL`, `ANLE_TESSDATA`, `TESSERACT_CMD`.
- Trình duyệt của Playwright (`python -m playwright uninstall --all`, hoặc xoá thư mục `ms-playwright` trong cache) và Tesseract (`winget uninstall UB-Mannheim.TesseractOCR`).
- Gói pip `playwright`, `pymupdf`, `pillow`, `truststore`: chỉ gỡ nếu notebook crawl bản án (`congbobanan_anle_crawler.ipynb`) hoặc dự án khác không dùng; `requests`, `beautifulsoup4`, `lxml` thì notebook crawl bản án có thể vẫn cần.

## 5. Không phải bỏ
- `congbobanan_anle_crawler.ipynb` (crawl **bản án**, không phải án lệ) và zip kết quả của nó.
- `samples/` và `validate.py` (vẫn hợp lệ với schema đã nới).
