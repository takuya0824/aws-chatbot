import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from infra_stack import (  # noqa: E402
    BASE_MODEL_ID,
    HOURLY_COST_ALARM_USD,
    INFERENCE_PROFILE_ID,
    METRICS_NAMESPACE,
    ChatbotStack,
)

ACCOUNT = "123456789012"
REGION = "ap-northeast-1"


@pytest.fixture(scope="module")
def template():
    app = cdk.App()
    stack = ChatbotStack(
        app, "TestStack", env=cdk.Environment(account=ACCOUNT, region=REGION)
    )
    return Template.from_stack(stack)


def test_lambda_uses_inference_profile(template):
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Handler": "app.handler",
            "Timeout": 30,
            "MemorySize": 256,
            "Environment": {
                "Variables": {"TABLE_NAME": Match.any_value(), "MODEL_ID": INFERENCE_PROFILE_ID}
            },
        },
    )


def test_bedrock_permission_is_limited_to_the_model(template):
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        {
                            "Action": "bedrock:InvokeModelWithResponseStream",
                            "Effect": "Allow",
                            "Resource": [
                                f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{INFERENCE_PROFILE_ID}",
                                f"arn:aws:bedrock:ap-northeast-1::foundation-model/{BASE_MODEL_ID}",
                                f"arn:aws:bedrock:ap-northeast-3::foundation-model/{BASE_MODEL_ID}",
                            ],
                        }
                    ]
                )
            }
        },
    )


def test_websocket_api_routes_to_lambda(template):
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Api",
        {"ProtocolType": "WEBSOCKET", "RouteSelectionExpression": "$request.body.action"},
    )
    for route in ("$connect", "$disconnect", "sendMessage"):
        template.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": route})


def test_api_is_throttled(template):
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {
            "StageName": "prod",
            "DefaultRouteSettings": {"ThrottlingBurstLimit": 20, "ThrottlingRateLimit": 10},
        },
    )


def test_lambda_can_reply_over_the_websocket(template):
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [Match.object_like({"Action": "execute-api:ManageConnections", "Effect": "Allow"})]
                )
            }
        },
    )


def test_history_table_expires_items(template):
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "BillingMode": "PAY_PER_REQUEST",
            "TimeToLiveSpecification": {"AttributeName": "expire_at", "Enabled": True},
        },
    )


def test_frontend_bucket_is_private(template):
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )


def test_lambda_publishes_metrics_to_namespace(template):
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Environment": {"Variables": Match.object_like({"METRICS_NAMESPACE": METRICS_NAMESPACE})}},
    )


def test_cost_alarm_estimates_bedrock_cost_from_tokens(template):
    template.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {
            "Threshold": HOURLY_COST_ALARM_USD,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching",
            "AlarmActions": [{"Ref": Match.string_like_regexp("^AlarmTopic")}],
            "Metrics": Match.array_with(
                [
                    Match.object_like(
                        {
                            "MetricStat": Match.object_like(
                                {
                                    "Metric": Match.object_like(
                                        {"Namespace": METRICS_NAMESPACE, "MetricName": "InputTokens"}
                                    ),
                                    "Period": 3600,
                                    "Stat": "Sum",
                                }
                            )
                        }
                    )
                ]
            ),
        },
    )


def test_chat_error_alarm_counts_lambda_and_model_errors(template):
    template.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {
            "Threshold": 1,
            "AlarmActions": [{"Ref": Match.string_like_regexp("^AlarmTopic")}],
            "Metrics": Match.array_with(
                [
                    Match.object_like({"Expression": "FILL(lambdaErrors, 0) + FILL(modelErrors, 0)"}),
                    Match.object_like(
                        {
                            "Id": "modelErrors",
                            "MetricStat": Match.object_like(
                                {
                                    "Metric": Match.object_like(
                                        {"Namespace": METRICS_NAMESPACE, "MetricName": "ModelErrors"}
                                    )
                                }
                            ),
                        }
                    ),
                ]
            ),
        },
    )


def test_alarm_topic_has_no_subscription_in_code(template):
    template.resource_count_is("AWS::SNS::Topic", 1)
    template.resource_count_is("AWS::SNS::Subscription", 0)
