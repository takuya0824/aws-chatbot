#!/usr/bin/env python3
import os

import aws_cdk as cdk

from github_oidc_stack import GitHubOidcStack
from infra_stack import ChatbotStack

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "ap-northeast-1"),
)

ChatbotStack(app, "AwsChatbotStack", env=env)
# GitHub Actions からデプロイするためのロール。手元から 1 回だけデプロイする
GitHubOidcStack(app, "AwsChatbotGitHubOidcStack", env=env)

app.synth()
