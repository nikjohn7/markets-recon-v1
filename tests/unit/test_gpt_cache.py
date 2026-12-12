"""Optimized GPT requests through the CLI and API transports, with fake replies."""

import base64
from dataclasses import replace
from hashlib import sha256

from marketsrecon.api_transport import OPENAI_API_URL, OpenAICompatibleTransport
from marketsrecon.cli_transport import CODEX_PDF_REFERENCE, TransportRequest, page_image_notice
from marketsrecon.recording import VisualPdfRequest
from tests.unit.test_cli_transport import CODEX_ARGV, CODEX_MODEL, _transport, codex_success
from tests.unit.test_model_access import GATEWAY, FakeOpenAI, gpt_completion
from tests.unit.test_page_render import MIXED, synthetic_pdf


REUSABLE = "Apply the same review rules to each source.\n\n"


def _request(dynamic, *, reusable=REUSABLE, pdf=None, pages=()):
    return TransportRequest(
        engine="codex", model=CODEX_MODEL, effort="high", command=("codex",),
        prompt=reusable + dynamic, stage="visual_verifier", reusable=reusable,
        visual_pdf=VisualPdfRequest(pdf, pages, True) if pdf else None,
        input_file_hashes={str(pdf.resolve()): sha256(pdf.read_bytes()).hexdigest()} if pdf else {},
    )


def test_optimized_codex_keeps_ephemeral_cli_and_maps_pages_after_the_prefix(tmp_path):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    home = tmp_path / "home"
    home.mkdir()
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)])

    for index, (requested, attached) in enumerate((((3, 1, 3), (1, 3)), ((2,), (2,)))):
        request = _request(f"Read {pdf} for question {index}.", pdf=pdf, pages=requested)
        result = transport.run_request(request)
        expected_prompt = REUSABLE + page_image_notice(attached) + f"Read {CODEX_PDF_REFERENCE} for question {index}."
        assert result.error is None
        assert launcher.stdin(index) == expected_prompt
        assert result.transport["provider_prompt_sha256"] == sha256(expected_prompt.encode()).hexdigest()
        assert result.transport["attached_pages"] == list(attached)
        names = [f"physical-page-{page:04}.png" for page in attached]
        image_args = [arg for name in names for arg in ("--image", name)]
        assert launcher.launches[index]["argv"] == [*CODEX_ARGV, *image_args, "--", "-"]
        assert launcher.launches[index]["cwd_files"] == names

    first, second = (launch["cwd"] for launch in launcher.launches)
    assert first != second
    assert not first.exists() and not second.exists()


def test_optimized_gpt_api_gates_cache_controls_and_preserves_page_attachments(tmp_path):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    request = _request(f"Read {pdf}.", pdf=pdf, pages=(3, 1, 3))
    client = FakeOpenAI([gpt_completion(CODEX_MODEL)])
    first_party = OpenAICompatibleTransport(base_url=OPENAI_API_URL + "/", client=client, scratch_root=tmp_path)
    result = first_party.run_request(request)
    assert result.error is None
    assert result.output.usage["cached_input_tokens"] == 40
    [params] = client.requests
    assert set(params) == {"model", "messages", "reasoning_effort", "prompt_cache_options"}
    assert params["model"] == CODEX_MODEL
    assert params["prompt_cache_options"] == {"mode": "explicit"}
    assert result.transport["request_settings"]["prompt_cache_options"] == params["prompt_cache_options"]
    [message] = params["messages"]
    assert message["role"] == "user"
    reusable, dynamic, *images = message["content"]
    assert reusable == {"type": "text", "text": REUSABLE, "prompt_cache_breakpoint": {"mode": "explicit"}}
    assert dynamic == {"type": "text", "text": page_image_notice((1, 3)) + f"Read {CODEX_PDF_REFERENCE}."}
    assert result.transport["attached_pages"] == [1, 3]
    assert [image["page"] for image in result.transport["images"]] == [1, 3]
    assert len(images) == 2
    for image, recorded in zip(images, result.transport["images"], strict=True):
        assert set(image) == {"type", "image_url"} and image["type"] == "image_url"
        url = image["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        assert sha256(base64.b64decode(url.split(",", 1)[1])).hexdigest() == recorded["sha256"]

    gateway_client = FakeOpenAI([gpt_completion(CODEX_MODEL)])
    gateway = OpenAICompatibleTransport(base_url=GATEWAY, client=gateway_client, scratch_root=tmp_path)
    assert gateway.run_request(request).error is None
    [gateway_params] = gateway_client.requests
    assert gateway_params == {
        "model": CODEX_MODEL, "reasoning_effort": "high",
        "messages": [{"role": "user", "content": [{"type": "text", "text": REUSABLE + dynamic["text"]}, *images]}],
    }

    unknown_model = "gpt-6.2-sol-custom"
    fallback_client = FakeOpenAI([gpt_completion(unknown_model), gpt_completion(CODEX_MODEL)])
    fallback = OpenAICompatibleTransport(client=fallback_client, model_ids={request.stage: unknown_model})
    text_only = _request("Summarize the example.")
    assert fallback.run_request(text_only).error is None
    baseline = OpenAICompatibleTransport(client=fallback_client)
    assert baseline.run_request(replace(text_only, reusable="")).error is None
    for outbound, model in zip(fallback_client.requests, (unknown_model, CODEX_MODEL), strict=True):
        assert outbound == {"model": model, "messages": [{"role": "user", "content": text_only.prompt}],
                            "reasoning_effort": "high"}

    older_client = FakeOpenAI([gpt_completion("gpt-5.5")] * 3)
    older = OpenAICompatibleTransport(client=older_client, model_ids={request.stage: "gpt-5.5"})
    for older_request in (text_only, _request("Summarize another example."),
                          _request("Summarize another example.", reusable="Use a different rule.\n\n")):
        result = older.run_request(older_request)
        assert result.error is None
        key = sha256(older_request.reusable.encode()).hexdigest()
        assert result.transport["request_settings"]["prompt_cache_key"] == key
        assert older_client.requests[-1] == {
            "model": "gpt-5.5", "messages": [{"role": "user", "content": older_request.prompt}],
            "reasoning_effort": "high", "prompt_cache_key": key,
        }
