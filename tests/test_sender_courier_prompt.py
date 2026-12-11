"""A sender address that is a street (not a branch) must never create a courier-pickup waybill silently."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.ai.schemas import ParsedRecipientInfo
from src.bot.handlers import PENDING_SESSIONS, USER_ACTIVE_SESSIONS, register_handlers, router
from src.bot.keyboards import WaybillActionCallback
from src.config import Settings
from src.nova_poshta.models import CityInfo, CounterpartyRecipientResult, WarehouseInfo, WaybillCreateResult
from src.storage import SenderProfile, UserSettingsManager

USER_ID = 777
SESSION_ID = "sess_sender_door"
NP = "src.nova_poshta.client.NovaPoshtaClient."


@pytest.fixture
def manager(tmp_path):
    mgr = UserSettingsManager(
        filepath=str(tmp_path / "s.json"),
        drafts_filepath=str(tmp_path / "d.json"),
        scansheets_filepath=str(tmp_path / "r.json"),
    )
    register_handlers(
        settings=Settings(TELEGRAM_BOT_TOKEN="dummy"),
        ai_extractor=MagicMock(),
        np_client=MagicMock(),
        storage_manager=mgr,
    )
    common = dict(sender_counterparty_ref="cp", sender_contact_ref="ct", sender_city_ref="city-if", sender_city_name="Івано-Франківськ")
    mgr.add_sender_profile(USER_ID, SenderProfile(
        id="p_branch", name="Branch", nova_poshta_api_key="k1",
        sender_address_ref="wh-ref", sender_warehouse_name="Відділення №8 (до 10 кг): вул. Миколайчука, 30", **common,
    ), set_active=False)
    mgr.add_sender_profile(USER_ID, SenderProfile(
        id="p_door", name="Door", nova_poshta_api_key="k2",
        sender_address_ref="door-ref", sender_warehouse_name="100-річчя Червоного Хреста вул. 30", **common,
    ), set_active=True)
    PENDING_SESSIONS.clear()
    USER_ACTIVE_SESSIONS.clear()
    PENDING_SESSIONS[SESSION_ID] = {
        "user_id": USER_ID,
        "parsed_info": ParsedRecipientInfo(first_name="Іван", last_name="Іваненко", phone="0501234567", city_name="Київ", warehouse_number=1),
        "city": CityInfo(Ref="rec-city", Description="Київ"),
        "warehouse": WarehouseInfo(Ref="rec-wh", Description="Відділення №1", Number="1", TypeOfWarehouse="Branch", CityRef="rec-city"),
        "payer_type": "Recipient",
        "declared_value": 500.0,
        "cargo_description": "Посилка",
        "cod_amount": 0.0,
    }
    USER_ACTIVE_SESSIONS[USER_ID] = SESSION_ID
    return mgr


async def _press(action: str):
    """Press a waybill button; return (callback, create_waybill mock)."""
    handler = next(h.callback for h in reversed(router.callback_query.handlers) if "process_waybill_callback" in str(h.callback))
    callback = MagicMock()
    callback.from_user.id = USER_ID
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    with patch(NP + "is_warehouse_ref", new_callable=AsyncMock, side_effect=lambda ref: ref == "wh-ref"), \
         patch(NP + "create_recipient_counterparty", new_callable=AsyncMock,
               return_value=CounterpartyRecipientResult(counterparty_ref="rcp", contact_person_ref="rct")), \
         patch(NP + "create_waybill", new_callable=AsyncMock,
               return_value=WaybillCreateResult(int_doc_number="20450000000001", ref="doc", cost=80.0, estimated_delivery_date="12.12.2026")) as create:
        await handler(callback, WaybillActionCallback(action=action, session_id=SESSION_ID))
    return callback, create


@pytest.mark.asyncio
async def test_door_sender_address_asks_before_creating(manager):
    callback, create = await _press("confirm")
    create.assert_not_called()
    assert "кур'єрський забір" in callback.message.edit_text.call_args[0][0]
    buttons = [b.text for row in callback.message.edit_text.call_args[1]["reply_markup"].inline_keyboard for b in row]
    assert any("Відділення №8" in b for b in buttons)   # the default branch from the other profile is offered
    assert SESSION_ID in PENDING_SESSIONS


@pytest.mark.asyncio
async def test_preview_card_shows_departure_point_and_flags_street_address(manager):
    callback, _ = await _press("back_to_card")
    card = callback.message.edit_text.call_args[0][0]
    assert "Відправка з:* Івано-Франківськ, 100-річчя Червоного Хреста вул. 30" in card
    assert "Це адреса, а не відділення" in card


@pytest.mark.asyncio
async def test_courier_choice_creates_doors_waybill(manager):
    _, create = await _press("sender_courier")
    assert create.call_args[1]["service_type"] == "DoorsWarehouse"
    assert manager.get_active_profile(USER_ID).sender_address_ref == "door-ref"   # one waybill only, nothing saved


@pytest.mark.asyncio
async def test_branch_choice_saves_branch_and_creates_warehouse_waybill(manager):
    _, create = await _press("sender_branch")
    assert create.call_args[1]["service_type"] == "WarehouseWarehouse"
    door_profile = next(p for p in manager.get_sender_profiles(USER_ID) if p.id == "p_door")
    assert door_profile.sender_address_ref == "wh-ref"
