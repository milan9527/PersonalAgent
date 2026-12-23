"""Deploy EventBridge Scheduler and its private Lambda routine executor."""
import time

from botocore.exceptions import ClientError


def provision(d, image, runtime, release, db_host, password_arn, subnets, task_sg, auth):
    from aws import lookup, policy, statement
    from identity import workload

    name = d.name + "-routines"
    service = d.client("scheduler")
    function = d.client("lambda")
    logs = d.client("logs")
    group = "/aws/lambda/" + name
    partition = d.client("sts").meta.partition
    arn = f"arn:{partition}:lambda:{d.region}:{d.account}:function:{name}"
    schedule_group = f"arn:{partition}:scheduler:{d.region}:{d.account}:schedule-group/{name}"
    schedule_arn = f"arn:{partition}:scheduler:{d.region}:{d.account}:schedule/{name}/*"
    lookup(service.create_schedule_group,["ConflictException"],Name=name,Tags=d.tag)
    lookup(logs.create_log_group,["ResourceAlreadyExistsException"],logGroupName=group)
    logs.put_retention_policy(logGroupName=group,retentionInDays=14)
    mail = f"arn:{partition}:secretsmanager:{d.region}:{d.account}:secret:{d.name}/mail/*"
    jwt_env, jwt_policy = workload(d,auth,"routine-worker")
    existing = lookup(function.get_function,["ResourceNotFoundException"],FunctionName=name)
    previous_env = existing["Configuration"].get("Environment",{}).get("Variables",{}) if existing else {}
    legacy = previous_env.get("RUNTIME_ARN") if not previous_env.get("RUNTIME_TOKEN_PROVIDER") else None
    legacy_grant = [statement(["bedrock-agentcore:InvokeAgentRuntime"],[legacy,legacy+"/runtime-endpoint/DEFAULT"])] if legacy else []
    worker_rules = [
        statement(["ec2:CreateNetworkInterface","ec2:DescribeNetworkInterfaces","ec2:DescribeSubnets",
                   "ec2:DeleteNetworkInterface","ec2:AssignPrivateIpAddresses","ec2:UnassignPrivateIpAddresses"],"*"),
        statement(["logs:CreateLogStream","logs:PutLogEvents"],f"arn:{partition}:logs:{d.region}:{d.account}:log-group:{group}:*"),
        *jwt_policy,
        statement(["xray:PutTraceSegments"],"*"),
        statement(["secretsmanager:GetSecretValue"],[password_arn,mail]),
        statement(["secretsmanager:CreateSecret","secretsmanager:DescribeSecret","secretsmanager:RestoreSecret",
                   "secretsmanager:PutSecretValue"],mail),
        statement(["scheduler:DeleteSchedule"],schedule_arn)]
    lambda_role = d.role("routine-worker","lambda.amazonaws.com",worker_rules+legacy_grant,trust_condition={})
    execution_role = d.role("routine-scheduler","scheduler.amazonaws.com",[
        statement(["lambda:InvokeFunction"],arn)],
        trust_condition={"StringEquals":{"aws:SourceAccount":d.account},"ArnEquals":{"aws:SourceArn":schedule_group}})
    env={"ROUTINE_SCHEDULE_GROUP":name,"ROUTINE_FUNCTION_ARN":arn,"ROUTINE_SCHEDULER_ROLE":execution_role}
    config={"Role":lambda_role,"Timeout":880,"MemorySize":512,
            "VpcConfig":{"SubnetIds":subnets,"SecurityGroupIds":[task_sg]},
            "ImageConfig":{"EntryPoint":["/usr/local/bin/python","-m","awslambdaric"],
                           "Command":["backend.routines.handle_event"],"WorkingDirectory":"/app"},
            "Environment":{"Variables":{**env,**jwt_env,"DB_HOST":db_host,"DB_APP_SECRET_ARN":password_arn,
                        "MAIL_SECRET_PREFIX":d.name+"/mail","RUNTIME_ARN":runtime,"RUNTIME_RELEASE":release,
                        "PYTHONUNBUFFERED":"1"}}}
    if not existing:
        for attempt in range(10):
            try:
                function.create_function(FunctionName=name,PackageType="Image",Code={"ImageUri":image},
                    Architectures=["arm64"],Tags={"Application":d.name},**config)
                break
            except ClientError as exc:
                if (attempt==9 or exc.response["Error"]["Code"]!="InvalidParameterValueException"
                        or "role" not in exc.response["Error"]["Message"].lower()):
                    raise
                time.sleep(4)
        function.get_waiter("function_active_v2").wait(FunctionName=name)
    else:
        current=existing["Configuration"]
        comparable={**current,"ImageConfig":current.get("ImageConfigResponse",{}).get("ImageConfig"),
            "VpcConfig":{k:sorted(current.get("VpcConfig",{}).get(k,[])) for k in config["VpcConfig"]}}
        ordered={**config,"VpcConfig":{k:sorted(v) for k,v in config["VpcConfig"].items()}}
        if existing["Code"]["ImageUri"]!=image:
            function.update_function_code(FunctionName=name,ImageUri=image)
            function.get_waiter("function_updated_v2").wait(FunctionName=name)
        if any(comparable.get(k)!=v for k,v in ordered.items()):
            function.update_function_configuration(FunctionName=name,**config)
            function.get_waiter("function_updated_v2").wait(FunctionName=name)
    if legacy_grant:
        d.iam.put_role_policy(RoleName=d.name+"-routine-worker",PolicyName="application",PolicyDocument=policy(*worker_rules))
    return env,[
        statement(["scheduler:CreateSchedule","scheduler:GetSchedule","scheduler:DeleteSchedule"],schedule_arn),
        statement(["iam:PassRole"],execution_role)|{"Condition":{"StringEquals":{"iam:PassedToService":"scheduler.amazonaws.com"}}},
        statement(["lambda:InvokeFunction"],arn)]


def migrate(d, spec, network):
    """Backfill once the old service tasks have stopped claiming due rows."""
    import copy
    clone=copy.deepcopy(spec)
    clone["family"]=d.name+"-routine-registration"
    container=clone["containerDefinitions"][0]
    container["command"]=["python","-m","backend.routines"]
    container.pop("portMappings",None)
    rev=d.ecs.register_task_definition(**clone)["taskDefinition"]["taskDefinitionArn"]
    try:
        result=d.ecs.run_task(cluster=d.name,taskDefinition=rev,launchType="FARGATE",networkConfiguration=network)
        if not result["tasks"]:
            raise RuntimeError("Could not launch Scheduler backfill")
        task=result["tasks"][0]["taskArn"]
        d.ecs.get_waiter("tasks_stopped").wait(cluster=d.name,tasks=[task],WaiterConfig={"Delay":5,"MaxAttempts":120})
        state=d.ecs.describe_tasks(cluster=d.name,tasks=[task])["tasks"][0]
        if state["containers"][0].get("exitCode")!=0:
            raise RuntimeError("Scheduler backfill failed; see /ecs/"+d.name+" log stream for "+task.split("/")[-1])
    finally:
        d.ecs.deregister_task_definition(taskDefinition=rev)
        d.ecs.delete_task_definitions(taskDefinitions=[rev])
