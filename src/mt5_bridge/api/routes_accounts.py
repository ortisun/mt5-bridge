"""GET /v1/accounts and POST /v1/accounts/{alias}/activate: the operator's
account catalogue and the switch between its accounts (core.account_switch).

The catalogue lives in the secret store; the API shows each account's alias,
login and server, never its password.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Request

from mt5_bridge.api.app_state import AppState, get_state
from mt5_bridge.api.errors import problem_for
from mt5_bridge.api.schemas import AccountActivationResponse, AccountEntryResponse
from mt5_bridge.core.account_switch import AccountsUnavailable, AccountSwitcher

router = APIRouter(prefix="/v1", tags=["accounts"])


def switcher_of(state: AppState) -> AccountSwitcher:
    if state.account_switcher is None:
        raise AccountsUnavailable(
            "no account catalogue is configured (MT5_BRIDGE_SECRET_BACKEND=openbao)"
        )
    return state.account_switcher


@router.get("/accounts", response_model=list[AccountEntryResponse])
async def list_accounts(*, request: Request) -> list[AccountEntryResponse]:
    accounts = await switcher_of(get_state(request)).list_accounts()
    return [
        AccountEntryResponse(
            alias=account.entry.alias,
            login=account.entry.login,
            server=account.entry.server,
            active=account.active,
        )
        for account in accounts
    ]


@router.post("/accounts/{alias}/activate", response_model=AccountActivationResponse)
async def activate_account(
    alias: Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,64}$")], *, request: Request
) -> AccountActivationResponse:
    """Bind the terminal to another catalogue account; audited."""
    state = get_state(request)
    previous_account_id = state.expected_account_id
    outcome = "FAILED"
    try:
        result = await switcher_of(state).activate(alias)
        outcome = "SWITCHED" if result.switched else "ALREADY_ACTIVE"
    except Exception as error:
        # A refused or blocked switch is audited too (plan §112): it may
        # have engaged the kill switch.
        problem = problem_for(error)
        outcome = problem.code if problem is not None else "FAILED"
        raise
    finally:
        state.audit.record(
            now=state.clock.now_utc(),
            account_id=previous_account_id,
            method="POST",
            path=f"/v1/accounts/{alias}/activate",
            payload_hash=None,
            outcome=outcome,
            client=request.client,
        )
    return AccountActivationResponse(
        alias=result.entry.alias,
        login=result.entry.login,
        server=result.entry.server,
        active=True,
        switched=result.switched,
    )
