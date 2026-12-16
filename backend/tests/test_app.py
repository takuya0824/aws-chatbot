import io
import json
import uuid

from boto3.dynamodb.conditions import Key

SESSION_ID = "11111111-1111-1111-1111-111111111111"


def _event(body, route="sendMessage"):
    return {
        "requestContext": {
            "routeKey": route,
            "connectionId": "conn-1",
            "domainName": "abc123.execute-api.ap-northeast-1.amazonaws.com",
            "stage": "prod",
        },
        "body": body if isinstance(body, str) else json.dumps(body),
    }


def _items(app, session_id):
    result = app.table.query(KeyConditionExpression=Key("session_id").eq(session_id))
    return result["Items"]


def _user(text):
    return {"role": "user", "content": [{"text": text}]}


def _assistant(text):
    return {"role": "assistant", "content": [{"text": text}]}


def _metric_logs(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]


def test_connect_and_disconnect_are_accepted(app, bedrock, connection):
    for route in ("$connect", "$disconnect"):
        assert app.handler(_event(None, route=route), None) == {"statusCode": 200}

    assert bedrock.calls == []
    assert connection.sent == []


def test_management_client_points_to_the_stage(app):
    client = app._management_client(_event(None)["requestContext"])

    assert client.meta.endpoint_url == "https://abc123.execute-api.ap-northeast-1.amazonaws.com/prod"


def test_invalid_json_sends_error(app, bedrock, connection):
    app.handler(_event("{not json"), None)

    assert connection.sent == [{"type": "error", "error": "invalid JSON body"}]
    assert bedrock.calls == []


def test_blank_message_sends_error(app, bedrock, connection):
    app.handler(_event({"message": "   "}), None)

    assert connection.sent == [{"type": "error", "error": "message is required"}]
    assert bedrock.calls == []


def test_too_long_message_sends_error_without_calling_model(app, bedrock, connection):
    app.handler(_event({"message": "あ" * (app.MAX_MESSAGE_CHARS + 1)}), None)

    assert connection.sent == [{"type": "error", "error": "message must be at most 2000 characters"}]
    assert bedrock.calls == []


def test_message_at_the_limit_is_accepted(app, bedrock, connection):
    bedrock.reply("はい")

    app.handler(_event({"message": "あ" * app.MAX_MESSAGE_CHARS}), None)

    assert connection.sent[-1]["type"] == "done"


def test_streams_chunks_in_order_and_saves_turn(app, bedrock, connection, monkeypatch):
    bedrock.reply("こんに", "ちは", "！")
    # user と assistant の保存が同じミリ秒に起きた場合を再現する
    now = 1_700_000_000.123
    monkeypatch.setattr(app.time, "time", lambda: now)

    res = app.handler(_event({"message": "  はじめまして  "}), None)

    assert res == {"statusCode": 200}
    assert connection.sent[:-1] == [
        {"type": "delta", "text": "こんに"},
        {"type": "delta", "text": "ちは"},
        {"type": "delta", "text": "！"},
    ]
    done = connection.sent[-1]
    assert done["type"] == "done"
    session_id = done["session_id"]
    assert str(uuid.UUID(session_id)) == session_id
    assert bedrock.calls[0]["modelId"] == "test-model"
    assert bedrock.calls[0]["messages"] == [_user("はじめまして")]
    # Tavily のキーがなければ、検索の道具は渡さない
    assert "toolConfig" not in bedrock.calls[0]

    items = _items(app, session_id)
    assert [(i["role"], i["text"]) for i in items] == [
        ("user", "はじめまして"),
        ("assistant", "こんにちは！"),
    ]
    # 同じミリ秒でも user → assistant の順に並ぶ
    assert [i["timestamp"] for i in items] == [int(now * 1000), int(now * 1000) + 1]
    # 1 日後に TTL で消える
    assert {i["expire_at"] for i in items} == {int(now) + app.TTL_SECONDS}


