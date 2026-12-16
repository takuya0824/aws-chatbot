import json
import os
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

TABLE_NAME = os.environ["TABLE_NAME"]
MODEL_ID = os.environ["MODEL_ID"]
METRICS_NAMESPACE = os.environ["METRICS_NAMESPACE"]
# SSM parameter holding the Tavily API key; web search is off while it is missing
TAVILY_API_KEY_PARAMETER = os.environ["TAVILY_API_KEY_PARAMETER"]

HISTORY_TURNS = 10  # number of past user+assistant turns kept as context
TTL_SECONDS = 60 * 60 * 24  # conversation history expires after 1 day
MAX_MESSAGE_CHARS = 2000  # the API is unauthenticated: cap the input tokens per request
MAX_SEARCHES = 3  # web searches per message (each one uses a Tavily credit)
SEARCH_RESULTS = 5
# Send at most one text message per interval instead of one per token: each
# message is an API call, and one per token made long replies time out.
STREAM_FLUSH_SECONDS = 0.2
JST = timezone(timedelta(hours=9))

SYSTEM_PROMPT = (
    "You are a friendly, concise assistant. Keep answers short unless the "
    "user asks for more detail."
)

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
bedrock = boto3.client("bedrock-runtime")
ssm = boto3.client("ssm")

WEB_SEARCH_TOOL = {
    "toolSpec": {
        "name": "web_search",
        "description": (
            "Search the web for up-to-date information. Use it before answering "
            "about people, groups, organizations, products, prices, events, news "
            "or anything else that may have changed recently."
        ),
        "inputSchema": {
            "json": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The search query"}
                },
                "required": ["query"],
            }
        },
    }
}

_api_key_cache: dict[str, str] = {}


def _tavily_api_key() -> str | None:
    """Reads the key once per Lambda container; None turns web search off.

    A missing key is not cached, so a key added later is used right away.
    """
    if "key" not in _api_key_cache:
        try:
            parameter = ssm.get_parameter(Name=TAVILY_API_KEY_PARAMETER, WithDecryption=True)
        except ssm.exceptions.ParameterNotFound:
            return None
        _api_key_cache["key"] = parameter["Parameter"]["Value"]
    return _api_key_cache["key"]


def _web_search(query: str, api_key: str) -> str:
    request = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps({"query": query, "max_results": SEARCH_RESULTS}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        results = json.load(response)["results"]
    return "\n\n".join(f"{r['title']}\n{r['url']}\n{r['content']}" for r in results)


def _system_prompt(search_enabled: bool) -> str:
    prompt = f"{SYSTEM_PROMPT} Today is {datetime.now(JST):%Y-%m-%d} (JST)."
    if search_enabled:
        prompt += (
            " Your knowledge has a cutoff and may be out of date. Do not answer "
            "questions about the current state of people, groups, organizations, "
            "products, prices or events from memory: use web_search first."
            " When you use web search results, list the URLs you relied on."
        )
    return prompt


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


def _read_stream(stream, send) -> tuple[list[dict], str, dict]:
    """Forwards text chunks to the client and rebuilds the assistant message."""
    blocks: dict[int, dict] = {}
    stop_reason = ""
    usage = {}
    unsent = ""
    last_sent: float | None = None  # None: nothing sent yet, so send at once

    def flush() -> None:
        nonlocal unsent, last_sent
        if unsent:
            send({"type": "delta", "text": unsent})
            unsent = ""
            last_sent = time.monotonic()

    for event in stream:
        if "contentBlockStart" in event:
            start = event["contentBlockStart"]
            tool_use = start["start"].get("toolUse")
            if tool_use:
                blocks[start["contentBlockIndex"]] = {
                    "toolUse": {**tool_use, "input": ""}
                }
        elif "contentBlockDelta" in event:
            delta = event["contentBlockDelta"]
            index = delta["contentBlockIndex"]
            if "text" in delta["delta"]:
                text = delta["delta"]["text"]
                blocks.setdefault(index, {"text": ""})["text"] += text
                unsent += text
                if last_sent is None or time.monotonic() - last_sent >= STREAM_FLUSH_SECONDS:
                    flush()
            elif "toolUse" in delta["delta"]:
                blocks[index]["toolUse"]["input"] += delta["delta"]["toolUse"]["input"]
        elif "messageStop" in event:
            stop_reason = event["messageStop"]["stopReason"]
        elif "metadata" in event:
            usage = event["metadata"]["usage"]
    flush()

    content = []
    for index in sorted(blocks):
        block = blocks[index]
        if "toolUse" in block:
            block["toolUse"]["input"] = json.loads(block["toolUse"]["input"] or "{}")
        elif not block["text"]:
            continue  # Bedrock rejects empty text blocks in the next request
        content.append(block)
    return content, stop_reason, usage


def _search_results(tool_uses: list[dict], api_key: str, searches_left: int, send) -> list[dict]:
    results = []
    for tool_use in tool_uses:
        query = tool_use["input"].get("query", "")
        if searches_left <= 0:
            text, status = "Search limit reached. Answer with what you have.", "error"
        else:
            searches_left -= 1
            send({"type": "status", "text": f"「{query}」を検索しています"})
            try:
                text, status = _web_search(query, api_key), "success"
            except Exception as exc:
                print(f"web search failed: {exc!r}")
                text, status = "The search failed.", "error"
        results.append(
            {
                "toolResult": {
                    "toolUseId": tool_use["toolUseId"],
                    "content": [{"text": text}],
                    "status": status,
                }
            }
        )
    return results


def _stream_reply(messages: list[dict], send) -> tuple[str, dict]:
    """Streams the reply to the client, running web searches the model asks for.

    Returns the reply text and the usage summed over every model call.
    """
    api_key = _tavily_api_key()
    conversation = list(messages)
    reply = []
    totals = {"inputTokens": 0, "outputTokens": 0, "webSearches": 0}
    # one model call per search, plus the final answer and one call that is
    # told the limit has been reached
    for _ in range(MAX_SEARCHES + 2):
        request = {
            "modelId": MODEL_ID,
            "system": [{"text": _system_prompt(api_key is not None)}],
            "messages": conversation,
            "inferenceConfig": {"maxTokens": 1024, "temperature": 0.7},
        }
        if api_key is not None:
            request["toolConfig"] = {"tools": [WEB_SEARCH_TOOL]}
        result = bedrock.converse_stream(**request)
        content, stop_reason, usage = _read_stream(result["stream"], send)
        totals["inputTokens"] += usage.get("inputTokens", 0)
        totals["outputTokens"] += usage.get("outputTokens", 0)
        reply += [block["text"] for block in content if "text" in block]

        tool_uses = [block["toolUse"] for block in content if "toolUse" in block]
        if stop_reason != "tool_use" or not tool_uses:
            break
        searches_left = MAX_SEARCHES - totals["webSearches"]
        conversation += [
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": _search_results(tool_uses, api_key, searches_left, send),
            },
        ]
        totals["webSearches"] += min(len(tool_uses), max(searches_left, 0))
    return "".join(reply), totals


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

    _put_metrics(
        InputTokens=usage["inputTokens"],
        OutputTokens=usage["outputTokens"],
        WebSearches=usage["webSearches"],
    )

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
