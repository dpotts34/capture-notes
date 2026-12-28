import json
import hashlib
import os
import threading
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from voice_note_intake.clients import ExternalClients
from voice_note_intake.config import Config
from voice_note_intake.note_action import InvalidNoteAction, parse_note_action

NONCE = "private-notification-nonce"


@pytest.fixture
def base_config(tmp_path: Path):
    return replace(Config.from_env(), state_dir=tmp_path)


@pytest.mark.asyncio
async def test_asr_sends_multipart_and_requires_text(base_config, tmp_path: Path):
    seen = {}

    async def handler(request):
        reader = await request.multipart()
        part = await reader.next()
        seen.update(
            name=part.name, filename=part.filename,
            content_type=part.headers["Content-Type"], body=await part.read(),
        )
        return web.json_response({"text": "hello world"})

    app = web.Application()
    app.router.add_post("/asr", handler)
    audio = tmp_path / "audio.bin"
    expected = b"sound"
    audio.write_bytes(expected)
    async with TestServer(app) as server:
        config = replace(base_config, asr_url=str(server.make_url("/asr")))
        async with ExternalClients(config) as clients:
            assert await clients.transcribe(
                audio, "audio/mp4", hashlib.sha256(expected).hexdigest(), len(expected)
            ) == "hello world"
    assert seen == {
        "name": "file", "filename": "audio.m4a", "content_type": "audio/mp4", "body": expected,
    }


@pytest.mark.asyncio
async def test_asr_rejects_symlink_without_uploading(base_config, tmp_path: Path):
    uploads = 0

    async def handler(_request):
        nonlocal uploads
        uploads += 1
        return web.json_response({"text": "followed"})

    app = web.Application()
    app.router.add_post("/asr", handler)
    target = tmp_path / "target.audio"
    target.write_bytes(b"attacker")
    audio = tmp_path / "archive.audio"
    audio.symlink_to(target)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, asr_url=str(server.make_url("/asr")))) as clients:
            with pytest.raises(OSError):
                await clients.transcribe(audio, "audio/wav", hashlib.sha256(b"attacker").hexdigest(), 8)
    assert uploads == 0


@pytest.mark.asyncio
async def test_asr_rejects_fifo_promptly(base_config, tmp_path: Path):
    fifo = tmp_path / "archive.audio"
    os.mkfifo(fifo)
    def write_fifo():
        fd = -1
        try:
            fd = os.open(fifo, os.O_WRONLY)
            os.write(fd, b"attacker")
        except BrokenPipeError:
            pass
        finally:
            if fd >= 0:
                os.close(fd)

    writer = threading.Thread(target=write_fifo, daemon=True)
    writer.start()
    async with ExternalClients(base_config) as clients:
        with pytest.raises(OSError):
            await clients.transcribe(fifo, "audio/wav", hashlib.sha256(b"attacker").hexdigest(), 8)
    writer.join(0.5)
    assert not writer.is_alive()


@pytest.mark.asyncio
async def test_asr_rejects_empty_text(base_config, tmp_path: Path):
    async def empty_asr(_request):
        return web.json_response({"text": "  "})

    app = web.Application()
    app.router.add_post("/asr", empty_asr)
    audio = tmp_path / "audio"
    audio.write_bytes(b"x")
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, asr_url=str(server.make_url("/asr")))) as clients:
            with pytest.raises(ValueError):
                await clients.transcribe(audio, "audio/wav", hashlib.sha256(b"x").hexdigest(), 1)


@pytest.mark.asyncio
async def test_llm_uses_simple_schema_and_repairs_once(base_config):
    requests = []

    async def handler(request):
        requests.append(await request.json())
        if "response_format" not in requests[-1]:
            content = "Cleaned transcript."
        elif len([item for item in requests if "response_format" in item]) == 1:
            content = '{"type":"task","content":"wrong"}'
        else:
            content = '{"title":"Meeting","body":"Notes","tags":["work"],"summary":"Summary"}'
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/llm", handler)
    async with TestServer(app) as server:
        config = replace(base_config, llm_url=str(server.make_url("/llm")))
        async with ExternalClients(config) as clients:
            action = await clients.format_note("raw transcript")
    assert action.title == "Meeting"
    assert len(requests) == 3
    assert "response_format" not in requests[0]
    assert requests[1]["response_format"]["type"] == "json_schema"
    assert "schema" in requests[1]["response_format"]
    assert "json_schema" not in requests[1]["response_format"]
    assert "repair" in requests[2]["messages"][-1]["content"].lower()


