# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Đức Duy · MSSV: 2A202604071 · Máy đo (CPU, số lõi, OS, Python): AMD Ryzen 5 5600H (6 lõi / 12 luồng), Windows 11 Home Single Language, Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

---

## Phần A: SLI, SLO và baseline

### **A1.** SLI đã chọn và lý do tách TTFT/TPOT

| Chỉ số | Giá trị đo / Mục tiêu | Nguồn |
|---|---|---|
| SLO cam kết | TTFT p95 ≤ 800 ms · Availability ≥ 0.99 · cửa sổ 30 ngày | `submission/slo.json` |
| Baseline availability / good_rate | `success_rate = 0.9927` (136/137), `good_rate = 0.9927`, `meets_slo = true` | `results/baseline.json` |
| Baseline TTFT (p50 / p95 / p99) | `125.0` / `172.0` / `250.0 ms` | `results/baseline.json` |
| Baseline TPOT (p50 / p95) | `8.55` / `9.1 ms` | `results/baseline.json` |

Trong `submission/slo.json`, hệ thống sử dụng 2 SLI chính cho dịch vụ agent CSKH (`cskh-agent-gateway`) trên cửa sổ trượt 30 ngày:
1. **Availability SLI**: Tỉ lệ request trả về thành công (`status == 200`) trên tổng số request hợp lệ, với SLO cam kết `≥ 0.99` (99%). Kết quả baseline đạt `success_rate = 0.9927` (`136/137` request) và `good_rate = 0.9927`, đạt SLO (`meets_slo = true`).
2. **Latency SLI (TTFT)**: Độ trễ đến token đầu tiên (`ttft_ms`) tính ở phân vị p95, với SLO cam kết `≤ 800 ms`. Kết quả baseline đạt `p50 = 125.0 ms`, `p95 = 172.0 ms`, `p99 = 250.0 ms` — nằm xa dưới ngưỡng `800 ms`.

**Lý do không dùng một chỉ số `total_ms` chung cho dịch vụ LLM streaming (`SSE`):** `total_ms` phụ thuộc tuyến tính vào độ dài câu trả lời (`output_tokens`). Một câu trả lời dài 300 token tự nhiên có `total_ms` lớn hơn nhiều so với câu 30 token dù hệ thống hoàn toàn khỏe mạnh, nên `total_ms` không phản ánh đúng độ trễ hay tình trạng nghẽn của hạ tầng.

**Cơ chế tách biệt giữa TTFT và TPOT:**
- **TTFT (Time To First Token)** đo khoảng thời gian từ lúc gửi request đến khi nhận được token đầu tiên. Chỉ số này chịu tác động bởi hàng đợi chờ decode slot, pha prefill (xử lý prompt đầu vào) và thời gian retry/backoff khi có lỗi tạm thời. TTFT quyết định trực tiếp cảm nhận phản hồi tức thì của người dùng cuối.
- **TPOT (Time Per Output Token)** đo tốc độ sinh từng token tiếp theo trong pha decode (bị giới hạn chủ yếu bởi băng thông bộ nhớ — *memory-bandwidth bound*). Ở baseline, TPOT đạt `p50 = 8.55 ms` / `p95 = 9.1 ms` (~110–117 token/giây), đảm bảo tốc độ hiển thị chữ chạy mượt mà hơn nhiều so với tốc độ đọc của con người.

### **A2.** p95 TTFT tự tính và so với `results/baseline.json`

| Hạng mục | Giá trị | Nguồn |
|---|---|---|
| Tổng request / request thành công (`status == 200`) | `137` / `136` (có 1 request `429`) | `results/baseline.requests.jsonl` |
| Công thức lab (`vlab/gateway.py`, hàm `pct`) | `s[min(N - 1, int(0.95 * N))]` với `N = 136` → `idx = 129` | `vlab/gateway.py` |
| p95 TTFT tự tính từ `.requests.jsonl` | `172.0 ms` | `results/baseline.requests.jsonl` |
| p95 TTFT trong `baseline.json` | `172.0 ms` | `results/baseline.json` |

Lọc `136` bản ghi thành công (`status == 200`) từ `results/baseline.requests.jsonl`, sắp xếp tăng dần theo `ttft_ms` và áp dụng đúng hàm `pct` trong `vlab/gateway.py` với `idx = min(136 - 1, int(0.95 * 136)) = 129`, giá trị tại vị trí `129` là `172.0 ms`, khớp hoàn toàn với `results/baseline.json`. Nếu đối chiếu thêm với phương pháp nội suy tuyến tính (như `statistics.quantiles`), kết quả có thể chênh lệch nhẹ vì `vlab/gateway.py` lấy chỉ số nguyên `int(0.95 * N)` theo kiểu nearest-rank thay vì nội suy giữa hai phần tử lân cận.

