"""Chat model choices from the Amazon Bedrock catalog in the deployment region."""
import os
import threading
import time

import boto3

DEFAULT_MODEL = "us.openai.gpt-6.2-sol"
_cache = {}
_lock = threading.Lock()


def default_model():
    return os.getenv("BEDROCK_MODEL") or DEFAULT_MODEL


def catalog():
    region = boto3.Session().region_name or "us-east-1"
    with _lock:
        saved = _cache.get(region)
        if saved and time.monotonic() < saved[0]:
            return saved[1]
        bedrock = boto3.client("bedrock",region_name=region)
        foundations = bedrock.list_foundation_models()["modelSummaries"]
        profiles = {}
        for page in bedrock.get_paginator("list_inference_profiles").paginate(typeEquals="SYSTEM_DEFINED"):
            for item in page["inferenceProfileSummaries"]:
                if item["status"]=="ACTIVE":
                    for model in item["models"]:
                        profiles.setdefault(model["modelArn"].split("/")[-1],set()).add(item["inferenceProfileId"])
        items = []
        for model in foundations:
            if model["modelLifecycle"]["status"] != "ACTIVE" or not model.get("responseStreamingSupported"):
                continue
            if "TEXT" not in model["inputModalities"] or "TEXT" not in model["outputModalities"]:
                continue
            key = model["modelId"]
            ids = sorted(profiles.get(key,()),key=lambda x:(x.startswith("global."),x))
            routes = ids or ([key] if "ON_DEMAND" in model["inferenceTypesSupported"] else [])
            if not routes:
                continue
            route = default_model() if default_model() in routes else routes[0]
            items.append({"id":route,"name":model["modelName"],"provider":model["providerName"]})
        items.sort(key=lambda x:(x["id"]!=default_model(),x["provider"],x["name"]))
        _cache[region] = time.monotonic()+600,items
        return items


def selected(model):
    if model == default_model():
        return model
    if not isinstance(model,str) or not any(x["id"] == model for x in catalog()):
        raise ValueError("该模型不在当前区域的 Bedrock 对话模型列表中。")
    return model
