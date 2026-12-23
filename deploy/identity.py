"""Provision Cognito login, password migration, and AgentCore workload credentials."""
import time

from botocore.config import Config
from botocore.exceptions import ClientError


def cognito_client(d):
    return d.client("cognito-idp", config=Config(use_fips_endpoint=d.region.startswith(("us-", "ca-"))))

def prepare(d):
    from aws import lookup
    # FIPS is a public AWS endpoint even when the deployment host has a private
    # Cognito DNS override for workloads in its VPC.
    cognito = cognito_client(d)
    name = d.name + "-users"
    password_policy = {"MinimumLength": 12, "RequireUppercase": False, "RequireLowercase": False,
                       "RequireNumbers": False, "RequireSymbols": False, "TemporaryPasswordValidityDays": 7}
    pool_settings = {"Policies": {"PasswordPolicy": password_policy},
                     "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},
                     "AccountRecoverySetting": {"RecoveryMechanisms": [{"Priority": 1, "Name": "admin_only"}]},
                     "DeletionProtection": "ACTIVE"}
    pool = next((p for page in cognito.get_paginator("list_user_pools").paginate(PaginationConfig={"PageSize":60})
                 for p in page["UserPools"] if p["Name"] == name), None)
    if pool is None:
        pool = cognito.create_user_pool(PoolName=name, UsernameConfiguration={"CaseSensitive": False},
            UserPoolAddOns={"AdvancedSecurityMode":"OFF"}, UserPoolTier="LITE",
            UserPoolTags={"Application":d.name}, **pool_settings)["UserPool"]
    pool_id = pool["Id"]
    pool = cognito.describe_user_pool(UserPoolId=pool_id)["UserPool"]
    if not pool.get("AdminCreateUserConfig", {}).get("AllowAdminCreateUserOnly"):
        cognito.update_user_pool(UserPoolId=pool_id, LambdaConfig=pool.get("LambdaConfig",{}), **pool_settings)
    clients = {v["ClientName"]:v["ClientId"] for page in cognito.get_paginator("list_user_pool_clients").paginate(UserPoolId=pool_id,PaginationConfig={"PageSize":60})
               for v in page["UserPoolClients"]}

    def app(name, **settings):
        if name in clients:
            return cognito.describe_user_pool_client(UserPoolId=pool_id,ClientId=clients[name])["UserPoolClient"]
        return cognito.create_user_pool_client(UserPoolId=pool_id,ClientName=name,**settings)["UserPoolClient"]

    login = app(d.name+"-login", GenerateSecret=False, ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH"],
                PreventUserExistenceErrors="ENABLED")
    scope = d.name + "/invoke"
    if not lookup(cognito.describe_resource_server, ["ResourceNotFoundException"], UserPoolId=pool_id, Identifier=d.name):
        cognito.create_resource_server(UserPoolId=pool_id,Identifier=d.name,Name="PersonalAgent Runtime",
            Scopes=[{"ScopeName":"invoke","ScopeDescription":"Invoke the PersonalAgent Runtime"}])
    machine = app(d.name+"-runtime", GenerateSecret=True, ExplicitAuthFlows=[],
                  AllowedOAuthFlowsUserPoolClient=True,AllowedOAuthFlows=["client_credentials"],
                  AllowedOAuthScopes=[scope],AccessTokenValidity=15,TokenValidityUnits={"AccessToken":"minutes"})
    domain = f"{d.name}-{d.account}-{d.region}"
    domain_state = cognito.describe_user_pool_domain(Domain=domain)["DomainDescription"]
    if not domain_state:
        cognito.create_user_pool_domain(Domain=domain,UserPoolId=pool_id)
    elif domain_state["UserPoolId"] != pool_id:
        raise RuntimeError("Cognito domain belongs to another user pool")
    issuer = f"https://cognito-idp.{d.region}.amazonaws.com/{pool_id}"
    base = f"https://{domain}.auth.{d.region}.amazoncognito.com"
    provider_name = d.name+"-cognito"
    provider = lookup(d.control.get_oauth2_credential_provider,["ResourceNotFoundException"],name=provider_name)
    if not provider:
        provider = d.control.create_oauth2_credential_provider(name=provider_name,credentialProviderVendor="CustomOauth2",
            oauth2ProviderConfigInput={"customOauth2ProviderConfig":{"oauthDiscovery":{"authorizationServerMetadata":{
                "issuer":issuer,"authorizationEndpoint":base+"/oauth2/authorize","tokenEndpoint":base+"/oauth2/token"}},
                "clientId":machine["ClientId"],"clientSecret":machine["ClientSecret"],
                "clientAuthenticationMethod":"CLIENT_SECRET_BASIC"}},tags={"Application":d.name})
    return {"pool":pool_id, "pool_arn":pool["Arn"], "pool_settings":pool_settings, "login":login["ClientId"],
            "scope":scope,"provider_name":provider_name,"provider_arn":provider["credentialProviderArn"],
            "provider_secret_arn":provider["clientSecretArn"]["secretArn"],
            "authorizer":{"customJWTAuthorizer":{"discoveryUrl":issuer+"/.well-known/openid-configuration",
                            "allowedClients":[machine["ClientId"]],"allowedScopes":[scope]}}}


