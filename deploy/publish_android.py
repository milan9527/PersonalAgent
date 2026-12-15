"""Publish a signed Android update to the website's private S3 origin."""
import argparse
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_CERT = "f7b3e642f170e2f1cb48e4ba5fb2d89e667263f0e6bfde5a9662045db384c104"


def current(s3, bucket, key):
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        return None


def publish(args):
    info = json.loads((ROOT / "android/release.json").read_text())
    data = args.apk.read_bytes()
    details = subprocess.check_output([args.aapt2, "dump", "badging", str(args.apk)], text=True)
    match = re.search(r"^package: name='com\.personaldsh\.assistant' versionCode='(\d+)' versionName='([^']+)'", details, re.M)
    if not match or (int(match[1]), match[2]) != (info["versionCode"], info["versionName"]):
        raise ValueError("APK identity/version does not match android/release.json")
    signature = subprocess.check_output([args.apksigner, "verify", "--print-certs", str(args.apk)], text=True)
    certs = re.findall(r"^Signer #\d+ certificate SHA-256 digest: (\w+)$", signature, re.M)
    if certs != [args.cert_sha256.lower()]:
        raise ValueError("Unexpected release signer")
    digest = hashlib.sha256(data).hexdigest()
    manifest = json.dumps({**info, "size": len(data), "sha256": digest}, ensure_ascii=False, indent=2) + "\n"

    cloudfront = boto3.client("cloudfront")
    dist = cloudfront.get_distribution_config(Id=args.distribution_id)["DistributionConfig"]
    origin = next(o for o in dist["Origins"]["Items"] if o["Id"] == dist["DefaultCacheBehavior"]["TargetOriginId"])
    if not origin.get("OriginAccessControlId") or ".s3." not in origin["DomainName"]:
        raise ValueError("Expected the website's S3 origin with OAC")
    bucket = origin["DomainName"].split(".s3.", 1)[0]
    s3 = boto3.client("s3", region_name=args.region)
    latest = "android/latest.json"
    previous = current(s3, bucket, latest)
    if previous:
        old = json.loads(s3.get_object(Bucket=bucket, Key=latest, IfMatch=previous["ETag"])["Body"].read())
        if old["versionCode"] > info["versionCode"] or (old["versionCode"] == info["versionCode"] and old["sha256"] != digest):
            raise ValueError("Use a higher versionCode for a different APK")
    filename = f"personal-assistant-{info['versionName']}.apk"
    key = "android/" + filename
    artifact = current(s3, bucket, key)
    if artifact:
        if artifact.get("Metadata", {}).get("sha256") != digest or artifact["ContentLength"] != len(data):
            raise ValueError("This versioned APK already exists with different bytes")
    else:
        s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/vnd.android.package-archive",
                      ContentDisposition=f'attachment; filename="{filename}"', CacheControl="public,max-age=31536000,immutable",
                      Metadata={"sha256": digest}, IfNoneMatch="*")
    condition = {"IfMatch": previous["ETag"]} if previous else {"IfNoneMatch": "*"}
    s3.put_object(Bucket=bucket, Key=latest, Body=manifest.encode(), ContentType="application/json; charset=utf-8",
                  CacheControl="no-cache, max-age=0, must-revalidate", **condition)
    invalidation = cloudfront.create_invalidation(DistributionId=args.distribution_id, InvalidationBatch={
        "CallerReference": str(uuid.uuid4()), "Paths": {"Quantity": 2, "Items": ["/" + latest, "/" + key]}})
    print(f"Published {key}, SHA-256 {digest}", flush=True)
    cloudfront.get_waiter("invalidation_completed").wait(DistributionId=args.distribution_id,
        Id=invalidation["Invalidation"]["Id"], WaiterConfig={"Delay": 4, "MaxAttempts": 150})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distribution-id", required=True)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--apk", type=Path, default=ROOT / "android/app/build/outputs/apk/release/app-release.apk")
    parser.add_argument("--aapt2", default="aapt2")
    parser.add_argument("--apksigner", default="apksigner")
    parser.add_argument("--cert-sha256", default=PRODUCTION_CERT)
    publish(parser.parse_args())
