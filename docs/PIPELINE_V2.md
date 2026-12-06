# PIPELINE v2: nạp bản án 3 dạng + trích dẫn án lệ bằng LLM nhỏ

## Luồng
`schemas → anle_json → judgments_ingest → judgments_process (cũ) → citations_llm → citations_merge → validate`
Vẫn dùng chung `PROGRESS`, `work/`, `outputs/` và shard `outputs/judgments/shards/` của bản cũ; giai đoạn cũ không bị sửa.

## Module mới
| File | Việc |
|---|---|
| `judgment_sources.py` | Đọc `details/<case_id>/{detail.html, full_text.txt|fulltext.txt, judgment_N.pdf}` từ zip (không giải nén) hoặc thư mục. Chọn văn bản theo điểm "giống bản án" (fulltext → PDF → HTML); PDF chỉ đọc khi cần (`pdf_mode`). Đọc metadata + nhãn "Áp dụng án lệ" từ HTML. Ghi nối tiếp `ingest_v2.jsonl` (chạy tiếp được). |
| `anle_retrieval.py` | BM25 (CPU) trên `precedents.jsonl`: rút ứng viên, chọn holding. |
| `llm_extract.py` | Cửa sổ quanh mọi chỗ nhắc "án lệ"/`NN/YYYY/AL`; prompt; backend `HFChatLLM` (Qwen, 4-bit tuỳ chọn, tự giảm batch khi OOM), `MockLLM`; phân tích JSON; **kiểm chứng**. |
| `citations_v2.py` | `citations_llm` (cache chạy tiếp) và `citations_merge` (gộp, `cited_by`, review queue, báo cáo). |

## Quy tắc kiểm chứng (chống bịa)
1. Mã án lệ phải thuộc ứng viên (số nêu rõ ∪ gợi ý của cổng ∪ BM25 top-k); ngoài danh sách → bỏ mã.
2. `evidence` phải có nguyên văn trong cửa sổ (so khớp sau bỏ dấu/dấu câu); không đạt → độ tin cậy thấp.
3. Độ tin cậy: số nêu rõ + evidence 0.95; chỉ số nêu rõ 0.85; chọn từ ứng viên + evidence 0.60; còn lại ≤ 0.35.
4. Chỉ `who=court` và `usage ∈ {applied, not_applied}` và độ tin cậy ≥ `min_confidence` (0.55) mới vào `citations_precedent`. Lời đương sự/VKS đi vào `party_or_other_mentions` (và hạ các mục "áp dụng" sai do luật cũ).
5. LLM lỗi JSON → thử lại 1 lần → rơi về luật (`llm_parse_failed`). Kết quả theo luật không bao giờ bị LLM xoá, trừ khi LLM xác định rõ đó là lời đương sự (có evidence).

## Khoá cache
`judgment_id + text_sha256 + cfg_hash` (chế độ, mô hình, prompt, `max_windows`, `candidates_k`…). Đổi cấu hình → khoá mới, cache cũ giữ nguyên.

## Trường mới trong `citations_precedent` (tuỳ chọn)
`method` (rule | rule+llm | llm | rules_retrieval), `confidence`, `evidence`, `resolution` (explicit | retrieval_llm | retrieval), `needs_review`.
`precedents.cited_by` = bản án mà Hội đồng xét xử **áp dụng** án lệ.

## Hạn chế đã biết
- Bộ đọc `detail.html` là heuristic (chưa kiểm chứng trên HTML thật của cổng): xem ô 6 của notebook.
- `HFChatLLM` chưa chạy với mô hình thật trong môi trường phát triển (không có GPU/HF); chỉ kiểm thử logic batch/OOM bằng stub và toàn luồng bằng `MockLLM`.
- Chất lượng của Qwen 1.5B/3B/7B trên bản án tiếng Việt, tốc độ và ngưỡng BM25 (`rules_min_score`, `rules_margin`) chưa đo.
- OCR PDF quét chưa được kiểm thử.
- `citations_llm` nạp toàn bộ bản án vào RAM (đủ cho vài nghìn bản án trên Colab).
