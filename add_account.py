import json
import os
import re
import sys
import time
import webbrowser
from pathlib import Path

from dotenv import load_dotenv
from plaid import ApiClient, Configuration, Environment
from plaid.api import plaid_api
from plaid.exceptions import ApiException
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import (
    ItemPublicTokenExchangeRequest,
)
from plaid.model.link_token_create_hosted_link import LinkTokenCreateHostedLink
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.link_token_get_request import LinkTokenGetRequest
from plaid.model.products import Products

PROJECT_DIR = Path(__file__).resolve().parent
ACCESS_DIR = PROJECT_DIR / ".plaid_access"
POLL_INTERVAL_SECONDS = 3
LINK_COMPLETION_TIMEOUT_SECONDS = 10 * 60


def env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"Missing {name}. Add it to {PROJECT_DIR / '.env'}.")
    return value


def plaid_client() -> plaid_api.PlaidApi:
    config = Configuration(
        host=Environment.Production,
        api_key={
            "clientId": env("PLAID_CLIENT_ID"),
            "secret": env("PLAID_SECRET"),
        },
    )
    return plaid_api.PlaidApi(ApiClient(config))


def plaid_json(data: object) -> dict:
    return ApiClient.sanitize_for_serialization(data)


def create_hosted_link_token(client: plaid_api.PlaidApi) -> dict:
    response = plaid_json(
        client.link_token_create(
            LinkTokenCreateRequest(
                client_name="Plaid Agent CLI",
                country_codes=[CountryCode("US"), CountryCode("CA")],
                language="en",
                products=[Products("transactions")],
                optional_products=[
                    Products("liabilities"),
                    Products("investments"),
                ],
                user=LinkTokenCreateRequestUser(client_user_id="local-user"),
                hosted_link=LinkTokenCreateHostedLink(),
            )
        )
    )
    if not response.get("hosted_link_url"):
        raise RuntimeError("Plaid did not return a hosted_link_url.")
    return response


def safe_filename(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "_", value)
    return value.strip("_") or "unknown_institution"


def save_access(result: dict, metadata: dict) -> Path:
    institution = metadata.get("institution") or {}
    identifier = (
        institution.get("institution_id")
        or institution.get("name")
        or result["item_id"]
    )
    path = ACCESS_DIR / f"{safe_filename(identifier)}.json"
    ACCESS_DIR.mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "access_token": result["access_token"],
                "item_id": result["item_id"],
                "institution": institution,
                "accounts": metadata.get("accounts", []),
                "link_session_id": metadata.get("link_session_id"),
                "request_id": result.get("request_id"),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    os.chmod(path, 0o600)
    return path


def exchange_and_save(
    client: plaid_api.PlaidApi, public_token: str, metadata: dict
) -> dict:
    result = plaid_json(
        client.item_public_token_exchange(
            ItemPublicTokenExchangeRequest(public_token=public_token)
        )
    )
    path = save_access(result, metadata)
    return {"saved_to": str(path), **result}


def extract_public_token(link_token_data: dict) -> tuple[str, dict] | None:
    for session in link_token_data.get("link_sessions") or []:
        results = session.get("results") or {}
        for item in results.get("item_add_results") or []:
            public_token = item.get("public_token")
            if public_token:
                metadata = {
                    "institution": item.get("institution") or {},
                    "accounts": item.get("accounts") or [],
                    "link_session_id": session.get("link_session_id"),
                }
                return public_token, metadata

        on_success = session.get("on_success") or {}
        public_token = on_success.get("public_token")
        if public_token:
            metadata = on_success.get("metadata") or {}
            metadata.setdefault("link_session_id", session.get("link_session_id"))
            return public_token, metadata

    return None


def extract_exit(link_token_data: dict) -> dict | None:
    for session in link_token_data.get("link_sessions") or []:
        exit_data = session.get("exit") or session.get("on_exit")
        if exit_data:
            return {
                "link_session_id": session.get("link_session_id"),
                **exit_data,
            }
    return None


def wait_for_public_token(
    client: plaid_api.PlaidApi, link_token: str
) -> tuple[str, dict]:
    deadline = time.monotonic() + LINK_COMPLETION_TIMEOUT_SECONDS
    request = LinkTokenGetRequest(link_token=link_token)

    while time.monotonic() < deadline:
        link_token_data = plaid_json(client.link_token_get(request))
        public_token = extract_public_token(link_token_data)
        if public_token:
            return public_token

        exit_data = extract_exit(link_token_data)
        if exit_data:
            raise RuntimeError(
                "Plaid Link exited before returning a public token:\n"
                + json.dumps(exit_data, indent=2, sort_keys=True)
            )

        time.sleep(POLL_INTERVAL_SECONDS)

    raise TimeoutError("Timed out waiting for Plaid Hosted Link to finish.")


def run() -> None:
    client = plaid_client()
    link_token_response = create_hosted_link_token(client)
    link_token = link_token_response["link_token"]
    hosted_link_url = link_token_response["hosted_link_url"]

    print(f"Opening {hosted_link_url}")
    webbrowser.open(hosted_link_url)
    print("Waiting for Plaid Hosted Link to finish...")

    public_token, metadata = wait_for_public_token(client, link_token)
    result = exchange_and_save(client, public_token, metadata)
    print(json.dumps(result, indent=2, sort_keys=True))


def main() -> None:
    load_dotenv(PROJECT_DIR / ".env")
    try:
        run()
    except ApiException as exc:
        print(exc.body or exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")


if __name__ == "__main__":
    main()
