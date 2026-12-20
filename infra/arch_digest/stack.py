"""ArchDigest infrastructure as code.

Everything the agent needs, in one stack:
Scheduler (Sat 09:00) -> Lambda -> DynamoDB / Bedrock (or Gemini) -> SNS email,
plus a failure alarm so nothing breaks silently.
"""

from pathlib import Path

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_scheduler as scheduler,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
)
from constructs import Construct

AGENT_DIR = Path(__file__).resolve().parents[2] / "agent"

BEDROCK_MODEL_ID = "us.amazon.nova-lite-v1:0"   # cross-region inference profile
GEMINI_PARAM_NAME = "/arch-digest/gemini-api-key"


class ArchDigestStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        notification_email: str | None,
        llm_provider: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        if not notification_email:
            raise ValueError(
                "Pass your email: cdk deploy -c notification_email=you@example.com"
            )
        if llm_provider not in ("bedrock", "gemini"):
            raise ValueError("llm_provider must be 'bedrock' or 'gemini'")

        # ---------- Memory: seen items (TTL) + ideas archive ----------
        table = dynamodb.Table(
            self,
            "Memory",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=False
            ),
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ---------- Notifications ----------
        topic = sns.Topic(self, "Notifications", display_name="ArchDigest")
        topic.add_subscription(subs.EmailSubscription(notification_email))

        # ---------- The agent ----------
        log_group = logs.LogGroup(
            self,
            "AgentLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        fn = lambda_.Function(
            self,
            "Agent",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="lambda_function.lambda_handler",
            code=lambda_.Code.from_asset(str(AGENT_DIR)),
            memory_size=256,
            timeout=Duration.minutes(3),
            reserved_concurrent_executions=1,   # one run at a time, caps runaway cost
            log_group=log_group,
            environment={
                "TABLE_NAME": table.table_name,
                "SNS_TOPIC_ARN": topic.topic_arn,
                "LLM_PROVIDER": llm_provider,
                "BEDROCK_MODEL_ID": BEDROCK_MODEL_ID,
                "GEMINI_PARAM_NAME": GEMINI_PARAM_NAME,
            },
        )

        # ---------- Least-privilege permissions ----------
        # Only the DynamoDB actions the code uses (not grant_read_write_data).
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:Query",
                    "dynamodb:BatchWriteItem",
                ],
                resources=[table.table_arn],
            )
        )
        topic.grant_publish(fn)

        if llm_provider == "bedrock":
            # A cross-region inference profile needs permission on the profile
            # and on the foundation model in each region it may route to.
            fn.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["bedrock:InvokeModel"],
                    resources=[
                        f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{BEDROCK_MODEL_ID}",
                        "arn:aws:bedrock:*::foundation-model/amazon.nova-lite-v1:0",
                    ],
                )
            )
        else:
            # The Gemini key stays a SecureString created by hand,
            # so the secret never appears in code or CloudFormation.
            fn.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["ssm:GetParameter"],
                    resources=[
                        f"arn:aws:ssm:{self.region}:{self.account}:parameter{GEMINI_PARAM_NAME}"
                    ],
                )
            )

        # ---------- Schedule: every Saturday 09:00 Israel time ----------
        scheduler_role = iam.Role(
            self,
            "SchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        fn.grant_invoke(scheduler_role)

        scheduler.CfnSchedule(
            self,
            "Schedule",
            schedule_expression="cron(0 9 ? * 7 *)",
            schedule_expression_timezone="Asia/Jerusalem",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF"
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=fn.function_arn,
                role_arn=scheduler_role.role_arn,
                # A failed run alarms instead of retrying, so no duplicate emails.
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_retry_attempts=0
                ),
            ),
        )

        # ---------- Failure alarm ----------
        alarm = cloudwatch.Alarm(
            self,
            "AgentErrors",
            alarm_description="ArchDigest run failed. Check the agent's CloudWatch logs.",
            metric=fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alarm.add_alarm_action(cw_actions.SnsAction(topic))
