"""A courier pickup happens only after the courier button; otherwise the parcel always leaves from a branch."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.ai.schemas import ParsedRecipientInfo
from src.bot.handlers import (
    PENDING_SESSIONS,
    USER_ACTIVE_SESSIONS,
    USER_COURIER_ADDR_WAITING,
    register_handlers,
    router,
)
from src.bot.keyboards import WaybillActionCallback
from src.config import Settings
from src.nova_poshta.models import CityInfo, StreetInfo, WarehouseInfo
from src.storage import SenderProfile, UserSettingsManager

USER_ID = 777
SESSION_ID = "sess_sender_door"
NP = "src.nova_poshta.client.NovaPoshtaClient."


def _setup(tmp_path, with_donor: bool = True) -> UserSettingsManager:
    """Active account 'p_door' holds a street address; 'p_branch' (optional) holds a real branch."""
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
    if with_donor:
        mgr.add_sender_profile(USER_ID, SenderProfile(
            id="p_branch", name="Branch", nova_poshta_api_key="k1",
            sender_counterparty_ref="cp-branch", sender_contact_ref="ct-branch",
            sender_city_ref="city-branch", sender_city_name="Івано-Франківськ",
            sender_address_ref="wh-ref", sender_warehouse_name="Відділення №8 (до 10 кг): вул. Миколайчука, 30",
        ), set_active=False)
    mgr.add_sender_profile(USER_ID, SenderProfile(
        id="p_door", name="Door", nova_poshta_api_key="k2",
        sender_counterparty_ref="cp-door", sender_contact_ref="ct-door",
        sender_city_ref="city-door", sender_city_name="Калуш",
        sender_address_ref="door-ref", sender_warehouse_name="100-річчя Червоного Хреста вул. 30",
    ), set_active=True)
    PENDING_SESSIONS.clear()
    USER_ACTIVE_SESSIONS.clear()
    USER_COURIER_ADDR_WAITING.clear()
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


class FakeNP:
    """Records every Nova Poshta request; is_warehouse_ref knows one real branch: 'wh-ref'."""

    def __init__(self, check_fails: bool = False):
        self.calls = []
        self.check_fails = check_fails

    async def post(self, model_name, called_method, method_properties, **_):
        self.calls.append((f"{model_name}/{called_method}", method_properties))
        if model_name == "Counterparty":
            return {"data": [{"Ref": "rcp", "ContactPerson": {"data": [{"Ref": "rct"}]}}]}
        if model_name == "Address":
            return {"data": [{"Ref": "new-door-ref", "Description": "вул. Шевченка, 10"}]}
        if called_method == "save":
            return {"data": [{"IntDocNumber": "20450000000001", "Ref": "doc", "CostOnSite": 80, "EstimatedDeliveryDate": "12.12.2026"}]}
        return {"data": []}

    async def is_branch(self, ref):
        if self.check_fails:
            raise RuntimeError("To many requests")
        return ref == "wh-ref"

    def sent(self, name):
        return [props for n, props in self.calls if n == name]

    def patches(self):
        return (
            patch(NP + "_post", new_callable=AsyncMock, side_effect=self.post),
            patch(NP + "is_warehouse_ref", new_callable=AsyncMock, side_effect=self.is_branch),
            patch(NP + "search_street", new_callable=AsyncMock, return_value=[
                StreetInfo(Ref="street-ref", Description="Шевченка", StreetsType="вул.", CityRef="city-branch"),
            ]),
        )


async def _press(action: str):
    handler = next(h.callback for h in reversed(router.callback_query.handlers) if "process_waybill_callback" in str(h.callback))
    callback = MagicMock()
    callback.from_user.id = USER_ID
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    await handler(callback, WaybillActionCallback(action=action, session_id=SESSION_ID))
    return callback


async def _send_text(text: str):
    handler = next(h.callback for h in reversed(router.message.handlers) if "process_text_message" in str(h.callback))
    message = MagicMock()
    message.text = text
    message.from_user.id = USER_ID
    message.answer = AsyncMock()
    message.bot.edit_message_reply_markup = AsyncMock()
    await handler(message)
    return message


@pytest.mark.asyncio
async def test_street_sender_address_is_replaced_with_branch_of_another_account(tmp_path):
    mgr, np = _setup(tmp_path), FakeNP()
    p1, p2, p3 = np.patches()
    with p1, p2, p3:
        await _press("confirm")
    doc = np.sent("InternetDocument/save")[0]
    assert (doc["SenderAddress"], doc["CitySender"], doc["ServiceType"]) == ("wh-ref", "city-branch", "WarehouseWarehouse")
    assert doc["Sender"] == "cp-door"                       # still the active account, only the branch is borrowed
    assert not np.sent("Address/save")
    assert mgr.get_active_profile(USER_ID).sender_address_ref == "wh-ref"   # saved: no repeat next time


@pytest.mark.asyncio
async def test_courier_pickup_only_after_button_and_typed_address(tmp_path):
    _setup(tmp_path)
    np = FakeNP()
    p1, p2, p3 = np.patches()
    with p1, p2, p3:
        card = (await _press("back_to_card")).message.edit_text.call_args
        assert "Відправка з:* Івано-Франківськ, Відділення №8" in card[0][0]
        assert any(b.text == "🚚 Кур'єрська доставка" for row in card[1]["reply_markup"].inline_keyboard for b in row)

        await _press("courier")
        assert USER_COURIER_ADDR_WAITING[USER_ID] == SESSION_ID
        message = await _send_text("вул. Шевченка 10, кв. 5")
        assert "Кур'єр забере з:* Івано-Франківськ, вул. Шевченка, буд. 10, кв. 5" in message.answer.call_args[0][0]
        assert USER_ID not in USER_COURIER_ADDR_WAITING
        assert not np.sent("Address/save")                  # nothing is registered before "Створити ТТН"

        await _press("confirm")
    addr = np.sent("Address/save")[0]
    assert (addr["CounterpartyRef"], addr["StreetRef"], addr["BuildingNumber"], addr["Flat"]) == ("cp-door", "street-ref", "10", "5")
    doc = np.sent("InternetDocument/save")[0]
    assert (doc["SenderAddress"], doc["CitySender"], doc["ServiceType"]) == ("new-door-ref", "city-branch", "DoorsWarehouse")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_donor, check_fails", [(False, False), (True, True)])
async def test_no_waybill_when_no_branch_is_known_or_the_check_fails(tmp_path, with_donor, check_fails):
    _setup(tmp_path, with_donor=with_donor)
    np = FakeNP(check_fails=check_fails)
    p1, p2, p3 = np.patches()
    with p1, p2, p3:
        callback = await _press("confirm")
    assert not np.sent("InternetDocument/save")
    assert callback.answer.call_args[1].get("show_alert") is True
    assert SESSION_ID in PENDING_SESSIONS