### **A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút)

Với SLO availability = `99%` (`0.99`), tỉ lệ lỗi cho phép (error budget) là `1 - 0.99 = 1%` (`0.01`). Tổng số phút trong cửa sổ 30 ngày là `30 × 24 × 60 = 43,200` phút.

- **Error budget theo thời gian:** `43,200 × 1% = 432` phút (`= 7 giờ 12 phút`).
- **Error budget theo số request lỗi (ở 300 req/phút):** Tổng số request trong 30 ngày là `43,200 × 300 = 12,960,000` request; số request lỗi cho phép là `12,960,000 × 1% = 129,600` request.

---

## Phần B: Resilience dưới chaos

### **B1.** Bảng trước/sau theo từng hook

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp | Nguồn |
|---|---|---|---|---|
| starter | `0.7681 / 156.0 / 1.0` | `0.0 / None / 1.0` | `0.8519 / 203.0 / 1.0` | `results/before/chaos.json` |
| + retry, backoff, circuit breaker | `1.0 / 250.0 / 1.29` | `0.0 / None / 0.304` | `0.8889 / 2250.0 / 1.136` | `results/b-retry-breaker/chaos.json` |
| + fallback (`fallback-small`) | `1.0 / 235.0 / 1.29` | `1.0 / 218.0 / 1.304` | `0.9136 / 2187.0 / 1.358` | `results/b-fallback/chaos.json` |
| + không retry `429` (bản chốt) | `1.0 / 235.0 / 1.29` | `1.0 / 250.0 / 1.304` | `0.8519 / 171.0 / 1.074` | `results/chaos.json` |

*Số liệu phụ trợ đáng dẫn:*
- Ở `results/b-retry-breaker/chaos-outage.requests.jsonl`: chỉ `7` request gọi vào model chết (`provider_503`), `62` request bị chặn ngay bởi `breaker_open`.
- Ở `results/chaos.json`: kịch bản `outage` có `fallback_share = 1.0`, `errors` có `fallback_share = 0.0`.

Phân tích tác động qua từng bước thay đổi:
1. **`starter` (`results/before/chaos.json`):** Không có cơ chế phục hồi nên ở `errors`, `success_rate` chỉ đạt `0.7681` (`amplification = 1.0`). Khi `main-large` sập (`outage`), `success_rate` rơi về `0.0` và toàn bộ request vẫn dội vào model chết (`amplification = 1.0`).
2. **`+ retry, backoff, circuit breaker` (`results/b-retry-breaker/chaos.json`):** Bật `max_attempts = 3`, exponential backoff (`base = 0.1 s`, `cap = 2.0 s`) kèm full jitter và `CircuitBreaker(failure_threshold = 5, reset_s = 2.0)`. Ở `errors`, `success_rate` tăng từ `0.7681` lên `1.0`, đổi lại `p95 TTFT` tăng nhẹ từ `156.0 ms` lên `250.0 ms` và `amplification` tăng lên `1.29` do các lần retry. Ở `outage`, breaker mở sau 5 lỗi liên tiếp nên chỉ `7` request chạm vào model chết (`provider_503`) và `62` request bị ngắt mạch ngay (`breaker_open`), kéo `amplification` giảm mạnh từ `1.0` xuống `0.304` (dù `success_rate` vẫn `0.0` vì chưa có fallback). Ở `ratelimit` (khi còn retry `429`), `success_rate` lên `0.8889` nhưng `p95 TTFT` vọt lên `2250.0 ms` vì phải chờ `retry-after`.
3. **`+ fallback (fallback-small)` (`results/b-fallback/chaos.json`):** Khi `main-large` mở breaker hoặc hết lượt thử, gateway chuyển hướng sang `fallback-small`. Nhờ đó `outage` đạt `success_rate = 1.0` với `p95 TTFT = 218.0 ms`. Hệ số `amplification` ở `outage` tăng từ `0.304` lên `1.304` (`~0.304` lượt gọi thăm dò/trước khi mở breaker vào `main-large` cộng `1.0` lượt phục vụ thành công trên `fallback-small`). Trong khi đó `errors` vẫn giữ `fallback_share = 0.0` vì retry trên model chính đã xử lý triệt để (`success_rate = 1.0`, `p95 = 235.0 ms`).
4. **`+ không retry 429 (bản chốt)` (`results/chaos.json`):** Loại bỏ `429` khỏi `is_retryable` giúp giữ nguyên `success_rate = 1.0` ở cả `errors` và `outage`, đồng thời ở `ratelimit` kéo `p95 TTFT` từ `2187.0 ms` xuống `171.0 ms` và giảm `amplification` từ `1.358` xuống `1.074`.

