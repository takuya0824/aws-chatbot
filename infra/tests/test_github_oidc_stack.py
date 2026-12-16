import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from github_oidc_stack import GitHubOidcStack  # noqa: E402

ACCOUNT = "123456789012"


@pytest.fixture(scope="module")
def template():
    app = cdk.App()
    stack = GitHubOidcStack(
        app, "TestOidcStack", env=cdk.Environment(account=ACCOUNT, region="ap-northeast-1")
    )
    return Template.from_stack(stack)


def test_only_main_branch_of_this_repo_can_assume_role(template):
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": [
                    Match.object_like(
                        {
                            "Action": "sts:AssumeRoleWithWebIdentity",
                            "Condition": {
                                "StringEquals": {
                                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                    "token.actions.githubusercontent.com:sub": "repo:takuya0824/aws-chatbot:ref:refs/heads/main",
                                }
                            },
                        }
                    )
                ]
            }
        },
    )


def test_role_can_only_assume_cdk_bootstrap_roles(template):
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": [
                    {
                        "Action": "sts:AssumeRole",
                        "Effect": "Allow",
                        "Resource": f"arn:aws:iam::{ACCOUNT}:role/cdk-hnb659fds-*",
                    }
                ]
            }
        },
    )
