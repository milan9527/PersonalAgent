"""Application-owned persistence resources in the selected VPC."""
import hashlib
import json


def prepare(d):
    from aws import lookup, wait_state
    rds, efs = d.client("rds"), d.client("efs")
    task_sg, db_sg = d.group(d.name + "-task"), d.group(d.name + "-db")
    rt_sg, fs_sg = d.group(d.name + "-runtime"), d.group(d.name + "-efs")
    for target, source, port in [(db_sg, task_sg, 5432), (fs_sg, rt_sg, 2049)]:
        lookup(d.ec2.authorize_security_group_ingress, ["InvalidPermission.Duplicate"], GroupId=target,
               IpPermissions=[{"IpProtocol":"tcp","FromPort":port,"ToPort":port,"UserIdGroupPairs":[{"GroupId":source}]}])
    subnets = d.args.runtime_subnets
    if not subnets:
        raise ValueError("Supply two --runtime-subnets in distinct supported AZs with outbound access.")
    if not lookup(rds.describe_db_subnet_groups, ["DBSubnetGroupNotFoundFault"], DBSubnetGroupName=d.name):
        rds.create_db_subnet_group(DBSubnetGroupName=d.name, DBSubnetGroupDescription=d.name, SubnetIds=subnets, Tags=d.tag)
    db = lookup(rds.describe_db_instances, ["DBInstanceNotFound"], DBInstanceIdentifier=d.name)
    if not db:
        rds.create_db_instance(DBInstanceIdentifier=d.name, Engine="postgres", DBInstanceClass="db.t4g.micro",
            AllocatedStorage=20, StorageType="gp3", StorageEncrypted=True, MasterUsername="assistantadmin",
            ManageMasterUserPassword=True, DBName="assistant", DBSubnetGroupName=d.name, VpcSecurityGroupIds=[db_sg],
            PubliclyAccessible=False, BackupRetentionPeriod=7, Tags=d.tag)
    memory = ensure_memory(d)
    fs = efs.describe_file_systems(CreationToken=d.name)["FileSystems"]
    fs = fs[0] if fs else efs.create_file_system(CreationToken=d.name,Encrypted=True,Tags=d.tag)
    fid=fs["FileSystemId"]
    wait_state(lambda:efs.describe_file_systems(FileSystemId=fid)["FileSystems"][0]["LifeCycleState"],{"available"},{"error"})
    existing = efs.describe_access_points(FileSystemId=fid)["AccessPoints"]
    ap = next((p for p in existing if p["ClientToken"]==d.name), None) or efs.create_access_point(FileSystemId=fid,ClientToken=d.name,PosixUser={"Uid":1000,"Gid":1000},
                RootDirectory={"Path":"/assistant","CreationInfo":{"OwnerUid":1000,"OwnerGid":1000,"Permissions":"0700"}},Tags=d.tag)
    known={x["SubnetId"] for x in efs.describe_mount_targets(FileSystemId=fid)["MountTargets"]}
    for subnet in subnets:
        if subnet not in known: efs.create_mount_target(FileSystemId=fid,SubnetId=subnet,SecurityGroups=[fs_sg])
    return {"ap":ap["AccessPointArn"],"fs":fs["FileSystemArn"],"memory":memory["id"],"rt_sg":rt_sg}

def gateway(d, alb):
    """HTTPS origin for CloudFront with a private integration to the ECS listener."""
    from aws import lookup,wait_state
    api=d.client("apigatewayv2")
    link_sg=d.group(d.name+"-vpclink")
    lookup(d.ec2.authorize_security_group_ingress,["InvalidPermission.Duplicate"],GroupId=d.group(d.name+"-alb"),
           IpPermissions=[{"IpProtocol":"tcp","FromPort":80,"ToPort":80,"UserIdGroupPairs":[{"GroupId":link_sg}]}])
    def list_all(method,**kwargs):
        items=[]
        while True:
            page=method(**kwargs);items.extend(page.get("Items",[]))
            if not page.get("NextToken"):return items
            kwargs["NextToken"]=page["NextToken"]
    link=next((l for l in list_all(api.get_vpc_links) if l["Name"]==d.name),None)
    if not link:link=api.create_vpc_link(Name=d.name,SubnetIds=d.alb_subnets,SecurityGroupIds=[link_sg])
    lid=link["VpcLinkId"]
    wait_state(lambda:api.get_vpc_link(VpcLinkId=lid)["VpcLinkStatus"],{"AVAILABLE"},{"FAILED"})
    item=next((a for a in list_all(api.get_apis) if a["Name"]==d.name),None) or api.create_api(Name=d.name,ProtocolType="HTTP")
    aid=item["ApiId"]
    listener=d.elb.describe_listeners(LoadBalancerArn=alb["LoadBalancerArn"])["Listeners"][0]["ListenerArn"]
    integration=next((i for i in list_all(api.get_integrations,ApiId=aid) if i.get("IntegrationUri")==listener),None)
    if not integration: integration=api.create_integration(ApiId=aid,IntegrationType="HTTP_PROXY",IntegrationMethod="ANY",
        IntegrationUri=listener,ConnectionType="VPC_LINK",ConnectionId=lid,PayloadFormatVersion="1.0",TimeoutInMillis=30000,
        RequestParameters={"overwrite:path":"$request.path"})
    if not any(r["RouteKey"]=="ANY /api/{proxy+}" for r in list_all(api.get_routes,ApiId=aid)):
        api.create_route(ApiId=aid,RouteKey="ANY /api/{proxy+}",Target="integrations/"+integration["IntegrationId"])
    if not any(s["StageName"]=="$default" for s in list_all(api.get_stages,ApiId=aid)):
        api.create_stage(ApiId=aid,StageName="$default",AutoDeploy=True)
    return item["ApiEndpoint"].removeprefix("https://"), lid