def workload(d, config, suffix):
    from aws import lookup, statement

    name = d.name + "-" + suffix
    identity = lookup(d.control.get_workload_identity,["ResourceNotFoundException"],name=name)
    if not identity:
        identity = d.control.create_workload_identity(name=name,tags={"Application":d.name})
    arn = identity["workloadIdentityArn"]
    directory = arn.split("/workload-identity/",1)[0]
    vault = config["provider_arn"].split("/oauth2credentialprovider/",1)[0]
    return {"RUNTIME_WORKLOAD_NAME":name, "RUNTIME_TOKEN_PROVIDER":config["provider_name"],
            "RUNTIME_TOKEN_SCOPE":config["scope"]}, [
        statement(["bedrock-agentcore:GetWorkloadAccessToken"],[directory,arn]),
        statement(["bedrock-agentcore:GetResourceOauth2Token"],[directory,arn,vault,config["provider_arn"]]),
        statement(["secretsmanager:GetSecretValue"],config["provider_secret_arn"])]


def migration(d, config, image, db_host, password_arn, subnets, task_sg):
    from aws import lookup, statement

    name = d.name + "-cognito-migration"
    function = d.client("lambda")
    logs = d.client("logs")
    group = "/aws/lambda/" + name
    lookup(logs.create_log_group,["ResourceAlreadyExistsException"],logGroupName=group)
    logs.put_retention_policy(logGroupName=group,retentionInDays=14)
    role = d.role("cognito-migration","lambda.amazonaws.com",[
        statement(["ec2:CreateNetworkInterface","ec2:DescribeNetworkInterfaces","ec2:DescribeSubnets",
                   "ec2:DeleteNetworkInterface","ec2:AssignPrivateIpAddresses","ec2:UnassignPrivateIpAddresses"],"*"),
        statement(["logs:CreateLogStream","logs:PutLogEvents"],f"arn:aws:logs:{d.region}:{d.account}:log-group:{group}:*"),
        statement(["secretsmanager:GetSecretValue"],password_arn)],trust_condition={})
    settings = {"Role":role,"Timeout":5,"MemorySize":512,
        "VpcConfig":{"SubnetIds":subnets,"SecurityGroupIds":[task_sg]},
        "ImageConfig":{"EntryPoint":["/usr/local/bin/python","-m","awslambdaric"],
                       "Command":["backend.identity.migrate_user"],"WorkingDirectory":"/app"},
        "Environment":{"Variables":{"COGNITO_POOL_ID":config["pool"],"DB_HOST":db_host,
                    "DB_APP_SECRET_ARN":password_arn,"PYTHONUNBUFFERED":"1"}}}
    existing = lookup(function.get_function,["ResourceNotFoundException"],FunctionName=name)
    if not existing:
        for attempt in range(10):
            try:
                function.create_function(FunctionName=name,PackageType="Image",Code={"ImageUri":image},
                    Architectures=["arm64"],Tags={"Application":d.name},**settings)
                break
            except ClientError as exc:
                if (attempt == 9 or exc.response["Error"]["Code"] != "InvalidParameterValueException"
                        or "role" not in exc.response["Error"]["Message"].lower()):
                    raise
                time.sleep(4)
        function.get_waiter("function_active_v2").wait(FunctionName=name)
    else:
        current = existing["Configuration"]
        comparable = {**current,"ImageConfig":current.get("ImageConfigResponse",{}).get("ImageConfig"),
                      "VpcConfig":{k:sorted(current["VpcConfig"][k]) for k in settings["VpcConfig"]}}
        ordered = {**settings,"VpcConfig":{k:sorted(v) for k,v in settings["VpcConfig"].items()}}
        if any(comparable.get(k)!=v for k,v in ordered.items()):
            function.update_function_configuration(FunctionName=name,**settings)
            function.get_waiter("function_updated_v2").wait(FunctionName=name)
        if existing["Code"]["ImageUri"] != image:
            function.update_function_code(FunctionName=name,ImageUri=image)
            function.get_waiter("function_updated_v2").wait(FunctionName=name)
    arn = function.get_function_configuration(FunctionName=name)["FunctionArn"]
    lookup(function.add_permission,["ResourceConflictException"],FunctionName=name,StatementId="cognito-user-migration",
           Action="lambda:InvokeFunction",Principal="cognito-idp.amazonaws.com",SourceArn=config["pool_arn"],SourceAccount=d.account)
    cognito = cognito_client(d)
    pool = cognito.describe_user_pool(UserPoolId=config["pool"])["UserPool"]
    if pool.get("LambdaConfig",{}).get("UserMigration") != arn:
        cognito.update_user_pool(UserPoolId=config["pool"],LambdaConfig={**pool.get("LambdaConfig",{}),"UserMigration":arn},
                                 **config["pool_settings"])


def api_permissions(config):
    from aws import statement

    return statement(["cognito-idp:AdminInitiateAuth","cognito-idp:AdminGetUser","cognito-idp:AdminCreateUser",
                      "cognito-idp:AdminSetUserPassword","cognito-idp:AdminDeleteUser"],config["pool_arn"])


def login_environment(d, config):
    return {"COGNITO_POOL_ID":config["pool"],"COGNITO_LOGIN_CLIENT":config["login"],
            "COGNITO_USE_FIPS":"1" if d.region.startswith(("us-", "ca-")) else "0"}
