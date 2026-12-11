"""Daily 9:00 AM Pakistan time (04:00 UTC): EventBridge invokes the Lambda with {"pakka_job": "morning"}.

Run from the repo root:  AWS_PROFILE=invariant python deploy/schedule_morning.py
Ayesha then ASKS each owner about buyers whose reminder day has come; nothing is sent without a yes.
"""
import json
import sys

import boto3

REGION, FN, RULE = "ap-southeast-2", "pakka-app", "pakka-morning-reminders"


def main() -> int:
    ev, lam = boto3.client("events", region_name=REGION), boto3.client("lambda", region_name=REGION)
    fn_arn = lam.get_function(FunctionName=FN)["Configuration"]["FunctionArn"]
    rule_arn = ev.put_rule(Name=RULE, ScheduleExpression="cron(0 4 * * ? *)", State="ENABLED",
                           Description="Pakka Hisaab: 9 AM PKT reminder check (asks the owner)")["RuleArn"]
    ev.put_targets(Rule=RULE, Targets=[{"Id": "pakka-app", "Arn": fn_arn, "Input": json.dumps({"pakka_job": "morning"})}])
    try:
        lam.add_permission(FunctionName=FN, StatementId="eventbridge-morning", Action="lambda:InvokeFunction",
                           Principal="events.amazonaws.com", SourceArn=rule_arn)
    except lam.exceptions.ResourceConflictException:
        pass  # already allowed
    print("scheduled:", RULE, "cron(0 4 * * ? *) = 9:00 PKT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
