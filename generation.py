"""Isolated, text-only AstrBot model calls."""

import asyncio


async def generate(provider, messages, max_tokens, timeout=30):
    """Use the explicitly selected AstrBot chat provider, without tools or history."""
    system, user = messages
    async with asyncio.timeout(timeout):
        response = await provider.text_chat(
            prompt=user["content"],
            system_prompt=system["content"],
            contexts=[],
            func_tool=None,
            max_tokens=max_tokens,
            request_max_retries=0,
        )
    if (
        response.role != "assistant"
        or response.tools_call_name
        or response.is_chunk
        or not isinstance(response.completion_text, str)
    ):
        return ""
    return response.completion_text.strip()
