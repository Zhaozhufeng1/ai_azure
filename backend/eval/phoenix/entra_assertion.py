"""Sidecar: keeps a federated Entra assertion on disk for Phoenix's sign-in.

Phoenix signs users in with Entra ID as a confidential client without a
secret (TOKEN_ENDPOINT_AUTH_METHOD=client_assertion_jwt): on every token
request it reads a JWT from a file and sends it as the client assertion. The
app registration trusts Phoenix's managed identity (federated credential), so
the JWT is that identity's token for api://AzureADTokenExchange.

This loop writes it to ASSERTION_FILE (a volume shared with the Phoenix
container) and refreshes it every REFRESH_SECONDS. The write is atomic
(rename), so Phoenix never reads half a token.

    AZURE_CLIENT_ID   the managed identity
    ASSERTION_FILE    default /var/run/entra/assertion
    REFRESH_SECONDS   default 600 (managed identity tokens live for hours)
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

from azure.identity import ManagedIdentityCredential

SCOPE = "api://AzureADTokenExchange/.default"
logger = logging.getLogger("entra-assertion")


def write_atomically(path: Path, token: str) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(token)
    tmp.chmod(0o640)
    tmp.replace(path)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    path = Path(os.environ.get("ASSERTION_FILE", "/var/run/entra/assertion"))
    refresh = int(os.environ.get("REFRESH_SECONDS", "600"))
    credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID"))
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            write_atomically(path, credential.get_token(SCOPE).token)
            logger.info("Assertion refreshed")
            wait = refresh
        except Exception:  # noqa: BLE001
            # Sign-ins fail until the next refresh works; keep trying sooner.
            logger.exception("Could not refresh the assertion")
            wait = 30
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
