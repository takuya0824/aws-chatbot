import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from infra_stack import BASE_MODEL_ID, INFERENCE_PROFILE_ID, ChatbotStack  # noqa: E402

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
                            "Action": "bedrock:InvokeModel",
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


def test_api_is_throttled(template):
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {"DefaultRouteSettings": {"ThrottlingBurstLimit": 20, "ThrottlingRateLimit": 10}},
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
