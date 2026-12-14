"""``moka serve`` (plans/serve.md): one conversation driven by JSON-RPC lines;
asks wait for the driver, a turn can be stopped or steered, the conversation
is saved after every turn."""

import asyncio
import json

from moka_code import headless
from moka_code.harness import events
from moka_code.harness.endpoint import Chunk, ToolCallPiece
from moka_code.harness.harness import build_harness
from moka_code.harness.providers import LlamaCpp
from moka_code.harness.roles import Role

from conftest import wait_until


def _calls(*calls):
    return Chunk(tool_calls=[ToolCallPiece(index=i, id=call_id, name=name, arguments=json.dumps(args))
                             for i, (call_id, name, args) in enumerate(calls)])


def _conversation(tmp_path, tools, replies, save=None):
    """A conversation whose model answers ``replies[n]`` to its n-th request
    (a list of chunks; a number in it waits that many seconds)."""
    harness = build_harness(str(tmp_path), None, None, role=Role(name="t", tools=tools),
                            endpoint=LlamaCpp(name="t", model="m"))
    requests = []

    async def completion(messages, tools=None):
        requests.append(messages)
        reply = replies[min(len(requests), len(replies)) - 1]
        for item in reply if isinstance(reply, list) else [reply]:
            if isinstance(item, (int, float)):
                await asyncio.sleep(item)
            else:
                yield item

    harness.endpoint.stream = completion
    ready = events.Ready(protocol=1, moka="test", server="t", model="m", effort=None,
                         role="t", sandbox=None, tools=sorted(harness.tools_map),
                         history=list(harness.history))
    return headless.Conversation(harness, ready, save, None), requests


class Client:
    """Drives ``headless.serve`` as the daemon would, over in-memory lines."""

    def __init__(self, conversation):
        self.reader = asyncio.StreamReader()
        self.out = []
        self.task = asyncio.ensure_future(
            headless.serve(conversation, self.reader, self.out.append))

    def send(self, request_id, method, **params):
        self.raw(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                             "params": params}))

    def raw(self, line):
        self.reader.feed_data((line + "\n").encode())

    def events(self, kind=None):
        return [m["params"] for m in self.out if m.get("method") == "event"
                and (kind is None or m["params"]["type"] == kind)]

    def response(self, request_id):
        return next((m for m in self.out if "method" not in m and m.get("id") == request_id), None)

    async def reply(self, request_id):
        await wait_until(lambda: self.response(request_id) is not None)
        return self.response(request_id)

    async def turns(self, count):
        await wait_until(lambda: len(self.events("TurnEnded")) >= count)
        return [e["outcome"] for e in self.events("TurnEnded")]

    async def close(self):
        self.reader.feed_eof()
        return await self.task


def test_ready_first_then_a_turn_per_prompt_saved_after_each(tmp_path):
    save = tmp_path / "run.json"
    conversation, _ = _conversation(tmp_path, {}, [Chunk(text="hi"), Chunk(text="again")],
                                    save=str(save))

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="hello")
        assert (await client.reply(1))["result"] == {"steered": False}
        assert await client.turns(1) == ["done"]
        assert json.loads(save.read_text())["history"][-1]["content"] == "hi"
        client.send(2, "prompt", text="more")
        assert await client.turns(2) == ["done", "done"]
        assert await client.close() == 0
        return client

    client = asyncio.run(scenario())
    first = client.out[0]
    assert first["method"] == "event" and first["params"]["type"] == "Ready"
    assert [e["text"] for e in client.events("Token")] == ["hi", "again"]
    assert json.loads(save.read_text())["history"][-1]["content"] == "again"


