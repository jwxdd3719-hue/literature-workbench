"""Optional real-time test. Delay a synthetic loopback response beyond both RC5 timeouts."""
import asyncio
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import Settings
from app.model_client import ModelClient
from app.tex_planning import TranslationOutput


async def main():
    calls = []

    async def respond(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        size = int(head.lower().split(b"content-length: ")[1].splitlines()[0])
        await reader.readexactly(size)
        calls.append(1)
        await asyncio.sleep(80)
        data = b'{"choices":[{"finish_reason":"stop","message":{"content":"{\\"segments\\":[]}"}}]}'
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                     + str(len(data)).encode() + b"\r\n\r\n" + data)
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        class Local(httpx.AsyncHTTPTransport):
            async def handle_async_request(self, request):
                request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
                return await super().handle_async_request(request)

        settings = Settings(Path.cwd(), model_name="gpt-6.2-sol", model_api_key="synthetic",
                            model_base_url="https://api.openai.com/v1")
        client = ModelClient(settings, Local(trust_env=False))
        start = time.monotonic()
        try:
            result = await client.complete("test", {}, TranslationOutput, partial_field="segments")
            assert len(calls) == 1 and result["segments"] == []
            print("PASS loopback, single request, elapsed seconds", round(time.monotonic()-start, 2))
        finally:
            await client.close()


if __name__=="__main__":
    asyncio.run(main())
