import copy
import json
import unittest
from typing import Any

from llmswitch.anthropic.convert import StreamConverter, error_to_anthropic, request_to_openai, response_to_anthropic
from llmswitch.translate.common import DONE, KEEPALIVE, SseEvent, sse_event

PNG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0="}}
PNG_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0="}}
READ_TOOL = {"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}
SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}


def text(value: str, **extra: Any) -> dict[str, Any]:
    return {"type": "text", "text": value, **extra}


def user(content: Any) -> dict[str, Any]:
    return {"role": "user", "content": content}


def assistant(content: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def tool(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def tool_use(call_id: str, name: str = "Read", arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments or {}}


def tool_result(call_id: str, content: Any = "ok", **extra: Any) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}


def convert(*messages: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return request_to_openai({"model": "lead", "max_tokens": 100, "messages": list(messages), **fields})


def converted_messages(*messages: dict[str, Any], **fields: Any) -> list[dict[str, Any]]:
    return convert(*messages, **fields)["messages"]


class RequestFieldTests(unittest.TestCase):
    def test_basic_fields(self):
        body = convert(user("hi"), temperature=0.5, top_p=0.9, stop_sequences=["END"])
        self.assertEqual(
            body,
            {
                "model": "lead",
                "max_tokens": 100,
                "temperature": 0.5,
                "top_p": 0.9,
                "stop": ["END"],
                "messages": [user("hi")],
            },
        )

    def test_stream_asks_for_usage(self):
        body = convert(user("hi"), stream=True)
        self.assertIs(body["stream"], True)
        self.assertEqual(body["stream_options"], {"include_usage": True})

    def test_no_stream_options_without_stream(self):
        body = convert(user("hi"), stream=False)
        self.assertIs(body["stream"], False)
        self.assertNotIn("stream_options", body)

    def test_empty_stop_sequences_are_left_out(self):
        self.assertNotIn("stop", convert(user("hi"), stop_sequences=[]))

    def test_fields_openai_servers_reject_are_dropped(self):
        cache = {"type": "ephemeral"}
        body = convert(
            user([text("hi", cache_control=cache)]),
            system=[text("be brief", cache_control=cache)],
            tools=[{**READ_TOOL, "cache_control": cache}],
            metadata={"user_id": "u"},
            thinking={"type": "adaptive"},
            context_management={"edits": []},
            output_config={"effort": "high"},
            cache_control=cache,
            top_k=5,
        )
        self.assertEqual(sorted(body), ["max_tokens", "messages", "model", "tools"])
        self.assertNotIn("cache_control", json.dumps(body))

    def test_system_string_and_blocks(self):
        self.assertEqual(converted_messages(user("hi"), system="one")[0], {"role": "system", "content": "one"})
        self.assertEqual(
            converted_messages(user("hi"), system=[text("one"), text("two")])[0],
            {"role": "system", "content": "one\n\ntwo"},
        )

    def test_empty_system_is_left_out(self):
        for system in ("", [], [text("")]):
            with self.subTest(system=system):
                self.assertEqual(converted_messages(user("hi"), system=system), [user("hi")])

    def test_input_is_not_mutated(self):
        body = {
            "model": "lead",
            "system": [text("s")],
            "messages": [
                user([PNG, text("q")]),
                {"role": "system", "content": "note"},
                assistant([{"type": "thinking", "thinking": "t", "signature": "x"}, tool_use("a")]),
                user([tool_result("a", [PNG], is_error=True), text("next")]),
            ],
            "tools": [READ_TOOL],
            "tool_choice": {"type": "any"},
            "stream": True,
        }
        before = copy.deepcopy(body)
        request_to_openai(body)
        self.assertEqual(body, before)


class RequestToolTests(unittest.TestCase):
    def test_tools_become_functions(self):
        custom = {"type": "custom", "name": "Go", "input_schema": {"type": "object"}}
        self.assertEqual(
            convert(user("hi"), tools=[READ_TOOL, custom])["tools"],
            [
                {
                    "type": "function",
                    "function": {
                        "name": "Read",
                        "description": "Read a file",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
                {"type": "function", "function": {"name": "Go", "parameters": {"type": "object"}}},
            ],
        )

    def test_server_side_tools_are_dropped(self):
        body = convert(user("hi"), tools=[SEARCH_TOOL, READ_TOOL])
        self.assertEqual([item["function"]["name"] for item in body["tools"]], ["Read"])

    def test_no_tools_left_means_no_tool_fields(self):
        for tools in ([SEARCH_TOOL], []):
            with self.subTest(tools=tools):
                body = convert(user("hi"), tools=tools, tool_choice={"type": "any"})
                self.assertNotIn("tools", body)
                self.assertNotIn("tool_choice", body)

    def test_tool_choice(self):
        cases: list[tuple[dict[str, Any], Any]] = [
            ({"type": "none"}, "none"),
            ({"type": "auto"}, "auto"),
            ({"type": "any"}, "required"),
            ({"type": "tool", "name": "Read"}, {"type": "function", "function": {"name": "Read"}}),
        ]
        for choice, expected in cases:
            with self.subTest(choice=choice):
                self.assertEqual(convert(user("hi"), tools=[READ_TOOL], tool_choice=choice)["tool_choice"], expected)

    def test_one_tool_at_a_time(self):
        for choice, parallel in (
            ({"type": "auto", "disable_parallel_tool_use": True}, False),
            ({"type": "any", "disable_parallel_tool_use": True}, False),
            ({"type": "auto", "disable_parallel_tool_use": False}, None),
            ({"type": "auto"}, None),
        ):
            with self.subTest(choice=choice):
                body = convert(user("hi"), tools=[READ_TOOL], tool_choice=choice)
                self.assertIs(body.get("parallel_tool_calls"), parallel)
        body = convert(user("hi"), tool_choice={"type": "auto", "disable_parallel_tool_use": True})
        self.assertNotIn("parallel_tool_calls", body)  # servers reject it without tools

    def test_tool_choice_of_a_dropped_tool_is_left_out(self):
        choice = {"type": "tool", "name": "web_search"}
        body = convert(user("hi"), tools=[SEARCH_TOOL, READ_TOOL], tool_choice=choice)
        self.assertNotIn("tool_choice", body)


class RequestMessageTests(unittest.TestCase):
    def test_text_blocks_become_one_string(self):
        self.assertEqual(converted_messages(user([text("a"), text("b")])), [user("a\n\nb")])

    def test_images_keep_their_place(self):
        url = {"type": "image", "source": {"type": "url", "url": "https://example.test/a.png"}}
        url_part = {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}
        self.assertEqual(
            converted_messages(user([text("a"), PNG, text("b"), url])),
            [user([text("a"), PNG_PART, text("b"), url_part])],
        )

    def test_assistant_tool_use(self):
        function = {"name": "Read", "arguments": '{"path": "가.txt"}'}
        self.assertEqual(
            converted_messages(user("q"), assistant([text("looking"), tool_use("a", "Read", {"path": "가.txt"})])),
            [
                user("q"),
                {**assistant("looking"), "tool_calls": [{"id": "a", "type": "function", "function": function}]},
            ],
        )

    def test_tool_use_without_text_has_null_content(self):
        message = converted_messages(user("q"), assistant([tool_use("a")]))[1]
        self.assertIsNone(message["content"])
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"], "{}")

    def test_thinking_history_becomes_reasoning_content(self):
        thinking = {"type": "thinking", "thinking": "hmm", "signature": "sig"}
        self.assertEqual(
            converted_messages(user("q"), assistant([thinking, text("a")]))[1],
            {"role": "assistant", "content": "a", "reasoning_content": "hmm"},
        )

    def test_hidden_thinking_is_dropped(self):
        blocks = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "redacted_thinking", "data": "x"}]
        self.assertEqual(converted_messages(user("q"), assistant([*blocks, text("a")]))[1], assistant("a"))

    def test_empty_assistant_content_stays_a_valid_message(self):
        for content in ("", [], [text("")], None):
            with self.subTest(content=content):
                self.assertEqual(
                    converted_messages(user("q"), assistant(content), user("r")), [user("q"), assistant(""), user("r")]
                )

    def test_tool_results_come_before_text(self):
        messages = converted_messages(
            user("q"),
            assistant([tool_use("a"), tool_use("b")]),
            user([text("and then?"), tool_result("a", "one"), tool_result("b", "two")]),
        )
        self.assertEqual(messages[2:], [tool("a", "one"), tool("b", "two"), user("and then?")])

    def test_tool_result_alone_adds_no_user_message(self):
        messages = converted_messages(user("q"), assistant([tool_use("a")]), user([tool_result("a")]))
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool"])

    def test_tool_result_content_shapes(self):
        cases: list[tuple[dict[str, Any], str]] = [
            (tool_result("a", [text("x"), text("y")]), "x\n\ny"),
            (tool_result("a", []), ""),
            ({"type": "tool_result", "tool_use_id": "a"}, ""),
            (tool_result("a", "no such file", is_error=True), "[tool error]\n\nno such file"),
            (tool_result("a", [text("no such file")], is_error=True), "[tool error]\n\nno such file"),
            (tool_result("a", "fine", is_error=False), "fine"),
        ]
        for block, expected in cases:
            with self.subTest(block=block):
                messages = converted_messages(user("q"), assistant([tool_use("a")]), user([block]))
                self.assertEqual(messages[2], tool("a", expected))

    def test_tool_result_images_move_to_the_user_message(self):
        messages = converted_messages(
            user("q"),
            assistant([tool_use("a"), tool_use("b")]),
            user([tool_result("a", [text("shot"), PNG]), tool_result("b", "two"), text("look")]),
        )
        self.assertEqual(
            messages[2:],
            [
                tool("a", "shot\n\n[image: see the next user message]"),
                tool("b", "two"),
                user([text("[image from tool call a]"), PNG_PART, text("look")]),
            ],
        )

    def test_blocks_the_server_cannot_read_leave_a_note(self):
        pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBE"}}
        plain = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "body"}}
        self.assertEqual(
            converted_messages(user([pdf, plain, text("sum up")])),
            [user("[document omitted: not supported by this server]\n\nbody\n\nsum up")],
        )

    def test_system_entry_goes_to_the_next_user_message(self):
        messages = converted_messages(
            user("q"),
            assistant([tool_use("a")]),
            {"role": "system", "content": "note"},
            user([tool_result("a"), text("go on")]),
        )
        self.assertEqual(messages[2:], [tool("a", "ok"), user("note\n\ngo on")])

    def test_system_entry_at_the_end_is_kept(self):
        self.assertEqual(
            converted_messages(user("q"), {"role": "system", "content": [text("note")]}), [user("q\n\nnote")]
        )

    def test_neighbouring_messages_of_one_side_are_joined(self):
        # The Messages API joins them; chat templates behind OpenAI servers often reject them.
        messages = converted_messages(
            user("q"),
            assistant([tool_use("a")]),
            assistant([tool_use("b")]),
            user([tool_result("a")]),
            user([tool_result("b")]),
        )
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "tool"])
        self.assertEqual([c["id"] for c in messages[1]["tool_calls"]], ["a", "b"])