### **B2.** Status được retry và lý do

Trong `submission/policy.py` (hàm `is_retryable`), chính sách phân tách rõ giữa lỗi tạm thời và lỗi tất định:
- **Có retry:** `408` (Request Timeout) và các mã `5xx` (`500–599`: trong `results/chaos.json` gặp `503` từ provider; `504` do gateway sinh khi timeout xuất hiện trong `results/before/fairness.json`). Đây là các **lỗi tạm thời (transient)** phát sinh do nghẽn cục bộ, timeout hoặc quá trình khởi động lại tiến trình; việc thử lại sau một khoảng backoff có jitter thường thành công.
- **Không retry:** `429` (phân tích chi tiết ở mục B3) và các mã **`4xx` còn lại** (`400`, `401`, `403`, `404`, `422`). Đây là các **lỗi tất định phía client (deterministic)** do sai định dạng payload, thiếu hoặc sai thông tin xác thực, không đủ quyền hay sai đường dẫn.

**Hậu quả nếu retry các lỗi `400` / `401`:** Các request này chắc chắn lỗi lặp lại y nguyên 100%, gây lãng phí decode slot, CPU và quota; làm tăng `amplification` và kéo dài hàng đợi cho các request hợp lệ khác; đồng thời với `401`/`403` còn có nguy cơ kích hoạt cơ chế khóa API key hoặc chặn chống lạm dụng từ nhà cung cấp.

### **B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`

| Biến thể `ratelimit` | `success_rate` | `good_rate` | `p95 TTFT (ms)` | `amplification` | Nguồn |
|---|---|---|---|---|---|
| starter (không retry) | `0.8519` | `0.8519` | `203.0` | `1.0` | `results/before/chaos.json` |
| retry `429`, cap `2.0 s` | `0.9136` | `0.7901` | `2187.0` | `1.358` | `results/b-fallback/chaos.json` |
| retry `429`, cap `0.5 s` | `0.8395` | `0.8148` | `625.0` | `1.148` | `results/b3-cap05/chaos.json` |
| không retry `429` (chốt) | `0.8519` | `0.8519` | `171.0` | `1.074` | `results/chaos.json` |

Theo cơ chế trong `vlab/provider.py` (dòng 158–162), khi vượt ngưỡng ITPM, provider trả `429` kèm header `retry-after = max(1, round(wait))`, tức **luôn tối thiểu `1 s` (`≥ 1000 ms`)** — lớn hơn toàn bộ ngân sách SLO `TTFT p95 ≤ 800 ms`. Bên cạnh đó, hạn mức ITPM được tính theo **API key**, nên việc chuyển sang `fallback-small` vẫn đụng cùng giới hạn `429` trên key đó.

- **Khi retry `429` với `cap = 2.0 s` (`results/b-fallback/chaos.json`):** Việc chờ hết `retry-after` giúp `success_rate` đạt mức cao nhất (`0.9136`), nhưng chính khoảng chờ `1–2 s` đẩy `p95 TTFT` vọt lên `2187.0 ms` (vượt xa ngưỡng `800 ms`), khiến tỉ lệ request vừa thành công vừa đạt độ trễ (`good_rate`) tụt xuống thấp nhất (`0.7901`), kèm `amplification = 1.358`.
- **Khi retry `429` với `cap = 0.5 s` (`results/b3-cap05/chaos.json`):** Cắt cap xuống `0.5 s` khiến gateway thử lại *trước* khi `retry-after ≥ 1 s` hết hạn. Kết quả tệ hơn cả không retry: `success_rate` giảm còn `0.8395`, `good_rate = 0.8148`, `amplification = 1.148`, vì các lần retry sớm tiếp tục nhận `429` và kích hoạt `CircuitBreaker` (vốn ghi nhận `429` là thất bại), phát sinh thêm `10` lỗi `503 breaker_open` trong `results/b3-cap05/chaos-ratelimit.requests.jsonl`.

**Lựa chọn đánh đổi cuối cùng — Không retry `429` (`results/chaos.json`):** Phương án này giữ `good_rate` cao nhất (`0.8519`), `p95 TTFT` rất thấp (`171.0 ms`) và `amplification` gần `1` (`1.074`). Đối với agent CSKH tương tác trực tiếp, việc trả lỗi `429` nhanh để giao diện/client chủ động báo bận hoặc giãn nhịp mang lại trải nghiệm tốt hơn nhiều so với việc giữ người dùng chờ hơn 2 giây rồi vẫn vi phạm SLO.

---

## Phần C: Công bằng giữa tenant và load shedding

