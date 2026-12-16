from aws_cdk import CfnOutput, Stack, aws_iam as iam
from constructs import Construct

# GitHub Actions が長期のアクセスキーを使わずに AWS へデプロイするためのロール。
# このリポジトリの main ブランチで動くワークフローだけが引き受けられる。
GITHUB_REPO = "takuya0824/aws-chatbot"
# cdk bootstrap が作るロールの名前に付く既定の識別子
CDK_BOOTSTRAP_QUALIFIER = "hnb659fds"


class GitHubOidcStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # OIDC プロバイダーは AWS アカウントに 1 つしか作れない。ほかのプロジェクトで作っているときは、
        # ここで作らずに iam.OidcProviderNative.from_oidc_provider_arn で既存のものを参照する
        provider = iam.OidcProviderNative(
            self,
            "GitHubOidcProvider",
            url="https://token.actions.githubusercontent.com",
            client_ids=["sts.amazonaws.com"],
        )

        role = iam.Role(
            self,
            "DeployRole",
            role_name="aws-chatbot-github-actions",
            assumed_by=iam.OpenIdConnectPrincipal(
                provider,
                conditions={
                    "StringEquals": {
                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                        "token.actions.githubusercontent.com:sub": f"repo:{GITHUB_REPO}:ref:refs/heads/main",
                    }
                },
            ),
        )
        # cdk deploy は、cdk bootstrap が作ったロール（アセットのアップロード・CloudFormation の実行）を
        # 引き受けて作業する。このロール自身には、それらを引き受ける権限だけを渡す
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[
                    f"arn:aws:iam::{self.account}:role/cdk-{CDK_BOOTSTRAP_QUALIFIER}-*"
                ],
            )
        )

        CfnOutput(self, "DeployRoleArn", value=role.role_arn)
