# terminal-mcp · Bộ nhớ dự án

## Điểm tiếp tục · 2026-12-22

main = de8de18 (chỉ thêm docs sau 8926946). Bản đang chạy trên controller là 8926946. Kiểm toán hậu merge 2026-12-19 kết luận **HOLD**: nhận nhầm WAITING_INPUT khi agent chỉ viết về đăng nhập/hạn mức, và ngưỡng đĩa 20 GiB.

PR mở, đều chưa merge và chưa triển khai:
- [#209](https://github.com/hungtranbkit/terminal-mcp/pull/209) Autonomous Execution VNext: đã merge 2026-12-22 (merge 56d8391, head 1be0bfa), đã triển khai lên controller.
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

### Terminal MCP – SpecGuard V1 · 2026-12-23 (task dt_415b804ec8144ca5)

Tên cũ, vẫn là cùng ID và cùng lịch sử: Spec & Task Steward; Living Spec & Task Traceability.

- [#210](https://github.com/hungtranbkit/terminal-mcp/pull/210) (draft): nhánh `agent/claude/spec-steward-v1-20261223`.
  - Code: `terminal_mcp/spec_steward.py`, `steward_cli.py`. Tài liệu: `docs/SPECGUARD.md`.
  - Feature TMCP-F066. Đã gắn ID TMCP-F001..F066 vào ma trận REQUIREMENTS.
  - **Tắt mặc định**, dry_run. Timer 900 s, kiểm toán hằng ngày lúc 3 giờ.
  - Codex vòng 1 tìm 13 P1 / 11 P2, đã sửa ở 1094786.
- Pilot ZGH: [zalo-group-hub#349](https://github.com/hungtranbkit/zalo-group-hub/pull/349) (draft, chỉ docs).
  - Đã chạy các ca âm tính trên bản clone tạm: mất album trong khi Forward vẫn xanh, xóa test, giấu mất mát, skip test.
  - Ca nào cũng bị phát hiện, và khôi phục thì tự hết.
- Canary trên controller: 2 chu kỳ dry-run, đọc DB live ở chế độ chỉ đọc, store riêng.
  - Không restart, không bật gì. Controller vẫn là pid 3838789.
- Còn vướng: bật trên controller cần cổng deploy và quyết định của owner/release owner. Lịch sử chat admin trước 2026-12-23 không backfill được.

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
- 2026-12-22 · Deployment Fast Track (task dt_b6afe62f133f47bc), tái dùng PR #209:
  - Fence ownership: 10 lỗi có sẵn là do fixture thiếu `node_id` (68a2a99); 39/39 đạt, mutation check làm đỏ 19/39.
  - Kiểm tra kết quả CI `ci_resolver` (c652432): `gh api` chỉ đọc, có allowlist repo; truncated/unknown thì tiếp tục chờ.
  - Ủy quyền owner có phạm vi (6f5fda3): chỉ phát qua dashboard có Cloudflare Access; HMAC, TTL, số lần dùng, CAS idempotent, chuỗi hash biên nhận; các hành động cấm không bao giờ ủy quyền được. Không có ủy quyền nào được tạo thay owner.
  - Workspace trust READY preflight (05bc318 → 47cd5a8), cờ `TERMINAL_MCP_WORKSPACE_TRUST=1`:
    - chỉ áp dụng cho root được chỉ định và thư mục con hợp lệ;
    - kiểm tra realpath, danh tính repo, worktree đã đăng ký, quyền sở hữu, symlink;
    - ghi atomic, có rollback;
    - không ghi đè trust level do owner đặt.
  - Hồi quy pilot thật (dt_8118e66e28e64e09: BLOCKED IDLE_GUARD_REFUSED khi Claude chờ background agent), sửa ở b779925 → 1be0bfa:
    - background agent đang chạy thì giữ task, không gửi gì;
    - guard từ chối một continuation thì không còn là kết cục: khôi phục claim nguyên tử, backoff 30 s → 10 phút, tối đa 10 lần;
    - dispatch đầu tiên vẫn giữ hợp đồng #118;
    - không dispatch trùng, không Enter mù.
  - Codex vòng 11–21: mọi P1/P2 đã sửa kèm test đỏ trên commit cũ; vòng 15 và 21 "No findings".
  - Full suite trên 6349360: 28 lỗi, đều nằm trong baseline; 0 lỗi mới; 39 lỗi baseline đã hết.
  - CI xanh. Job macOS memory bị hủy do runner hết giờ nên chạy lại, lần sau xanh.
  - Canary cô lập (port riêng, state riêng, chỉ session `tmcp-canary-*`): smoke 7/7 trên 1be0bfa; trust preflight READY và không đổi config.
  - Merge 56d8391, cây giống hệt bản canary.
  - Triển khai 11:51 (giờ máy): backup sqlite, drop-in mới, health, MCP handshake, liên tục 3/3 task.
    - 11:52:53 có 1 đợt 9 lỗi ClientDisconnect ở node_heartbeat, ngay sau khi mạng mất ~10 phút; PR không đụng code này; không lặp lại.
  - Rollback: xóa drop-in `-vnext-56d839185662.conf`, daemon-reload, restart.
  - Pilot ZGH:
    - muse_7cd2a0ad đã xong (owner chọn A; menu cũ đóng bằng Esc; audit UX chỉ đọc DONE);
    - muse_a0464b4c đã xong;
    - muse_d10f1b98 đang chạy; các quyết định backup/thiết bị thuộc owner.
  - Ngoài phạm vi (quyết định owner):
    - tiến trình cùng user Unix nằm trong ranh giới tin cậy của ủy quyền;
    - ProtectHome không có hiệu lực vì controller dùng chung mount namespace với host.
- 2026-12-23 · SpecGuard V1, PR #210 (359fc84 → 1094786 → ee5339b).
  - Ghi intent, tiêu chí nghiệm thu có version và receipt; follow-up, handoff Muse và yêu cầu trùng thành amendment, không mất tiêu chí.
  - Phân loại thay đổi đa nhãn, đối chiếu với diff thật.
  - So ứng viên với inventory của bản phát hành đã chấp nhận (SHA cố định): xóa, tắt hoặc làm yếu hành vi/test đều bị gắn cờ dù suite xanh; giữ trạng thái verified cho tới khi có bằng chứng hoặc có retire kèm approval.
  - Test đỏ trên commit cũ, xanh sau khi sửa.
  - Pilot ZGH #349, canary dry-run trên controller.
