from astrbot.api.star import Star
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.provider.register import register_provider_adapter
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial


@register_provider_adapter(
    "openai_stream_only", "OpenAI compatible API requiring streaming requests"
)
class StreamOnlyProvider(ProviderOpenAIOfficial):
    async def _query(
        self, payloads, tools, *, request_max_retries=None, conversation_id=None
    ):
        # Plugins and cron still need one complete response, including tool calls.
        final_response = None
        async for response in self._query_stream(
            payloads,
            tools,
            request_max_retries=request_max_retries,
            conversation_id=conversation_id,
        ):
            if not response.is_chunk:
                final_response = response
        if final_response is None:
            raise EmptyModelOutputError("Streaming request ended without a final response")
        return final_response


class Main(Star):
    pass
