"""Shared test fixtures."""

import pytest
from unittest.mock import AsyncMock, patch


@pytest.fixture(autouse=True)
def sender_address_is_branch():
    """No network in tests: every sender address is a branch unless a test patches this itself."""
    with patch(
        "src.nova_poshta.client.NovaPoshtaClient.is_warehouse_ref",
        new_callable=AsyncMock,
        return_value=True,
    ) as m:
        yield m
