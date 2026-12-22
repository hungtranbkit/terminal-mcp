# terminal-mcp · Bộ nhớ dự án

## Điểm tiếp tục · 2026-12-22

main = de8de18 (chỉ thêm docs sau 8926946). Bản đang chạy trên controller là 8926946. Kiểm toán hậu merge 2026-12-19 kết luận **HOLD**: nhận nhầm WAITING_INPUT khi agent chỉ viết về đăng nhập/hạn mức, và ngưỡng đĩa 20 GiB.

PR mở, đều chưa merge và chưa triển khai:
- [#209](https://github.com/hungtranbkit/terminal-mcp/pull/209) Autonomous Execution VNext (draft, head e436cf0).
  - Bộ phân loại blocker tất định; RECOVERING/WAITING_DEPENDENCY tách khỏi blocker thật của owner.
  - Phục hồi có ngân sách, circuit breaker, fencing; Muse theo mẫu cố định; marker TMCP-WAITING.
  - **Tắt mặc định**: chỉ bật khi `TERMINAL_MCP_AUTONOMY=1`, qua một cổng rollout riêng.
  - 62 test fault-injection; Codex review 4 vòng, vòng cuối "No findings".
- [#207](https://github.com/hungtranbkit/terminal-mcp/pull/207) neo mẫu auth/quota (sửa P1-1 của kiểm toán).
  - Ready, head f6800fc, 43 test; Codex review 3 vòng, vòng cuối "No findings".
- [#206](https://github.com/hungtranbkit/terminal-mcp/pull/206) Senior Engineering Rules V1.0 (8d41338, CI xanh).
- [#177](https://github.com/hungtranbkit/terminal-mcp/pull/177) phạm vi phê duyệt owner: draft cũ, chưa có người phụ trách. VNext tái dùng ý tưởng scope digest/expiry/revoke, không sửa file của PR này.

Còn vướng:
- Merge và triển khai cần cổng review/release hiện có, cộng quyết định của owner.
- Bật autonomy trên controller cần rollout riêng có kiểm chứng: controller chưa có resolver CI, nên wait `ci:` bị từ chối và quay về đường cũ.
- 10 test `test_direct_start_ownership_fence` đã đỏ sẵn trên main.

## Quy ước bàn giao

Đọc AGENTS.md, hồ sơ này và tài liệu liên quan khi bắt đầu. Cập nhật điểm tiếp tục sau mỗi phân tích hoặc thay đổi và trước khi bàn giao. Ghi mục tiêu, ID task, người phụ trách, trạng thái, bằng chứng, điều còn vướng và hành động kế tiếp. Phân biệt đã kiểm thử, đã merge và đã triển khai.

Nối thêm vào lịch sử theo ngày. Tóm tắt phát hiện, căn cứ, quyết định, lý do, SHA/PR và kết quả kiểm tra. Với task hủy, xóa hoặc thay thế, giữ ID, lý do và liên kết kế nhiệm nếu có. Sửa sai bằng bản ghi mới. Không ghi bí mật, dữ liệu cá nhân hoặc thông tin nội bộ vào tài liệu công khai. Khi thiếu quyền ghi, báo rõ phần chưa đồng bộ.

## Lịch sử

- 2026-12-12 · Khởi tạo hồ sơ Git để tiếp tục công việc qua nhiều cuộc trò chuyện. Nguồn ban đầu gồm commit và mẫu PR mở trên GitHub. Cần đối chiếu tiến độ ngoài Git trước khi giao lại việc.
- 2026-12-19 · Kiểm toán hậu merge 530d908..bbe33da cho kết quả HOLD. Có 20 test mới đỏ. Phát hiện P1: mẫu auth/quota khớp cả văn bản của agent nên báo nhầm WAITING_INPUT; ngưỡng đĩa 20 GiB chặn task.
- 2026-12-20 · Senior Engineering Rules V1.0 vào chính sách điều phối 1.8.0 và WORK_POLICY 1.2.0, trong PR #206 (8d41338). Kiểm thử: 0 lỗi mới so với 8926946. Chưa merge.
- 2026-12-21 · Engineering Framework V1. PR #207 sửa P1-1 (a74c824 → f6800fc). Full suite: 0 lỗi mới; 14 lỗi `test_controller` là flaky, chạy lại cô lập thì main cũng đỏ. Task giám sát FAILED vì NODE_UNREACHABLE sau 30 phút dù agent vẫn đang làm. Đó chính là lỗi VNext xử lý.
- 2026-12-22 · Autonomous Execution VNext, PR #209: 40b1b98, 4ff0921, 544518f, 72a03aa, 3867039.
  - So với baseline (cùng lỗi bơm vào): task bị chặn nhầm owner giảm từ 4/4 kịch bản hạ tầng xuống 0/4. Chờ CI: 7→2 lượt agent, ký tự prompt −71%.
  - classify_blocker ~30 µs; tick 2.21→2.23 ms.
  - Codex tìm 10 lỗi P1/P2 qua 3 vòng, đều đã sửa kèm test hồi quy (test đỏ trên commit cũ); vòng 4 "No findings".
  - Tắt mặc định, chưa triển khai.
- 2026-12-22 · Owner bổ sung 3 ca nghiệm thu, vẫn trong cùng task: d843003 → e436cf0.
  - Ca 1, phụ thuộc regression chạy lâu:
    - task được đánh thức theo sự kiện, 0 lượt agent chỉ để hỏi trạng thái;
    - tiếp tục 3 s sau khi phụ thuộc xong;
    - phát hiện treo là tùy chọn (`stall=`), để build im lặng nhưng vẫn khỏe không bị báo treo nhầm.
  - Ca 2, bàn giao build: chỉ build 1 lần; mỗi task chờ được tiếp tục đúng 1 lần, kể cả khi có 2 supervisor và sự kiện trùng.
  - Ca 3, agent in TMCP-BLOCKED nhưng registry vẫn RUNNING:
    - registry được đối soát sau 75 s;
    - marker phải nằm sau bản echo của lần dispatch hiện tại, là dòng cuối, và ổn định;
    - ghi kết quả qua CAS `finish_if_active`;
    - nếu không xác nhận được marker, sau 30 phút báo MARKER_UNCONFIRMED.
  - Codex review thêm 6 vòng trên phần bổ sung, tổng 10 vòng: 7 P1, 7 P2, 4 P3, đều đã sửa kèm test; vòng 7b1cfd7 cho "No findings".
  - Rủi ro còn lại (đã ghi chú): thay đổi xuất hiện rồi biến mất giữa hai lần lấy mẫu sẽ không được thấy.
