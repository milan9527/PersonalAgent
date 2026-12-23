"""Build and deploy the personal assistant using AWS service APIs directly."""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from storage import prepare, gateway, stream_gateway
import timers

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BEDROCK_MODEL = "us.openai.gpt-6.2-sol"


def lookup(call, missing, **kwargs):
    try:
        return call(**kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in missing:
            raise
        return None


def website_certificate(acm, domains, preferred=None):
    """Select an issued CloudFront-region certificate that covers every alias."""
    options = ([preferred] if preferred else []) + [
        cert["CertificateArn"] for page in acm.get_paginator("list_certificates").paginate(
            CertificateStatuses=["ISSUED"], Includes={"keyTypes":["RSA_2048","RSA_3072","RSA_4096","EC_prime256v1"]})
        for cert in page["CertificateSummaryList"]
        if any(domain in cert.get("SubjectAlternativeNameSummaries", []) or
               "*."+domain.partition(".")[2] in cert.get("SubjectAlternativeNameSummaries", []) for domain in domains)
        or cert.get("HasAdditionalSubjectAlternativeNames")]
    for arn in dict.fromkeys(options):
        cert = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        names = {name.lower() for name in cert["SubjectAlternativeNames"]}
        if cert["Status"]=="ISSUED" and all(domain in names or "*."+domain.partition(".")[2] in names for domain in domains):
            return {"ACMCertificateArn":arn,"SSLSupportMethod":"sni-only","MinimumProtocolVersion":"TLSv1.2_2021"}
    raise ValueError("No issued us-east-1 ACM certificate covers " + ", ".join(domains))


def distribution_update(current, desired):
    """Keep CloudFront's required update fields and unmodified origin settings."""
    updated = current.copy()
    for key, value in desired.items():
        previous = current.get(key)
        if isinstance(value, dict) and isinstance(previous, dict) and key != "ViewerCertificate":
            value = distribution_update(previous, value)
        elif key == "Items" and value and isinstance(value[0], dict):
            identity = next((k for k in ("Id", "PathPattern") if k in value[0]), None)
            if identity:
                existing = {item[identity]:item for item in (previous or [])}
                value = [distribution_update(existing.get(item[identity], {}), item) for item in value]
        updated[key] = value
    return updated


def wait_state(read, complete, failed, timeout=1200):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = read()
        if status in complete:
            return
        if status in failed:
            raise RuntimeError(f"Resource entered {status}")
        time.sleep(6)
    raise TimeoutError("AWS resource did not become ready")


def statement(actions, resources):
    return {"Effect": "Allow", "Action": actions, "Resource": resources}


def policy(*statements):
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


class Deployment:
    def __init__(self, args):
        self.args = args
        self.name = args.name
        self.region = args.region
        self.storage = {}
        session = boto3.Session(region_name=args.region)
        self.client = session.client
        self.account = self.client("sts").get_caller_identity()["Account"]
        self.tag = [{"Key": "Application", "Value": self.name}]
        self.ec2 = self.client("ec2")
        self.cf = self.client("cloudfront")
        self.control = self.client("bedrock-agentcore-control")
        self.ecs = self.client("ecs")
        self.elb = self.client("elbv2")
        self.iam = self.client("iam")
        self.bucket = f"{self.name}-{self.account}-{self.region}"

    def network(self):
        args, ec2 = self.args, self.ec2
        if args.vpc_id:
            self.vpc = args.vpc_id
        else:
            vpcs = ec2.describe_vpcs(Filters=[{"Name": "is-default", "Values": ["true"]}])["Vpcs"]
            if not vpcs:
                raise ValueError("Supply --vpc-id and the ALB and task subnet IDs.")
            self.vpc = vpcs[0]["VpcId"]
        filters = [{"Name": "vpc-id", "Values": [self.vpc]}]
        subnets = ec2.describe_subnets(Filters=filters)["Subnets"]
        by_id = {x["SubnetId"]: x for x in subnets}
        defaults = [x["SubnetId"] for x in subnets if x.get("DefaultForAz")]
        self.alb_subnets = args.alb_subnets or defaults
        alb_zones = {by_id[x]["AvailabilityZone"] for x in self.alb_subnets if x in by_id}
        self.task_subnets = args.task_subnets or (self.alb_subnets if args.private_tasks else
            [x for x in defaults if by_id[x]["AvailabilityZone"] in alb_zones])
        if not self.task_subnets or not set(self.task_subnets + self.alb_subnets) <= by_id.keys():
            raise ValueError("Select subnets from the specified VPC.")
        if any(by_id[x]["AvailabilityZone"] not in alb_zones for x in self.task_subnets):
            raise ValueError("ECS task subnets must be in availability zones enabled on the ALB.")
        if len({by_id[x]["AvailabilityZone"] for x in self.alb_subnets}) != len(self.alb_subnets) or len(self.alb_subnets) < 2:
            raise ValueError("Select exactly one ALB subnet per AZ in at least two AZs.")

    def role(self, suffix, principal, rules, *, trust_condition=None):
        name = self.name + "-" + suffix
        result = lookup(self.iam.get_role, ["NoSuchEntity"], RoleName=name)
        if not result:
            trust = {"Effect": "Allow", "Principal": {"Service": principal}, "Action": "sts:AssumeRole"}
            condition = {"StringEquals": {"aws:SourceAccount": self.account}} if trust_condition is None else trust_condition
            if condition:
                trust["Condition"] = condition
            result = self.iam.create_role(RoleName=name, AssumeRolePolicyDocument=policy(trust), Tags=self.tag)
        self.iam.put_role_policy(RoleName=name, PolicyName="application", PolicyDocument=policy(*rules))
        return result["Role"]["Arn"]

    def image(self, component, dockerfile, files):
        ecr = self.client("ecr")
        repo = self.name + "/" + component
        found = lookup(ecr.describe_repositories, ["RepositoryNotFoundException"], repositoryNames=[repo])
        info = found["repositories"][0] if found else ecr.create_repository(repositoryName=repo,
                   imageTagMutability="IMMUTABLE", tags=[{"Key": "Application", "Value": self.name}])["repository"]
        digest = hashlib.sha256()
        for file in [dockerfile, ".dockerignore", *files]:
            digest.update(file.encode() + b"\0" + (ROOT / file).read_bytes())
        tag = digest.hexdigest()[:24]
        def find():
            result = lookup(ecr.describe_images, ["ImageNotFoundException"], repositoryName=repo, imageIds=[{"imageTag": tag}])
            return result["imageDetails"][0]["imageDigest"] if result else None
        sha = find()
        if not sha:
            ref = info["repositoryUri"] + ":" + tag
            auth = ecr.get_authorization_token()["authorizationData"][0]
            user, password = base64.b64decode(auth["authorizationToken"]).split(b":", 1)
            subprocess.run(["docker", "login", "--username", user.decode(), "--password-stdin", auth["proxyEndpoint"]], input=password, check=True)
            subprocess.run(["docker", "buildx", "build", "--platform", "linux/arm64", "--provenance=false", "--push",
                            "-t", ref, "-f", dockerfile, "."], cwd=ROOT, check=True)
            sha = find()
        if not sha:
            raise RuntimeError("Pushed image digest unavailable")
        return info["repositoryUri"] + "@" + sha, info["repositoryArn"]

    def model_provider(self):
        name = self.args.provider
        if not name:
            return None
        existing = lookup(self.control.get_api_key_credential_provider, ["ResourceNotFoundException"], name=name)
        if not existing:
            key = os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                raise ValueError(f"Provider {name} does not exist; set DEEPSEEK_API_KEY to create it.")
            self.control.create_api_key_credential_provider(name=name, apiKey=key)
            existing = self.control.get_api_key_credential_provider(name=name)
        return existing

    def transaction_search(self):
        xray = self.client("xray")
        if xray.get_trace_segment_destination()["Destination"] == "CloudWatchLogs":
            return
        prefix = f"arn:aws:logs:{self.region}:{self.account}:log-group:"
        rule = statement("logs:PutLogEvents",[prefix+"aws/spans:*",prefix+"/aws/application-signals/data:*"])
        rule.update(Principal={"Service":"xray.amazonaws.com"},Condition={
            "StringEquals":{"aws:SourceAccount":self.account},
            "ArnLike":{"aws:SourceArn":f"arn:aws:xray:{self.region}:{self.account}:*"}})
        self.client("logs").put_resource_policy(policyName=self.name+"-transaction-search",policyDocument=policy(rule))
        xray.update_trace_segment_destination(Destination="CloudWatchLogs")

    def trace_delivery(self, resource, name):
        logs = self.client("logs")
        source, target = name+"-traces", self.name+"-traces"
        destination = logs.put_delivery_destination(name=target,deliveryDestinationType="XRAY")["deliveryDestination"]["arn"]
        logs.put_delivery_source(name=source, resourceArn=resource, logType="TRACES")
        deliveries = (d for page in logs.get_paginator("describe_deliveries").paginate() for d in page["deliveries"])
        if not any(d["deliverySourceName"] == source and d["deliveryDestinationArn"] == destination for d in deliveries):
            logs.create_delivery(deliverySourceName=source,deliveryDestinationArn=destination)

    def code_interpreter(self):
        name = self.name.replace("-", "_") + "_public"
        control = self.control
        pages = control.get_paginator("list_code_interpreters").paginate(type="CUSTOM")
        identifier = next((item["codeInterpreterId"] for page in pages for item in page["codeInterpreterSummaries"]
                           if item["name"] == name and item["status"] != "DELETED"), None)
        if not identifier:
            token = hashlib.sha256(f"{self.account}/{self.region}/{name}/PUBLIC".encode()).hexdigest()
            created = control.create_code_interpreter(
                name=name, networkConfiguration={"networkMode":"PUBLIC"}, clientToken=token,
                description="Public web access for PersonalAgent code execution", tags={"Application":self.name})
            identifier = created["codeInterpreterId"]

        def read():
            return control.get_code_interpreter(codeInterpreterId=identifier)

        wait_state(lambda: read()["status"], {"READY"}, {"CREATE_FAILED","DELETING","DELETED","DELETE_FAILED"})
        interpreter = read()
        if interpreter["networkConfiguration"]["networkMode"] != "PUBLIC":
            raise ValueError(f"Code Interpreter {name} requires PUBLIC network mode")
        return interpreter

    def mcp_secret_policy(self):
        return statement(["secretsmanager:CreateSecret","secretsmanager:GetSecretValue","secretsmanager:DeleteSecret"],
                         f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:{self.name}/mcp/*")

    def runtime(self, image, repository, provider, auth):
        control, name = self.control, self.name.replace("-", "_") + "_jwt"
        agent_arn = f"arn:aws:bedrock-agentcore:{self.region}:{self.account}"
        logs = f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/bedrock-agentcore/runtimes/*"
        workload_dir = agent_arn + ":workload-identity-directory/default"
        role_rules = [statement(["ecr:GetAuthorizationToken"], "*"),
                      statement(["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], repository),
                      statement(["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"], [logs, logs + ":*"]),
                      statement(["logs:DescribeLogGroups"], "*"),
                      statement(["bedrock-agentcore:GetWorkloadAccessToken"], [workload_dir,
                                workload_dir + "/workload-identity/" + name + "-*"])]
        from knowledge import prepare_knowledge, gateway_network
        storage = self.storage
        interpreter = self.code_interpreter()
        interpreter_arns = [f"arn:aws:bedrock-agentcore:{self.region}:{owner}:code-interpreter/aws.codeinterpreter.v1"
                            for owner in ("aws", self.account)]
        interpreter_arns.append(interpreter["codeInterpreterArn"])
        storage.update(prepare_knowledge(self))
        gateway_network(self,storage)
        role_rules.extend([
            self.mcp_secret_policy(),
            statement(["bedrock-agentcore:InvokeGateway"], storage["knowledge_arn"]),
            statement(["bedrock-agentcore:CreateEvent","bedrock-agentcore:ListEvents","bedrock-agentcore:DeleteEvent","bedrock-agentcore:RetrieveMemoryRecords","bedrock-agentcore:ListMemoryRecords",
                       "bedrock-agentcore:BatchCreateMemoryRecords","bedrock-agentcore:BatchUpdateMemoryRecords","bedrock-agentcore:GetMemoryRecord","bedrock-agentcore:DeleteMemoryRecord"],
                      [agent_arn + ":memory/" + storage["memory"],agent_arn + ":memory/" + storage["memory"] + "/*"]),
            statement(["bedrock-agentcore:StartCodeInterpreterSession","bedrock-agentcore:InvokeCodeInterpreter","bedrock-agentcore:StopCodeInterpreterSession"],
                      interpreter_arns),
            statement(["logs:PutResourcePolicy"],[logs,logs+":*"]),
            statement(["xray:PutTraceSegments","xray:PutTelemetryRecords","xray:GetSamplingRules","xray:GetSamplingTargets"],"*"),
            statement(["cloudwatch:PutMetricData"],"*") | {"Condition":{"StringEquals":{"cloudwatch:namespace":"bedrock-agentcore"}}},
            statement(["bedrock-agentcore:InvokeWebSearch"], f"arn:aws:bedrock-agentcore:{self.region}:aws:tool/web-search.v1"),
            statement(["bedrock-agentcore:StartBrowserSession","bedrock-agentcore:ConnectBrowserAutomationStream","bedrock-agentcore:StopBrowserSession"],
                       [f"arn:aws:bedrock-agentcore:{self.region}:aws:browser/aws.browser.v1",f"arn:aws:bedrock-agentcore:{self.region}:{self.account}:browser/aws.browser.v1"]),
            statement(["elasticfilesystem:DescribeAccessPoints","elasticfilesystem:DescribeMountTargets","elasticfilesystem:DescribeFileSystems"],"*"),
            {**statement(["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],storage["fs"]),
             "Condition":{"ArnEquals":{"elasticfilesystem:AccessPointArn":storage["ap"]}}},
            statement(["ec2:CreateNetworkInterface","ec2:DeleteNetworkInterface","ec2:DescribeNetworkInterfaces",
                       "ec2:DescribeSubnets","ec2:DescribeSecurityGroups","ec2:DescribeVpcs","ec2:CreateNetworkInterfacePermission"],"*")
        ])
        if not provider:
            role_rules.extend([
                statement(["bedrock:ListFoundationModels","bedrock:ListInferenceProfiles"],"*"),
                statement(["bedrock:InvokeModel","bedrock:InvokeModelWithResponseStream"],
                          [f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                           "arn:aws:bedrock:*::foundation-model/*"])])
        # Warm VMs can finish turns with the previous profile while the endpoint and ECS roll.
        old_policy = lookup(self.iam.get_role_policy, ["NoSuchEntity"], RoleName=self.name+"-runtime", PolicyName="application")
        if old_policy:
            previous = [r for r in old_policy["PolicyDocument"]["Statement"] if "bedrock:InvokeModel" in r["Action"]]
            if previous and any(rule not in role_rules for rule in previous):
                self.iam.put_role_policy(RoleName=self.name+"-runtime", PolicyName="model-rollout", PolicyDocument=policy(*previous))
        role = self.role("runtime", "bedrock-agentcore.amazonaws.com", role_rules)
        settings = {"roleArn": role, "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": image}},
                    "authorizerConfiguration":auth["authorizer"],
                    "networkConfiguration": {"networkMode": "VPC","networkModeConfig":{"subnets": self.args.runtime_subnets,"securityGroups":[storage["rt_sg"]]}}, "protocolConfiguration": {"serverProtocol": "HTTP"},
                    "filesystemConfigurations": [{"efsAccessPoint": {"mountPath": "/mnt/personal","accessPointArn":storage["ap"]}}],
                    "environmentVariables": {"PERSONAL_ASSISTANT_HOME": "/mnt/personal","MEMORY_ID":storage["memory"],"KNOWLEDGE_GATEWAY_URL":storage["knowledge_url"],"ENABLE_BROWSER":"1",
                    "CODE_INTERPRETER_ID":interpreter["codeInterpreterId"],"MCP_SECRET_PREFIX":self.name+"/mcp",
                    "UNIFIED_TRACES_DESTINATION_ENABLED":"true","OTEL_PROPAGATORS":"tracecontext,xray,baggage",
                    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT":"false","OTEL_PYTHON_DISABLED_INSTRUMENTATIONS":"botocore,bedrock",
                    "OTEL_RESOURCE_ATTRIBUTES":"deployment.environment.name=production","OTEL_TRACES_SAMPLER":"always_on",
                    **({"BEDROCK_MODEL":self.args.bedrock_model, "DSH_MODEL":self.args.bedrock_model} if not provider else {
                        "DSH_MODEL":self.args.model, "DEEPSEEK_CREDENTIAL_PROVIDER":self.args.provider,
                        "DEEPSEEK_BASE_URL":self.args.model_url})}}
        existing = next((r for page in control.get_paginator("list_agent_runtimes").paginate()
                         for r in page["agentRuntimes"] if r["agentRuntimeName"] == name), None)
        if existing:
            rid = existing["agentRuntimeId"]
            wait_state(lambda:control.get_agent_runtime(agentRuntimeId=rid)["status"],{"READY","UPDATE_FAILED","CREATE_FAILED"},{"DELETING"})
            current = control.get_agent_runtime(agentRuntimeId=rid)
            current.get("networkConfiguration",{}).get("networkModeConfig",{}).pop("requireServiceS3Endpoint",None)
            if any(current.get(k) != v for k, v in settings.items()):
                control.update_agent_runtime(agentRuntimeId=rid, **settings)
        else:
            for attempt in range(8):
                try:
                    rid = control.create_agent_runtime(agentRuntimeName=name,tags={"Application":self.name},**settings)["agentRuntimeId"]
                    break
                except ClientError as exc:
                    if attempt==7 or exc.response["Error"]["Code"]!="ValidationException": raise
                    time.sleep(5)
        def state():
            return control.get_agent_runtime(agentRuntimeId=rid)
        wait_state(lambda: state()["status"], {"READY"}, {"CREATE_FAILED", "UPDATE_FAILED"})
        runtime = state()
        runtime_arn = runtime["agentRuntimeArn"]
        self.iam.put_role_policy(RoleName=self.name+"-runtime",PolicyName="agentic-status",PolicyDocument=policy(
            statement(["bedrock-agentcore:GetAgentRuntimeEndpoint"],[runtime_arn,runtime_arn+"/runtime-endpoint/DEFAULT"]),
            statement(["bedrock-agentcore:GetMemory"],agent_arn+":memory/"+storage["memory"])))
        release = str(runtime["agentRuntimeVersion"])
        def default_endpoint():
            ep = lookup(control.get_agent_runtime_endpoint, ["ResourceNotFoundException"], agentRuntimeId=rid, endpointName="DEFAULT")
            if not ep:return "PENDING"
            return ep["status"] if ep["status"] != "READY" or ep["liveVersion"] == release else "PENDING"
        wait_state(default_endpoint, {"READY"}, {"CREATE_FAILED","UPDATE_FAILED"})
        if provider:
            workload = runtime["workloadIdentityDetails"]["workloadIdentityArn"]
            grants = [statement(["bedrock-agentcore:GetResourceApiKey"], [workload_dir, workload,
                       agent_arn + ":token-vault/default", provider["credentialProviderArn"]]),
                      statement(["bedrock-agentcore:GetWorkloadAccessToken"], [workload_dir, workload]),
                      statement(["secretsmanager:GetSecretValue"], provider["apiKeySecretArn"]["secretArn"])]
            self.iam.put_role_policy(RoleName=self.name + "-runtime", PolicyName="model-credential", PolicyDocument=policy(*grants))
        return runtime["agentRuntimeArn"]

    def group(self, name):
        filters = [{"Name": "vpc-id", "Values": [self.vpc]}, {"Name": "group-name", "Values": [name]}]
        found = self.ec2.describe_security_groups(Filters=filters)["SecurityGroups"]
        if found:
            return found[0]["GroupId"]
        return self.ec2.create_security_group(GroupName=name, Description=self.name, VpcId=self.vpc,
                    TagSpecifications=[{"ResourceType": "security-group", "Tags": self.tag}])["GroupId"]

    def load_balancer(self):
        alb_sg, task_sg = self.group(self.name + "-alb"), self.group(self.name + "-task")
        lookup(self.ec2.authorize_security_group_ingress, ["InvalidPermission.Duplicate"], GroupId=task_sg,
               IpPermissions=[{"IpProtocol":"tcp","FromPort":8081,"ToPort":8081,"UserIdGroupPairs":[{"GroupId":alb_sg}]}])
        found = lookup(self.elb.describe_load_balancers, ["LoadBalancerNotFound"], Names=[self.name])
        alb = found["LoadBalancers"][0] if found else self.elb.create_load_balancer(Name=self.name,
              Scheme="internal", Type="application", Subnets=self.alb_subnets, SecurityGroups=[alb_sg], Tags=self.tag)["LoadBalancers"][0]
        if alb["VpcId"] != self.vpc or alb["Scheme"] != "internal":
            raise ValueError("Existing load balancer is not the selected internal application origin.")
        groups = lookup(self.elb.describe_target_groups, ["TargetGroupNotFound"], Names=[self.name])
        tg = groups["TargetGroups"][0] if groups else self.elb.create_target_group(Name=self.name, Protocol="HTTP", Port=8081,
              VpcId=self.vpc, TargetType="ip", HealthCheckPath="/health", Tags=self.tag)["TargetGroups"][0]
        self.elb.modify_target_group(TargetGroupArn=tg["TargetGroupArn"],HealthCheckIntervalSeconds=10,
                                     HealthCheckTimeoutSeconds=5,HealthyThresholdCount=2)
        self.elb.modify_target_group_attributes(TargetGroupArn=tg["TargetGroupArn"],
            Attributes=[{"Key":"deregistration_delay.timeout_seconds","Value":"30"}])
        lb = alb["LoadBalancerArn"]
        if not self.elb.describe_listeners(LoadBalancerArn=lb)["Listeners"]:
            self.elb.create_listener(LoadBalancerArn=lb, Port=80, Protocol="HTTP", DefaultActions=[
                {"Type": "forward", "TargetGroupArn": tg["TargetGroupArn"]}])
        if {zone["SubnetId"] for zone in alb["AvailabilityZones"]} != set(self.alb_subnets):
            self.elb.set_subnets(LoadBalancerArn=lb, Subnets=self.alb_subnets)
        self.elb.get_waiter("load_balancer_available").wait(LoadBalancerArns=[lb])
        return alb, tg["TargetGroupArn"], task_sg

    def migrate_database(self, image, execution_role, db_host, credentials, network):
        container={"name":"migration","image":image,"essential":True,"command":["python","-m","backend.users"],
                   "environment":[{"name":"DB_HOST","value":db_host}],
                   "secrets":[{"name":k,"valueFrom":v} for k,v in credentials.items()],
                   "logConfiguration":{"logDriver":"awslogs","options":{"awslogs-group":"/ecs/"+self.name,
                      "awslogs-region":self.region,"awslogs-stream-prefix":"api"}}}
        task=self.ecs.register_task_definition(family=self.name+"-migrate",cpu="256",memory="512",
                executionRoleArn=execution_role,networkMode="awsvpc",requiresCompatibilities=["FARGATE"],
                runtimePlatform={"cpuArchitecture":"ARM64","operatingSystemFamily":"LINUX"},
                containerDefinitions=[container])["taskDefinition"]["taskDefinitionArn"]
        try:
            launched=self.ecs.run_task(cluster=self.name,taskDefinition=task,launchType="FARGATE",networkConfiguration=network)
            if not launched["tasks"]:
                raise RuntimeError(launched["failures"])
            tid=launched["tasks"][0]["taskArn"]
            self.ecs.get_waiter("tasks_stopped").wait(cluster=self.name,tasks=[tid],WaiterConfig={"Delay":5,"MaxAttempts":120})
            finished=self.ecs.describe_tasks(cluster=self.name,tasks=[tid])["tasks"][0]
            if finished["containers"][0].get("exitCode")!=0:
                raise RuntimeError("Database migration failed: "+finished.get("stoppedReason",""))
        finally:
            self.ecs.deregister_task_definition(taskDefinition=task)
            self.ecs.delete_task_definitions(taskDefinitions=[task])

    def api(self, image, repository, runtime, tg, sg, configured, auth):
        import identity

        sm, logs = self.client("secretsmanager"), self.client("logs")
        def secret(name, value):
            existing=lookup(sm.describe_secret,["ResourceNotFoundException"],SecretId=name)
            return existing or sm.create_secret(Name=name,SecretString=value,Tags=self.tag)
        channel_secrets=[secret(self.name+"/channels/"+key,"{}")["ARN"] for key in ("wechat","wecom","feishu")]
        password=secret(self.name+"/db-app",secrets.token_urlsafe(40))
        owner=secret(self.name+"/owner",json.dumps({"username":"owner","password":secrets.token_urlsafe(24)}))
        rds=self.client("rds")
        rds.get_waiter("db_instance_available").wait(DBInstanceIdentifier=self.name)
        db=rds.describe_db_instances(DBInstanceIdentifier=self.name)["DBInstances"][0]
        master=db["MasterUserSecret"]["SecretArn"]
        group = "/ecs/" + self.name
        lookup(logs.create_log_group, ["ResourceAlreadyExistsException"], logGroupName=group)
        logs.put_retention_policy(logGroupName=group, retentionInDays=14)
        exec_role = self.role("execution", "ecs-tasks.amazonaws.com", [
            statement(["ecr:GetAuthorizationToken"], "*"),
            statement(["ecr:BatchGetImage", "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer"], repository),
            statement(["logs:CreateLogStream", "logs:PutLogEvents"], f"arn:aws:logs:{self.region}:{self.account}:log-group:{group}:*"),
            statement(["secretsmanager:GetSecretValue"], [password["ARN"],owner["ARN"],master])])
        self.ecs.create_cluster(clusterName=self.name)
        net = {"awsvpcConfiguration": {"subnets": self.task_subnets, "securityGroups": [sg],
               "assignPublicIp": "DISABLED" if self.args.private_tasks else "ENABLED"}}
        self.migrate_database(image,exec_role,db["Endpoint"]["Address"],{
            "DB_APP_PASSWORD":password["ARN"],"DB_BOOTSTRAP":master,"OWNER_LOGIN":owner["ARN"]},net)
        release = self.control.get_agent_runtime_endpoint(agentRuntimeId=runtime.rsplit("/",1)[-1], endpointName="DEFAULT")["liveVersion"]
        identity.migration(self,auth,image,db["Endpoint"]["Address"],password["ARN"],self.args.runtime_subnets,sg)
        jwt_env, jwt_policy = identity.workload(self,auth,"api")
        jwt_env.update(identity.login_environment(self,auth))
        timer_env, timer_policy = timers.provision(self,image,runtime,release,db["Endpoint"]["Address"],password["ARN"],self.args.runtime_subnets,sg,auth)
        task_rules = [
            statement(["bedrock:ListFoundationModels","bedrock:ListInferenceProfiles"],"*"),
            statement(["xray:PutTraceSegments"],"*"),
            statement(["secretsmanager:GetSecretValue","secretsmanager:PutSecretValue"],channel_secrets),
            identity.api_permissions(auth),
            statement(["secretsmanager:CreateSecret","secretsmanager:PutSecretValue","secretsmanager:GetSecretValue","secretsmanager:DeleteSecret","secretsmanager:RestoreSecret","secretsmanager:DescribeSecret"],f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:{self.name}/mail/*"),
            *jwt_policy, *timer_policy]
        old_role = lookup(self.iam.get_role_policy,["NoSuchEntity"],RoleName=self.name+"-api",PolicyName="application")
        legacy_grants = [rule for rule in old_role["PolicyDocument"]["Statement"]
                         if "bedrock-agentcore:InvokeAgentRuntime" in rule["Action"]] if old_role else []
        task_role = self.role("api", "ecs-tasks.amazonaws.com", task_rules+legacy_grants)
        container = {"name": "api", "image": image, "essential": True, "stopTimeout":120, "portMappings": [{"containerPort": 8081, "protocol": "tcp"}],
                     "secrets": [{"name": "DB_APP_PASSWORD", "valueFrom": password["ARN"]}],
                     "environment": [{"name": "RUNTIME_ARN", "value": runtime}, {"name":"RUNTIME_RELEASE","value":release},
                                     {"name":"CHAT_MODEL_PROVIDER","value":"external" if configured else "bedrock"},
                                     {"name":"BEDROCK_MODEL","value":self.args.bedrock_model},
                                     {"name":"CHANNEL_SECRET_PREFIX","value":self.name+"/channels"},{"name":"DB_HOST","value":db["Endpoint"]["Address"]},{"name":"MAIL_SECRET_PREFIX","value":self.name+"/mail"},
                                     *[{"name":k,"value":v} for k,v in (timer_env|jwt_env).items()]],
                     "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": group,
                     "awslogs-region": self.region, "awslogs-stream-prefix": "api"}}}
        spec = dict(family=self.name, cpu="256", memory="512", executionRoleArn=exec_role, taskRoleArn=task_role,
                    requiresCompatibilities=["FARGATE"], networkMode="awsvpc", containerDefinitions=[container],
                    runtimePlatform={"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"})
        # Tag the desired specification, since ECS fills in defaults on read.
        version = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        existing = self.ecs.list_task_definitions(familyPrefix=self.name, sort="DESC")
        exact = next((x for x in existing["taskDefinitionArns"] if x.rsplit("/", 1)[1].split(":")[0] == self.name), None)
        if exact and {"key": "ConfigHash", "value": version} in self.ecs.list_tags_for_resource(resourceArn=exact)["tags"]:
            task = exact
        else:
            task = self.ecs.register_task_definition(**spec, tags=[{"key": "ConfigHash", "value": version}])["taskDefinition"]["taskDefinitionArn"]
        found = self.ecs.describe_services(cluster=self.name, services=[self.name])["services"]
        if found and found[0]["status"] == "ACTIVE":
            self.ecs.update_service(cluster=self.name, service=self.name, taskDefinition=task, networkConfiguration=net, desiredCount=1)
        else:
            self.ecs.create_service(cluster=self.name, serviceName=self.name, taskDefinition=task,
                desiredCount=1, launchType="FARGATE", networkConfiguration=net,
                loadBalancers=[{"targetGroupArn": tg, "containerName": "api", "containerPort": 8081}])
        self.ecs.get_waiter("services_stable").wait(cluster=self.name, services=[self.name])
        if legacy_grants:
            self.iam.put_role_policy(RoleName=self.name+"-api",PolicyName="application",PolicyDocument=policy(*task_rules))
        timers.migrate(self,spec,net)

    def website(self, alb):
        s3 = self.client("s3")
        if not lookup(s3.head_bucket, ["404", "NoSuchBucket"], Bucket=self.bucket, ExpectedBucketOwner=self.account):
            location = {} if self.region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": self.region}}
            s3.create_bucket(Bucket=self.bucket, **location)
        s3.put_public_access_block(Bucket=self.bucket, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        s3.put_bucket_ownership_controls(Bucket=self.bucket, OwnershipControls={"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]})
        def cf_items(operation, key):
            for page in self.cf.get_paginator(operation).paginate():
                yield from page[key].get("Items", [])
        oac = next((x for x in cf_items("list_origin_access_controls", "OriginAccessControlList") if x["Name"] == self.name), None)
        if not oac:
            oac = self.cf.create_origin_access_control(OriginAccessControlConfig={"Name": self.name,
                "SigningBehavior": "always", "SigningProtocol": "sigv4", "OriginAccessControlOriginType": "s3"})["OriginAccessControl"]
        api_domain, link_id = gateway(self, alb)
        stream_domain = stream_gateway(self, alb, link_id)
        origin_config = {"HTTPPort":80,"HTTPSPort":443,"OriginProtocolPolicy":"https-only",
                         "OriginSslProtocols":{"Quantity":1,"Items":["TLSv1.2"]},"OriginReadTimeout":60,
                         "OriginKeepaliveTimeout":5}
        origins = [{"Id": "site", "DomainName": f"{self.bucket}.s3.{self.region}.amazonaws.com",
                    "OriginAccessControlId": oac["Id"], "S3OriginConfig": {"OriginAccessIdentity": ""}},
                   {"Id": "api", "DomainName": api_domain, "CustomOriginConfig": origin_config},
                   {"Id":"stream","DomainName":stream_domain,"OriginPath":"/live","CustomHeaders":{"Quantity":0},
                    "CustomOriginConfig":origin_config,"ConnectionAttempts":3,"ConnectionTimeout":10,
                    "OriginShield":{"Enabled":False}}]
        read = {"Quantity": 2, "Items": ["GET", "HEAD"]}
        common = {"ViewerProtocolPolicy": "redirect-to-https", "TrustedSigners": {"Enabled": False, "Quantity": 0},
                  "Compress": True}
        api = {**common, "PathPattern": "/api/*", "TargetOriginId": "api",
               "AllowedMethods": {"Quantity": 7, "Items": ["GET", "HEAD", "OPTIONS", "PUT", "PATCH", "POST", "DELETE"],
                                  "CachedMethods": read},
               "CachePolicyId": "4135ea2d-6df8-44a3-9df3-4b5a84be39ad",
               "OriginRequestPolicyId": "b689b0a8-53d0-40ab-baf2-68738e2966ac"}
        stream = {**api,"PathPattern":"/api/job-stream","TargetOriginId":"stream","Compress":False,
                  "SmoothStreaming":False,"TrustedKeyGroups":{"Enabled":False,"Quantity":0},
                  "LambdaFunctionAssociations":{"Quantity":0},"FunctionAssociations":{"Quantity":0},
                  "FieldLevelEncryptionId":""}
        # AllViewerExceptHostHeader forwards the app token and JSON content type.
        spec = {"CallerReference": self.bucket, "DefaultRootObject": "index.html", "Enabled": True,
                "Origins": {"Quantity": len(origins), "Items": origins}, "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
                "DefaultCacheBehavior": {**common, "TargetOriginId": "site", "AllowedMethods": {**read, "CachedMethods": read},
                "CachePolicyId": "658327ea-f89d-4fab-a63d-7e88639e58f6"},
                "CacheBehaviors": {"Quantity": 2, "Items": [stream,api]}, "PriceClass": "PriceClass_100"}
        label = self.bucket + " "
        dist = next((d for d in cf_items("list_distributions", "DistributionList") if d["Comment"].startswith(label)), None)
        aliases = dist.get("Aliases", {}).get("Items", []) if dist else []
        domain = getattr(self.args, "domain", None)
        if domain:
            aliases = sorted(set([*aliases, domain]))
            preferred = dist["ViewerCertificate"].get("ACMCertificateArn") if dist else None
            spec["ViewerCertificate"] = website_certificate(boto3.client("acm",region_name="us-east-1"), aliases, preferred)
        elif aliases:
            cert = dist["ViewerCertificate"]
            spec["ViewerCertificate"] = {k:cert[k] for k in ("ACMCertificateArn","IAMCertificateId","SSLSupportMethod","MinimumProtocolVersion") if k in cert}
        if aliases:
            spec["Aliases"] = {"Quantity":len(aliases),"Items":aliases}
        spec["Comment"] = label + hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]
        if not dist:
            dist = self.cf.create_distribution(DistributionConfig=spec)["Distribution"]
        elif dist["Comment"] != spec["Comment"]:
            current = self.cf.get_distribution_config(Id=dist["Id"])
            spec = distribution_update(current["DistributionConfig"], spec)
            spec["CallerReference"] = current["DistributionConfig"]["CallerReference"]
            dist = self.cf.update_distribution(Id=dist["Id"], IfMatch=current["ETag"], DistributionConfig=spec)["Distribution"]
        s3.put_bucket_policy(Bucket=self.bucket, Policy=policy({"Effect": "Allow",
            "Principal": {"Service": "cloudfront.amazonaws.com"}, "Action": "s3:GetObject",
            "Resource": "arn:aws:s3:::" + self.bucket + "/*",
            "Condition": {"StringEquals": {"AWS:SourceArn": dist["ARN"]}}}))
        data = (ROOT / "dist/index.html").read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        previous = lookup(s3.head_object, ["404", "NoSuchKey"], Bucket=self.bucket, Key="index.html")
        if not previous or previous["Metadata"].get("sha256") != digest:
            s3.put_object(Bucket=self.bucket, Key="index.html", Body=data, ContentType="text/html; charset=utf-8",
                          CacheControl="no-cache", Metadata={"sha256": digest})
            self.cf.create_invalidation(DistributionId=dist["Id"], InvalidationBatch={
                "CallerReference": str(time.time_ns()), "Paths": {"Quantity": 2, "Items": ["/", "/index.html"]}})
        self.cf.get_waiter("distribution_deployed").wait(Id=dist["Id"])
        return "https://" + (domain or (aliases[0] if aliases else dist["DomainName"]))

    def run(self):
        import identity

        self.network()
        print(f"Target: account {self.account}, {self.region}, VPC {self.vpc}, prefix {self.name}", flush=True)
        print("Private S3 + CloudFront OAC | /api/* via API Gateway VPC Link → internal ALB → Fargate → AgentCore Runtime", flush=True)
        if not self.args.apply:
            print("Read-only plan. Pass --apply to create or update the AWS application.")
            return
        self.storage = prepare(self)
        provider = self.model_provider()
        subprocess.run(["npm", "ci"], cwd=ROOT, check=True)
        subprocess.run(["npm", "run", "build"], cwd=ROOT, check=True)
        rt_image, rt_repo = self.image("runtime", "harness/Dockerfile", [
            "requirements.txt","harness/stock-requirements.txt","harness/stock_skill.py","harness/mcp_connections.py","harness/subagents.py","harness/registry.py","harness/capabilities.json", "harness/extensions.py", "harness/telemetry.py", "harness/aws-mcp-tools.json",
            *[str(p.relative_to(ROOT)) for p in sorted((ROOT/"harness/skills").rglob("*")) if p.is_file()], "harness/web.py","harness/search.py","harness/bedrock.py","harness/skill_routing.py","harness/personal.py","harness/documents.py","harness/projects.py","harness/agent.py", "harness/runtime.py", "harness/calendar-tools.mjs", "shared/event.js", "package.json", "shared/bedrock_models.py", "shared/http_json.py"])
        api_image, api_repo = self.image("api", "backend/Dockerfile", ["backend/api.py","backend/routines.py","backend/notifications.py","backend/identity.py","backend/channels.py","backend/conversations.py","backend/mail.py","backend/microsoft.py","backend/briefs.py","backend/goals.py","backend/users.py", "shared/bedrock_models.py", "shared/http_json.py"])
        auth = identity.prepare(self)
        runtime = self.runtime(rt_image, rt_repo, provider, auth)
        self.transaction_search()
        self.trace_delivery(runtime, self.name+"-runtime-jwt")
        self.trace_delivery(runtime.split(":runtime/")[0]+":memory/"+self.storage["memory"], self.name+"-memory")
        alb, group, sg = self.load_balancer()
        self.api(api_image, api_repo, runtime, group, sg, bool(provider), auth)
        lookup(self.iam.delete_role_policy, ["NoSuchEntity"], RoleName=self.name+"-runtime", PolicyName="model-rollout")
        url = self.website(alb)
        print(f"App: {url}\nRegion: {self.region}\nOwner login secret: {self.name}/owner")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="apply to the selected AWS account")
    parser.add_argument("--region", default=boto3.Session().region_name or "us-east-1")
    parser.add_argument("--name", default="personal-dsh", help="unique application prefix in this account")
    parser.add_argument("--domain", type=lambda s:s.strip().lower().rstrip("."),
                        help="CloudFront custom hostname with an issued us-east-1 ACM certificate")
    parser.add_argument("--provider", help="Use this AgentCore Identity API key provider instead of Bedrock")
    parser.add_argument("--model", default="deepseek-v4-flash")
    parser.add_argument("--model-url", default="https://api.deepseek.com", help="DeepSeek Messages-compatible API root")
    parser.add_argument("--runtime-subnets", nargs="+")
    parser.add_argument("--bedrock-model",default=DEFAULT_BEDROCK_MODEL)
    parser.add_argument("--vpc-id")
    parser.add_argument("--alb-subnets", nargs="+")
    parser.add_argument("--task-subnets", nargs="+")
    parser.add_argument("--private-tasks", action="store_true", help="task subnets supply NAT or service endpoints")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,23}[a-z0-9]", args.name):
        parser.error("Use a 3–25 character lowercase application prefix.")
    Deployment(args).run()
