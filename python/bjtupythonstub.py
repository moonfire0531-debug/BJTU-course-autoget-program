"""运行安装目录中的选课脚本，并将本次监听的端口告知 Electron。"""

import asyncio
import importlib.util
import os
import sys

import truststore
import websockets


async def serve(script_path):
    # 学校站点的证书链由 Windows 系统证书库校验。
    truststore.inject_into_ssl()
    sys.path.insert(0, os.path.dirname(script_path))
    spec = importlib.util.spec_from_file_location("login", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    server = module.WebSocketServer()
    async with websockets.serve(
        server.handle_connection, "127.0.0.1", 0, origins=[None]
    ) as listener:
        port = listener.sockets[0].getsockname()[1]
        print(f"WS_PORT={port}", flush=True)
        await listener.wait_closed()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: bjtupythonstub.exe <python script>")
    asyncio.run(serve(os.path.abspath(sys.argv[1])))
