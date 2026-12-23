"""Cognito account verification and AgentCore Identity service tokens."""
import os
import uuid
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from backend import users

AWS_TIMEOUTS = Config(connect_timeout=3,read_timeout=8,retries={"total_max_attempts":1})


def pool():
    config=AWS_TIMEOUTS.merge(Config(use_fips_endpoint=True)) if os.getenv("COGNITO_USE_FIPS")=="1" else AWS_TIMEOUTS
    return boto3.client("cognito-idp",config=config)


def login(name, password):
    cognito=pool()
    user_pool=os.environ["COGNITO_POOL_ID"]
    try:
        answer=cognito.admin_initiate_auth(UserPoolId=user_pool,ClientId=os.environ["COGNITO_LOGIN_CLIENT"],
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",AuthParameters={"USERNAME":name,"PASSWORD":password})
        if not answer.get("AuthenticationResult"):
            return None
        profile=cognito.admin_get_user(UserPoolId=user_pool,Username=name)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NotAuthorizedException","UserNotFoundException","UserNotConfirmedException",
                                               "PasswordResetRequiredException","TooManyRequestsException",
                                               "UserLambdaValidationException"):
            return None
        raise
    sub=next((a["Value"] for a in profile["UserAttributes"] if a["Name"]=="sub"),None)
    if not sub:
        raise RuntimeError("Cognito account missing subject")
    with users.connect() as db:
        row=db.execute("""UPDATE accounts SET cognito_sub=%s
            WHERE username=%s AND (cognito_sub IS NULL OR cognito_sub=%s) RETURNING id""",(sub,name,sub)).fetchone()
        if row:
            return users.new_session(db,row["id"])
    return None


def add_account(db, name, password):
    # Cognito controls password verification for new accounts. RDS owns the local profile.
    name=users.account_name(name,password)
    cognito=pool()
    settings={"UserPoolId":os.environ["COGNITO_POOL_ID"],"Username":name}
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("cognito-account:"+name,))
    if db.execute("SELECT 1 FROM accounts WHERE username=%s",(name,)).fetchone():
        raise ValueError("账号已存在。")
    user=cognito.admin_create_user(**settings,MessageAction="SUPPRESS",TemporaryPassword=password)["User"]
    try:
        cognito.admin_set_user_password(**settings,Password=password,Permanent=True)
        sub=next(a["Value"] for a in user["Attributes"] if a["Name"]=="sub")
        db.execute("INSERT INTO accounts(id,username,password,cognito_sub) VALUES(%s,%s,'',%s)",(uuid.uuid4(),name,sub))
    except Exception:
        cognito.admin_delete_user(**settings)
        raise


def migrate_user(event, _context):
    # The migration endpoint is only invoked by this pool. Never log the event.
    if event.get("triggerSource")!="UserMigration_Authentication" or event.get("userPoolId")!=os.environ["COGNITO_POOL_ID"]:
        raise ValueError("Unsupported migration request")
    if not os.getenv("DB_APP_PASSWORD"):
        os.environ["DB_APP_PASSWORD"]=boto3.client("secretsmanager",config=AWS_TIMEOUTS).get_secret_value(
            SecretId=os.environ["DB_APP_SECRET_ARN"])["SecretString"]
    name=event["userName"].strip().lower()
    password=event["request"].get("password")
    if not isinstance(password,str) or not 1<=len(password)<=256 or len(name)>96:
        raise ValueError("Account verification failed")
    with users.connect() as db:
        account=users.verify_password(db,name,password,unmigrated_only=True)
    if not account:
        raise ValueError("Account verification failed")
    event["response"].update(userAttributes={},finalUserStatus="CONFIRMED",messageAction="SUPPRESS",forceAliasCreation=False)
    return event


def service_token(region):
    identity=boto3.client("bedrock-agentcore",region_name=region,config=AWS_TIMEOUTS)
    workload=identity.get_workload_access_token(workloadName=os.environ["RUNTIME_WORKLOAD_NAME"])
    grant=identity.get_resource_oauth2_token(workloadIdentityToken=workload["workloadAccessToken"],
        resourceCredentialProviderName=os.environ["RUNTIME_TOKEN_PROVIDER"],
        scopes=[os.environ["RUNTIME_TOKEN_SCOPE"]],oauth2Flow="M2M")
    return grant["accessToken"]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def invoke_with_jwt(arn, session_id, payload, accept, timeout, trace_headers):
    region=arn.split(":")[3]
    query=urlencode({"qualifier":"DEFAULT"})
    url=f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{quote(arn,safe='')}/invocations?{query}"
    headers={"Authorization":"Bearer "+service_token(region),"Content-Type":"application/json","Accept":accept,
             "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id":session_id,**trace_headers}
    return build_opener(NoRedirect()).open(Request(url,payload,headers),timeout=timeout)