### **C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`

| Tham số / Dữ kiện | Giá trị | Nguồn |
|---|---|---|
| Cấu hình đã chọn | `tenant_rate_per_s = 10.0`, `tenant_burst = 10`, `max_inflight = 15` | `submission/policy.py` |
| Tải hợp lệ của `shop` | `8 req/s` (`baseline`, `chaos`), `5 req/s` (`fairness`) | `lab.py` |
| Tải gây ồn của `noisy` | `30 req/s` (`fairness`) | `lab.py` |
| Capacity `main-large` | 6 slot, $W \approx 0.368\text{ s}$ → đỉnh đo được `17.5 req/s` | `vlab/provider.py`, `results/before/ramp_meta.json` |
| Đánh đổi đo được ở `baseline` | `1/137` request bị `429 tenant_rate_limit` (`success_rate = 0.9927 ≥ 0.99`) | `results/baseline.json`, `results/baseline.requests.jsonl` |
| Hiệu quả ở `fairness` | `noisy` bị chặn `196` request bằng `429` ngay tại gateway | `results/fairness.json` |

Tham số `tenant_rate_per_s = 10.0` được chọn nằm gọn trong khoảng giữa hai cận:
- **Cận dưới:** Phải lớn hơn tải bình thường của tenant hợp lệ (`shop` ở mức `8 req/s` trong `baseline`/`chaos`, và trong bài `ramp` mỗi tenant trong 3 tenant đạt tới `28 / 3 ≈ 9.33 req/s`) để không bóp nhầm lưu lượng sạch.
- **Cận trên:** Khi `noisy` (`30 req/s`) bị kìm xuống `10 req/s` cộng với `shop` (`5 req/s`) trong `fairness`, tổng tải đi qua gateway là `15 req/s` — vẫn nhỏ hơn công suất của `main-large` (~`16.3–17.5 req/s`), đảm bảo hàng đợi không bị tích tụ.

Tham số `tenant_burst = 10` đủ lớn để hấp thụ các cụm request đến ngẫu nhiên theo tiến trình Poisson của tenant bình thường (`shop`), đồng thời giới hạn lượng request `noisy` có thể xả dồn vào hàng đợi 6 slot (10 request chỉ mất khoảng `0.6 s` để xử lý). Đánh đổi nhỏ đo được ở `baseline` là `1/137` request của `shop` dính `429 tenant_rate_limit`, nhưng `success_rate = 0.9927 ≥ 0.99` vẫn đạt SLO, đổi lại trong `fairness` đã chặn được `196` request gây nhiễu ngay tại cửa gateway.

### **C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau

| Chỉ số | Trước (`results/before/fairness.json`) | Sau (`results/fairness.json`) |
|---|---|---|
| `shop` `good_rate` / `p95 TTFT` | `0.1111` / `9969.0 ms` | `1.0` / `594.0 ms` |
| `shop` `status_codes` | `200: 35`, `504: 1` | `200: 36` |
| `noisy` `good_rate` / `p95 TTFT` | `0.059` / `9906.0 ms` | `0.3508` / `579.0 ms` |
| `noisy` `status_codes` | `200: 273`, `429: 29` (provider), `504: 3` | `200: 107`, `429: 196` (gateway), `503: 2` (shed) |

Ở bản `starter` (`results/before/fairness.json`), vì không có giới hạn theo tenant và không có cơ chế shed tải, `noisy` (`30 req/s`) nhồi đầy hàng đợi trước 6 decode slot. Dù `noisy` nhận được `273` mã `200`, hầu hết đều bị kẹt gần 10 giây (`p95 TTFT = 9906.0 ms`) nên `good_rate` chỉ đạt `0.059`, đồng thời kéo `shop` chết theo (`good_rate = 0.1111`, `p95 TTFT = 9969.0 ms`, dính `1` lỗi `504`).

Khi áp dụng **fail fast (`429` / `503` ngay tại cửa)** bằng token bucket và `max_inflight = 15` (`results/fairness.json`), hàng đợi được giữ ngắn dưới ngưỡng SLO. Điểm khác biệt cốt lõi nằm ở nguồn gốc mã `429`: trước đây `29` lỗi `429` phát sinh từ *provider* sau khi đã tiêu tốn thời gian chờ và tài nguyên; nay `196` lỗi `429` được *gateway* từ chối tức thì (cùng `2` lỗi `503 shed` tại cửa). Nhờ đó, `shop` phục hồi hoàn toàn (`good_rate = 1.0`, `p95 TTFT = 594.0 ms`, `36/36` mã `200`), và chính `noisy` cũng tăng `good_rate` gần **6 lần** (`0.059 → 0.3508`, `p95 TTFT = 579.0 ms`).

