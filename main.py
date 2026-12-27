"""保留 python main.py 和 uvicorn main:app 两个入口。"""

from src.eupho_core.server import app, create_app, main

__all__ = ["app", "create_app", "main"]

if __name__ == "__main__":
    main()