def completion(message: dict[str, Any], finish: str | None = "stop", **extra: Any) -> dict[str, Any]:
    return {"id": "c1", "model": "real/model", "choices": [{"message": message, "finish_reason": finish}], **extra}


def call(call_id: str | None, name: str, arguments: str) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "function", "function": {"name": name, "arguments": arguments}}
    return result if call_id is None else {"id": call_id, **result}


class ResponseTests(unittest.TestCase):
    def test_text_answer(self):
        data = completion({"role": "assistant", "content": "hi"}, usage={"prompt_tokens": 7, "completion_tokens": 2})
        self.assertEqual(
            response_to_anthropic(data, "lead"),
            {
                "id": "c1",
                "type": "message",
                "role": "assistant",
                "model": "lead",
                "content": [text("hi")],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 2,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        )

    def test_both_reasoning_names(self):
        for name in ("reasoning", "reasoning_content"):
            with self.subTest(name=name):
                content = response_to_anthropic(completion({name: "hmm", "content": "hi"}), "lead")["content"]
                self.assertEqual(content, [{"type": "thinking", "thinking": "hmm", "signature": ""}, text("hi")])

    def test_same_reasoning_under_both_names_is_used_once(self):
        message = {"reasoning": "hmm", "reasoning_content": "hmm", "content": "hi"}
        self.assertEqual(len(response_to_anthropic(completion(message), "lead")["content"]), 2)

    def test_tool_calls(self):
        calls = [call("a", "Read", '{"path": "x"}'), call("b", "List", "")]
        result = response_to_anthropic(completion({"content": None, "tool_calls": calls}, "tool_calls"), "lead")
        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual(result["content"], [tool_use("a", "Read", {"path": "x"}), tool_use("b", "List")])

    def test_tool_call_without_id_gets_a_unique_one(self):
        calls = [call(None, "Read", "{}"), call(None, "Read", "{}")]
        content = response_to_anthropic(completion({"tool_calls": calls}, "tool_calls"), "lead")["content"]
        ids = [block["id"] for block in content]
        self.assertTrue(all(ids))
        self.assertEqual(len(set(ids)), 2)

    def test_arguments_that_cannot_be_used_are_an_error(self):
        for arguments in ('{"path": "x', "[1]", '"x"'):
            with self.subTest(arguments=arguments):
                data = completion({"tool_calls": [call("a", "Read", arguments)]}, "tool_calls")
                result = response_to_anthropic(data, "lead")
                self.assertEqual((result["type"], result["error"]["type"]), ("error", "api_error"))
                self.assertIn("Read", result["error"]["message"])

    def test_call_cut_off_by_the_token_limit_is_left_out(self):
        calls = [call("a", "Read", '{"path": "x"}'), call("b", "Write", '{"path": "y", "con')]
        result = response_to_anthropic(completion({"content": "ok", "tool_calls": calls}, "length"), "lead")
        self.assertEqual(result["content"], [text("ok"), tool_use("a", "Read", {"path": "x"})])
        self.assertEqual(result["stop_reason"], "max_tokens")

    def test_arguments_of_a_tool_that_needs_none(self):
        for arguments in ("", None, "{}", "null"):
            with self.subTest(arguments=arguments):
                data = completion({"tool_calls": [{"id": "a", "function": {"name": "L", "arguments": arguments}}]})
                self.assertEqual(response_to_anthropic(data, "lead")["content"], [tool_use("a", "L")])

    def test_error_in_a_successful_reply(self):
        cases: list[tuple[Any, dict[str, Any]]] = [
            ({"message": "engine died", "code": 503}, error_to_anthropic(503, "engine died")),
            ({"message": "slow down", "code": "429"}, error_to_anthropic(429, "slow down")),
            ({"message": "engine died", "code": "boom"}, error_to_anthropic(500, "engine died")),
            ("engine died", error_to_anthropic(500, "engine died")),
        ]
        for error, expected in cases:
            with self.subTest(error=error):
                self.assertEqual(response_to_anthropic({"error": error}, "lead"), expected)

    def test_reply_without_an_answer_is_an_error(self):
        for data in ({"choices": []}, {"id": "c1"}, {"object": "error", "message": "engine died", "code": 500}):
            with self.subTest(data=data):
                self.assertEqual(response_to_anthropic(data, "lead")["type"], "error")

    def test_given_up_answers_are_errors(self):
        for reason in ("abort", "error", "something_new"):
            with self.subTest(reason=reason):
                result = response_to_anthropic(completion({"content": "half an ans"}, reason), "lead")
                self.assertEqual(result["type"], "error")
                self.assertIn(reason, result["error"]["message"])

    def test_stop_reasons(self):
        with_tool = {"tool_calls": [call("a", "Read", "{}")]}
        plain = {"content": "hi"}
        cases = [
            (plain, "stop", "end_turn"),
            (plain, "length", "max_tokens"),
            (plain, "content_filter", "refusal"),
            (plain, None, "end_turn"),
            (plain, "tool_calls", "end_turn"),  # no call to answer: the client must not wait for one
            (with_tool, "tool_calls", "tool_use"),
            (with_tool, "stop", "tool_use"),
            (with_tool, "function_call", "tool_use"),
            (with_tool, None, "tool_use"),
            (with_tool, "length", "max_tokens"),
        ]
        for message, finish, expected in cases:
            with self.subTest(finish=finish, tool=message is with_tool):
                result = response_to_anthropic(completion(message, finish), "lead")
                self.assertEqual(result["stop_reason"], expected)

    def test_cached_tokens_are_counted_once(self):
        usage = {"prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 60}}
        self.assertEqual(
            response_to_anthropic(completion({"content": "x"}, usage=usage), "lead")["usage"],
            {
                "input_tokens": 40,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 60,
            },
        )

    def test_missing_parts_do_not_crash(self):
        result = response_to_anthropic({"choices": [{}]}, "lead")
        self.assertTrue(result["id"])
        self.assertEqual((result["content"], result["stop_reason"]), ([], "end_turn"))
        self.assertEqual(result["usage"]["output_tokens"], 0)


def parse_frame(frame: bytes) -> dict[str, Any]:
    name, data = frame.decode("utf-8").removesuffix("\n\n").split("\n")
    event = json.loads(data.removeprefix("data: "))
    assert name == "event: " + event["type"], frame
    return event


class Reader:
    """Reads frames the way a Messages API client does and fails on any break of the event order."""

    def __init__(self, frames: list[bytes]) -> None:
        self.events = [parse_frame(frame) for frame in frames]
        self.types = [event["type"] for event in self.events]
        self.blocks: list[dict[str, Any]] = []
        self.fragments: list[list[str]] = []
        assert self.types[0] == "message_start", self.types
        assert self.types[-2:] == ["message_delta", "message_stop"], self.types
        self.start = self.events[0]["message"]
        self.end = self.events[-2]
        self.stop_reason = self.end["delta"]["stop_reason"]
        is_open = False
        for event in self.events[1:-2]:
            match event["type"]:
                case "content_block_start":
                    assert not is_open and event["index"] == len(self.blocks), event
                    is_open = True
                    self.blocks.append(dict(event["content_block"]))
                    self.fragments.append([])
                case "content_block_delta":
                    assert is_open and event["index"] == len(self.blocks) - 1, event
                    self._delta(event["delta"])
                case "content_block_stop":
                    assert is_open and event["index"] == len(self.blocks) - 1, event
                    is_open = False
                case other:
                    raise AssertionError("unexpected " + other)
        assert not is_open
        for block, parts in zip(self.blocks, self.fragments, strict=True):
            key = {"text": "text", "thinking": "thinking", "tool_use": "input"}[block["type"]]
            assert not block[key], "the start event carries an empty block"
            block[key] = "".join(parts)

    def _delta(self, delta: dict[str, Any]) -> None:
        kind, key = {
            "text": ("text_delta", "text"),
            "thinking": ("thinking_delta", "thinking"),
            "tool_use": ("input_json_delta", "partial_json"),
        }[self.blocks[-1]["type"]]
        assert delta["type"] == kind, delta
        self.fragments[-1].append(delta[key])

    def calls(self) -> list[tuple[str, str, str]]:
        return [(b["id"], b["name"], b["input"]) for b in self.blocks if b["type"] == "tool_use"]


def chunk(delta: dict[str, Any] | None = None, finish: str | None = None) -> SseEvent:
    return sse_event({"id": "c1", "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]})


def part(
    index: int | None, arguments: str | None = None, name: str | None = None, call_id: str | None = None
) -> dict[str, Any]:
    function = {key: value for key, value in (("name", name), ("arguments", arguments)) if value is not None}
    result: dict[str, Any] = {"function": function}
    if index is not None:
        result["index"] = index
    if call_id is not None:
        result["id"] = call_id
    return result


def calls(*parts: dict[str, Any]) -> SseEvent:
    return chunk({"tool_calls": list(parts)})


def run(*events: SseEvent) -> Reader:
    converter = StreamConverter("lead")
    frames = [frame for event in events for frame in converter.feed(event)]
    return Reader(frames + converter.finish())


class StreamTests(unittest.TestCase):
    def test_event_order_for_text(self):
        read = run(chunk({"role": "assistant", "content": ""}), chunk({"content": "he"}), chunk({"content": "y"}), DONE)
        self.assertEqual(
            read.types,
            [
                "message_start",
                "content_block_start",
                "content_block_delta",
                "content_block_delta",
                "content_block_stop",
                "message_delta",
                "message_stop",
            ],
        )
        self.assertEqual(read.blocks, [text("hey")])
        self.assertEqual((read.start["id"], read.start["model"]), ("c1", "lead"))
        self.assertEqual((read.start["content"], read.start["stop_reason"]), ([], None))

    def test_text_is_forwarded_at_once(self):
        frames = StreamConverter("lead").feed(chunk({"content": "한글"}))
        self.assertEqual(parse_frame(frames[-1])["delta"], {"type": "text_delta", "text": "한글"})

    def test_reasoning_then_text(self):
        for name in ("reasoning", "reasoning_content"):
            with self.subTest(name=name):
                read = run(chunk({name: "h"}), chunk({name: "m"}), chunk({"content": "hi"}), chunk(finish="stop"), DONE)
                self.assertEqual(read.blocks, [{"type": "thinking", "thinking": "hm", "signature": ""}, text("hi")])
                self.assertEqual(read.stop_reason, "end_turn")

    def test_reasoning_under_both_names_is_used_once(self):
        read = run(chunk({"reasoning": "h", "reasoning_content": "h"}), DONE)
        self.assertEqual(read.blocks[0]["thinking"], "h")

    def test_usage_only_final_chunk(self):
        usage = {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}
        read = run(chunk({"content": "x"}), chunk(finish="stop"), sse_event({"choices": [], "usage": usage}), DONE)
        self.assertEqual(read.stop_reason, "end_turn")
        self.assertEqual((read.end["usage"]["input_tokens"], read.end["usage"]["output_tokens"]), (9, 4))

    def test_finish_reason_length(self):
        self.assertEqual(run(chunk({"content": "x"}), chunk(finish="length"), DONE).stop_reason, "max_tokens")

    def test_split_tool_arguments(self):
        read = run(
            chunk({"content": "ok"}),
            calls(part(0, "", "Read", "a")),
            calls(part(0, '{"pa')),
            calls(part(0, 'th": "x"}')),
            chunk(finish="tool_calls"),
            DONE,
        )
        self.assertEqual(read.blocks[0], text("ok"))
        self.assertEqual(read.calls(), [("a", "Read", '{"path": "x"}')])
        self.assertEqual(read.fragments[1], ['{"pa', 'th": "x"}'])
        self.assertEqual(read.stop_reason, "tool_use")

    def test_interleaved_tools_keep_their_own_arguments(self):
        read = run(
            calls(part(0, "", "Read", "a"), part(1, "", "Grep", "b")),
            calls(part(0, '{"path"')),
            calls(part(1, '{"q"')),
            calls(part(0, ': "x"}')),
            calls(part(1, ': "y"}')),
            chunk(finish="tool_calls"),
            DONE,
        )
        self.assertEqual(read.calls(), [("a", "Read", '{"path": "x"}'), ("b", "Grep", '{"q": "y"}')])
        self.assertEqual(read.fragments, [['{"path"', ': "x"}'], ['{"q"', ': "y"}']])

    def test_second_tool_streams_once_the_first_is_complete(self):
        converter = StreamConverter("lead")
        converter.feed(calls(part(0, '{"p": "}"}\n', "Read", "a")))
        frames = converter.feed(calls(part(1, '{"q"', "Grep", "b")))
        kinds = [parse_frame(frame)["type"] for frame in frames]
        self.assertEqual(kinds, ["content_block_stop", "content_block_start", "content_block_delta"])

    def test_half_a_character_does_not_break_the_stream(self):
        half = SseEvent(raw=b"", data={"choices": [{"delta": {"content": "\ud83d"}}]})
        self.assertEqual(run(half, DONE).blocks, [text("\ud83d")])

    def test_tool_without_arguments_still_lets_the_next_one_out(self):
        read = run(calls(part(0, "", "List", "a")), calls(part(1, "{}", "Grep", "b")), chunk(finish="tool_calls"), DONE)
        self.assertEqual(read.calls(), [("a", "List", ""), ("b", "Grep", "{}")])

    def test_tool_call_without_id(self):
        read = run(calls(part(0, "{}", "Read")), calls(part(1, "{}", "Read")), chunk(finish="tool_calls"), DONE)
        ids = [block["id"] for block in read.blocks]
        self.assertTrue(all(ids))
        self.assertEqual(len(set(ids)), 2)

    def test_tool_calls_without_index(self):
        read = run(
            calls(part(None, '{"a"', "Read", "a")),
            calls(part(None, ": 1}")),
            calls(part(None, "{}", "Grep", "b")),
            DONE,
        )
        self.assertEqual(read.calls(), [("a", "Read", '{"a": 1}'), ("b", "Grep", "{}")])

    def test_different_calls_under_one_index(self):
        read = run(calls(part(0, "{}", "Read", "a"), part(0, '{"q"', "Grep", "b")), calls(part(0, ": 1}")), DONE)
        self.assertEqual(read.calls(), [("a", "Read", "{}"), ("b", "Grep", '{"q": 1}')])

    def test_whole_calls_under_one_index_without_ids(self):
        for first, second in (
            (part(0, '{"p": 1}', "Read"), part(0, '{"p": 2}', "Read")),
            (part(0, "{}", "Read"), part(0, "{}", "Read")),
            (part(0, "", "List"), part(0, '{"p": 2}', "Read")),
            (part(0, '{"p": 1}', "Read", "a"), part(0, '{"p": 2}', "Read")),
        ):
            expected = [(p["function"]["name"], p["function"]["arguments"]) for p in (first, second)]
            for events in ((calls(first, second),), (calls(first), calls(second))):
                with self.subTest(first=first, second=second, events=len(events)):
                    read = run(*events, chunk(finish="tool_calls"), DONE)
                    self.assertEqual([c[1:] for c in read.calls()], expected)
                    self.assertEqual(len({c[0] for c in read.calls()}), 2)

    def test_name_repeated_without_an_id_does_not_start_a_new_call(self):
        read = run(calls(part(0, '{"a"', "Read")), calls(part(0, ": 1}", "Read")), calls(part(0, "", "Read")), DONE)
        self.assertEqual([c[1:] for c in read.calls()], [("Read", '{"a": 1}')])

    def test_repeated_id_and_name_do_not_start_a_new_call(self):
        read = run(calls(part(0, '{"a"', "Read", "a")), calls(part(0, ": 1}", "Read", "a")), DONE)
        self.assertEqual(read.calls(), [("a", "Read", '{"a": 1}')])

    def test_call_that_never_gets_a_name_is_dropped(self):
        read = run(calls(part(0, "{}", None, "a")), chunk({"content": "x"}), chunk(finish="tool_calls"), DONE)
        self.assertEqual((read.blocks, read.stop_reason), ([text("x")], "end_turn"))

    def test_text_after_tool_calls(self):
        read = run(
            calls(part(0, '{"a"', "Read", "a")),
            chunk({"content": "wait"}),
            calls(part(0, ": 1}")),
            chunk({"content": "ing"}),
            chunk(finish="tool_calls"),
            DONE,
        )
        self.assertEqual(read.calls(), [("a", "Read", '{"a": 1}')])
        self.assertEqual(read.blocks[1:], [text("waiting")])
        self.assertEqual(read.stop_reason, "tool_use")

    def test_finish_reason_missing(self):
        self.assertEqual(run(chunk({"content": "x"}), DONE).stop_reason, "end_turn")
        self.assertEqual(run(calls(part(0, "{}", "Read", "a")), DONE).stop_reason, "tool_use")

    def test_stream_that_ends_early_gets_no_ending(self):
        for events in ((chunk({"content": "half an ans"}),), (calls(part(0, '{"command": "rm -r', "Bash", "a")),), ()):
            with self.subTest(events=events):
                converter = StreamConverter("lead")
                for event in events:
                    converter.feed(event)
                self.assertEqual(converter.finish(), [])

    def test_given_up_answers_end_in_an_error(self):
        for reason in ("abort", "error", "something_new"):
            with self.subTest(reason=reason):
                converter = StreamConverter("lead")
                converter.feed(chunk({"content": "half an ans"}))
                converter.feed(chunk(finish=reason))
                converter.feed(DONE)
                [frame] = converter.finish()
                event = parse_frame(frame)
                self.assertEqual((event["type"], event["error"]["type"]), ("error", "api_error"))
                self.assertIn(reason, event["error"]["message"])
                self.assertEqual(converter.finish(), [])

    def test_finish_twice_ends_once(self):
        converter = StreamConverter("lead")
        converter.feed(chunk({"content": "x"}, "stop"))
        self.assertTrue(converter.finish())
        self.assertEqual(converter.finish(), [])
        self.assertEqual(converter.feed(chunk({"content": "late"})), [])

    def test_comments_and_null_fields_are_ignored(self):
        self.assertEqual(StreamConverter("lead").feed(KEEPALIVE), [])
        read = run(
            KEEPALIVE,
            sse_event({"choices": [{"delta": None}]}),
            sse_event({"choices": None, "usage": None}),
            chunk({"content": None, "tool_calls": None, "reasoning": None}),
            DONE,
        )
        self.assertEqual(read.blocks, [])

    def test_upstream_error_event(self):
        converter = StreamConverter("lead")
        converter.feed(chunk({"content": "x"}))
        frames = converter.feed(sse_event({"error": {"message": "engine died", "code": 503}}))
        self.assertEqual([parse_frame(frame) for frame in frames], [error_to_anthropic(503, "engine died")])
        self.assertEqual(converter.feed(chunk({"content": "y"}, "stop")) + converter.feed(DONE), [])
        self.assertEqual(converter.finish(), [], "nothing may follow an error")

    def test_error_codes(self):
        for code, status in ((429, 429), ("429", 429), ("529", 529), ("x", 500), (None, 500), (7, 500), (True, 500)):
            with self.subTest(code=code):
                [frame] = StreamConverter("lead").feed(sse_event({"error": {"message": "no", "code": code}}))
                self.assertEqual(parse_frame(frame), error_to_anthropic(status, "no"))


class ErrorTests(unittest.TestCase):
    def test_types(self):
        cases = {
            400: "invalid_request_error",
            401: "authentication_error",
            403: "permission_error",
            404: "not_found_error",
            405: "invalid_request_error",
            413: "request_too_large",
            429: "rate_limit_error",
            500: "api_error",
            503: "overloaded_error",
            504: "timeout_error",
            529: "overloaded_error",
        }
        for status, kind in cases.items():
            with self.subTest(status=status):
                self.assertEqual(
                    error_to_anthropic(status, "왜"), {"type": "error", "error": {"type": kind, "message": "왜"}}
                )

    def test_message_is_taken_out_of_an_openai_error_body(self):
        cases = ['{"error": {"message": "too long", "code": 400}}', '{"message": "too long"}', '{"error": "too long"}']
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(error_to_anthropic(400, body)["error"]["message"], "too long")

    def test_other_text_is_unchanged(self):
        for body in ("plain", '{"detail": 1}', "[1]", ""):
            with self.subTest(body=body):
                self.assertEqual(error_to_anthropic(400, body)["error"]["message"], body)


if __name__ == "__main__":
    unittest.main()