def stream_gateway(d, alb, link_id):
    """Regional REST API for the job event stream through the existing VPC link."""
    from aws import lookup
    gw = d.client("apigateway")
    name = d.name + "-stream"
    api = next((item for page in gw.get_paginator("get_rest_apis").paginate()
                for item in page["items"] if item["name"] == name), None)
    if not api:
        api = gw.create_rest_api(name=name, endpointConfiguration={"types":["REGIONAL"]},
                                 tags={"Application":d.name})
    aid = api["id"]
    resources = {row["path"]:row["id"] for row in gw.get_resources(restApiId=aid)["items"]}
    parent = resources["/"]
    for part, path in (("api","/api"), ("job-stream","/api/job-stream")):
        parent = resources.get(path) or gw.create_resource(restApiId=aid,parentId=parent,pathPart=part)["id"]
    method = {"restApiId":aid,"resourceId":parent,"httpMethod":"POST"}
    current = lookup(gw.get_method, ["NotFoundException"], **method)
    if not current:
        gw.put_method(**method, authorizationType="NONE")
    config = {"type":"HTTP_PROXY","integrationHttpMethod":"POST","connectionType":"VPC_LINK",
              "connectionId":link_id,"uri":"http://"+alb["DNSName"]+"/api/job-stream",
              "integrationTarget":alb["LoadBalancerArn"],"responseTransferMode":"STREAM","timeoutInMillis":120000}
    deployed = lookup(gw.get_stage, ["NotFoundException"],restApiId=aid,stageName="live")
    existing = (current or {}).get("methodIntegration",{})
    change = any(existing.get("httpMethod" if k=="integrationHttpMethod" else k) != v for k,v in config.items())
    if change:
        gw.put_integration(**method, **config)
    fingerprint = hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()[:16]
    active = gw.get_deployment(restApiId=aid,deploymentId=deployed["deploymentId"]) if deployed else {}
    if active.get("description") != fingerprint:
        gw.create_deployment(restApiId=aid,stageName="live",description=fingerprint)
    return f"{aid}.execute-api.{d.region}.amazonaws.com"


def ensure_memory(d):
    """Reconcile native strategies in place so existing accounts keep their records."""
    from aws import wait_state
    name=d.name.replace("-","_")
    strategies=[
        {"userPreferenceMemoryStrategy":{"name":"preferences","namespaces":["/users/{actorId}/preferences/"]}},
        {"semanticMemoryStrategy":{"name":"facts","namespaces":["/users/{actorId}/facts/"]}},
        {"episodicMemoryStrategy":{"name":"episodes","namespaces":["/users/{actorId}/episodes/"],
            "reflectionConfiguration":{"namespaces":["/users/{actorId}/episodes/"]}}}]
    schema={"metadataSchema":[{"key":"sourceSession","type":"STRING","extractionType":"STRICTLY_CONSISTENT"}]}
    for spec in strategies:
        next(iter(spec.values()))["memoryRecordSchema"]=schema
    memory=next((x for page in d.control.get_paginator("list_memories").paginate() for x in page["memories"]
                 if x["id"].rsplit("-",1)[0]==name),None)
    if not memory:
        memory=d.control.create_memory(name=name,eventExpiryDuration=30,memoryStrategies=strategies,indexedKeys=[{"key":"sourceSession","type":"STRING"}],
            tags={"Application":d.name})["memory"]
    def current():
        return d.control.get_memory(memoryId=memory["id"])["memory"]
    wait_state(lambda:current()["status"],{"ACTIVE"},{"FAILED"})
    names={row["name"] for row in current()["strategies"]}
    missing=[spec for spec in strategies if next(iter(spec.values()))["name"] not in names]
    changes=[{"memoryStrategyId":row["strategyId"],"memoryRecordSchema":schema}
        for row in current()["strategies"] if row["name"] in ("facts","preferences","episodes") and row.get("memoryRecordSchema")!=schema]
    if missing or changes:
        updates={}
        if missing:updates["addMemoryStrategies"]=missing
        if changes:updates["modifyMemoryStrategies"]=changes
        index=[] if any(k.get("key")=="sourceSession" for k in current().get("indexedKeys",[])) else [{"key":"sourceSession","type":"STRING"}]
        d.control.update_memory(memoryId=memory["id"],memoryStrategies=updates,**({"addIndexedKeys":index} if index else {}))
    def status():
        resource=current()
        states={x["name"]:x["status"] for x in resource["strategies"]}
        if resource["status"] in ("FAILED","UPDATE_FAILED") or "FAILED" in states.values():return "FAILED"
        return "ACTIVE" if resource["status"]=="ACTIVE" and all(states.get(n)=="ACTIVE" for n in ("preferences","facts","episodes")) else "CREATING"
    wait_state(status,{"ACTIVE"},{"FAILED"})
    return current()
