# uv 0.13.6

随包分发 [Astral uv 0.13.6 官方发行物](https://github.com/astral-sh/uv/releases/tag/0.13.6) 的 Linux x86_64 与 aarch64 musl 归档，原样保留，不在安装或启动时下载 uv。仅提取对应架构的 `uv`，不执行 `uvx`。上游采用 [Apache-2.0](LICENSE-APACHE) 或 [MIT](LICENSE-MIT) 许可。许可证来自[对应源码](https://github.com/astral-sh/uv/tree/329bf9448afd9f9088d14a4d57fbc61eb454f117)。

更新时逐一从上游 Release 复核资产名称和 SHA-256（`*.archive.sha256`），再核对解压后程序（`*.binary.sha256`）。两组校验值与启动入口一并审阅，不能把本地重新计算的摘要当成上游证明。包内校验不能替代对软件包来源与 Tenon 整包指纹的独立审批。
