import json
import os
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key

TABLE_NAME = os.environ["TABLE_NAME"]
MODEL_ID = os.environ["MODEL_ID"]
METRICS_NAMESPACE = os.environ["METRICS_NAMESPACE"]

HISTORY_TURNS = 10  # number of past user+assistant turns kept as context
TTL_SECONDS = 60 * 60 * 24  # conversation history expires after 1 day
MAX_MESSAGE_CHARS = 2000  # the API is unauthenticated: cap the input tokens per request

SYSTEM_PROMPT = (
    "You are a friendly, concise assistant. Keep answers short unless the "
    "user asks for more detail."
)

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
bedrock = boto3.client("bedrock-runtime")


def _management_client(request_context: dict):
    # replies go back over the WebSocket through the API Gateway management API
    return boto3.client(
        "apigatewaymanagementapi",
        endpoint_url=f"https://{request_context['domainName']}/{request_context['stage']}",
    )


def _load_history(session_id: str) -> list[dict]:
    result = table.query(
        KeyConditionExpression=Key("session_id").eq(session_id),
        ScanIndexForward=False,
        Limit=HISTORY_TURNS * 2,
    )
    return [
        {"role": item["role"], "content": [{"text": item["text"]}]}
        for item in reversed(result.get("Items", []))
    ]


def _save_turn(session_id: str, role: str, text: str, offset_ms: int) -> None:
    now = time.time()
    table.put_item(
        Item={
            "session_id": session_id,
            "timestamp": int(now * 1000) + offset_ms,
            "role": role,
            "text": text,
            "expire_at": int(now) + TTL_SECONDS,
        }
    )


def _put_metrics(**values: int) -> None:
    # CloudWatch embedded metric format: Lambda writes this log line and
    # CloudWatch turns it into metrics, so no extra API call is needed
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": METRICS_NAMESPACE,
                            "Dimensions": [[]],
                            "Metrics": [
                                {"Name": name, "Unit": "Count"} for name in values
                            ],
                        }
                    ],
                },
                **values,
            }
        )
    )


def _stream_reply(messages: list[dict], send) -> tuple[str, dict]:
    """Calls Bedrock with streaming and forwards each text chunk to the client."""
    result = bedrock.converse_stream(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM_PROMPT}],
        messages=messages,
        inferenceConfig={"maxTokens": 1024, "temperature": 0.7},
    )
    chunks = []
    usage = {}
    for event in result["stream"]:
        if "contentBlockDelta" in event:
            text = event["contentBlockDelta"]["delta"].get("text", "")
            if text:
                chunks.append(text)
                send({"type": "delta", "text": text})
        elif "metadata" in event:
            usage = event["metadata"]["usage"]
    return "".join(chunks), usage


class _ClientGone(Exception):
    """The browser closed the WebSocket before the reply was finished."""


def _handle_message(raw_body: str | None, send) -> None:
    try:
        body = json.loads(raw_body or "{}")
    except json.JSONDecodeError:
        send({"type": "error", "error": "invalid JSON body"})
        return

    user_message = (body.get("message") or "").strip()
    if not user_message:
        send({"type": "error", "error": "message is required"})
        return
    if len(user_message) > MAX_MESSAGE_CHARS:
        send(
            {
                "type": "error",
                "error": f"message must be at most {MAX_MESSAGE_CHARS} characters",
            }
        )
        return

    session_id = body.get("session_id") or str(uuid.uuid4())

    history = _load_history(session_id)
    messages = history + [{"role": "user", "content": [{"text": user_message}]}]

    try:
        reply, usage = _stream_reply(messages, send)
    except _ClientGone:
        raise
    except Exception as exc:
        # keep the details in the log only; the API is public
        print(f"model invocation failed: {exc!r}")
        _put_metrics(ModelErrors=1)
        send({"type": "error", "error": "model invocation failed"})
        return

    _put_metrics(InputTokens=usage["inputTokens"], OutputTokens=usage["outputTokens"])

    # offset_ms keeps the user/assistant pair ordered under the same millisecond
    _save_turn(session_id, "user", user_message, offset_ms=0)
    _save_turn(session_id, "assistant", reply, offset_ms=1)

    send({"type": "done", "session_id": session_id})


def handler(event, context):
    request_context = event["requestContext"]
    if request_context["routeKey"] in ("$connect", "$disconnect"):
        return {"statusCode": 200}

    client = _management_client(request_context)

    def send(payload: dict) -> None:
        try:
            client.post_to_connection(
                ConnectionId=request_context["connectionId"],
                Data=json.dumps(payload, ensure_ascii=False).encode(),
            )
        except client.exceptions.GoneException as exc:
            raise _ClientGone from exc

    try:
        _handle_message(event.get("body"), send)
    except _ClientGone:
        pass  # nobody is listening any more; the partial reply is not saved
    return {"statusCode": 200}
