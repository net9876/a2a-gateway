"""Local demo: call an agent through the gateway as a standard A2A client.

    uv run python scripts/demo_client.py echo "hello"            # a2a-sdk client, A2A 1.0
    uv run python scripts/demo_client.py echo-legacy "hello" --raw03  # raw A2A 0.3 JSON-RPC

Needs a dev token: A2AGW_DEMO_TOKEN (see README, "Local demo").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid

import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.helpers.proto_helpers import new_text_message
from a2a.types import Role, SendMessageRequest
from google.protobuf.json_format import MessageToDict

GATEWAY = os.environ.get("A2AGW_PUBLIC_URL", "http://127.0.0.1:8080")


async def via_sdk(alias: str, text: str, token: str) -> None:
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        client = await ClientFactory(
            ClientConfig(httpx_client=http, streaming=True)
        ).create_from_url(f"{GATEWAY}/agents/{alias}")
        request = SendMessageRequest(message=new_text_message(text, role=Role.ROLE_USER))
        async for event in client.send_message(request):
            print(json.dumps(MessageToDict(event), indent=2))


async def via_raw_03(alias: str, text: str, token: str) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "message": {
                "kind": "message",
                "messageId": uuid.uuid4().hex,
                "role": "user",
                "parts": [{"kind": "text", "text": text}],
            }
        },
    }
    async with httpx.AsyncClient() as http:
        resp = await http.post(
            f"{GATEWAY}/agents/{alias}", json=body, headers={"Authorization": f"Bearer {token}"}
        )
        print(resp.status_code, json.dumps(resp.json(), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("alias")
    parser.add_argument("text")
    parser.add_argument("--raw03", action="store_true", help="send a raw A2A 0.3 request")
    args = parser.parse_args()
    token = os.environ["A2AGW_DEMO_TOKEN"]
    asyncio.run((via_raw_03 if args.raw03 else via_sdk)(args.alias, args.text, token))


if __name__ == "__main__":
    main()