@pytest.mark.asyncio
async def test_format_note_cleans_then_formats_and_appends_cleaned_transcript(base_config):
    requests = []
    raw = "um send it thursday no wait friday period"
    cleaned = "Send it Friday."

    async def handler(request):
        payload = await request.json()
        requests.append(payload)
        content = cleaned if "response_format" not in payload else json.dumps({
            "title": "Reminder", "body": "Send the item.", "tags": ["reminder"], "summary": "Send it."
        })
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/llm", handler)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, llm_url=str(server.make_url("/llm")))) as clients:
            action = await clients.format_note(raw)

    assert len(requests) == 2
    assert "cleanup engine" in requests[0]["messages"][0]["content"]
    assert requests[0]["messages"][1]["content"] == f"<transcript>\n{raw}\n</transcript>"
    assert requests[1]["messages"][1]["content"] == f"Format this cleaned transcript:\n<transcript>\n{cleaned}\n</transcript>"
    assert action.body == f"Send the item.\n\n# Transcript\n\n{cleaned}"


@pytest.mark.asyncio
@pytest.mark.parametrize("content,finish_reason", [("", "stop"), (" \n", "stop"), ("cleaned", "length")])
async def test_format_note_rejects_empty_or_truncated_cleanup_before_formatting(base_config, content, finish_reason):
    calls = []

    async def handler(request):
        calls.append(await request.json())
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})

    app = web.Application()
    app.router.add_post("/llm", handler)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, llm_url=str(server.make_url("/llm")))) as clients:
            with pytest.raises(InvalidNoteAction):
                await clients.format_note("raw dictated words")

    assert calls
    assert all("response_format" not in payload for payload in calls)


