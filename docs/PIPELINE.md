# Pipeline nạp án lệ (`NN_YYYY.json`) + trích dẫn án lệ trong bản án (`anlebench/`)

```
build_schemas.py              (có sẵn)  → schemas/*.schema.json
anlebench/schemas_ext.py      (mới)     → +anle_json, +judgment_texts, judgments.source, nới precedents (xem dưới)
anlebench/anle_json.py        (mới)     NN_YYYY.json (zip/thư mục) → anle_json_raw.jsonl + precedents.jsonl (+ báo cáo, danh sách thiếu)
anlebench/judgment_ingest.py  (mới)     zip congbobanan → judgments / judgment_texts / citations_flat.csv
anlebench/citations.py        (mới)     trích dẫn án lệ + điều luật (offset ký tự trong text_clean)
anlebench/pipeline.py         (mới)     các giai đoạn + đường dẫn Drive;  anlebench/progress.py ghi file PROGRESS
notebooks/legal_case_bench_pipeline.ipynb   notebook (Colab / Jupyter) dùng repo này
```
Dựng schema: `python build_schemas.py && python -m anlebench.schemas_ext` — kiểm thử: `python -m unittest discover -s tests -v`.

## Thư mục Drive (`MyDrive/LEGAL/legal_case_bench_ds_data/`)
```
PROGRESS                       JSON tiến trình (trạng thái từng giai đoạn, bộ đếm, các phiên chạy)
inputs/anle_judgments.zip      zip bản án (kết quả congbobanan_anle_crawler.ipynb)           ┐ CÙNG MỘT THƯ MỤC
inputs/<tên>.zip               zip chứa các NN_YYYY.json (hoặc một thư mục chứa chúng)       ┘
repo/…zip                      (tuỳ chọn) repo hoặc bản vá nếu không git clone
work/judgments_extracted/      listing.csv + judgments.jsonl giải nén từ zip bản án (chỉ 2 file, bỏ PDF)
outputs/precedents/            anle_json_raw.jsonl  anle_json_report.json  precedents.jsonl|.json  precedents_incomplete.jsonl
outputs/judgments/             shards/part-*.jsonl  judgments.jsonl  judgment_texts.jsonl  citations_flat.csv  extraction_report.json
outputs/validation_report.json
```

## Án lệ: `NN_YYYY.json` → `precedents.jsonl`
Mỗi file là một mảng JSON (thường 1 phần tử) hoặc một object. Ví dụ `1_2016.json`:
`id`, `adoption_date`, `publication_date`, `precedent_source`, `abstract`, `law_citation[{type,name,year,article,clause,point}]`, `keywords[]`,
`content{case_content, decision[{idx,content}], precedent_content}`.

| Dữ liệu thô | → `precedents` | Ghi chú |
|---|---|---|
| `id` `01/2016/AL` | `precedent_id` `AL-01/2016`, `so_hieu` | file lệch id → báo cáo, dùng id |
| `adoption_date` | `ngay_thong_qua` | thiếu → `precedents_incomplete.jsonl` |
| `publication_date` | `quyet_dinh_cong_bo.ngay` | **không có số QĐ công bố** |
| `precedent_source` | `source_judgment.so_hieu` (+ `loai` suy từ hậu tố GĐT/TT/PT/ST), `linh_vuc` suy từ mã (HS, DS, HNGĐ…) | không có ngày/cơ quan/trích yếu |
| `abstract` | `holdings[0]`: tách `tinh_huong` / `giai_phap_phap_ly` nếu có nhãn "Tình huống án lệ:" / "Giải pháp pháp lý:"; không thì `holdings[0].abstract` (nguyên văn) | án lệ 2016 thường là một câu khái quát |
| `law_citation` | `provisions_cited[]` + `holdings[0].provisions` (`prov_id` qua bảng `vnlegal`, chọn phiên bản luật theo `year` hoặc ngày thông qua) | không map được → `prov_id: null`, có trong `unmapped_laws` |
| `keywords` | `keywords` | rỗng → incomplete |
| `content.precedent_content` | `text_sections.nhan_dinh[0]` (`in_an_le_content=true`, `stance=adopted`), `vi_tri_noi_dung.doan=[1]` | **số đoạn 1 là số giả** (có `vi_tri_noi_dung.note`) |
| `content.case_content` | `text_sections.noi_dung_vu_an` | dữ liệu thô gộp nội dung vụ án + nhận định, không tách |
| `content.decision` | `text_sections.quyet_dinh` (`1. …\n2. …`) | |

**Không bịa dữ liệu thiếu:** `ten` (tên án lệ) để trống, `ngay_hieu_luc` null, `status` = `unknown`; mọi thứ thiếu được liệt kê trong `curation.note`.
Để nhận được các bản ghi này, `schemas_ext` NỚI `precedents.schema.json`: `quyet_dinh_cong_bo.so_hieu`, `source_judgment.{ngay,loai,co_quan,ve_viec}`,
`holdings[*].{tinh_huong,giai_phap_phap_ly}` thành tuỳ chọn; thêm `holdings[*].abstract` và `vi_tri_noi_dung.note`. Bản ghi mẫu `samples/precedents.jsonl` vẫn hợp lệ.
Pipeline **không còn gộp** với bản mẫu đã duyệt (`samples/precedents.jsonl`); nếu cần giữ nhãn `key_facts` đã duyệt cho một án lệ thì làm riêng.

## Quy ước dữ liệu bản án
- `judgments.jsonl` tuân `schemas/judgments.schema.json`; mọi `span` là `[start,end)` ký tự trong `text_clean` của `judgment_texts.jsonl` (cùng `judgment_id = CB-<case_id>`).
- `citations_precedent[*].usage`: **chỉ xét câu của Hội đồng xét xử** (phần nhận định / quyết định). Đương sự viện dẫn ở phần khác nằm ở
  `quality.citation_extraction.party_or_other_mentions` và cột `voice` của `citations_flat.csv`.
- `applied` / `considered_not_applied`: heuristic theo dấu hiệu phủ định ("không áp dụng", "không thuộc trường hợp áp dụng"…); cần kiểm tra mẫu.
- "án lệ số 12" (thiếu năm) chỉ được suy ra năm nếu có trong `precedents.jsonl` (bảng số→năm); nếu không → `unresolved_precedent_mentions`.
- Điều luật → `prov_id` bằng bảng văn bản (`vnlegal.py`), chọn phiên bản luật theo năm ghi trong câu hoặc ngày xét xử. Điều không có tên luật đi kèm không được gán (đếm ở `unresolved_law_refs`).
- Zip bản án: `judgments.jsonl` của crawler có trường `anle_list` là **lượt xem/tải** (ul.list_count_pub), không phải số án lệ → số án lệ được viện dẫn phải trích từ văn bản bản án.
