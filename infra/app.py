#!/usr/bin/env python3
import aws_cdk as cdk

from arch_digest.stack import ArchDigestStack

app = cdk.App()

ArchDigestStack(
    app,
    "ArchDigest",
    notification_email=app.node.try_get_context("notification_email"),
    llm_provider=app.node.try_get_context("llm_provider") or "bedrock",
    monthly_budget_usd=float(app.node.try_get_context("monthly_budget_usd") or 1),
    env=cdk.Environment(region="us-east-1"),
)

app.synth()
