import importlib
import sys
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber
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


@pytest.fixture
def bedrock(app):
    """Bedrock の呼び出しを Stubber で差し替え、送った内容を検証する。"""
    with Stubber(app.bedrock) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()
