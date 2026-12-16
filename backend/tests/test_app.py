import json
import uuid

from boto3.dynamodb.conditions import Key
from botocore.stub import ANY

SESSION_ID = "11111111-1111-1111-1111-111111111111"


def _event(body, method="POST"):
    return {
        "requestContext": {"http": {"method": method}},
        "body": body if isinstance(body, str) else json.dumps(body),
    }


def _converse_response(text):
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 12, "outputTokens": 34, "totalTokens": 46},
        "metrics": {"latencyMs": 1},
    }


def _expect_converse(bedrock, messages, reply="こんにちは！"):
    bedrock.add_response(
        "converse",
        _converse_response(reply),
        {
            "modelId": "test-model",
            "system": ANY,
            "messages": messages,
            "inferenceConfig": ANY,
        },
    )


def _items(app, session_id):
    result = app.table.query(KeyConditionExpression=Key("session_id").eq(session_id))
    return result["Items"]


def _user(text):
    return {"role": "user", "content": [{"text": text}]}


def _assistant(text):
    return {"role": "assistant", "content": [{"text": text}]}


def test_options_returns_cors_headers_without_calling_model(app, bedrock):
    res = app.handler(_event("", method="OPTIONS"), None)

    assert res["statusCode"] == 200
    assert res["headers"]["Access-Control-Allow-Origin"] == "*"


def test_invalid_json_returns_400(app, bedrock):
    res = app.handler(_event("{not json"), None)

    assert res["statusCode"] == 400
    assert json.loads(res["body"]) == {"error": "invalid JSON body"}


def test_blank_message_returns_400(app, bedrock):
    res = app.handler(_event({"message": "   "}), None)

    assert res["statusCode"] == 400
    assert json.loads(res["body"]) == {"error": "message is required"}


def test_too_long_message_returns_400_without_calling_model(app, bedrock):
    res = app.handler(_event({"message": "あ" * (app.MAX_MESSAGE_CHARS + 1)}), None)

    assert res["statusCode"] == 400
    assert json.loads(res["body"]) == {"error": "message must be at most 2000 characters"}


def test_message_at_the_limit_is_accepted(app, bedrock):
    message = "あ" * app.MAX_MESSAGE_CHARS
    _expect_converse(bedrock, [_user(message)])

    res = app.handler(_event({"message": message}), None)

    assert res["statusCode"] == 200


def test_new_conversation_generates_session_id_and_saves_turn(app, bedrock, monkeypatch):
    _expect_converse(bedrock, [_user("はじめまして")])
    # user と assistant の保存が同じミリ秒に起きた場合を再現する
    now = 1_700_000_000.123
    monkeypatch.setattr(app.time, "time", lambda: now)

    res = app.handler(_event({"message": "  はじめまして  "}), None)

    assert res["statusCode"] == 200
    assert res["headers"]["Access-Control-Allow-Origin"] == "*"
    body = json.loads(res["body"])
    assert body["reply"] == "こんにちは！"
    session_id = body["session_id"]
    assert str(uuid.UUID(session_id)) == session_id

    items = _items(app, session_id)
    assert [(i["role"], i["text"]) for i in items] == [
        ("user", "はじめまして"),
        ("assistant", "こんにちは！"),
    ]
    # 同じミリ秒でも user → assistant の順に並ぶ
    assert [i["timestamp"] for i in items] == [int(now * 1000), int(now * 1000) + 1]
    # 1 日後に TTL で消える
    assert {i["expire_at"] for i in items} == {int(now) + app.TTL_SECONDS}


def _metric_logs(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]


def test_records_token_usage_as_metrics(app, bedrock, capsys):
    _expect_converse(bedrock, [_user("こんにちは")])

    app.handler(_event({"message": "こんにちは"}), None)

    [log] = _metric_logs(capsys)
    [directive] = log["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "TestChatbot"
    assert [m["Name"] for m in directive["Metrics"]] == ["InputTokens", "OutputTokens"]
    assert (log["InputTokens"], log["OutputTokens"]) == (12, 34)


def test_sends_only_latest_turns_in_order(app, bedrock):
    turns = app.HISTORY_TURNS + 2
    for n in range(turns):
        app.table.put_item(Item={"session_id": SESSION_ID, "timestamp": n * 10, "role": "user", "text": f"q{n}"})
        app.table.put_item(Item={"session_id": SESSION_ID, "timestamp": n * 10 + 1, "role": "assistant", "text": f"a{n}"})

    history = []
    for n in range(turns - app.HISTORY_TURNS, turns):
        history += [_user(f"q{n}"), _assistant(f"a{n}")]
    _expect_converse(bedrock, history + [_user("次の質問")])

    res = app.handler(_event({"session_id": SESSION_ID, "message": "次の質問"}), None)

    assert res["statusCode"] == 200
    assert json.loads(res["body"])["session_id"] == SESSION_ID


def test_model_failure_returns_502_and_saves_nothing(app, bedrock):
    bedrock.add_client_error("converse", service_error_code="ThrottlingException", http_status_code=429)

    res = app.handler(_event({"session_id": SESSION_ID, "message": "こんにちは"}), None)

    assert res["statusCode"] == 502
    assert json.loads(res["body"])["error"].startswith("model invocation failed")
    assert _items(app, SESSION_ID) == []


def test_model_failure_records_no_token_metrics(app, bedrock, capsys):
    bedrock.add_client_error("converse", service_error_code="ThrottlingException", http_status_code=429)

    app.handler(_event({"session_id": SESSION_ID, "message": "こんにちは"}), None)

    assert _metric_logs(capsys) == []
