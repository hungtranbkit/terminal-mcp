# terminal-mcp · Bộ nhớ dự án

## Điểm tiếp tục · 2026-12-12

Nhánh main khi khởi tạo hồ sơ ở [0f3d2e4d1207bc8c854ff7219475d69fdb4e75fd](https://github.com/hungtranbkit/terminal-mcp/commit/0f3d2e4d1207bc8c854ff7219475d69fdb4e75fd).

Commit gần nhất được ghi nhận

> Merge pull request #141 from hungtranbkit/fix/browser-sandbox-required-b02-20261128

### PR mở được tìm thấy (danh sách có thể thiếu)

- [#177](https://github.com/hungtranbkit/terminal-mcp/pull/177) feat(work): scope-bound owner approval — reuse, expiry, revoke, Web/MCP parity (Owner-Driven Orchestration V1, DEV)
- [#176](https://github.com/hungtranbkit/terminal-mcp/pull/176) fix(start): atomic initial claim for keyed direct starts (#164 V1.1)
- [#175](https://github.com/hungtranbkit/terminal-mcp/pull/175) fix(admission): stalled host is NODE_UNREACHABLE in the #142 volume probe; update stale fake nodes (25 reds since #142)
- [#174](https://github.com/hungtranbkit/terminal-mcp/pull/174) feat(pf-surface): opt-in authenticated /pf/mcp service surface (AUTHENTICATED_WRITE_SURFACE_ABSENT, OFF, stacked on #173)
- [#173](https://github.com/hungtranbkit/terminal-mcp/pull/173) feat(fence): pf-fence-v2 time-bounded fence + send deadline (#172 F3/F4, flag OFF, stacked)
- [#172](https://github.com/hungtranbkit/terminal-mcp/pull/172) feat(fence): pf-fence-v1 receiver contract + independent #154 regression tests (stacked on #154, flag OFF)
- [#171](https://github.com/hungtranbkit/terminal-mcp/pull/171) feat(grants): task-scoped least-privilege runtime grants via provider hooks (flag OFF)
- [#169](https://github.com/hungtranbkit/terminal-mcp/pull/169) feat(queue): opt-in durable evidence when the task follower hits its TTL (flag OFF)
- [#168](https://github.com/hungtranbkit/terminal-mcp/pull/168) feat(memory): flag-gated Memanto pilot adapter (brief/checkpoint, fail-open)
- [#167](https://github.com/hungtranbkit/terminal-mcp/pull/167) fix(sessions): scoped, expiring, single-use delete_session confirmation
- [#166](https://github.com/hungtranbkit/terminal-mcp/pull/166) test(supervisor): fix flaky test_redaction_before_persistence
- [#165](https://github.com/hungtranbkit/terminal-mcp/pull/165) fix(supervise): never send an agent task's next text into a shell after the agent exits
- [#164](https://github.com/hungtranbkit/terminal-mcp/pull/164) fix(start): persist before probe, retry own reader, bound owner health (STATUS_PROBE_TIMEOUT despite inspect IDLE)
- [#163](https://github.com/hungtranbkit/terminal-mcp/pull/163) fix(queue): queued shell task fails with its real exit code instead of timing out
- [#162](https://github.com/hungtranbkit/terminal-mcp/pull/162) Admin Inbox / Dot attention-mail pilot (default OFF, fake + mock SMTP)
- [#161](https://github.com/hungtranbkit/terminal-mcp/pull/161) docs: native Shell mode audit, no-root-shell policy and coordination
- [#159](https://github.com/hungtranbkit/terminal-mcp/pull/159) release candidate: iPhone mobile input hotfix on live 591b411 (webterm-only, no node-agent dependency)
- [#156](https://github.com/hungtranbkit/terminal-mcp/pull/156) fix(node-ssh): heal stale route_collision once the route is OpenSSH again
- [#155](https://github.com/hungtranbkit/terminal-mcp/pull/155) feat(turn): publish and forward required_tools on terminal_turn (#97 B06)
- [#154](https://github.com/hungtranbkit/terminal-mcp/pull/154) Fence supervised task dispatch to the receiving tmux instance
- [#147](https://github.com/hungtranbkit/terminal-mcp/pull/147) release(#128): integrated SSH Web + mobile input candidate
- [#145](https://github.com/hungtranbkit/terminal-mcp/pull/145) Handle confirmed pre-dispatch target loss safely
- [#144](https://github.com/hungtranbkit/terminal-mcp/pull/144) feat: add shared AUTONOMY_FIRST v1 policy
- [#140](https://github.com/hungtranbkit/terminal-mcp/pull/140) test: make admission capacity fixtures explicit
- [#139](https://github.com/hungtranbkit/terminal-mcp/pull/139) fix: bound direct Codex dispatch and preserve receipt truth
- [#137](https://github.com/hungtranbkit/terminal-mcp/pull/137) P0 follow-up: guard first supervised dispatch into existing idle sessions
- [#136](https://github.com/hungtranbkit/terminal-mcp/pull/136) fix: report effective disk capacity excluding reserved blocks
- [#132](https://github.com/hungtranbkit/terminal-mcp/pull/132) fix(fleet): gate trusted unattended tasks before launch
- [#127](https://github.com/hungtranbkit/terminal-mcp/pull/127) P0: verified work evidence and truthful agent progress (#126)

Kiểm tra [PR hiện tại](https://github.com/hungtranbkit/terminal-mcp/pulls) và [issues](https://github.com/hungtranbkit/terminal-mcp/issues), đối chiếu HEAD, owner, task registry, checkpoint và thay đổi chưa commit trước khi nhận việc. PR mở chưa chứng minh task đang chạy. Chưa kiểm kê lịch sử task đã xóa.

## Quy ước bàn giao

Đọc AGENTS.md, hồ sơ này và tài liệu liên quan khi bắt đầu. Cập nhật điểm tiếp tục sau mỗi phân tích hoặc thay đổi và trước khi bàn giao. Ghi mục tiêu, ID task, người phụ trách, trạng thái, bằng chứng, điều còn vướng và hành động kế tiếp. Phân biệt đã kiểm thử, đã merge và đã triển khai.

Nối thêm vào lịch sử theo ngày. Tóm tắt phát hiện, căn cứ, quyết định, lý do, SHA/PR và kết quả kiểm tra. Với task hủy, xóa hoặc thay thế, giữ ID, lý do và liên kết kế nhiệm nếu có. Sửa sai bằng bản ghi mới. Không ghi bí mật, dữ liệu cá nhân hoặc thông tin nội bộ vào tài liệu công khai. Khi thiếu quyền ghi, báo rõ phần chưa đồng bộ.

## Lịch sử

- 2026-12-12 · Khởi tạo hồ sơ Git để tiếp tục công việc qua nhiều cuộc trò chuyện. Nguồn ban đầu gồm commit và mẫu PR mở trên GitHub. Cần đối chiếu tiến độ ngoài Git trước khi giao lại việc.
