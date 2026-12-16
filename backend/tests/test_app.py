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
    assert [m["Name"] for m in directive["Metrics"]] == ["InputTokens", "OutputTokens"]
    assert (log["InputTokens"], log["OutputTokens"]) == (12, 34)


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
