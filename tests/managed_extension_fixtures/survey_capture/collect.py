"""Synthetic collection client: no processor/app route and no subject selector."""

import json
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def main():
    config = json.load(sys.stdin)
    request = Request(
        config["origin"] + "/api/v1/source-materials",
        method="POST",
        data=json.dumps(config["point"]).encode(),
        headers={
            "Authorization": "Bearer " + config["token"],
            "Origin": config["origin"],
            "Content-Type": "application/json",
            "X-Ear-Material-Kind": "survey_fix",
            "X-Ear-Material-Version": "1",
            "X-Ear-Material-Id": "same-event",
            "X-Ear-Material-Captured-At": "2026-01-12T03:00:00Z",
        },
    )
    try:
        response = build_opener(ProxyHandler({})).open(request, timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        print(json.dumps({"status": response.status, "response": json.load(response)}))


if __name__ == "__main__":
    main()