def test_a_tool_set_to_ask_waits_for_approve(tmp_path):
    conversation, _ = _conversation(tmp_path, {"bash": "ask"}, [
        _calls(("c1", "bash", {"command": "touch made"})), Chunk(text="done")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("PermissionRequest"))
        await asyncio.sleep(0.05)
        assert not (tmp_path / "made").exists()             # it waits
        client.send(2, "approve", id="nope")
        assert (await client.reply(2))["error"]["code"] == 1
        client.send(3, "approve", id="c1")
        assert (await client.reply(3))["result"] == {}
        assert await client.turns(1) == ["done"]
        await client.close()

    asyncio.run(scenario())
    assert (tmp_path / "made").exists()


def test_deny_gives_the_reason_to_the_model(tmp_path):
    conversation, _ = _conversation(tmp_path, {"bash": "ask"}, [
        _calls(("c1", "bash", {"command": "touch made"})), Chunk(text="ok")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("PermissionRequest"))
        client.send(2, "deny", id="c1", reason="use the test runner")
        await client.turns(1)
        await client.close()

    asyncio.run(scenario())
    assert not (tmp_path / "made").exists()
    [tool] = [m for m in conversation.harness.history if m.get("role") == "tool"]
    assert "use the test runner" in tool["content"]


def test_the_ask_tool_waits_for_answer(tmp_path):
    conversation, requests = _conversation(tmp_path, {"ask": "yes"}, [
        _calls(("q1", "ask", {"question": "Which?", "options": ["a", "b"]})), Chunk(text="ok")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("Questions"))
        [question] = client.events("Questions")[0]["items"]
        client.send(2, "answer", answers={question["id"]: {"choices": ["b"]}})
        assert (await client.reply(2))["result"] == {}
        await client.turns(1)
        client.send(3, "answer", answers=None)
        assert (await client.reply(3))["error"]["code"] == 1  # nothing waits now
        await client.close()

    asyncio.run(scenario())
    [tool] = [m for m in conversation.harness.history if m.get("role") == "tool"]
    assert "b" in tool["content"]


def test_stop_ends_the_turn_and_the_process_carries_on(tmp_path):
    conversation, _ = _conversation(tmp_path, {"bash": "yes"}, [
        _calls(("c1", "bash", {"command": "sleep 30"})), Chunk(text="next")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("ToolStarted"))
        client.send(2, "stop")
        assert (await client.reply(2))["result"] == {"stopped": True}
        assert await client.turns(1) == ["stopped"]
        client.send(3, "prompt", text="again")
        assert await client.turns(2) == ["stopped", "done"]
        await client.close()

    asyncio.run(scenario())
    [tool] = [m for m in conversation.harness.history if m.get("role") == "tool"]
    assert "CANCELLED" in tool["content"]


def test_a_prompt_during_a_turn_steers_or_becomes_the_next_turn(tmp_path):
    conversation, requests = _conversation(tmp_path, {"bash": "yes"}, [
        [_calls(("c1", "bash", {"command": "sleep 0.3"}))],
        Chunk(text="took the steer"),
        [0.3, Chunk(text="answered")],
        Chunk(text="the leftover"),
    ])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("ToolStarted"))
        client.send(2, "prompt", text="also this")          # joins after the tool
        assert (await client.reply(2))["result"] == {"steered": True}
        assert await client.turns(1) == ["done"]
        assert client.events("Steered")[0]["key"] == 2
        client.send(3, "prompt", text="second")
        await wait_until(lambda: len(requests) == 3)
        client.send(4, "prompt", text="late")               # the turn ends first
        assert await client.turns(3) == ["done", "done", "done"]
        await client.close()

    asyncio.run(scenario())
    users = [m["content"] for m in conversation.harness.history if m.get("role") == "user"]
    assert users == ["go", "also this", "second", "late"]


def test_a_background_command_ending_while_idle_starts_a_turn(tmp_path):
    conversation, _ = _conversation(tmp_path, {"bash": "yes"}, [
        _calls(("c1", "bash", {"command": "sleep 0.2; echo built", "background": True})),
        Chunk(text="started"),
        Chunk(text="built it"),
    ])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        assert await client.turns(2) == ["done", "done"]   # the second one on its own
        assert client.events("BackgroundDone")
        # Told as it went: its output with its call's id, then its end.
        assert any(e["id"] == "c1" and "built" in e["data"] for e in client.events("ToolOutput"))
        [ended] = client.events("BackgroundEnded")
        assert (ended["id"], ended["job"], ended["outcome"], ended["code"]) == ("c1", "bg1", "done", 0)
        await client.close()

    asyncio.run(scenario())


def test_eof_during_a_turn_stops_it_and_ends_with_0(tmp_path):
    conversation, _ = _conversation(tmp_path, {"bash": "yes"}, [
        _calls(("c1", "bash", {"command": "sleep 30"}))])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("ToolStarted"))
        assert await client.close() == 0
        return client

    client = asyncio.run(scenario())
    assert [e["outcome"] for e in client.events("TurnEnded")] == ["stopped"]


def test_rewind_cuts_from_a_message_and_saves(tmp_path):
    """Editing a sent message: the history from it on goes (saved at once);
    the edited text is then sent as any prompt."""
    save = tmp_path / "run.json"
    conversation, requests = _conversation(tmp_path, {}, [Chunk(text="one"), Chunk(text="two"),
                                                          Chunk(text="edited")], save=str(save))

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="first")
        await client.turns(1)
        client.send(2, "prompt", text="second")
        await client.turns(2)
        second = [e for e in conversation.harness.history if e.get("content") == "second"][0]
        client.send(3, "rewind", id=second["id"])
        assert (await client.reply(3))["result"] == {}
        saved = [e.get("content") for e in json.loads(save.read_text())["history"]]
        assert "second" not in saved and saved[-1] == "one"
        client.send(4, "rewind", id="nope")
        assert (await client.reply(4))["error"]["code"] == 1
        client.send(5, "prompt", text="second, edited")
        await client.turns(3)
        await client.close()

    asyncio.run(scenario())
    contents = [e.get("content") for e in conversation.harness.history]
    assert contents[-2:] == ["second, edited", "edited"] and "second" not in contents
    assert [m["content"] for m in requests[-1] if m["role"] == "user"][-1] == "second, edited"


def test_rewind_to_a_call_then_resume_asks_again(tmp_path):
    """Redoing a form: the ask's answer and what followed go; ``resume``
    runs the ask again, and the new answer carries the turn on."""
    conversation, _ = _conversation(tmp_path, {"ask": "yes"}, [
        _calls(("q1", "ask", {"question": "Which?", "options": ["a", "b"]})),
        Chunk(text="took it"), Chunk(text="took it again")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="go")
        await wait_until(lambda: client.events("Questions"))
        [question] = client.events("Questions")[0]["items"]
        client.send(2, "answer", answers={question["id"]: {"choices": ["a"]}})
        await client.turns(1)
        client.send(3, "resume")
        await client.turns(2)                       # nothing pending: an empty turn
        client.send(4, "rewind", call="q1")
        assert (await client.reply(4))["result"] == {}
        assert not [e for e in conversation.harness.history if e.get("role") == "tool"]
        client.send(5, "resume")
        assert (await client.reply(5))["result"] == {}
        await wait_until(lambda: len(client.events("Questions")) == 2)
        client.send(6, "rewind", call="q1")
        assert (await client.reply(6))["error"]["code"] == 1   # a turn runs
        [question] = client.events("Questions")[1]["items"]
        client.send(7, "answer", answers={question["id"]: {"choices": ["b"]}})
        await client.turns(3)
        await client.close()

    asyncio.run(scenario())
    [tool] = [m for m in conversation.harness.history if m.get("role") == "tool"]
    assert "b" in tool["content"] and conversation.harness.history[-1]["content"] == "took it again"


def test_a_prompt_attaches_images_by_their_markers(tmp_path, monkeypatch):
    """Images come as base64 with their marker number, stored as a paste is;
    those whose ``[image #n]`` is in the text go with the message."""
    import base64
    import struct
    import zlib

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    def png(width, height):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        pixels = zlib.compress(b"".join(b"\0" + b"\0\0\0" * width for _ in range(height)))
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")

    conversation, requests = _conversation(tmp_path, {}, [Chunk(text="I see it")])
    one, two = (base64.b64encode(png(w, 2)).decode() for w in (3, 5))

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="x", images=[{"n": 1, "data": "%%%"}])
        assert (await client.reply(1))["error"]["code"] == -32602
        client.send(2, "prompt", text="x", images=[{"n": 1, "data": base64.b64encode(b"text").decode()}])
        assert "not a PNG" in (await client.reply(2))["error"]["message"]
        client.send(3, "prompt", text="look [image #2]",
                    images=[{"n": 1, "data": one}, {"n": 2, "data": two, "name": "shot.png"}])
        assert (await client.reply(3))["result"] == {"steered": False}
        await client.turns(1)
        await client.close()

    asyncio.run(scenario())
    [user] = [e for e in conversation.harness.history if e.get("role") == "user"]
    assert [(i["n"], i["name"], i["width"]) for i in user["images"]] == [(2, "shot.png", 5)]
    sent = requests[-1][-1]["content"]
    assert sent[0] == {"type": "text", "text": "look [image #2]"}
    assert sent[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_an_image_a_call_reads_comes_with_its_result(tmp_path, monkeypatch):
    """A ``read`` of an image file: its result event carries the image, with
    its bytes (the driver may be elsewhere)."""
    import base64

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    gif = b"GIF89a\x02\x00\x03\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff,\x00\x00\x00\x00\x02\x00\x03\x00\x00\x02\x02D\x01\x00;"
    (tmp_path / "dot.gif").write_bytes(gif)
    conversation, _ = _conversation(tmp_path, {"read": "yes"}, [
        [_calls(("r1", "read", {"path": "dot.gif"}))], [Chunk(text="A dot.")]])

    async def scenario():
        client = Client(conversation)
        client.send(1, "prompt", text="look")
        await client.turns(1)
        [result] = [e for e in client.events("ToolResult")]
        await client.close()
        return result

    result = asyncio.run(scenario())
    assert result["outcome"] == "completed"
    assert (result["image"]["name"], result["image"]["width"], result["image"]["height"]) == ("dot.gif", 2, 3)
    assert base64.b64decode(result["image"]["data"]) == gif


def test_compact_runs_as_a_turn_and_saves(tmp_path):
    """``/compact`` from the driver: between turns only, its events then
    ``TurnEnded``, saved after it; nothing to compact is a notice."""
    save = tmp_path / "run.json"
    conversation, requests = _conversation(tmp_path, {}, [
        Chunk(text="one"), [Chunk(text="two"), 30], Chunk(text="the summary")], save=str(save))

    async def scenario():
        client = Client(conversation)
        client.send(1, "compact")
        assert (await client.reply(1))["result"] == {}
        assert await client.turns(1) == ["done"]
        assert client.events("Notice")[-1]["message"] == "No messages to compact."
        client.send(2, "prompt", text="first")
        await client.turns(2)
        client.send(3, "prompt", text="second")
        await wait_until(lambda: client.events("Token")[-1]["text"] == "two")
        client.send(4, "compact")
        assert (await client.reply(4))["error"]["code"] == 1
        client.send(5, "stop")
        await client.turns(3)
        client.send(6, "compact")
        assert (await client.reply(6))["result"] == {}
        assert await client.turns(4) == ["done", "done", "stopped", "done"]
        await client.close()
        return client

    client = asyncio.run(scenario())
    kinds = [e["type"] for e in client.events()]
    last = kinds[kinds.index("CompactionStarted"):]
    assert last[0] == "CompactionStarted" and "Compacted" in last and last[-1] == "TurnEnded"
    assert client.events("Compacted")[0]["tokens"] > 0
    saved = json.loads(save.read_text())["history"]
    assert any(str(e.get("content", "")).startswith("[COMPACTION_SUMMARY]") for e in saved)


def test_files_lists_what_the_at_picker_shows(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    conversation, _ = _conversation(tmp_path, {}, [Chunk(text="x")])

    async def scenario():
        client = Client(conversation)
        client.send(1, "files")
        reply = await client.reply(1)
        await client.close()
        return reply

    files = asyncio.run(scenario())["result"]["files"]
    assert files == conversation.harness.list_files_and_folders()
    assert any(f.endswith("app.py") for f in files)


def test_protocol_errors(tmp_path):
    conversation, _ = _conversation(tmp_path, {}, [Chunk(text="x")])

    async def scenario():
        client = Client(conversation)
        client.raw("not json")
        client.raw(json.dumps({"id": 1, "method": "prompt"}))
        client.send(2, "fly")
        client.send(3, "prompt", text="")
        client.send(4, "kill", id="nope")
        client.raw(json.dumps({"jsonrpc": "2.0", "method": "stop"}))   # no reply
        await client.reply(4)
        await client.close()
        return client

    client = asyncio.run(scenario())
    errors = [m["error"]["code"] for m in client.out if "error" in m]
    assert errors == [-32700, -32600, -32601, -32602, 1]
