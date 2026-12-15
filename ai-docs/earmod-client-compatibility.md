---
audience: ai
doc-type: guide
based-on: 官方应用独立安装的客户端兼容要求、设备交换协议、手机客户端协议与合成回归用例
---

# 应用增删期间的客户端兼容性验证

[设备交换](../docs/modules/device-exchange.md)和[兼容手机入口](../docs/modules/phone-client-protocol.md)是两套协议。检查服务器内部重构对旧客户端的影响时，分别运行以下测试，保留各自的身份、上传和回执格式。

## 设备交换：两个端点、三次启动

[跨端回归](../tests/test_earmod_client_compatibility.py)对时序记录、活动与笔记各执行一次，在同一个临时实例中切换受管应用目录，三次构造 API 和设备交换服务。每次都重新打开设备登记与材料库。

1. **未安装被测应用。** 同账号用空请求体邀请手机、用 `device_type=desktop` 邀请电脑。两端同名、材料 ID 相同、附件相同。各自提交音频，Context 只完成附件传输。预期获得两张不同的音频回执，附件确认不产生 Context 回执。
2. **安装并启用。** 沿用两个端点，不重新配对。按丢失音频提交响应的情形重发 `prepare`，应返回原回执并免传附件。Context 重新准备并上传，分别归档。
3. **移除被测应用。** 重发四个 `submit`，只返回对应的重复回执。收件记录的兼容与应用查询路径结果相同。另一账号不能列出或解绑设备。撤销电脑后，电脑提交被拒，手机仍可重试。最终按来源核对两个音频投递及字节；Context 没有排入处理队列。

## 离线回归命令

在仓库根目录运行，测试数据由临时账号、合成附件和固定协议向量组成：

```sh
uv run pytest -q tests/test_earmod_client_compatibility.py \
  modules/core/api/tests/test_device_http.py::test_device_routes_bind_the_account_and_not_the_invitation \
  modules/core/api/tests/test_device_http.py::test_invitation_returns_scannable_matrix \
  modules/core/api/tests/test_device_http.py::test_raw_materials_personal_lane_and_application_gates \
  modules/core/device_exchange/tests/test_exchange.py::test_desktop_invitation_pins_type_across_restart_revoke_and_repair \
  modules/core/device_exchange/tests/test_exchange.py::test_context_commit_replay_conflict_and_revoke_after_restart \
  modules/core/device_exchange/tests/test_exchange.py::test_route_selected_at_final_admission_and_never_on_replay \
  modules/core/ingest/tests/test_protocol_vectors.py \
  modules/core/ingest/tests/test_native_upload.py::test_native_upload_utc_queue_retry_conflict_and_no_legacy \
  modules/core/ingest/tests/test_native_upload.py::test_native_context_archived_independently
```

[设备 HTTP](../modules/core/api/tests/test_device_http.py)覆盖同源、邀请、兑换和账号权限；[设备服务](../modules/core/device_exchange/tests/test_exchange.py)覆盖重配类型、重传冲突及投递去向；旧手机客户端另核对[固定向量](../modules/core/ingest/tests/test_protocol_vectors.py)的配对、直传和中继，以及[原生收件](../modules/core/ingest/tests/test_native_upload.py)的音频去重和独立 Context 归档。

## 证据范围

跨端回归通过进程内 ASGI 请求调用设备 HTTP 接口，用模拟 SDK 信任列表和附件传输调用服务端收件方法。切换的是应用目录快照；实际发行包安装和卸载需按[验收指南](verification.md)另验。合成音频只验证字节交接。该场景不运行客户端程序、真实 EarLink 网络、解码或识别。涉及设备协议改动时，另行授权后用现有客户端版本验证升级前配对、升级后重连和断网补传，单独记录版本与结果。
