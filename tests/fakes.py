"""Test doubles that stand in for heavy or networked parts (the embedding model, the Claude API)."""
import hashlib
import json
import math
import re


class FakeEmbedder:
    """Hashed bag of words: each word adds 1 to one of 384 slots, then the vector is scaled to length 1.
    Deterministic and instant; texts sharing words get a higher cosine, which is all the tests need."""
    model = "fake@test"
    dims = 384

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for word in re.findall(r"\w+", text.lower()):
            # hashlib, not hash(): Python salts str hashes per process, so vectors would differ between runs
            v[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % self.dims] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


class FakeAnthropicClient:
    """A REAL anthropic.Anthropic whose HTTP layer is an httpx2.MockTransport: every request goes through the
    SDK's own code (request building, status-to-exception mapping, structured-output parsing) but never leaves
    the process. A hand-made fake would only test what we think the SDK does; this tests what it does.
    Pass .client to jobpilot.llm.LLM. The SDK reply is `body` as JSON with `status`, or `error` raised by
    the transport (e.g. httpx2.ConnectError, httpx2.ReadTimeout). .requests holds the JSON bodies sent."""

    def __init__(self, body: object = None, status: int = 200, error: Exception | None = None,
                 request_id: str = "req_test_1"):
        import anthropic
        import httpx2
        self.requests: list[dict] = []

        def handler(request):
            self.requests.append(json.loads(request.content))
            if error is not None:
                raise error
            content = body if isinstance(body, bytes) else json.dumps(body).encode()
            return httpx2.Response(status, content=content, headers={"request-id": request_id,
                                                                     "content-type": "application/json"})
        self.client = anthropic.Anthropic(api_key="dummy-not-a-key", max_retries=0,
                                          http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def message(text: str | None, stop_reason: str = "end_turn", input_tokens: int = 1500,
            output_tokens: int = 300) -> dict:
    """A Messages API response body with one text block (none if text is None)."""
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [] if text is None else [{"type": "text", "text": text}],
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                      "cache_creation_input_tokens": None, "cache_read_input_tokens": None}}


def api_error(kind: str, message: str) -> dict:
    """An error response body, as the API sends with a 4xx/5xx status."""
    return {"type": "error", "error": {"type": kind, "message": message}}