### **C3.** Token bucket khi có nhiều replica và bản production

1. **Vấn đề khi chạy `3` (hoặc $N$) replica gateway:** `TokenBucket` hiện lưu trạng thái (`_tokens`, `_last`) trong RAM cục bộ của từng tiến trình (`vlab/gateway.py` dòng 58 và `submission/policy.py`). Khi chạy 3 replica sau bộ cân bằng tải, mỗi replica cấp phát một bucket độc lập, khiến mỗi tenant thực tế hưởng hạn mức gấp **3×** (`3 × rate_per_s` và `3 × burst`), phá vỡ cô lập tenant và có thể làm quá tải provider.
2. **Giải pháp phân tán với Redis + Lua script nguyên tử:** Cần chuyển trạng thái bucket ra kho dùng chung (Redis) và đóng gói toàn bộ chuỗi *đọc số token hiện tại → tính lượng nạp thêm theo thời gian → kiểm tra `≥ 1` → trừ token* vào **1 Lua script** để Redis thực thi **nguyên tử (atomic)**, loại bỏ race condition khi nhiều replica truy cập đồng thời. Cần thiết kế rõ chế độ dự phòng khi Redis gián đoạn: chọn **fail-open** (tạm rơi về bộ giới hạn cục bộ mức an toàn để giữ khả dụng) hoặc **fail-closed** (từ chối để bảo vệ provider nếu chi phí/rủi ro sập cao).
3. **Giới hạn theo token (TPM/ITPM/OTPM) thay vì chỉ theo request (RPS):** Đối với LLM, chi phí tính toán và hạn mức thực của nhà cung cấp tỉ lệ với số token đầu vào và đầu ra (một prompt 4.000 token tiêu tốn tài nguyên gấp hàng chục lần prompt 70 token). Vì vậy, hệ thống production cần áp dụng giới hạn theo token (ước lượng `input_tokens` trước khi gọi để trừ trước, sau đó đối soát và điều chỉnh lại dựa trên trường `usage` thực tế từ response) song song với giới hạn RPS/concurrency.

---

## Phần D: Capacity, đầu gối, Little's law

### **D1.** Đầu gối trước và sau, goodput theo offered

| `offered_rps` | Trước: `goodput` / `p95` / `good` (`results/before/ramp.csv`) | Sau: `goodput` / `p95` / `good` (`results/ramp.csv`) |
|---:|---|---|
| 4 | `3.5` / `156.0 ms` / `1.0` | `3.5` / `157.0 ms` / `1.0` |
| 8 | `6.33` / `187.0 ms` / `1.0` | `6.33` / `187.0 ms` / `1.0` |
| 12 | `11.83` / `375.0 ms` / `1.0` | `11.83` / `390.0 ms` / `1.0` |
| 16 | `17.5` / `704.0 ms` / `1.0` | `17.33` / `656.0 ms` / `0.9905` |
| 20 | `7.33` / `1500.0 ms` / `0.3793` | `16.83` / `734.0 ms` / `0.8707` |
| 24 | `8.67` / `2984.0 ms` / `0.3586` | `17.17` / `750.0 ms` / `0.7103` |
| 28 | `3.0` / `5156.0 ms` / `0.1017` | `16.67` / `796.0 ms` / `0.565` |

| Chỉ số tổng hợp | Trước (`results/before/ramp_meta.json`) | Sau (`results/ramp_meta.json`) |
|---|---|---|
| `first_step_below_slo_rps` | `20` | `20` |
| `max_goodput_rps` | `17.5` | `17.33` |
| Tỉ lệ `goodput@28 / max_goodput_rps` | `3.0 / 17.5 = 17.14%` | `16.67 / 17.33 = 96.19%` (ngưỡng ≥ 80%) |

Cả hai phiên bản đều chạm đầu gối quanh `16–20 req/s` (`first_step_below_slo_rps = 20`). Tuy nhiên, hành vi sau đầu gối (`offered_rps >= 20`) hoàn toàn trái ngược:
- **Bản `starter`:** Cho phép toàn bộ request xếp hàng vô hạn khiến `p95 TTFT` phình lên `1500.0 → 2984.0 → 5156.0 ms`, kéo `goodput` sụp đổ từ đỉnh `17.5 req/s` xuống còn `3.0 req/s` ở bậc `28 req/s` (`17.14%` công suất đỉnh — hiện tượng *congestion collapse*).
- **Bản chốt:** Nhờ `max_inflight = 15` (shed `503` sớm khi đầy), `p95 TTFT` được giữ ổn định dưới ngưỡng SLO (`734.0 → 750.0 → 796.0 ms ≤ 800 ms`) và `goodput` đi ngang quanh đỉnh (`16.83 → 17.17 → 16.67 req/s`), đạt `96.19%` công suất đỉnh tại `28 req/s`.

