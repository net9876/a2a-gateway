"""Azure OpenAI in Foundry, ``v1`` endpoint, signed in with the service's own identity."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import httpx

from modelgw.providers.base import Answer, ProviderError, Usage
from modelgw.registry.manifests import Deployment

TokenProvider = Callable[[], Awaitable[str]]


def entra_token(scope: str, azure_client_id: str | None) -> TokenProvider:
    """A token for the models. ``azure-identity`` keeps it until shortly before it expires."""
    holder: list[Any] = []

    async def token() -> str:
        import anyio

        if not holder:
            from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

            holder.append(
                ManagedIdentityCredential(client_id=azure_client_id)
                if azure_client_id
                else DefaultAzureCredential(exclude_interactive_browser_credential=True)
            )
        got = await anyio.to_thread.run_sync(holder[0].get_token, scope)
        return str(got.token)

    return token


def _count(value: object) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _part(value: dict[str, Any], group: str, name: str) -> int:
    details = value.get(group)
    return _count(cast(dict[str, Any], details).get(name)) if isinstance(details, dict) else 0


def _usage(raw: object) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    u = cast(dict[str, Any], raw)
    if not isinstance(u.get("prompt_tokens"), int):
        return None
    given = _count(u["prompt_tokens"])
    return Usage(
        input_tokens=given,
        output_tokens=_count(u.get("completion_tokens")),
        cached_input_tokens=min(_part(u, "prompt_tokens_details", "cached_tokens"), given),
        reasoning_tokens=_part(u, "completion_tokens_details", "reasoning_tokens"),
    )


def _retry_after(resp: httpx.Response) -> int | None:
    value = resp.headers.get("retry-after", "")
    return min(int(value), 3600) if value.isdigit() else None


def _failed(resp: httpx.Response) -> ProviderError:
    """From the status and the error's code only: its text may quote the request."""
    try:
        code = str(resp.json()["error"].get("code"))
    except (ValueError, KeyError, TypeError, AttributeError):
        code = ""
    status = resp.status_code
    if status == 429:
        return ProviderError("throttled", billed="no", retry_after=_retry_after(resp))
    if code == "content_filter":
        return ProviderError("content_filtered", billed="unknown")
    if code == "context_length_exceeded":
        return ProviderError("context_overflow", billed="no")
    if status == 408 or status >= 500:
        return ProviderError("unavailable", billed="unknown")
    return ProviderError("refused", billed="no")


def _choice(raw: dict[str, Any]) -> dict[str, Any]:
    source = raw["message"]
    message: dict[str, Any] = {"role": "assistant", "content": source.get("content")}
    if source.get("refusal") is not None:
        message["refusal"] = source["refusal"]
    if source.get("tool_calls"):
        message["tool_calls"] = [
            {
                "id": c["id"],
                "type": "function",
                "function": {
                    "name": c["function"]["name"],
                    "arguments": c["function"]["arguments"],
                },
            }
            for c in source["tool_calls"]
        ]
    return {"index": 0, "finish_reason": raw["finish_reason"], "message": message}


class AzureOpenAI:
    def __init__(self, client: httpx.AsyncClient, token: TokenProvider) -> None:
        self._client = client
        self._token = token

    def expects(self, deployment: Deployment) -> str:
        return f"{deployment.model.family}-{deployment.model.version}"

    async def chat(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> Answer:
        try:
            token = await self._token()
        except Exception as exc:
            raise ProviderError("unavailable", billed="no") from exc
        sent = {
            **body,
            "model": deployment.provider_deployment,
            "max_completion_tokens": max_output_tokens,
        }
        try:
            resp = await self._client.post(
                f"{address}/openai/v1/chat/completions",
                json=sent,
                headers={"Authorization": f"Bearer {token}"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ProviderError("unavailable", billed="no") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("unavailable", billed="unknown") from exc
        if resp.status_code != 200:
            raise _failed(resp)
        try:
            data = resp.json()
            return Answer(
                str(data["model"]), _choice(data["choices"][0]), _usage(data.get("usage"))
            )
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("unavailable", billed="unknown") from exc
