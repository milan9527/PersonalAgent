"""Provision a dedicated Bedrock managed knowledge base and its native AgentCore Gateway target."""
import hashlib
import time
from botocore.exceptions import ClientError

GUIDE = """个人助理使用指南 / Personal assistant workspace guide
资料回执：在「我的文件」上传 Word、Excel、PowerPoint 或带文字层的 PDF。单个文件上限为 20 MiB。
选择「在对话中使用」可让助理查阅该文件。下载保留原始文件格式。用户的私人文件和记忆均按账号隔离。
在「工具与技能 → 基本工具」中，默认启用文件的列出、搜索、阅读、保存、Office 文档与交互作品生成，以及记忆的保存、检索、更正和删除。已有账号保留主动停用或卸载的选择。
内置 Browser、Code Interpreter、Web Search 和 Knowledge Base 始终可用。
The file upload limit is 20 MiB per file. Open My Files to upload a document, then choose Use in conversation.
"""


def prepare_knowledge(d):
    from aws import lookup, statement, wait_state
    kb = d.client("bedrock-agent")
    s3 = d.client("s3")
    name = d.name + "-knowledge"
    bucket = f"{name}-{d.account}-{d.region}"
    if not lookup(s3.head_bucket, ["404", "NoSuchBucket"], Bucket=bucket):
        options = {} if d.region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": d.region}}
        s3.create_bucket(Bucket=bucket, **options)
    s3.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration=dict.fromkeys(
        ["BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"], True))
    digest = hashlib.sha256(GUIDE.encode()).hexdigest()
    key = "workspace-guide.txt"
    old = lookup(s3.head_object, ["404", "NoSuchKey"], Bucket=bucket, Key=key)
    if not old or old["Metadata"].get("sha256") != digest:
        s3.put_object(Bucket=bucket, Key=key, Body=GUIDE.encode(), ContentType="text/plain; charset=utf-8",
                      ServerSideEncryption="AES256", Metadata={"sha256": digest})
    arn = "arn:aws:s3:::" + bucket
    role = d.role("knowledge", "bedrock.amazonaws.com", [
        statement(["s3:ListBucket", "s3:GetBucketLocation"], arn), statement(["s3:GetObject"], arn+"/*")])
    def named(client, op, key, name, **params):
        token = {}
        while True:
            response = getattr(client, op)(**params, **token)
            for entry in response[key]:
                if entry["name"] == name:
                    return entry
            if not response.get("nextToken"):
                return None
            token = {"nextToken":response["nextToken"]}
    def create(call, **params):
        for attempt in range(7):
            try:
                return call(**params)
            except ClientError as exc:
                if attempt == 6 or not any(x in str(exc).lower() for x in ("assume", "not authorized", "invalid role")):
                    raise
                time.sleep(5)
    record = named(kb,"list_knowledge_bases","knowledgeBaseSummaries",name)
    if not record:
        record = create(kb.create_knowledge_base,name=name,roleArn=role,tags={"Application":d.name},
            knowledgeBaseConfiguration={"type":"MANAGED","managedKnowledgeBaseConfiguration":{"embeddingModelType":"MANAGED"}})["knowledgeBase"]
    kid = record["knowledgeBaseId"]
    kargs = {"knowledgeBaseId":kid}
    wait_state(lambda:kb.get_knowledge_base(**kargs)["knowledgeBase"]["status"],["ACTIVE"],["FAILED"])
    karn = kb.get_knowledge_base(**kargs)["knowledgeBase"]["knowledgeBaseArn"]
    source = named(kb,"list_data_sources","dataSourceSummaries","workspace-guide",**kargs)
    if not source:
        source = kb.create_data_source(**kargs,name="workspace-guide",dataSourceConfiguration={
            "type":"MANAGED_KNOWLEDGE_BASE_CONNECTOR","managedKnowledgeBaseConnectorConfiguration":{"connectorParameters":{
                "type":"S3","version":"1","connectionConfiguration":{"bucketName":bucket,"bucketOwnerAccountId":d.account}}}})["dataSource"]
    src = {**kargs,"dataSourceId":source["dataSourceId"]}
    wait_state(lambda:kb.get_data_source(**src)["dataSource"]["status"],["AVAILABLE"],["FAILED"])
    jobs = kb.list_ingestion_jobs(**src,sortBy={"attribute":"STARTED_AT","order":"DESCENDING"})["ingestionJobSummaries"]
    job = next((j for j in jobs if j.get("description")==digest and j["status"] in ("STARTING","IN_PROGRESS","COMPLETE")),None)
    if not job:
        job = kb.start_ingestion_job(**src,description=digest)["ingestionJob"]
    g = d.control
    gwrole = d.role("knowledge-gateway","bedrock-agentcore.amazonaws.com",[
        statement(["bedrock:GetKnowledgeBase","bedrock:Retrieve"],karn)])
    gw = named(g,"list_gateways","items",name)
    if not gw:
        gw = create(g.create_gateway,name=name,roleArn=gwrole,protocolType="MCP",authorizerType="AWS_IAM",tags={"Application":d.name})
    gid = {"gatewayIdentifier":gw["gatewayId"]}
    wait_state(lambda:g.get_gateway(**gid)["status"],["READY"],["FAILED"])
    gateway = g.get_gateway(**gid)
    target = named(g,"list_gateway_targets","items","managed-kb",**gid)
    if not target:
        target = create(g.create_gateway_target,**gid,name="managed-kb",targetConfiguration={"mcp":{"connector":{
            "source":{"connectorId":"bedrock-knowledge-bases"},"enabled":["Retrieve"],
            "configurations":[{"name":"Retrieve","parameterValues":{"knowledgeBaseId":kid}}]}}},
            credentialProviderConfigurations=[{"credentialProviderType":"GATEWAY_IAM_ROLE"}])
    wait_state(lambda:g.get_gateway_target(**gid,targetId=target["targetId"])["status"],["READY"],["FAILED"])
    def ingestion():
        result = kb.get_ingestion_job(**src,ingestionJobId=job["ingestionJobId"])["ingestionJob"]
        if result["status"]=="FAILED" or result.get("statistics",{}).get("numberOfDocumentsFailed"):
            raise RuntimeError("Knowledge ingestion failed: "+str(result.get("failureReasons",[])))
        return result["status"]
    wait_state(ingestion,["COMPLETE"],["STOPPED"])
    return {"knowledge_url":gateway["gatewayUrl"],"knowledge_arn":gateway["gatewayArn"]}