### **D2.** Kiểm Little's law

Áp dụng định luật Little $L = \lambda \cdot W$ để đối chiếu hai chiều:

1. **Thông lượng tối đa lý thuyết từ 6 slot:**
   Model `main-large` có `S = 6` decode slot. Thời gian giữ 1 slot trung bình mỗi request là:
   $$W_{\text{service}} \approx \text{base\_ttft} + 31 \times \text{tpot} = 0.12 + 31 \times 0.008 = 0.368\text{ s}$$
   Khi cả 6 slot hoạt động liên tục ($L = S = 6$), thông lượng tối đa lý thuyết là:
   $$\lambda_{\max} = \frac{S}{W_{\text{service}}} = \frac{6}{0.368} \approx 16.30\text{ req/s}$$
   So với `max_goodput_rps` thực đo (`17.33`–`17.5 req/s`), sai lệch nhỏ (~6–7%) là bình thường do phân bố đến ngẫu nhiên Poisson trong cửa sổ đo ngắn `6 s` và jitter của thời gian token đầu tiên (`first`).

2. **Kiểm tại trạng thái bão hòa (bậc `24 req/s` trong `results/ramp.csv`):**
   Với `ok = 104` request hoàn thành trong `6 s`, thông lượng thực tế là $\lambda = 104 / 6 \approx 17.33\text{ req/s}$. Thời gian lưu trung bình trong hệ thống (gồm chờ hàng đợi + phục vụ) là:
   $$W \approx \text{TTFT}_{p50} + 31 \times \text{TPOT}_{p50} = 0.531 + 31 \times 0.00855 \approx 0.796\text{ s}$$
   (TTFT p50 `531 ms` lấy từ `results/ramp.csv` ở bậc 24 req/s; TPOT p50 `8.55 ms` lấy từ `results/baseline.json` vì `ramp.csv` không có cột TPOT.)
   Số request trung bình đồng thời trong hệ thống là:
   $$L = \lambda \cdot W \approx 17.33 \times 0.796 \approx 13.80\text{ request}$$
   Kết quả $L \approx 13.80$ khớp chặt với ngưỡng `max_inflight = 15` đã cấu hình trong `submission/policy.py` (6 slot đang decode + tối đa ~9 request xếp hàng để giữ `p95 TTFT ≤ 800 ms`).

### **D3.** Số replica cho 60 req/s và giả định

- **Điểm nghẽn hệ thống:** Nằm ở **decode slot của LLM provider** (`main-large`), không phải ở tầng gateway; việc nhân bản thêm gateway không tạo thêm decode slot.
- **Các giả định thiết kế:**
  - Công suất bền vững **dưới đầu gối** của 1 replica provider: chọn mức an toàn `12 req/s` (khoảng 70–75% công suất lý thuyết `16.30 req/s` / đỉnh `17.33 req/s`) để hấp thụ biến động cụm Poisson mà vẫn giữ `p95 TTFT ≤ 800 ms`.
  - Dự phòng **`N + 1`**: bổ sung `1` replica dự phòng để chịu lỗi 1 node hoặc phục vụ rolling deploy mà không làm thiếu hụt công suất dưới `60 req/s`.
- **Số replica provider cần thiết:**
  $$\left\lceil \frac{60}{12} \right\rceil + 1 = 5 + 1 = 6\text{ replica}$$
- **Số replica gateway:** Cần tối thiểu **`2–3` replica** để đảm bảo High Availability (rolling upgrade không gián đoạn, chịu lỗi 1 node), đồng thời phải chuyển `TokenBucket` sang **Redis + Lua** như mục C3 để giữ đúng hạn mức theo từng tenant.

---

## Phần E: Cảnh báo, runbook, postmortem

### **E1.** Ngưỡng và % budget mỗi rule

| Rule (`submission/alerts.json`) | Severity | `long / short` (phút) | `burn_rate` | % budget tiêu trong cửa sổ dài |
|---|---|---|---|---|
| `page-fast` | `page` | `60 / 5` | `14.4` | `2.0%` |
| `page-slow` | `page` | `360 / 30` | `6.0` | `5.0%` |
| `ticket` | `ticket` | `4320 / 360` | `1.0` | `10.0%` |