@pytest.mark.asyncio
async def test_llm_falls_back_when_primary_fails(base_config):
    requests = []

    async def primary(_request):
        return web.Response(status=503)

    async def fallback(request):
        requests.append(await request.json())
        if "response_format" not in requests[-1]:
            content = "Cleaned transcript."
        else:
            content = '{"title":"Fallback","body":"Notes","tags":["voice"],"summary":"Summary"}'
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/primary", primary)
    app.router.add_post("/fallback", fallback)
    async with TestServer(app) as server:
        config = replace(
            base_config,
            llm_url=str(server.make_url("/primary")),
            llm_fallback_url=str(server.make_url("/fallback")),
            llm_fallback_model="qwen-9b",
        )
        async with ExternalClients(config) as clients:
            action = await clients.format_note("raw transcript")
    assert action.title == "Fallback"
    assert [request["model"] for request in requests] == ["qwen-9b", "qwen-9b"]
    assert requests[0]["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_hosted_backup_gets_its_own_key_and_a_standard_request(base_config):
    seen = []

    async def handler(request):
        body = await request.json()
        seen.append((request.path, request.headers.get("Authorization"), body))
        if request.path == "/local":
            return web.Response(status=503)
        content = (
            '{"title":"T","body":"B","tags":["x"],"summary":"S"}'
            if "response_format" in body
            else "Cleaned."
        )
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/local", handler)
    app.router.add_post("/hosted", handler)
    async with TestServer(app) as server:
        config = replace(
            base_config,
            llm_url=str(server.make_url("/local")),
            llm_api_key="main-key",
            llm_fallback_url=str(server.make_url("/hosted")),
            llm_fallback_model="hosted-model",
            llm_fallback_api_key="backup-key",
            llm_fallback_request_format="openai",
        )
        async with ExternalClients(config) as clients:
            for form in ("voice", "typed"):
                assert (await clients.format_note("raw", form=form)).title == "T"
            assert (await clients.format_forwarded("why", "text", [])).title == "T"
    assert {(path, key) for path, key, _ in seen} == {
        ("/local", "Bearer main-key"),
        ("/hosted", "Bearer backup-key"),
    }
    hosted = [body for path, _, body in seen if path == "/hosted"]
    assert all(set(body) <= {"model", "messages", "response_format"} for body in hosted)
    schema = next(body for body in hosted if "response_format" in body)["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert set(schema["schema"]["required"]) == {"title", "body", "tags", "summary"}


@pytest.mark.asyncio
@pytest.mark.parametrize("hosted", [True, False])
async def test_transcription_sends_key_and_model_only_when_set(base_config, tmp_path, hosted):
    seen = {}

    async def handler(request):
        seen["key"] = request.headers.get("Authorization")
        seen["fields"] = set(form := await request.post())
        seen["model"] = form.get("model")
        seen["name"] = form["file"].filename
        return web.json_response({"text": "hello"})

    audio = tmp_path / "note.audio"
    audio.write_bytes(b"RIFF")
    app = web.Application()
    app.router.add_post("/asr", handler)
    async with TestServer(app) as server:
        config = replace(base_config, asr_url=str(server.make_url("/asr")))
        if hosted:
            config = replace(config, asr_api_key="speech-key", asr_model="speech-model")
        async with ExternalClients(config) as clients:
            await clients.transcribe(audio, "audio/mp4; codecs=mp4a.40.2", hashlib.sha256(b"RIFF").hexdigest(), 4)
    assert seen == (
        {"key": "Bearer speech-key", "fields": {"file", "model"}, "model": "speech-model", "name": "note.m4a"}
        if hosted
        else {"key": None, "fields": {"file"}, "model": None, "name": "note.m4a"}
    )


def test_note_action_is_strict_and_bounded():
    valid = '{"title":"T","body":"B","tags":["x"],"summary":"S"}'
    assert parse_note_action(valid).tags == ("x",)
    with pytest.raises(InvalidNoteAction):
        parse_note_action('{"title":"T","body":"B","tags":[],"summary":"S","path":"../../x"}')
    with pytest.raises(InvalidNoteAction):
        parse_note_action(json.dumps({"title": "x" * 201, "body": "B", "tags": [], "summary": "S"}))


@pytest.mark.parametrize(
    "content",
    [
        '{"title":"first","title":"last","body":"B","tags":[],"summary":"S"}',
        '{"title":"T","body":"B","tags":[{"tag":"first","tag":"last"}],"summary":"S"}',
    ],
)
def test_note_action_rejects_duplicate_members_at_every_depth(content):
    with pytest.raises(InvalidNoteAction, match="duplicate"):
        parse_note_action(content)


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"title":"T","body":"B","tags":[],"summary":"S"}\n```',
        'prefix {"title":"T","body":"B","tags":[],"summary":"S"}',
        '{"title":"T","body":"B","tags":[],"summary":"S"} suffix',
        '{"title":"T","body":"B","tags":[],"summary":"S"} {}',
    ],
)
def test_note_action_rejects_any_non_object_wrapping(content):
    with pytest.raises(InvalidNoteAction):
        parse_note_action(content)


@pytest.mark.asyncio
async def test_llm_fails_closed_after_one_repair(base_config):
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        content = "Cleaned transcript." if calls == 1 else "{}"
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/llm", handler)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, llm_url=str(server.make_url("/llm")))) as clients:
            with pytest.raises(InvalidNoteAction):
                await clients.format_note("transcript")
    assert calls == 3


@pytest.mark.asyncio
async def test_ntfy_payload_has_identifiers_but_no_content(base_config):
    seen = {}

    async def handler(request):
        seen["message"] = await request.text()
        seen["headers"] = dict(request.headers)
        return web.json_response({"id": "ntfy-event-123"})

    app = web.Application()
    app.router.add_post("/topic", handler)
    request_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            event_id = await clients.notify(
                "completed", "Voice Inbox/2026-01-01-note.md", request_id, thread_id,
                NONCE, "Safe concise summary"
            )
    encoded = json.dumps(seen)
    assert event_id == "ntfy-event-123"
    assert request_id in seen["message"] and thread_id in seen["message"]
    assert "Voice Inbox/2026-01-01-note.md" in seen["message"]
    assert "Safe concise summary" in seen["message"]
    assert NONCE not in encoded
    assert seen["headers"]["Title"] == "Voice note completed"
    assert seen["headers"]["Tags"] and seen["headers"]["Priority"] == "default"
    assert not seen["message"].lstrip().startswith("{")
    assert "transcript" not in encoded and "audio" not in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "not json", "{}", '{"id":"  "}'])
async def test_ntfy_rejects_success_without_valid_event_id(base_config, body):
    async def handler(_request):
        return web.Response(text=body)

    app = web.Application()
    app.router.add_post("/topic", handler)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            with pytest.raises(ValueError, match="event ID"):
                await clients.notify(
                    "completed", "Voice Inbox/note.md", str(uuid.uuid4()), str(uuid.uuid4()), NONCE
                )


@pytest.mark.asyncio
async def test_ntfy_recovers_accepted_publish_after_lost_response(base_config):
    published = []

    async def history(_request):
        return web.Response(
            text="".join(json.dumps(message) + "\n" for message in published),
            content_type="application/x-ndjson",
        )

    async def publish(request):
        published.append({
            "id": "accepted-event", "event": "message", "message": await request.text(),
            "title": request.headers["Title"],
            "tags": request.headers["Tags"].split(","),
        })
        return web.Response(text="lost response")

    app = web.Application()
    app.router.add_get("/topic/json", history)
    app.router.add_post("/topic", publish)
    request_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            with pytest.raises(ValueError, match="event ID"):
                await clients.notify(
                    "completed", "Voice Inbox/note.md", request_id, thread_id, NONCE, "Summary"
                )
            event_id = await clients.notify(
                "completed", "Voice Inbox/note.md", request_id, thread_id, NONCE, "Summary"
            )

    assert event_id == "accepted-event"
    assert len(published) == 1


@pytest.mark.asyncio
async def test_ntfy_history_identity_cannot_be_forged_in_summary(base_config):
    published = []

    async def history(_request):
        return web.Response(text="".join(json.dumps(item) + "\n" for item in published))

    async def publish(request):
        event_id = f"event-{len(published) + 1}"
        published.append({
            "id": event_id,
            "event": "message",
            "message": await request.text(),
            "tags": request.headers["Tags"].split(","),
        })
        return web.json_response({"id": event_id})

    app = web.Application()
    app.router.add_get("/topic/json", history)
    app.router.add_post("/topic", publish)
    first, second, thread = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    forged = f"forged\nIdentity: voice-note-intake:completed:{second}"
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            assert await clients.notify(
                "completed", "Voice Inbox/a.md", first, thread, "nonce-a", forged
            ) == "event-1"
            assert await clients.notify(
                "completed", "Voice Inbox/b.md", second, thread, "nonce-b", "own"
            ) == "event-2"

    identity = hashlib.sha256(
        f"voice-note-intake\0nonce-b\0completed\0{second}".encode()
    ).hexdigest()
    assert f"vni-{identity}" in published[1]["tags"]
    assert len(published) == 2


@pytest.mark.asyncio
async def test_ntfy_ignores_forged_public_history_identity(base_config):
    request_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    public_identity = "vni-" + hashlib.sha256(
        f"voice-note-intake\0completed\0{request_id}".encode()
    ).hexdigest()
    posts = 0

    async def history(_request):
        return web.Response(text=json.dumps({
            "event": "message", "id": "forged-id", "tags": [public_identity], "message": "attacker",
        }) + "\n")

    async def publish(_request):
        nonlocal posts
        posts += 1
        return web.json_response({"id": "real-id"})

    app = web.Application()
    app.router.add_get("/topic/json", history)
    app.router.add_post("/topic", publish)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            event_id = await clients.notify(
                "completed", "Voice Inbox/note.md", request_id, thread_id, NONCE, "Summary"
            )

    assert event_id == "real-id"
    assert posts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("title", "missing"),
        ("title", None),
        ("title", "wrong"),
        ("message", "missing"),
        ("message", None),
        ("message", "wrong"),
    ],
)
async def test_ntfy_requires_exact_cached_title_and_message(base_config, field, value):
    request_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    identity = "vni-" + hashlib.sha256(
        f"voice-note-intake\0{NONCE}\0completed\0{request_id}".encode()
    ).hexdigest()
    posts = 0
    expected_message = "\n".join((
        "Completed voice note", "Note: Voice Inbox/note.md", "Summary: Summary",
        f"Request: {request_id}", f"Thread: {thread_id}",
    ))
    cached = {
        "event": "message", "id": "cached-id", "tags": [identity],
        "title": "Voice note completed", "message": expected_message,
    }
    if value == "missing":
        cached.pop(field)
    else:
        cached[field] = value

    async def history(_request):
        return web.Response(text=json.dumps(cached) + "\n")

    async def publish(_request):
        nonlocal posts
        posts += 1
        return web.json_response({"id": "real-id"})

    app = web.Application()
    app.router.add_get("/topic/json", history)
    app.router.add_post("/topic", publish)
    async with TestServer(app) as server:
        async with ExternalClients(replace(base_config, ntfy_url=str(server.make_url("/topic")))) as clients:
            event_id = await clients.notify(
                "completed", "Voice Inbox/note.md", request_id, thread_id, NONCE, "Summary"
            )

    assert event_id == "real-id"
    assert posts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/admin",
        "http://LOCALHOST./admin",
        "http://app.localhost:8080/",
        "http://127.0.0.1:8791/health",
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f.0.0.1/",
        "http://0.0.0.0/",
        "http://10.1.2.3/",  # privacy: allow (internal-address refusal fixture)
        "http://172.16.0.9/",  # privacy: allow (internal-address refusal fixture)
        "http://192.168.1.10/",  # privacy: allow (internal-address refusal fixture)
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::]/",
        "http://[fd00::1]/",
        "http://[fe80::1%25eth0]/",
        "http://[::ffff:127.0.0.1]/",
        "http://user@127.0.0.1/",
    ],
)
async def test_fetch_page_refuses_internal_hosts_without_calling_service(
    base_config, url: str
):
    calls = []

    async def scrape(request):
        calls.append(await request.json())
        return web.json_response({"data": {"markdown": "secret"}})

    app = web.Application()
    app.router.add_post("/v2/scrape", scrape)
    async with TestServer(app) as server:
        config = replace(base_config, page_fetch_url=str(server.make_url("")))
        async with ExternalClients(config) as clients:
            with pytest.raises(ValueError, match="page fetch refused"):
                await clients.fetch_page(url)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/page",
        "http://93.184.216.34/",
        "https://[2606:4700:4700::1111]/x",
        "https://localhost.example.invalid/",
    ],
)
async def test_fetch_page_forwards_public_hosts(base_config, url: str):
    calls = []

    async def scrape(request):
        calls.append((await request.json())["url"])
        return web.json_response({"data": {"markdown": "# Page"}})

    app = web.Application()
    app.router.add_post("/v2/scrape", scrape)
    async with TestServer(app) as server:
        config = replace(base_config, page_fetch_url=str(server.make_url("")))
        async with ExternalClients(config) as clients:
            assert await clients.fetch_page(url) == ("# Page", url)
    assert calls == [url]


@pytest.mark.asyncio
async def test_forwarded_source_link_escapes_title_and_url(base_config, monkeypatch):
    async with ExternalClients(base_config) as clients:

        async def completion(target, messages, *, schema):
            return '{"title":"T","body":"B","tags":[],"summary":"S"}'

        monkeypatch.setattr(clients, "_completion", completion)
        action = await clients.format_forwarded(
            None,
            "page text",
            [],
            source_url="https://example.invalid/a_(b)",
            source_title="Tips [and] tricks",
        )
    assert "[Tips [and\\] tricks](https://example.invalid/a_(b%29)" in action.body


@pytest.mark.asyncio
async def test_voice_cleanup_and_formatting_share_one_cleanup_pass(base_config):
    contents = []

    async def llm(request):
        payload = await request.json()
        contents.append(payload["messages"][-1]["content"])
        if "response_format" in payload:
            body = '{"title":"T","body":"B","tags":[],"summary":"S"}'
        else:
            body = "Cleaned transcript."
        return web.json_response({"choices": [{"message": {"content": body}}]})

    app = web.Application()
    app.router.add_post("/llm", llm)
    async with TestServer(app) as server:
        config = replace(base_config, llm_url=str(server.make_url("/llm")))
        async with ExternalClients(config) as clients:
            action = await clients.format_note("um raw transcript")
    assert len(contents) == 2
    assert "um raw transcript" in contents[0]
    assert "Cleaned transcript." in contents[1]
    assert action.body.endswith("# Transcript\n\nCleaned transcript.")


@pytest.mark.asyncio
async def test_cleanup_knows_the_terms_in_the_owners_list(base_config, tmp_path):
    prompts = []

    async def handler(request):
        body = await request.json()
        prompts.append(body["messages"][0]["content"])
        content = (
            '{"title":"T","body":"B","tags":["x"],"summary":"S"}'
            if "response_format" in body
            else "Cleaned."
        )
        return web.json_response({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_post("/llm", handler)
    terms = tmp_path / "terms.md"
    terms.write_text("# Names\n\nOne per line.\n\n- Example 4 E4B\n- Widget {v2}\n-\n", encoding="utf-8")
    async with TestServer(app) as server:
        config = replace(base_config, llm_url=str(server.make_url("/llm")), terms_file=terms)
        async with ExternalClients(config) as clients:
            action = await clients.format_note("raw")
            assert action.transcript == "Cleaned."
            assert "<terms>\nExample 4 E4B\nWidget {v2}\n</terms>" in prompts[0]
            assert "One per line." not in prompts[0]
            # A list that cannot be read never costs a capture.
            terms.unlink()
            assert await clients.clean_transcript("raw") == "Cleaned."
            assert "<terms>" not in prompts[-1]
