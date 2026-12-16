import importlib
import json
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda"))

TABLE_NAME = "test-chat-history"
MODEL_ID = "test-model"
METRICS_NAMESPACE = "TestChatbot"


@pytest.fixture
def app(monkeypatch):
    """DynamoDB を moto の偽物にして、Lambda のモジュールを読み込み直す。"""
    monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("MODEL_ID", MODEL_ID)
    monkeypatch.setenv("METRICS_NAMESPACE", METRICS_NAMESPACE)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName=TABLE_NAME,
            KeySchema=[
                {"AttributeName": "session_id", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "session_id", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        # app.py は import の時点で環境変数を読み、boto3 のクライアントを作るので、毎回読み込み直す
        sys.modules.pop("app", None)
        yield importlib.import_module("app")


class FakeBedrock:
    """converse_stream の偽物。送られた引数を記録し、決めた断片を順に返す。"""

    def __init__(self):
        self.calls = []
        self._chunks = []
        self._usage = {"inputTokens": 12, "outputTokens": 34, "totalTokens": 46}
        self._error = None
        self._fail_after = None

    def reply(self, *chunks):
        self._chunks = list(chunks)

    def fail(self, error, after_chunks=None):
        """after_chunks を指定すると、その数の断片を返したあとで失敗する。"""
        self._error = error
        self._fail_after = after_chunks

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None and self._fail_after is None:
            raise self._error
        return {"stream": self._events()}

    def _events(self):
        yield {"messageStart": {"role": "assistant"}}
        for n, chunk in enumerate(self._chunks):
            if self._fail_after == n:
                raise self._error
            yield {"contentBlockDelta": {"delta": {"text": chunk}, "contentBlockIndex": 0}}
        yield {"contentBlockStop": {"contentBlockIndex": 0}}
        yield {"messageStop": {"stopReason": "end_turn"}}
        yield {"metadata": {"usage": self._usage, "metrics": {"latencyMs": 1}}}


class GoneException(Exception):
    pass


class FakeConnection:
    """API Gateway の管理 API の偽物。WebSocket で送った内容を記録する。"""

    class exceptions:
        GoneException = GoneException

    def __init__(self):
        self.sent = []
        self.gone_after = None

    def post_to_connection(self, ConnectionId, Data):
        if self.gone_after is not None and len(self.sent) >= self.gone_after:
            raise GoneException()
        assert ConnectionId == "conn-1"
        self.sent.append(json.loads(Data))


@pytest.fixture
def bedrock(app, monkeypatch):
    fake = FakeBedrock()
    monkeypatch.setattr(app, "bedrock", fake)
    return fake


@pytest.fixture
def connection(app, monkeypatch):
    fake = FakeConnection()
    monkeypatch.setattr(app, "_management_client", lambda request_context: fake)
    return fake