def gateway_network(d, settings):
    """Resolve only this application's gateway to an interface reachable by its Runtime security group."""
    from urllib.parse import urlsplit
    from aws import lookup, policy, statement, wait_state
    ec2 = d.ec2
    sg = d.group(d.name+"-knowledge-endpoint")
    lookup(ec2.authorize_security_group_ingress,["InvalidPermission.Duplicate"],GroupId=sg,IpPermissions=[{
        "IpProtocol":"tcp","FromPort":443,"ToPort":443,
        "UserIdGroupPairs":[{"GroupId":d.storage["rt_sg"]}]}])
    service = f"com.amazonaws.{d.region}.bedrock-agentcore.gateway"
    filters = [{"Name":"service-name","Values":[service]},{"Name":"vpc-id","Values":[d.vpc]},
               {"Name":"tag:Application","Values":[d.name]},{"Name":"vpc-endpoint-state","Values":["pending","available"]}]
    existing = ec2.describe_vpc_endpoints(Filters=filters)["VpcEndpoints"]
    ep_policy = policy({**statement(["bedrock-agentcore:InvokeGateway"],settings["knowledge_arn"]),"Principal":"*"})
    ep = existing[0] if existing else ec2.create_vpc_endpoint(VpcEndpointType="Interface",VpcId=d.vpc,
        ServiceName=service,SubnetIds=d.args.runtime_subnets,SecurityGroupIds=[sg],PrivateDnsEnabled=False,
        PolicyDocument=ep_policy,TagSpecifications=[{"ResourceType":"vpc-endpoint","Tags":d.tag}])["VpcEndpoint"]
    eid = ep["VpcEndpointId"]
    def endpoint():
        return ec2.describe_vpc_endpoints(VpcEndpointIds=[eid])["VpcEndpoints"][0]
    wait_state(lambda:endpoint()["State"],["available"],["failed","rejected","deleted"])
    destination = endpoint()["DnsEntries"][0]
    dns = d.client("route53")
    hostname = urlsplit(settings["knowledge_url"]).hostname+"."
    zone = None
    params={"DNSName":hostname}
    while True:
        page=dns.list_hosted_zones_by_name(**params)
        matches = [z for z in page["HostedZones"] if z["Name"]==hostname and z["Config"]["PrivateZone"]]
        for z in matches:
            if any(v["VPCId"]==d.vpc for v in dns.get_hosted_zone(Id=z["Id"])["VPCs"]):
                zone=z
                break
        if zone or not page["IsTruncated"] or page.get("NextDNSName")!=hostname:
            break
        params={"DNSName":page["NextDNSName"],"HostedZoneId":page["NextHostedZoneId"]}
    if not zone:
        zone=dns.create_hosted_zone(Name=hostname,CallerReference=f"{d.name}-{eid}",
            HostedZoneConfig={"PrivateZone":True},VPC={"VPCId":d.vpc,"VPCRegion":d.region})["HostedZone"]
    record={"Name":hostname,"Type":"A","AliasTarget":{"HostedZoneId":destination["HostedZoneId"],
             "DNSName":destination["DnsName"]+".","EvaluateTargetHealth":False}}
    current=dns.list_resource_record_sets(HostedZoneId=zone["Id"],StartRecordName=hostname,StartRecordType="A",MaxItems="1")
    if record not in current["ResourceRecordSets"]:
        change=dns.change_resource_record_sets(HostedZoneId=zone["Id"],ChangeBatch={"Changes":[{"Action":"UPSERT","ResourceRecordSet":record}]})
        wait_state(lambda:dns.get_change(Id=change["ChangeInfo"]["Id"])["ChangeInfo"]["Status"],["INSYNC"],[])