| Sự cố (`results/alerts.json`) | Tỉ lệ lỗi | Thời lượng | `budget_consumed` | Phản ứng | Độ trễ phát hiện |
|---|---:|---:|---:|---|---:|
| `fast_burn` | `25%` | `60 phút` | `4.66%` | `page` | `34 phút` |
| `slow_burn` | `8%` | `360 phút` | `2.40%` | `page` | `273 phút` |
| `chronic` | `2%` | `4320 phút` | `19.13%` | `ticket` | `2200 phút` |
| `blip` | `30%` | `3 phút` | `0.29%` | không bắn | — |

*Tổng kết `results/alerts.json`:* `fast_burn_paged: true`, `slow_burn_paged: true`, `chronic_ticketed: true`, `chronic_paged: false`, `blip_paged: false`, `noise_pages: 0`.

Áp dụng công thức $\text{burn\_rate} \times \frac{\text{long\_window\_min}}{43200} \times 100\%$:
- `page-fast`: $14.4 \times \frac{60}{43200} \times 100\% = 2.0\%$.
- `page-slow`: $6.0 \times \frac{360}{43200} \times 100\% = 5.0\%$.
- `ticket`: $1.0 \times \frac{4320}{43200} \times 100\% = 10.0\%$.

**Vai trò cặp cửa sổ dài + ngắn (tỉ lệ `1:12`):** Một cảnh báo chỉ bắn khi *cả hai* cửa sổ cùng vượt ngưỡng. Cửa sổ dài giúp lọc nhiễu ngắn hạn (như sự cố `blip` 30% lỗi trong 3 phút trên cửa sổ 60 phút chỉ tạo burn rate $\approx \frac{3}{60} \times 30 = 1.5\times \ll 14.4\times$ nên không bắn; tương tự 6 spike 1 phút cũng không kích hoạt, giữ `noise_pages = 0`). Ngược lại, cửa sổ ngắn giúp tắt cảnh báo nhanh sau khi sự cố kết thúc mà không bị treo suốt thời lượng cửa sổ dài. Ngoài ra, sự cố `slow_burn` chỉ tiêu `2.40%` budget dù kéo dài 6 giờ vì xảy ra lúc `02:00` sáng (`lab.py` dòng 297), khi lưu lượng ban đêm chỉ ở mức `80 req/phút` (thấp hơn nhiều so với `300 req/phút` ban ngày).

### **E2.** Runbook cảnh báo page nhanh (`page-fast`)

1. **Triệu chứng & kích hoạt:** Rule `page-fast` kích hoạt khi burn rate vượt `14.4×` đồng thời ở cửa sổ `60 phút` và `5 phút` (tỉ lệ lỗi > `14.4%`, tiêu thụ ≥ `2%` error budget mỗi giờ).
2. **Kiểm tra nhanh (Health / Log / Trace):**
   - Kiểm tra health probe gateway: `GET /healthz` (liveness) và `GET /readyz` (readiness — trả `503` nếu đang drain).
   - Lọc log JSON (`*.requests.jsonl`) theo `status`, `reason` (`provider_503`, `provider_429`, `breaker_open`, `tenant_rate_limit`, `shed`), `tenant`, `model`, `fallback`, `attempts`, `ttft_ms`, `correlation_id`.
   - Kiểm tra trace OTel GenAI (`*.spans.jsonl`, semconv v0.1.0) qua `gen_ai.request.model`, `gen_ai.response.model`, `http.response.status_code`, `app.tenant`, `app.attempts`.
3. **Các bước giảm thiểu theo thứ tự:**
   - *Nếu `provider_503` / `breaker_open` trên `main-large`:* Xác nhận circuit breaker đã mở và lưu lượng đang chuyển sang `fallback_model` (`fallback-small`), theo dõi `fallback_share` và `p95 TTFT`.
   - *Nếu một tenant tăng đột biến (`noisy`):* Giảm tạm `tenant_rate_per_s` / `tenant_burst` cho tenant đó để bảo vệ các tenant chuẩn (`shop`, `bank`).
   - *Nếu `ttft_ms` tăng vọt do quá tải toàn cục:* Hạ tạm `max_inflight` để kích hoạt `503 shed` sớm giữ `goodput`; nếu xuất hiện `provider_429`, kiểm tra hạn mức ITPM theo API key để nâng quota hoặc xoay sang key dự phòng.
4. **Điều kiện Escalate:** Sau `15 phút` áp dụng giảm thiểu nhưng burn rate cửa sổ `5 phút` chưa giảm xuống dưới `14.4×`, hoặc cả `fallback-small` cũng phát sinh lỗi, hoặc xác định lỗi diện rộng từ hạ tầng/nhà cung cấp LLM → escalate ngay cho SRE Lead / Incident Commander và liên hệ vendor.
5. **Tiêu chí đóng cảnh báo:** Cửa sổ ngắn (`5 phút`) hết cháy, hệ thống duy trì ổn định `success_rate ≥ 0.99` và `p95 TTFT ≤ 800 ms` trong ít nhất `15–30 phút`; khôi phục các cấu hình can thiệp tạm thời (nếu có) và mở ticket postmortem.

