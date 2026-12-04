"""FW2's own confidence in the tool it calls (MODEL_TIERS S4b-2a).

The local loop streams. When the seat sends token logprobs (llama-server: ``logprobs: true``), the SSE
reassembler keeps them in the non-streamed shape (choices[0].logprobs.content), and
``tool_name_confidence`` reads the probability of the tool name the model called: the product of the
probabilities of the generated tokens that spell it (the bake-off's measure, eval/bakeoff/run_sel12.py).
No logprobs sent: nothing changes. Synthetic streams only.
"""
from __future__ import annotations

import json
import math

from agent_friday.services import model_router as mr


class _Resp:
    encoding = "utf-8"

    def __init__(self, chunks):
        self._lines = ["data: " + json.dumps(c) for c in chunks] + ["data: [DONE]"]

    def iter_lines(self, decode_unicode=True):
        return iter(self._lines)

    def close(self):
        pass


def _tok(token, p):
    return {"token": token, "logprob": math.log(p), "bytes": None, "top_logprobs": []}


def _tool_stream(probs=(0.99, 0.98, 0.5), with_logprobs=True):
    # llama-server spells the call in tokens while the delta carries the parsed tool_calls fragments.
    toks = [("{\"name\": \"", 1.0), ("send", probs[0]), ("_email", probs[1]), ("\", \"arguments\": {}}", probs[2])]
    chunks = []
    for i, (t, p) in enumerate(toks):
        ch = {"index": 0, "delta": {}}
        if i == 1:
            ch["delta"] = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "send_email", "arguments": ""}}]}
        if i == 3:
            ch["delta"] = {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}
        if with_logprobs:
            ch["logprobs"] = {"content": [_tok(t, p)]}
        chunks.append({"model": "fw2", "choices": [ch]})
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    return chunks


def test_the_reassembled_stream_keeps_the_token_logprobs_in_the_unstreamed_shape():
    out = mr._consume_sse_completion(_Resp(_tool_stream()))
    toks = out["choices"][0]["logprobs"]["content"]
    assert [t["token"] for t in toks][1:3] == ["send", "_email"]
    assert out["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "send_email"


def test_the_confidence_is_the_product_over_the_tokens_that_spell_the_name():
    out = mr._consume_sse_completion(_Resp(_tool_stream((0.99, 0.98, 0.5))))
    assert mr.tool_name_confidence(out) == round(0.99 * 0.98, 6)


def test_without_logprobs_nothing_changes_and_there_is_no_confidence():
    out = mr._consume_sse_completion(_Resp(_tool_stream(with_logprobs=False)))
    assert "logprobs" not in out["choices"][0]
    assert mr.tool_name_confidence(out) is None


def test_no_tool_call_is_no_confidence():
    chunks = [{"choices": [{"index": 0, "delta": {"content": "hi"}, "logprobs": {"content": [_tok("hi", 0.9)]}}]}]
    assert mr.tool_name_confidence(mr._consume_sse_completion(_Resp(chunks))) is None


def test_the_unstreamed_body_reads_the_same_way():
    body = {"choices": [{"message": {"tool_calls": [{"function": {"name": "open_app"}}]},
                         "logprobs": {"content": [_tok("open", 0.9), _tok("_app", 0.5)]}}]}
    assert mr.tool_name_confidence(body) == round(0.45, 6)


def test_a_cancelled_stream_has_no_confidence():
    out = {"choices": [{"message": {"content": ""}, "finish_reason": "cancelled",
                        "logprobs": {"content": [_tok("send", 0.99)]}}]}
    assert mr.tool_name_confidence(out) is None