def test_sends_only_latest_turns_in_order(app, bedrock, connection):
    turns = app.HISTORY_TURNS + 2
    for n in range(turns):
        app.table.put_item(Item={"session_id": SESSION_ID, "timestamp": n * 10, "role": "user", "text": f"q{n}"})
        app.table.put_item(Item={"session_id": SESSION_ID, "timestamp": n * 10 + 1, "role": "assistant", "text": f"a{n}"})
    bedrock.reply("答え")

    app.handler(_event({"session_id": SESSION_ID, "message": "次の質問"}), None)

    history = []
    for n in range(turns - app.HISTORY_TURNS, turns):
        history += [_user(f"q{n}"), _assistant(f"a{n}")]
    assert bedrock.calls[0]["messages"] == history + [_user("次の質問")]
    assert connection.sent[-1] == {"type": "done", "session_id": SESSION_ID}


def test_records_token_usage_as_metrics(app, bedrock, connection, capsys):
    bedrock.reply("こんにちは")

    app.handler(_event({"message": "こんにちは"}), None)

    [log] = _metric_logs(capsys)
    [directive] = log["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "TestChatbot"
    assert [m["Name"] for m in directive["Metrics"]] == ["InputTokens", "OutputTokens", "WebSearches"]
    assert (log["InputTokens"], log["OutputTokens"], log["WebSearches"]) == (12, 34, 0)


def test_model_failure_sends_error_and_saves_nothing(app, bedrock, connection, capsys):
    bedrock.fail(RuntimeError("throttled"))

    res = app.handler(_event({"session_id": SESSION_ID, "message": "こんにちは"}), None)

    assert res == {"statusCode": 200}
    assert connection.sent == [{"type": "error", "error": "model invocation failed"}]
    assert _items(app, SESSION_ID) == []
    [log] = _metric_logs(capsys)
    assert log["ModelErrors"] == 1


def test_failure_in_the_middle_of_stream_saves_nothing(app, bedrock, connection):
    bedrock.reply("途中", "まで")
    bedrock.fail(RuntimeError("stream broken"), after_chunks=1)

    app.handler(_event({"session_id": SESSION_ID, "message": "こんにちは"}), None)

    assert connection.sent == [
        {"type": "delta", "text": "途中"},
        {"type": "error", "error": "model invocation failed"},
    ]
    assert _items(app, SESSION_ID) == []


def test_client_gone_stops_streaming_quietly(app, bedrock, connection, capsys):
    bedrock.reply("一", "二", "三")
    connection.gone_after = 1

    res = app.handler(_event({"session_id": SESSION_ID, "message": "こんにちは"}), None)

    assert res == {"statusCode": 200}
    assert connection.sent == [{"type": "delta", "text": "一"}]
    assert _items(app, SESSION_ID) == []
    assert _metric_logs(capsys) == []


def test_system_prompt_tells_todays_date_in_jst(app, bedrock, connection, monkeypatch):
    bedrock.reply("はい")
    # 2023-11-14 22:13:20 UTC = 2023-11-15 07:13:20 JST

    class FixedDatetime(app.datetime):
        @classmethod
        def now(cls, tz=None):
            return app.datetime.fromtimestamp(1_700_000_000, tz)

    monkeypatch.setattr(app, "datetime", FixedDatetime)

    app.handler(_event({"message": "今日は何日？"}), None)

    assert "Today is 2023-11-15 (JST)." in bedrock.calls[0]["system"][0]["text"]


def test_searches_the_web_and_continues_the_reply(app, bedrock, connection, search, capsys):
    bedrock.search("乃木坂46 メンバー", text="調べます。")
    bedrock.reply("最新のメンバーは", "…です。")

    app.handler(_event({"session_id": SESSION_ID, "message": "乃木坂46のメンバーを教えて"}), None)

    assert search == ["乃木坂46 メンバー"]
    assert connection.sent == [
        {"type": "delta", "text": "調べます。"},
        {"type": "status", "text": "「乃木坂46 メンバー」を検索しています"},
        {"type": "delta", "text": "最新のメンバーは"},
        {"type": "delta", "text": "…です。"},
        {"type": "done", "session_id": SESSION_ID},
    ]
    assert bedrock.calls[0]["toolConfig"] == {"tools": [app.WEB_SEARCH_TOOL]}
    # 2 回目の呼び出しには、道具を呼んだ返事と検索結果が付く
    assert bedrock.calls[1]["messages"][1:] == [
        {
            "role": "assistant",
            "content": [
                {"text": "調べます。"},
                {"toolUse": {"toolUseId": "tool-1-1", "name": "web_search", "input": {"query": "乃木坂46 メンバー"}}},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "toolResult": {
                        "toolUseId": "tool-1-1",
                        "content": [{"text": "結果: 乃木坂46 メンバー"}],
                        "status": "success",
                    }
                }
            ],
        },
    ]
    # 履歴には質問と、届けた返事の全文だけを保存する
    assert [(i["role"], i["text"]) for i in _items(app, SESSION_ID)] == [
        ("user", "乃木坂46のメンバーを教えて"),
        ("assistant", "調べます。最新のメンバーは…です。"),
    ]
    [log] = _metric_logs(capsys)
    assert (log["InputTokens"], log["OutputTokens"], log["WebSearches"]) == (24, 68, 1)


