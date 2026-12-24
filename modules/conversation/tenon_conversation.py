"""对话处理模块。仅依赖标准库、协议适配器和纯函数，不加载 Ear 配置。"""

import asyncio

if __package__:
    from src.tenon_rpc import Frame, Rejected, connect

    from .conversation_processor import extract
else:  # Tenon 独立交付包保留原有扁平布局。
    from conversation_processor import extract

    from tenon_rpc import Frame, Rejected, connect


async def main() -> None:
    link = await connect("ear.processing", "ear.core.main")

    async def start(config: Frame) -> None:
        if config or link.binding is None:
            raise ValueError("expected Core and no module configuration")

    async def process(i: int, params: Frame) -> Frame:
        args = params["arguments"]
        if (
            params["service"] != "demo.processor"
            or params["version"] != "1.0"
            or params["method"] != "process"
            or params["caller"]["module"] != "ear.core.main"
            or not params["caller"]["instance"]
            or set(args) != {"ticket"}
            or link.binding is None
        ):
            raise Rejected()
        source = await link.call(link.binding, "read", args, parent=i)
        try:
            rows = await asyncio.to_thread(extract, source["text"].encode("utf-8"))
        except ValueError:
            raise Rejected("invalid-input") from None
        return {"records": rows}

    await link.run(
        "demo.conversation.main", "0.1.0", start, process, link.stopping.wait
    )


if __name__ == "__main__":
    asyncio.run(main())
