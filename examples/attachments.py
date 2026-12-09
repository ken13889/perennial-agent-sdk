"""Send a user-turn image to a vision-capable endpoint.

The host owns the bytes. The SDK never fetches a URL; if the image lives at a URL,
download it in the host (with your own allowlist and size limits) and pass the bytes.
"""
import asyncio
from pathlib import Path

from perennial_agent import (
    AgentConfig,
    AgentSDK,
    Attachment,
    AttachmentConfig,
    DatabaseConfig,
    EndpointConfig,
    SDKConfig,
)


async def main() -> None:
    config = SDKConfig(
        database=DatabaseConfig(url="sqlite:///./attachments-example.db", auto_migrate=True),
        model=EndpointConfig(input_modalities=frozenset({"text", "image"})),
        attachments=AttachmentConfig(enabled=True, directory="./attachments-example"),
        agent=AgentConfig(context_window=32768, max_output_tokens=1024),
    )
    image = await asyncio.to_thread(Path("screenshot.png").read_bytes)
    async with AgentSDK(config) as sdk:
        result = await sdk.as_owner("demo-owner").run(
            "demo-conversation",
            "Describe what is wrong with this screenshot.",
            attachments=[Attachment(image, "image/png", "screenshot.png")],
        )
        print(result.status, result.content)


if __name__ == "__main__":
    asyncio.run(main())