def test_stops_searching_after_the_limit(app, bedrock, connection, search, capsys):
    for n in range(app.MAX_SEARCHES + 1):
        bedrock.search(f"q{n}")
    bedrock.reply("わかった範囲で答えます")

    app.handler(_event({"message": "たくさん調べて"}), None)

    assert search == [f"q{n}" for n in range(app.MAX_SEARCHES)]
    [last_result] = bedrock.calls[-1]["messages"][-1]["content"]
    assert last_result["toolResult"]["status"] == "error"
    assert connection.sent[-1]["type"] == "done"
    [log] = _metric_logs(capsys)
    assert log["WebSearches"] == app.MAX_SEARCHES


def test_failed_search_is_reported_to_the_model(app, bedrock, connection, api_key, monkeypatch):
    def broken_search(query, api_key):
        raise OSError("timeout")

    monkeypatch.setattr(app, "_web_search", broken_search)
    bedrock.search("天気")
    bedrock.reply("検索できませんでした")

    app.handler(_event({"message": "今日の天気は？"}), None)

    [result] = bedrock.calls[1]["messages"][-1]["content"]
    assert result["toolResult"]["status"] == "error"
    assert result["toolResult"]["content"] == [{"text": "The search failed."}]
    assert connection.sent[-1]["type"] == "done"


def test_web_search_calls_tavily(app, monkeypatch):
    sent = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        sent.update(url=request.full_url, body=json.loads(request.data), auth=request.get_header("Authorization"))
        return Response(json.dumps({"results": [
            {"title": "T1", "url": "https://example.com/1", "content": "C1", "score": 0.9},
            {"title": "T2", "url": "https://example.com/2", "content": "C2", "score": 0.8},
        ]}).encode())

    monkeypatch.setattr(app.urllib.request, "urlopen", fake_urlopen)

    text = app._web_search("AWS Lambda", "key-123")

    assert sent == {
        "url": "https://api.tavily.com/search",
        "body": {"query": "AWS Lambda", "max_results": 5},
        "auth": "Bearer key-123",
    }
    assert text == "T1\nhttps://example.com/1\nC1\n\nT2\nhttps://example.com/2\nC2"


def test_api_key_is_read_from_ssm_once(app):
    app.ssm.put_parameter(Name="/test/tavily-api-key", Value="secret", Type="SecureString")
    assert app._tavily_api_key() == "secret"

    app.ssm.delete_parameter(Name="/test/tavily-api-key")
    assert app._tavily_api_key() == "secret"  # コンテナの中では読み直さない


def test_api_key_added_later_is_used(app):
    assert app._tavily_api_key() is None  # キーがなければ検索しない

    app.ssm.put_parameter(Name="/test/tavily-api-key", Value="secret", Type="SecureString")
    assert app._tavily_api_key() == "secret"


def test_text_is_sent_in_batches(app, bedrock, connection, monkeypatch):
    monkeypatch.setattr(app, "STREAM_FLUSH_SECONDS", 60)
    # 起動してすぐのマシン（時計の値が小さい）でも、最初の断片はすぐ送る
    monkeypatch.setattr(app.time, "monotonic", lambda: 1.0)
    bedrock.reply("こん", "にち", "は")

    app.handler(_event({"message": "こんにちは"}), None)

    # 最初の断片はすぐ送り、残りは間隔を空けてまとめて送る（ここでは最後にまとめて）
    assert connection.sent[:-1] == [
        {"type": "delta", "text": "こん"},
        {"type": "delta", "text": "にちは"},
    ]