### **E3.** Postmortem sự cố `fast_burn` (≤ 1 trang, không đổ lỗi)

- **Tóm tắt:** Trong khung giờ cao điểm ngày thứ 6 (`10:00–11:00`), dịch vụ `cskh-agent-gateway` ghi nhận tỉ lệ lỗi `25%` kéo dài `60 phút`, kích hoạt cảnh báo `page-fast` sau `34 phút` và tự phục hồi hoàn toàn lúc `11:00`.
- **Tác động:** Sự cố kéo dài `60 phút` trong khung giờ ban ngày với tỉ lệ lỗi `25%`, tiêu tốn **`4.66%`** error budget 30 ngày (`budget_consumed = 0.0466` trong `results/alerts.json`), gây gián đoạn phản hồi cho một phần khách hàng CSKH.
- **Timeline:**
  - `10:00` (phút 7800): Tỉ lệ lỗi trên luồng phục vụ tăng vọt lên `25%`.
  - `10:34` (phút 7834): Rule `page-fast` vượt ngưỡng `14.4×` trên cả hai cửa sổ `60 phút` và `5 phút`, bắn cảnh báo tới on-call.
  - `10:36–10:45`: On-call kiểm tra `/healthz`, `/readyz`, lọc log `*.requests.jsonl` theo `reason`/`correlation_id` và span OTel GenAI để khoanh vùng lỗi upstream, theo dõi cơ chế fallback/giảm thiểu.
   - `11:00` (phút 7860): Tỉ lệ lỗi trở về mức nền. Trong vài phút sau, burn của cửa sổ ngắn `5 phút` hạ dưới `14.4×` nên rule ngừng bắn. *(Thời điểm on-call xác nhận và đóng cảnh báo là giả định.)*
- **Nguyên nhân gốc (giả định):** Một phần cụm model chính `main-large` hoặc cấu hình định tuyến upstream gặp lỗi `503` ngắt quãng ở mức `25%` — đủ lớn để đốt error budget nhanh nhưng chưa tạo chuỗi lỗi liên tiếp chạm ngưỡng mở circuit breaker ngay lập tức (hoặc quota ITPM bị thu hẹp cục bộ).
- **Điều làm tốt:** Cảnh báo `page-fast` phát hiện được sự cố ngay trong giờ diễn ra; hệ thống cảnh báo có `noise_pages = 0` nên kỹ sư trực tin cậy hoàn toàn vào page; hệ thống log JSON có `correlation_id` và span OTel GenAI giúp khoanh vùng nguyên nhân nhanh.
- **Điều cần cải thiện:** Độ trễ phát hiện `34 phút` còn dài do cửa sổ `60 phút` cần thời gian tích lũy đủ burn rate; cần bổ sung theo dõi tỉ lệ lỗi trượt cục bộ theo model hoặc cơ chế canary/fallback sớm hơn với lỗi ngắt quãng không liên tiếp.
- **Action items:**

| Hành động | Chủ sở hữu | Ưu tiên / Hạn |
|---|---|---|
| Bổ sung cảnh báo sớm theo tỉ lệ lỗi cục bộ/model (sliding-window error ratio) để rút ngắn thời gian phát hiện dưới 10 phút | Team SRE / Observability | P1 · Tuần tới |
| Đánh giá chuyển `CircuitBreaker` sang đếm tỉ lệ lỗi theo cửa sổ trượt thay vì chỉ đếm lỗi liên tiếp | Team Platform / Gateway | P2 · Trong tháng |
| Thiết lập kiểm tra tự động hạn mức ITPM và kịch bản xoay API key dự phòng trên staging | Team SRE & Infra | P2 · Trong tháng |

---

## Ghi chú dùng AI

1. **Tên công cụ AI đã dùng:** Claude Code.
2. **AI đã làm:** Hỗ trợ giải thích các khái niệm SRE cho LLM (tách TTFT/TPOT, burn-rate multi-window, Little's law), gợi ý viết code, rà soát lập luận đánh đổi retry `429` và thiết kế token bucket phân tán, runbook.
3. **Phần tự làm và tự kiểm chứng lại:** Tự cấu hình và tinh chỉnh các tham số trong `submission/policy.py`, `submission/slo.json` và `submission/alerts.json`; tự chạy `py lab.py all` và `py -m labkit` để thu thập số liệu thực tế; tự đối chiếu toàn bộ bảng số liệu, phép tính error budget, Little's law và phần trăm burn rate với các tệp trong `results/`.
