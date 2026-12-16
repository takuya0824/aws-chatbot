from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as apigwv2_integrations,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cloudwatch_actions,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_logs as logs,
    aws_s3 as s3,
    aws_s3_deployment as s3_deployment,
    aws_sns as sns,
)
from constructs import Construct

# Cheapest current-generation Claude model on Bedrock (Converse API).
# Claude Haiku 4.5 doesn't support on-demand invocation by the bare
# foundation-model ID in ap-northeast-1 — it must be invoked through the
# "JP" geo cross-region inference profile, which routes to Tokyo/Osaka.
BASE_MODEL_ID = "anthropic.claude-haiku-4-5-20251001-v1:0"
INFERENCE_PROFILE_ID = "jp.anthropic.claude-haiku-4-5-20251001-v1:0"
JP_GEO_REGIONS = ["ap-northeast-1", "ap-northeast-3"]

# The Lambda publishes token usage under this namespace (embedded metric format).
METRICS_NAMESPACE = "AwsChatbot"
# Claude Haiku 4.5 list price (USD per million tokens), used only to estimate
# cost for the alarm and dashboard.
INPUT_USD_PER_MTOK = 1.0
OUTPUT_USD_PER_MTOK = 5.0
# Alarm when the estimated Bedrock cost within one hour reaches this amount.
HOURLY_COST_ALARM_USD = 1.0
# SecureString parameter holding the Tavily API key. It is created by hand (the
# key stays out of the repository); web search is off while it does not exist.
# The name must not start with "aws" or "ssm" (reserved by Parameter Store).
TAVILY_API_KEY_PARAMETER = "/bedrock-chatbot/tavily-api-key"


class ChatbotStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Lambda creates its log group on first run unless one is given, and such
        # a log group outlives `cdk destroy`. Create every log group here so that
        # it is deleted with the stack and keeps logs only for a week.
        def log_group(construct_id: str, **props) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                construct_id,
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.DESTROY,
                **props,
            )

        # A Lambda that still writes logs after `cdk destroy` has deleted its log
        # group (a custom resource reports success to CloudFormation, then logs a
        # few last lines) would create the group again. The groups above always
        # exist before the functions run, so the functions never need to create one.
        deny_create_log_group = iam.PolicyStatement(
            effect=iam.Effect.DENY,
            actions=["logs:CreateLogGroup"],
            resources=["*"],
        )

        # --- DynamoDB: conversation history (pay-per-request, auto-expiring) ---
        table = dynamodb.Table(
            self,
            "ChatHistoryTable",
            partition_key=dynamodb.Attribute(
                name="session_id", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp", type=dynamodb.AttributeType.NUMBER
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expire_at",
            removal_policy=RemovalPolicy.DESTROY,
        )

        # --- Lambda: chat handler (Bedrock Converse API + DynamoDB history) ---
        chat_fn = _lambda.Function(
            self,
            "ChatFunction",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="app.handler",
            code=_lambda.Code.from_asset("../backend/lambda"),
            # a reply with web searches makes several model calls
            timeout=Duration.seconds(60),
            memory_size=256,
            log_group=log_group("ChatFunctionLogs"),
            environment={
                "TABLE_NAME": table.table_name,
                "MODEL_ID": INFERENCE_PROFILE_ID,
                "METRICS_NAMESPACE": METRICS_NAMESPACE,
                "TAVILY_API_KEY_PARAMETER": TAVILY_API_KEY_PARAMETER,
            },
        )
        table.grant_read_write_data(chat_fn)
        chat_fn.add_to_role_policy(deny_create_log_group)
        # Decrypting with the AWS managed key (aws/ssm) needs no KMS permission.
        chat_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:aws:ssm:{self.region}:{self.account}:parameter{TAVILY_API_KEY_PARAMETER}"
                ],
            )
        )
        chat_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModelWithResponseStream"],
                resources=[
                    # the inference profile itself, plus every foundation-model
                    # resource it may route the request to (JP geo: Tokyo/Osaka)
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{INFERENCE_PROFILE_ID}",
                    *[
                        f"arn:aws:bedrock:{r}::foundation-model/{BASE_MODEL_ID}"
                        for r in JP_GEO_REGIONS
                    ],
                ],
            )
        )
        # Anthropic models on Bedrock are AWS Marketplace products — the calling
        # principal needs these (non resource-scoped) actions to auto-subscribe
        # on first invocation.
        chat_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "aws-marketplace:ViewSubscriptions",
                    "aws-marketplace:Subscribe",
                ],
                resources=["*"],
            )
        )

        # --- API Gateway (WebSocket API) ---
        # Replies are streamed: the Lambda pushes each chunk from Bedrock to the
        # browser over the WebSocket. Python Lambdas cannot stream an HTTP
        # response natively, so a WebSocket is used instead of an HTTP API.
        def lambda_integration(name: str):
            return apigwv2_integrations.WebSocketLambdaIntegration(name, chat_fn)

        ws_api = apigwv2.WebSocketApi(
            self,
            "ChatApi",
            connect_route_options=apigwv2.WebSocketRouteOptions(
                integration=lambda_integration("ConnectIntegration")
            ),
            disconnect_route_options=apigwv2.WebSocketRouteOptions(
                integration=lambda_integration("DisconnectIntegration")
            ),
        )
        ws_api.add_route(
            "sendMessage", integration=lambda_integration("SendMessageIntegration")
        )
        # No auth on this API — throttle the stage to bound cost.
        ws_stage = apigwv2.WebSocketStage(
            self,
            "ChatStage",
            web_socket_api=ws_api,
            stage_name="prod",
            auto_deploy=True,
            throttle=apigwv2.ThrottleSettings(rate_limit=10, burst_limit=20),
        )
        ws_stage.grant_management_api_access(chat_fn)

        # --- S3 + CloudFront: static frontend ---
        site_bucket = s3.Bucket(
            self,
            "FrontendBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        # The helper Lambda behind auto_delete_objects takes no log group option:
        # name one after the function and create it before the helper first runs.
        auto_delete_handler = self.node.find_child(
            "Custom::S3AutoDeleteObjectsCustomResourceProvider"
        ).node.find_child("Handler")
        auto_delete_logs = log_group(
            "AutoDeleteObjectsLogs", log_group_name=f"/aws/lambda/{auto_delete_handler.ref}"
        )
        site_bucket.node.find_child("AutoDeleteObjectsCustomResource").node.add_dependency(
            auto_delete_logs
        )
        # its role is a plain CloudFormation resource, so add the deny as an inline policy
        self.node.find_child("Custom::S3AutoDeleteObjectsCustomResourceProvider").node.find_child(
            "Role"
        ).add_property_override(
            "Policies",
            [
                {
                    "PolicyName": "DenyCreateLogGroup",
                    "PolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [deny_create_log_group.to_statement_json()],
                    },
                }
            ],
        )

        distribution = cloudfront.Distribution(
            self,
            "FrontendDistribution",
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_200,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            ),
        )

        # Deploy the frontend assets plus a generated config.js carrying the
        # deploy-time WebSocket URL (unknown until the stage is created above).
        frontend_deployment = s3_deployment.BucketDeployment(
            self,
            "FrontendDeployment",
            sources=[
                s3_deployment.Source.asset("../frontend"),
                s3_deployment.Source.data(
                    "config.js",
                    f"window.WS_URL = '{ws_stage.url}';",
                ),
            ],
            destination_bucket=site_bucket,
            distribution=distribution,
            distribution_paths=["/*"],
            log_group=log_group("FrontendDeploymentLogs"),
        )
        frontend_deployment.handler_role.add_to_principal_policy(deny_create_log_group)

        # --- Monitoring: alarms (to an SNS topic) and a dashboard ---
        # The topic has no subscription here so that no e-mail address lives in
        # the repository; subscribe to it once after deploying (see README).
        alarm_topic = sns.Topic(self, "AlarmTopic")
        alarm_action = cloudwatch_actions.SnsAction(alarm_topic)

        def token_metric(name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=METRICS_NAMESPACE,
                metric_name=name,
                statistic="Sum",
                period=Duration.hours(1),
            )

        estimated_cost = cloudwatch.MathExpression(
            expression=(
                f"(input * {INPUT_USD_PER_MTOK} + output * {OUTPUT_USD_PER_MTOK}) / 1000000"
            ),
            using_metrics={
                "input": token_metric("InputTokens"),
                "output": token_metric("OutputTokens"),
            },
            label="Estimated Bedrock cost (USD / hour)",
            period=Duration.hours(1),
        )
        cost_alarm = estimated_cost.create_alarm(
            self,
            "BedrockCostAlarm",
            alarm_description=(
                f"Estimated Bedrock cost reached {HOURLY_COST_ALARM_USD} USD in an hour"
            ),
            threshold=HOURLY_COST_ALARM_USD,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        cost_alarm.add_alarm_action(alarm_action)

        # Bedrock failures are answered over the WebSocket (no Lambda error),
        # so the Lambda reports them as ModelErrors; add unhandled Lambda errors.
        chat_errors = cloudwatch.MathExpression(
            expression="FILL(lambdaErrors, 0) + FILL(modelErrors, 0)",
            using_metrics={
                "lambdaErrors": chat_fn.metric_errors(
                    statistic="Sum", period=Duration.minutes(5)
                ),
                "modelErrors": cloudwatch.Metric(
                    namespace=METRICS_NAMESPACE,
                    metric_name="ModelErrors",
                    statistic="Sum",
                    period=Duration.minutes(5),
                ),
            },
            label="Chat errors (Lambda + Bedrock)",
            period=Duration.minutes(5),
        )
        chat_error_alarm = chat_errors.create_alarm(
            self,
            "ChatErrorAlarm",
            alarm_description="The Lambda failed or Bedrock could not answer",
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        chat_error_alarm.add_alarm_action(alarm_action)

        dashboard = cloudwatch.Dashboard(self, "Dashboard", dashboard_name="aws-chatbot")
        dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Estimated Bedrock cost (USD / hour)",
                left=[estimated_cost],
                left_annotations=[cost_alarm.to_annotation()],
            ),
            cloudwatch.GraphWidget(
                title="Tokens (per hour)",
                left=[token_metric("InputTokens"), token_metric("OutputTokens")],
                right=[token_metric("WebSearches")],
            ),
            cloudwatch.GraphWidget(
                title="WebSocket (per 5 minutes)",
                left=[
                    ws_stage.metric(name, statistic="Sum", period=Duration.minutes(5))
                    for name in ("ConnectCount", "MessageCount", "ClientError")
                ]
                + [chat_errors],
            ),
            cloudwatch.GraphWidget(
                title="Lambda duration (ms)",
                left=[chat_fn.metric_duration(statistic="Average", period=Duration.minutes(5))],
            ),
        )

        CfnOutput(self, "AlarmTopicArn", value=alarm_topic.topic_arn)
        CfnOutput(self, "SiteURL", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "WebSocketURL", value=ws_stage.url)
        CfnOutput(self, "TableName", value=table.table_name)
