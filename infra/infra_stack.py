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


class ChatbotStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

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
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "TABLE_NAME": table.table_name,
                "MODEL_ID": INFERENCE_PROFILE_ID,
                "METRICS_NAMESPACE": METRICS_NAMESPACE,
            },
        )
        table.grant_read_write_data(chat_fn)
        chat_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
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

        # --- API Gateway (HTTP API — cheaper than REST API) ---
        http_api = apigwv2.HttpApi(
            self,
            "ChatApi",
            cors_preflight=apigwv2.CorsPreflightOptions(
                allow_origins=["*"],
                allow_methods=[
                    apigwv2.CorsHttpMethod.POST,
                    apigwv2.CorsHttpMethod.OPTIONS,
                ],
                allow_headers=["content-type"],
            ),
        )
        http_api.add_routes(
            path="/chat",
            methods=[apigwv2.HttpMethod.POST],
            integration=apigwv2_integrations.HttpLambdaIntegration(
                "ChatIntegration", chat_fn
            ),
        )

        # No auth on this API — throttle the default stage to bound cost.
        cfn_stage = http_api.default_stage.node.default_child
        cfn_stage.default_route_settings = apigwv2.CfnStage.RouteSettingsProperty(
            throttling_burst_limit=20,
            throttling_rate_limit=10,
        )

        # --- S3 + CloudFront: static frontend ---
        site_bucket = s3.Bucket(
            self,
            "FrontendBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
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
        # deploy-time API URL (unknown until the HttpApi is created above).
        s3_deployment.BucketDeployment(
            self,
            "FrontendDeployment",
            sources=[
                s3_deployment.Source.asset("../frontend"),
                s3_deployment.Source.data(
                    "config.js",
                    f"window.API_URL = '{http_api.api_endpoint}/chat';",
                ),
            ],
            destination_bucket=site_bucket,
            distribution=distribution,
            distribution_paths=["/*"],
        )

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

        # 5xx covers Lambda errors and the 502 returned when Bedrock fails.
        server_errors = http_api.metric_server_error(
            statistic="Sum", period=Duration.minutes(5)
        )
        server_error_alarm = server_errors.create_alarm(
            self,
            "ApiServerErrorAlarm",
            alarm_description="The chat API returned 5xx responses",
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        server_error_alarm.add_alarm_action(alarm_action)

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
            ),
            cloudwatch.GraphWidget(
                title="API requests (per 5 minutes)",
                left=[
                    http_api.metric_count(statistic="Sum", period=Duration.minutes(5)),
                    http_api.metric_client_error(statistic="Sum", period=Duration.minutes(5)),
                    server_errors,
                ],
            ),
            cloudwatch.GraphWidget(
                title="Lambda duration (ms)",
                left=[chat_fn.metric_duration(statistic="Average", period=Duration.minutes(5))],
            ),
        )

        CfnOutput(self, "AlarmTopicArn", value=alarm_topic.topic_arn)
        CfnOutput(self, "SiteURL", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "ApiURL", value=f"{http_api.api_endpoint}/chat")
        CfnOutput(self, "TableName", value=table.table_name)
