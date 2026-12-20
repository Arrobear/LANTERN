"""Run installed CoverUp with a fixed SDK response for integration tests."""

import openai
from openai.types.responses import Response


class FixtureClient:
    def __init__(self, **kwargs):
        self.responses = self

    async def create(self, **kwargs):
        code = "```python\nfrom target import value\ndef test_value():\n    assert value(1) == 1\n    assert value(0) == 0\n```"
        return Response.model_construct(
            id="resp_fixture", object="response", created_at=0, status="completed", model="fixture",
            output=[openai.types.responses.ResponseOutputMessage.model_validate({
                "id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": code, "annotations": []}],
            })],
        )


openai.AsyncOpenAI = FixtureClient

from coverup.coverup import main

if __name__ == "__main__":
    main()
