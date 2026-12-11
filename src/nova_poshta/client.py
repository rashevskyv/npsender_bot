"""Async client for interacting with Nova Poshta API 2.0."""

import asyncio
import calendar
import datetime
import time
import logging
import re
from typing import Optional, List, Dict, Any, Tuple
import httpx

from src.config import Settings
from src.utils.text_cleaner import normalize_apostrophes, get_city_search_variants, clean_city_name
from src.nova_poshta.models import (
    CityInfo,
    WarehouseInfo,
    CounterpartyRecipientResult,
    WaybillCreateResult,
    WaybillItemInfo,
    ScanSheetInfo,
    StreetInfo,
    AddressSaveResult,
    CODItemInfo,
    CODMonthlyStats,
    TrackingDocumentDetails,
)

logger = logging.getLogger(__name__)

UKRAINIAN_MONTHS = {
    1: "Січень",
    2: "Лютий",
    3: "Березень",
    4: "Квітень",
    5: "Травень",
    6: "Червень",
    7: "Липень",
    8: "Серпень",
    9: "Вересень",
    10: "Жовтень",
    11: "Листопад",
    12: "Грудень",
}

_HTTP_TIMEOUT = httpx.Timeout(timeout=30.0, connect=10.0, read=25.0, write=15.0)
_http_client: Optional[httpx.AsyncClient] = None
_http_client_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_http_client() -> httpx.AsyncClient:
    """Return a shared keep-alive HTTP client (reuses TCP/TLS connections across API calls)."""
    global _http_client, _http_client_loop
    loop = asyncio.get_running_loop()
    # Connections are bound to the event loop, so recreate the client if the loop changed (tests).
    if _http_client is None or _http_client_loop is not loop or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
        _http_client_loop = loop
    return _http_client


def _clean_phone(phone_str: Optional[str]) -> str:
    """Extract digits from phone string and return last 9 digits."""
    if not phone_str:
        return ""
    digits = "".join(filter(str.isdigit, str(phone_str)))
    return digits[-9:] if len(digits) >= 9 else digits


def _extract_float_amount(val: Any) -> float:
    """Safely extract float currency amount from numbers or strings with formatting."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(" ", "").replace(",", ".")
    cleaned = "".join([c for c in s if c.isdigit() or c == "."])
    try:
        return float(cleaned) if cleaned else 0.0
    except (ValueError, TypeError):
        return 0.0



def classify_transfer_status(item: "CODItemInfo") -> str:
    """Classify a COD shipment by the money transfer back to the sender.

    Returns one of:
      "waiting"   — готівковий переказ чекає на відправника (НЕ ЗАБРАНО) — головне
      "collected" — переказ виплачено / забрано відправником
      "card"      — виплата на картку, забирати нічого
      "pending"   — посилку ще не отримали, гроші очікуються (переказу ще нема)
      "refused"   — відмова / повернення
      "draft"     — чернетка
    """
    if item.is_draft:
        return "draft"
    if item.is_refused:
        return "refused"

    state_name = (item.state_name or "").lower()

    if item.cod_payment_type == "card":
        return "card" if item.is_received else "pending"

    # Cash COD
    if item.is_received:
        # ponytail: cash collected-vs-waiting split uses NP StateId 11 (виплачено)
        # vs 9/10/106 (отримано, переказ ще в касі). If real codes differ, narrow
        # here; the exact per-transfer signal is tracking RedeliveryNum.
        if item.state_id == "11" or any(w in state_name for w in ["виплачено", "видано грошовий переказ", "переказ видано"]):
            return "collected"
        return "waiting"
    return "pending"


def is_arrived_for_pickup(state_id: str, state_name: str) -> bool:
    """True when an incoming shipment has arrived (branch / postomat) and waits for the recipient.

    NP StateId 7 = "Прибув у відділення" (verified on live data); 8 = arrived at a branch/postomat.
    In-transit (5), address changed (104), preparing (4) are not "waiting" yet.
    """
    return str(state_id) in ("7", "8") or "прибув" in (state_name or "").lower()


def _name_matches(user_name: Optional[str], target_name: Optional[str]) -> bool:
    """Check if any word in user_name matches target_name."""
    if not user_name or not target_name:
        return False
    u_words = [w.lower().strip() for w in user_name.split() if len(w.strip()) > 2]
    t_lower = target_name.lower()
    return any(w in t_lower for w in u_words)


def check_is_light_return(doc: Dict[str, Any]) -> bool:
    """Check if a document dictionary represents a Nova Poshta Light Return ('Легке повернення')."""
    if not isinstance(doc, dict):
        return False

    # 1. Check LightReturnNumber
    lr_num = str(doc.get("LightReturnNumber", "") or "").strip()
    if lr_num and lr_num not in ("0", "False", "false", "None"):
        return True

    # 2. Check ServiceType / CargoType / TypeOfService
    service_type = str(
        doc.get("ServiceType", "")
        or doc.get("TypeOfService", "")
        or doc.get("CargoType", "")
        or ""
    ).lower()
    if any(k in service_type for k in ["lightreturn", "easyreturn", "легкеповернення"]):
        return True

    # 3. Check Description / CargoDescription / AdditionalInformation / Status / StateName
    text_fields = [
        str(doc.get("Description", "") or ""),
        str(doc.get("CargoDescriptionString", "") or ""),
        str(doc.get("AdditionalInformation", "") or ""),
        str(doc.get("AdditionalInformationEW", "") or ""),
        str(doc.get("StateName", "") or ""),
        str(doc.get("StateDescription", "") or ""),
        str(doc.get("Status", "") or ""),
        str(doc.get("UndeliveryReasons", "") or ""),
    ]
    for text in text_fields:
        lower_t = text.lower()
        if any(
            phrase in lower_t
            for phrase in [
                "легке повернення",
                "легкеповернення",
                "light return",
                "easy return",
                "повернення за програмою легке повернення",
            ]
        ):
            return True

    return False


def _extract_doc_year_month(doc: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """Extract (year, month) tuple from document date fields."""
    for field in ["DateTime", "CreateTime", "DateCreated", "Date"]:
        raw = doc.get(field)
        if raw is None:
            continue
        if isinstance(raw, (datetime.datetime, datetime.date)):
            return (raw.year, raw.month)
        if not isinstance(raw, (str, int, float)):
            continue
        raw_str = str(raw).strip()
        if not raw_str:
            continue
        # ISO format: YYYY-MM-DD, YYYY/MM/DD, YYYY.MM.DD
        m_iso = re.search(r"\b(\d{4})[-/.](\d{2})[-/.]\d{2}", raw_str)
        if m_iso:
            try:
                y = int(m_iso.group(1))
                m = int(m_iso.group(2))
                if 1900 <= y <= 2100 and 1 <= m <= 12:
                    return (y, m)
            except Exception:
                pass
        # UA format: DD.MM.YYYY, DD-MM-YYYY, DD/MM/YYYY
        m_ua = re.search(r"\b\d{2}[-./](\d{2})[-./](\d{4})\b", raw_str)
        if m_ua:
            try:
                m = int(m_ua.group(1))
                y = int(m_ua.group(2))
                if 1900 <= y <= 2100 and 1 <= m <= 12:
                    return (y, m)
            except Exception:
                pass
    return None


def _normalize_phone_doc(doc: Dict[str, Any], source: str = "phone") -> Dict[str, Any]:
    """Normalize document item returned by getOutgoingDocumentsByPhone or getIncomingDocumentsByPhone to standard waybill dict format."""
    num = str(doc.get("Number") or doc.get("IntDocNumber", "")).strip()
    cost_val = doc.get("Cost") or doc.get("CostOnSite") or "0"
    ap_cost = doc.get("AfterpaymentOnGoodsCost") or doc.get("RedeliverySum") or ""

    # Status / state mapping
    sc = str(doc.get("TrackingStatusCode", doc.get("StateId", doc.get("StatusCode", ""))))
    sn = str(doc.get("TrackingStatusName", doc.get("StateName", doc.get("Status", "Unspecified"))))

    rec_name = str(
        doc.get("RecipientFullName")
        or doc.get("RecipientName")
        or doc.get("RecipientContactPerson")
        or doc.get("RecipientDescription")
        or "N/A"
    )
    rec_phone = str(doc.get("PhoneRecipient") or doc.get("RecipientsPhone") or "")
    snd_name = str(
        doc.get("SenderName")
        or doc.get("SenderContactPerson")
        or doc.get("SenderDescription")
        or "N/A"
    )
    snd_phone = str(doc.get("PhoneSender") or doc.get("SendersPhone") or "")

    est_date = (
        doc.get("ScheduledDeliveryDate")
        or doc.get("ArrivalDateTime")
        or doc.get("EstimatedDeliveryDate")
    )

    is_lr = (
        bool(doc.get("LightReturn"))
        or bool(doc.get("LightReturnNumber"))
        or "легке повернення" in str(doc.get("CargoDescription", "")).lower()
    )

    card_mask = str(doc.get("CardMaskedNumber") or "").strip()

    return {
        "IntDocNumber": num,
        "Number": num,
        "Ref": str(doc.get("RefEW") or doc.get("Ref") or num),
        "DateTime": doc.get("DateTime") or doc.get("CreateTime", ""),
        "Cost": cost_val,
        "CostOnSite": cost_val,
        "StateId": sc,
        "StatusCode": sc,
        "StateName": sn,
        "Status": sn,
        "RecipientContactPerson": rec_name,
        "RecipientDescription": rec_name,
        "RecipientsPhone": rec_phone,
        "SenderContactPerson": snd_name,
        "SenderDescription": snd_name,
        "SendersPhone": snd_phone,
        "CityRecipientDescription": str(doc.get("CityRecipientDescription", "N/A")),
        "RecipientAddressDescription": str(doc.get("RecipientAddressDescription", "N/A")),
        "Description": str(doc.get("CargoDescription", "Посилка")),
        "EstimatedDeliveryDate": est_date,
        "AfterpaymentOnGoodsCost": ap_cost,
        # Payment-at-pickup fields (incoming): delivery cost, who still owes it, storage fee.
        "DocumentCost": doc.get("DocumentCost"),
        "ExpressWaybillPaymentStatus": doc.get("ExpressWaybillPaymentStatus"),
        "StoragePrice": doc.get("StoragePrice"),
        "RedeliverySum": str(doc.get("RedeliverySum", "")),
        "CardMaskedNumber": card_mask,
        "RedeliveryPaymentCard": card_mask,
        "LightReturn": is_lr,
        "LightReturnNumber": doc.get("LightReturnNumber", ""),
        "DeletionMark": bool(doc.get("DeletionMark", False)),
        "_source": source,
    }


class NovaPoshtaClient:
    """Nova Poshta API 2.0 client."""

    _waybills_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
    _incoming_waybills_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
    _city_settlement_cache: Dict[str, str] = {}
    _warehouse_ref_cache: Dict[str, bool] = {}


    def __init__(self, settings: Settings):
        self.api_key = settings.nova_poshta_api_key
        self.api_url = settings.nova_poshta_api_url
        self.settings = settings

    def invalidate_waybills_cache(self):
        """Clear in-memory waybills cache for this client's API key."""
        cache_key = self.api_key or "default"
        NovaPoshtaClient._waybills_cache = {
            k: v for k, v in NovaPoshtaClient._waybills_cache.items()
            if not k.startswith(cache_key)
        }
        NovaPoshtaClient._incoming_waybills_cache = {
            k: v for k, v in NovaPoshtaClient._incoming_waybills_cache.items()
            if not k.startswith(cache_key)
        }

    async def _fetch_raw_waybills_with_cache(
        self, days_back: int = 30, ttl_seconds: int = 300, user_phone: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fetch raw document list (combining getDocumentList and getOutgoingDocumentsByPhone) with cache."""
        cache_key = self.api_key or "default"
        now = time.time()

        if cache_key in NovaPoshtaClient._waybills_cache:
            ts, cached_docs = NovaPoshtaClient._waybills_cache[cache_key]
            if now - ts < ttl_seconds:
                logger.debug(f"Returning {len(cached_docs)} cached waybill docs for API key (age: {now - ts:.1f}s)")
                return cached_docs

        today = datetime.date.today()
        from_date = (today - datetime.timedelta(days=days_back)).strftime("%d.%m.%Y")
        to_date = today.strftime("%d.%m.%Y")

        docs = []
        try:
            res = await self._post(
                model_name="InternetDocument",
                called_method="getDocumentList",
                method_properties={
                    "DateTimeFrom": from_date,
                    "DateTimeTo": to_date,
                    "Page": "1",
                    "Limit": "100",
                    "GetFullList": "1",
                },
            )
            docs = res.get("data", [])
        except Exception as e:
            logger.warning(f"Error fetching getDocumentList: {e}")

        merged_map: Dict[str, Dict[str, Any]] = {
            str(d.get("IntDocNumber", "")): d for d in docs if d.get("IntDocNumber")
        }

        # Query getOutgoingDocumentsByPhone for real API keys to include branch-created (5900...) shipments
        if not (self.api_key and self.api_key.startswith("test_")):
            eff_phone = _clean_phone(user_phone) if user_phone else _clean_phone(getattr(self.settings, "sender_phone", None))
            try:
                p_props: Dict[str, Any] = {
                    "DateTimeFrom": from_date,
                    "DateTimeTo": to_date,
                }
                if eff_phone:
                    p_props["Phone"] = eff_phone
                res_phone = await self._post(
                    model_name="InternetDocument",
                    called_method="getOutgoingDocumentsByPhone",
                    method_properties=p_props,
                )
                p_data = res_phone.get("data", [])
                phone_docs = p_data[0].get("result", []) if p_data and isinstance(p_data[0], dict) else []
                for pdoc in phone_docs:
                    p_num = str(pdoc.get("Number", "")).strip()
                    if not p_num:
                        continue
                    norm = _normalize_phone_doc(pdoc, source="outgoing_by_phone")
                    if p_num not in merged_map:
                        merged_map[p_num] = norm
                    else:
                        for k in [
                            "StateId", "StatusCode", "StateName", "Status",
                            "EstimatedDeliveryDate", "AfterpaymentOnGoodsCost",
                            "RedeliverySum", "CardMaskedNumber", "RedeliveryPaymentCard",
                        ]:
                            if norm.get(k) and not merged_map[p_num].get(k):
                                merged_map[p_num][k] = norm[k]
            except Exception as e:
                logger.warning(f"Error fetching getOutgoingDocumentsByPhone: {e}")

        final_docs = list(merged_map.values())
        NovaPoshtaClient._waybills_cache[cache_key] = (now, final_docs)
        return final_docs

    async def _fetch_raw_incoming_waybills_with_cache(
        self, days_back: int = 30, ttl_seconds: int = 300, user_phone: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fetch raw incoming documents using getIncomingDocumentsByPhone with cache."""
        eff_phone = _clean_phone(user_phone) if user_phone else _clean_phone(getattr(self.settings, "sender_phone", None))
        cache_key = f"{self.api_key or 'default'}_{eff_phone or 'all'}"
        now = time.time()

        if cache_key in NovaPoshtaClient._incoming_waybills_cache:
            ts, cached_docs = NovaPoshtaClient._incoming_waybills_cache[cache_key]
            if now - ts < ttl_seconds:
                return cached_docs

        today = datetime.date.today()
        from_date = (today - datetime.timedelta(days=days_back)).strftime("%d.%m.%Y")
        to_date = today.strftime("%d.%m.%Y")

        docs = []
        try:
            p_props: Dict[str, Any] = {
                "DateTimeFrom": from_date,
                "DateTimeTo": to_date,
            }
            if eff_phone:
                p_props["Phone"] = eff_phone
            res_phone = await self._post(
                model_name="InternetDocument",
                called_method="getIncomingDocumentsByPhone",
                method_properties=p_props,
            )
            p_data = res_phone.get("data", [])
            phone_docs = p_data[0].get("result", []) if p_data and isinstance(p_data[0], dict) else []
            for pdoc in phone_docs:
                p_num = str(pdoc.get("Number", "")).strip()
                if not p_num:
                    continue
                docs.append(_normalize_phone_doc(pdoc, source="incoming_by_phone"))
        except Exception as e:
            logger.warning(f"Error fetching getIncomingDocumentsByPhone: {e}")

        NovaPoshtaClient._incoming_waybills_cache[cache_key] = (now, docs)
        return docs

    async def _post(
        self,
        model_name: str,
        called_method: str,
        method_properties: Dict[str, Any],
        max_retries: int = 3,
    ) -> Dict[str, Any]:
        """Make raw POST request to Nova Poshta API with automatic retry on network timeouts, connection drops, and rate limits."""
        payload = {
            "apiKey": self.api_key,
            "modelName": model_name,
            "calledMethod": called_method,
            "methodProperties": method_properties,
        }
        for attempt in range(max_retries + 1):
            try:
                response = await _get_http_client().post(self.api_url, json=payload)
                response.raise_for_status()
                data = response.json()
                if not data.get("success", False):
                    errors = ", ".join(data.get("errors", []))
                    warnings = ", ".join(data.get("warnings", []))
                    err_msg = f"Nova Poshta API Error [{model_name}/{called_method}]: {errors or warnings}"

                    if ("many requests" in err_msg.lower() or "too many" in err_msg.lower()) and attempt < max_retries:
                        backoff = 0.6 * (attempt + 1)
                        logger.warning(
                            f"Rate limited by Nova Poshta API ({err_msg}). Retrying in {backoff:.1f}s (attempt {attempt + 1}/{max_retries})..."
                        )
                        await asyncio.sleep(backoff)
                        continue

                    logger.error(err_msg)
                    raise RuntimeError(err_msg)
                return data
            except (httpx.TimeoutException, httpx.NetworkError) as net_err:
                err_type = type(net_err).__name__
                err_detail = str(net_err).strip() or err_type
                if attempt < max_retries:
                    backoff = 1.0 * (attempt + 1)
                    logger.warning(
                        f"Nova Poshta API connection/timeout error [{model_name}/{called_method}]: {err_type} ({err_detail}). "
                        f"Retrying in {backoff:.1f}s (attempt {attempt + 1}/{max_retries})..."
                    )
                    await asyncio.sleep(backoff)
                    continue

                logger.error(
                    f"Nova Poshta API connection/timeout error [{model_name}/{called_method}] exhausted all {max_retries + 1} attempts: {err_type} ({err_detail})"
                )
                raise RuntimeError(
                    f"Помилка з'єднання з сервером Нової Пошти [{model_name}/{called_method}]: {err_type} ({err_detail}). Спробуйте ще раз."
                ) from net_err

    async def fetch_sender_profile(self, api_key_override: Optional[str] = None) -> Dict[str, Any]:
        """Fetch Sender Counterparty info, Contact Person info, phone, and name from Nova Poshta API."""
        orig_key = self.api_key
        if api_key_override:
            self.api_key = api_key_override

        try:
            res = await self._post(
                model_name="Counterparty",
                called_method="getCounterparties",
                method_properties={"CounterpartyProperty": "Sender", "Page": "1"},
            )
            cps = res.get("data", [])
            if not cps:
                raise RuntimeError("Не знайдено контрагента відправника для цього API-ключа Нової Пошти.")

            cp_item = cps[0]
            cp_ref = cp_item.get("Ref", "")
            sender_name = cp_item.get("Description", "")

            # Get contact persons for this counterparty
            res_cp = await self._post(
                model_name="Counterparty",
                called_method="getCounterpartyContactPersons",
                method_properties={"Ref": cp_ref, "Page": "1"},
            )
            contacts = res_cp.get("data", [])
            contact_ref = ""
            phone = ""
            if contacts:
                contact_item = contacts[0]
                contact_ref = contact_item.get("Ref", "")
                phone = contact_item.get("Phones", "")
                first = contact_item.get("FirstName", "")
                last = contact_item.get("LastName", "")
                middle = contact_item.get("MiddleName", "")
                contact_full_name = f"{last} {first} {middle}".strip()
                if not contact_full_name:
                    contact_full_name = str(contact_item.get("Description", "")).strip()

                if not sender_name or "приватна особа" in sender_name.lower() or contact_full_name:
                    if contact_full_name:
                        sender_name = contact_full_name

            addr_data = await self.fetch_sender_address_from_api(counterparty_ref=cp_ref)
            sender_city_ref = addr_data.get("sender_city_ref", "")
            sender_address_ref = addr_data.get("sender_address_ref", "")
            sender_city_name = addr_data.get("sender_city_name", "")
            sender_warehouse_name = addr_data.get("sender_warehouse_name", "")

            return {
                "sender_counterparty_ref": cp_ref,
                "sender_contact_ref": contact_ref,
                "sender_name": sender_name,
                "sender_phone": phone,
                "sender_city_ref": sender_city_ref,
                "sender_address_ref": sender_address_ref,
                "sender_city_name": sender_city_name,
                "sender_warehouse_name": sender_warehouse_name,
                "api_sender_city_ref": sender_city_ref,
                "api_sender_address_ref": sender_address_ref,
                "api_sender_city_name": sender_city_name,
                "api_sender_warehouse_name": sender_warehouse_name,
            }
        finally:
            self.api_key = orig_key

    async def fetch_sender_address_from_api(
        self, counterparty_ref: Optional[str] = None
    ) -> Dict[str, str]:
        """Fetch sender departure address / warehouse configured in the Nova Poshta cabinet (website)."""
        cp_ref = counterparty_ref or self.settings.sender_counterparty_ref
        if not cp_ref:
            try:
                cps = await self.get_sender_counterparties()
                if cps:
                    cp_ref = cps[0].get("Ref", "")
            except Exception as e:
                logger.debug(f"Could not get sender counterparties: {e}")

        city_ref = ""
        address_ref = ""
        city_name = ""
        warehouse_name = ""

        # 1. Try Counterparty/getCounterpartyAddresses with different properties
        if cp_ref:
            for prop in ["Sender", "", "Recipient"]:
                try:
                    params: Dict[str, Any] = {"Ref": cp_ref}
                    if prop:
                        params["CounterpartyProperty"] = prop
                    res = await self._post(
                        model_name="Counterparty",
                        called_method="getCounterpartyAddresses",
                        method_properties=params,
                    )
                    addrs = res.get("data", [])
                    if addrs:
                        first = addrs[0]
                        city_ref = first.get("CityRef", "")
                        address_ref = first.get("Ref", "")
                        city_name = first.get("CityDescription", "")
                        warehouse_name = first.get("Description", "")
                        if city_ref and address_ref:
                            break
                except Exception as e:
                    logger.debug(f"Error querying getCounterpartyAddresses ({prop}): {e}")

        # 2. If still empty, check recent outgoing documents created on the site
        if not city_ref or not address_ref:
            try:
                res_docs = await self._post(
                    model_name="InternetDocument",
                    called_method="getDocumentList",
                    method_properties={"GetFullList": "0", "DateTime": "", "Page": "1"},
                )
                docs = res_docs.get("data", [])
                for doc in docs:
                    c_ref = doc.get("CitySender")
                    a_ref = doc.get("SenderAddress")
                    if c_ref and a_ref:
                        city_ref = c_ref
                        address_ref = a_ref
                        city_name = doc.get("CitySenderDescription", "")
                        warehouse_name = doc.get("SenderAddressDescription", "")
                        break
            except Exception as e:
                logger.debug(f"Error querying getDocumentList for departure address: {e}")

        return {
            "sender_city_ref": city_ref,
            "sender_address_ref": address_ref,
            "sender_city_name": city_name,
            "sender_warehouse_name": warehouse_name,
        }

    async def get_loyalty_info(self, api_key_override: Optional[str] = None) -> Dict[str, Any]:
        """Fetch client loyalty card details via LoyaltyUser/getLoyaltyInfoByApiKey."""
        orig_key = self.api_key
        if api_key_override:
            self.api_key = api_key_override

        try:
            res = await self._post(
                model_name="LoyaltyUser",
                called_method="getLoyaltyInfoByApiKey",
                method_properties={},
            )
            data = res.get("data", [])
            if not data:
                return {}
            card_info = data[0]
            first = card_info.get("FirstName", "")
            last = card_info.get("LastName", "")
            middle = card_info.get("MiddleName", "")
            full_name = f"{last} {first} {middle}".strip()
            if not full_name:
                full_name = str(card_info.get("FullName") or card_info.get("FullNameCounterparty") or "").strip()

            return {
                "full_name": full_name,
                "phone": card_info.get("Phone", ""),
                "loyalty_card": card_info.get("LoyaltyCard", ""),
                "loyalty_card_ref": card_info.get("LoyaltyCardRef", ""),
                "user_login": card_info.get("UserLogin", ""),
                "barcode_number": card_info.get("BarcodeNumber", ""),
                "card_type": card_info.get("LoyaltyCardType", ""),
                "card_subtype": card_info.get("LoyaltyCardSubtype", ""),
                "discount": card_info.get("Discount", 0),
                "email": card_info.get("Email", ""),
                "cid": card_info.get("Cid", ""),
            }
        except Exception as e:
            logger.warning(f"Failed to fetch loyalty info: {e}")
            return {}
        finally:
            self.api_key = orig_key

    async def get_settlement_ref(
        self, city_ref: str, city_name: Optional[str] = None
    ) -> Optional[str]:
        """Resolve SettlementRef for a given CityRef, utilizing memory cache or searchSettlements."""
        if not city_ref:
            return None
        cached = NovaPoshtaClient._city_settlement_cache.get(city_ref)
        if cached:
            return cached

        if not city_name:
            return None

        norm_city_name = clean_city_name(city_name)
        try:
            res = await self._post(
                model_name="Address",
                called_method="searchSettlements",
                method_properties={"CityName": norm_city_name, "Limit": "10"},
            )
            for grp in res.get("data", []):
                for addr in grp.get("Addresses", []):
                    d_city = addr.get("DeliveryCity")
                    s_ref = addr.get("Ref")
                    if d_city and s_ref:
                        NovaPoshtaClient._city_settlement_cache[d_city] = s_ref
                        if d_city == city_ref:
                            return s_ref
        except Exception as e:
            logger.debug(f"Failed to lookup SettlementRef for {city_name}: {e}")

        return NovaPoshtaClient._city_settlement_cache.get(city_ref)

    async def search_city(self, city_name: str) -> List[CityInfo]:
        """Search for a city by name with intelligent apostrophe normalization, phonetic variants, and settlement fallback."""
        variants = get_city_search_variants(city_name)
        if not variants:
            return []

        res = {"data": []}
        chosen_variant = variants[0]
        for v in variants:
            resp = await self._post(
                model_name="Address",
                called_method="getCities",
                method_properties={"FindByString": v, "Limit": "10"},
            )
            if resp.get("data"):
                res = resp
                chosen_variant = v
                break

        # Fallback to searchSettlements if getCities returned no data for all variants
        if not res.get("data"):
            for v in variants:
                try:
                    resp_s = await self._post(
                        model_name="Address",
                        called_method="searchSettlements",
                        method_properties={"CityName": v, "Limit": "10"},
                    )
                    s_data = resp_s.get("data", [])
                    if s_data and s_data[0].get("Addresses"):
                        cities = []
                        for addr in s_data[0].get("Addresses", []):
                            d_city = addr.get("DeliveryCity") or addr.get("Ref")
                            s_ref = addr.get("Ref")
                            if d_city and s_ref:
                                NovaPoshtaClient._city_settlement_cache[d_city] = s_ref
                            cities.append(
                                CityInfo(
                                    Ref=d_city or s_ref or "",
                                    Description=addr.get("MainDescription") or addr.get("Present", ""),
                                    AreaDescription=addr.get("Area"),
                                    RegionsDescription=addr.get("Region"),
                                    SettlementRef=s_ref,
                                )
                            )
                        if cities:
                            return cities
                except Exception as e:
                    logger.debug(f"Fallback searchSettlements error for '{v}': {e}")

        # Fallback to universal offline fuzzy database search if API returned no data for all variants
        if not res.get("data"):
            try:
                from src.utils.city_search import city_search_engine

                fuzzy_cities = city_search_engine.search(city_name, limit=10)
                if fuzzy_cities:
                    logger.info(
                        f"Resolved '{city_name}' via offline fuzzy search to: "
                        f"{[c.description for c in fuzzy_cities[:3]]}"
                    )
                    # Resolve SettlementRef for top candidate(s)
                    for fc in fuzzy_cities[:3]:
                        if not fc.settlement_ref:
                            clean_c_desc = clean_city_name(fc.description)
                            try:
                                s_ref = await self.get_settlement_ref(fc.ref, clean_c_desc)
                                if s_ref:
                                    fc.settlement_ref = s_ref
                            except Exception as e:
                                logger.debug(
                                    f"Failed resolving SettlementRef for fuzzy city {fc.description}: {e}"
                                )
                    return fuzzy_cities
            except Exception as e:
                logger.warning(f"Offline fuzzy city search failed for '{city_name}': {e}")

        settlement_map: Dict[str, str] = {}
        try:
            res_settle = await self._post(
                model_name="Address",
                called_method="searchSettlements",
                method_properties={"CityName": chosen_variant, "Limit": "10"},
            )
            for grp in res_settle.get("data", []):
                for addr in grp.get("Addresses", []):
                    d_city = addr.get("DeliveryCity")
                    s_ref = addr.get("Ref")
                    if d_city and s_ref:
                        settlement_map[d_city] = s_ref
                        NovaPoshtaClient._city_settlement_cache[d_city] = s_ref
        except Exception:
            pass

        cities = []
        for item in res.get("data", []):
            c_ref = item.get("Ref", "")
            s_ref = settlement_map.get(c_ref) or NovaPoshtaClient._city_settlement_cache.get(c_ref)
            cities.append(
                CityInfo(
                    Ref=c_ref,
                    Description=item.get("Description", ""),
                    AreaDescription=item.get("AreaDescription"),
                    RegionsDescription=item.get("RegionsDescription"),
                    SettlementRef=s_ref,
                )
            )
        return cities


    async def get_warehouse(
        self, city_ref: str, warehouse_number: int, is_postomat: bool = False
    ) -> Optional[WarehouseInfo]:
        """Find specific warehouse or postomat by number in given city."""
        res = await self._post(
            model_name="Address",
            called_method="getWarehouses",
            method_properties={
                "CityRef": city_ref,
                "FindByString": str(warehouse_number),
                "WarehouseId": str(warehouse_number),
                "Language": "UA",
                "Limit": "100",
            },
        )
        warehouses = res.get("data", [])
        target_num_str = str(warehouse_number)

        # Filter by number
        matched = []
        for item in warehouses:
            num = str(item.get("Number", "")).strip()
            if num == target_num_str:
                matched.append(item)

        if not matched:
            return None

        # If user explicitly wants a postomat or branch, try to filter by TypeOfWarehouse
        # Postomat type refs usually contain 'postomat' or TypeOfWarehouse 'f9316480-5f2d-425d-bc2c-ac7cd36078a6' / '841339c7-591a-42e2-8233-7a0a00f0ed6f'
        selected = matched[0]
        if is_postomat:
            for item in matched:
                desc = item.get("Description", "").lower()
                if "поштомат" in desc or "postomat" in desc:
                    selected = item
                    break

        return WarehouseInfo(
            Ref=selected.get("Ref", ""),
            Description=selected.get("Description", ""),
            Number=str(selected.get("Number", "")),
            TypeOfWarehouse=selected.get("TypeOfWarehouse", ""),
            CityRef=selected.get("CityRef", city_ref),
            CityDescription=selected.get("CityDescription"),
        )

    async def is_warehouse_ref(self, ref: str) -> bool:
        """True when ref is a branch or postomat, False when it is a street (courier) address."""
        cached = NovaPoshtaClient._warehouse_ref_cache.get(ref)
        if cached is None:
            res = await self._post(
                model_name="Address",
                called_method="getWarehouses",
                method_properties={"Ref": ref},
            )
            cached = bool(res.get("data"))
            NovaPoshtaClient._warehouse_ref_cache[ref] = cached
        return cached

    async def search_street(
        self,
        city_ref: str,
        street_name: str,
        settlement_ref: Optional[str] = None,
        city_name: Optional[str] = None,
    ) -> List[StreetInfo]:
        """Search for streets by name within a city with intelligent variations, settlement streets integration, and ranking."""
        raw_name = normalize_apostrophes(street_name).strip()
        if not raw_name or not city_ref:
            return []

        # Remove street type prefixes like вул., пров., etc.
        cleaned = raw_name
        street_prefixes = [
            "вул.", "вулиця", "пров.", "провулок", "просп.", "проспект", "пр-т",
            "бульв.", "бульвар", "б-р", "наб.", "набережна", "тупик", "узвіз",
            "площа", "майдан", "шосе", "алея", "проїзд", "дорога"
        ]
        for p in street_prefixes:
            pattern = rf"^{re.escape(p)}\s*|\s*{re.escape(p)}$"
            cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE).strip()

        words = [w for w in re.findall(r"[\w']+", cleaned) if len(w) >= 2]

        seen_refs = set()
        all_streets: List[StreetInfo] = []

        async def _query_get_street(query_str: str):
            if not query_str:
                return
            try:
                res = await self._post(
                    model_name="Address",
                    called_method="getStreet",
                    method_properties={
                        "CityRef": city_ref,
                        "FindByString": query_str,
                        "Page": "1",
                    },
                )
                for item in res.get("data", []):
                    ref_str = str(item.get("Ref", ""))
                    if ref_str and ref_str not in seen_refs:
                        seen_refs.add(ref_str)
                        all_streets.append(
                            StreetInfo(
                                Ref=ref_str,
                                Description=str(item.get("Description", "")),
                                StreetsType=str(item.get("StreetsType", "вул.")),
                                CityRef=str(item.get("CityRef", city_ref)),
                            )
                        )
            except Exception as e:
                logger.warning(f"Error querying getStreet with '{query_str}': {e}")

        # 1. First attempt: direct query with cleaned name and reversed words
        queries = [cleaned]
        if len(words) > 1:
            queries.append(" ".join(reversed(words)))
            for w in reversed(words):
                if len(w) >= 3 and w not in queries:
                    queries.append(w)

        for q in queries:
            await _query_get_street(q)
            if all_streets:
                break

        # 2. If getStreet returned nothing, try intelligent settlement streets search (searchSettlementStreets)
        if not all_streets:
            eff_settle_ref = settlement_ref or await self.get_settlement_ref(city_ref, city_name)
            candidate_descriptions: List[str] = []
            if eff_settle_ref:
                try:
                    res_sss = await self._post(
                        model_name="Address",
                        called_method="searchSettlementStreets",
                        method_properties={
                            "SettlementRef": eff_settle_ref,
                            "StreetName": cleaned,
                            "Limit": "20",
                        },
                    )
                    for grp in res_sss.get("data", []):
                        for addr in grp.get("Addresses", []):
                            desc = addr.get("SettlementStreetDescription")
                            if desc and desc not in candidate_descriptions:
                                candidate_descriptions.append(desc)
                except Exception as e:
                    logger.warning(f"Error querying searchSettlementStreets with '{cleaned}': {e}")

            # Query getStreet with candidate descriptions returned by searchSettlementStreets
            for cand in candidate_descriptions:
                await _query_get_street(cand)

        # 3. If still nothing found, expand with common Ukrainian military, academic, and historical titles
        if not all_streets:
            titles = [
                "Генерала", "Академіка", "Гетьмана", "Степана", "Богдана", "Тараса",
                "Івана", "Лесі", "Володимира", "Михайла", "Князя", "Героїв", "Полковника",
                "Майора", "Професора", "Маршала", "Святого", "Василя", "Олександра", "Юрія"
            ]
            title_queries = [f"{t} {cleaned}" for t in titles]
            for tq in title_queries:
                await _query_get_street(tq)
                if all_streets:
                    break

        # Rank all_streets by similarity to raw input
        def score_street(s: StreetInfo) -> float:
            s_desc_lower = s.description.lower()
            s_words = set(re.findall(r"[\w']+", s_desc_lower))
            q_words = set(w.lower() for w in words)
            overlap = len(s_words & q_words)
            # Exact match bonus
            if s_desc_lower == cleaned.lower():
                overlap += 3.0
            elif cleaned.lower() in s_desc_lower:
                overlap += 2.0
            # Street type bonus if user specified "вул" / "пров" etc.
            if "вул" in raw_name.lower() and "вул" in s.streets_type.lower():
                overlap += 0.5
            elif "пров" in raw_name.lower() and "пров" in s.streets_type.lower():
                overlap += 0.5
            elif "просп" in raw_name.lower() and "просп" in s.streets_type.lower():
                overlap += 0.5
            return float(overlap)

        all_streets.sort(key=score_street, reverse=True)
        return all_streets


    async def create_counterparty_address(
        self,
        counterparty_ref: str,
        street_ref: str,
        building_number: str,
        flat: str = "",
        note: str = "",
    ) -> AddressSaveResult:
        """Create and save a recipient address for a counterparty in Nova Poshta."""
        res = await self._post(
            model_name="Address",
            called_method="save",
            method_properties={
                "CounterpartyRef": counterparty_ref,
                "StreetRef": street_ref,
                "BuildingNumber": str(building_number).strip(),
                "Flat": str(flat).strip() if flat else "",
                "Note": note,
            },
        )
        data = res.get("data", [])
        if not data:
            raise RuntimeError("Address/save returned empty data array")

        addr_info = data[0]
        return AddressSaveResult(
            Ref=str(addr_info.get("Ref", "")),
            Description=str(addr_info.get("Description", "")),
        )

    async def create_recipient_counterparty(
        self, first_name: str, last_name: str, phone: str, middle_name: str = ""
    ) -> CounterpartyRecipientResult:
        """Create or get Recipient Counterparty and Contact Person."""
        # Sanitize phone (must start with 380)
        phone_clean = "".join(filter(str.isdigit, phone))
        if len(phone_clean) == 10 and phone_clean.startswith("0"):
            phone_clean = f"38{phone_clean}"

        res = await self._post(
            model_name="Counterparty",
            called_method="save",
            method_properties={
                "FirstName": normalize_apostrophes(first_name).strip(),
                "MiddleName": normalize_apostrophes(middle_name).strip(),
                "LastName": normalize_apostrophes(last_name).strip(),
                "Phone": phone_clean,
                "Email": "",
                "CounterpartyType": "PrivatePerson",
                "CounterpartyProperty": "Recipient",
            },
        )
        data = res.get("data", [])
        if not data:
            raise RuntimeError("Counterparty/save returned empty data array")

        cp_item = data[0]
        cp_ref = cp_item.get("Ref", "")
        contact_person_data = cp_item.get("ContactPerson", {}).get("data", [])
        contact_ref = contact_person_data[0].get("Ref", "") if contact_person_data else ""

        return CounterpartyRecipientResult(
            counterparty_ref=cp_ref,
            contact_person_ref=contact_ref,
        )

    async def create_waybill(
        self,
        recipient_cp_ref: str,
        recipient_contact_ref: str,
        recipient_phone: str,
        recipient_city_ref: str,
        recipient_warehouse_ref: str,
        payer_type: str = "Recipient",
        description: str = "Посилка",
        seats_amount: int = 1,
        weight: float = 1.0,
        declared_value: float = 300.0,
        cod_amount: Optional[float] = None,
        cod_payer_type: str = "Recipient",
        service_type: Optional[str] = None,
    ) -> WaybillCreateResult:
        """Create Nova Poshta Express Waybill (ТТН)."""
        today_str = datetime.date.today().strftime("%d.%m.%Y")

        phone_clean = "".join(filter(str.isdigit, recipient_phone))
        if len(phone_clean) == 10 and phone_clean.startswith("0"):
            phone_clean = f"38{phone_clean}"

        options_seat = [
            {
                "volumetricVolume": "0.004",
                "volumetricWidth": "20",
                "volumetricLength": "20",
                "volumetricHeight": "10",
                "weight": str(weight),
            }
            for _ in range(seats_amount)
        ]

        eff_service_type = service_type or self.settings.default_service_type or "WarehouseWarehouse"

        method_props = {
            "Sender": self.settings.sender_counterparty_ref,
            "ContactSender": self.settings.sender_contact_ref,
            "SendersPhone": self.settings.sender_phone,
            "CitySender": self.settings.sender_city_ref,
            "SenderAddress": self.settings.sender_address_ref,
            "Recipient": recipient_cp_ref,
            "ContactRecipient": recipient_contact_ref,
            "RecipientsPhone": phone_clean,
            "CityRecipient": recipient_city_ref,
            "RecipientAddress": recipient_warehouse_ref,
            "PayerType": payer_type,
            "PaymentMethod": self.settings.default_payment_method,
            "ServiceType": eff_service_type,
            "SeatsAmount": str(seats_amount),
            "Weight": str(weight),
            "Cost": str(declared_value),
            "CargoType": self.settings.default_cargo_type,
            "Description": description,
            "DateTime": today_str,
            "OptionsSeat": options_seat,
        }

        if cod_amount and cod_amount > 0:
            declared_value = max(declared_value, cod_amount)
            method_props["Cost"] = str(declared_value)
            bw_entry: Dict[str, Any] = {
                "PayerType": cod_payer_type,
                "CargoType": "Money",
                "RedeliveryString": str(int(cod_amount)),
            }
            method_props["BackwardDeliveryData"] = [bw_entry]

        res = await self._post(
            model_name="InternetDocument",
            called_method="save",
            method_properties=method_props,
        )
        data = res.get("data", [])
        if not data:
            raise RuntimeError("InternetDocument/save returned empty data array")

        doc_info = data[0]
        self.invalidate_waybills_cache()
        return WaybillCreateResult(
            int_doc_number=doc_info.get("IntDocNumber", ""),
            ref=doc_info.get("Ref", ""),
            cost=float(doc_info.get("CostOnSite", doc_info.get("Cost", 0))),
            estimated_delivery_date=doc_info.get("EstimatedDeliveryDate"),
        )

    async def get_outgoing_waybills(
        self,
        user_phone: Optional[str] = None,
        user_name: Optional[str] = None,
        user_cp_ref: Optional[str] = None,
        days_back: int = 30,
        limit: int = 20,
    ) -> List[WaybillItemInfo]:
        """Fetch list of active outgoing shipments sent by user (not yet received) for the past N days."""
        eff_phone = user_phone or getattr(self.settings, "sender_phone", None)
        eff_name = user_name or getattr(self.settings, "sender_name", None)
        eff_cp_ref = user_cp_ref or getattr(self.settings, "sender_counterparty_ref", None)

        raw_docs = await self._fetch_raw_waybills_with_cache(days_back=days_back, user_phone=eff_phone)
        items = []
        for doc in raw_docs:
            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            state_name = str(doc.get("StateName", doc.get("Status", "Unspecified")))

            # Skip items already received/picked up by recipient
            if state_id in ("9", "10", "11", "106") or any(
                kw in state_name.lower() for kw in ["отримано", "забрано", "видано"]
            ):
                continue

            doc_sender_cp = str(doc.get("Sender", ""))
            doc_sender_phone = doc.get("SendersPhone")
            doc_sender_name = doc.get("SenderContactPerson") or doc.get("SenderDescription")

            is_outgoing = False
            if eff_cp_ref and doc_sender_cp and eff_cp_ref == doc_sender_cp:
                is_outgoing = True
            elif eff_phone and doc_sender_phone and _clean_phone(eff_phone) == _clean_phone(doc_sender_phone):
                is_outgoing = True
            elif doc.get("_source") == "outgoing_by_phone":
                is_outgoing = True
            elif not eff_phone and not eff_cp_ref:
                is_outgoing = True

            if not is_outgoing:
                continue

            cost_val = doc.get("CostOnSite") or doc.get("Cost") or "0"
            items.append(
                WaybillItemInfo(
                    int_doc_number=str(doc.get("IntDocNumber", "")),
                    state_name=state_name,
                    state_id=state_id,
                    recipient_name=str(doc.get("RecipientContactPerson", doc.get("RecipientDescription", "N/A"))),
                    recipient_phone=doc.get("RecipientsPhone"),
                    sender_name=str(doc.get("SenderContactPerson", doc.get("SenderDescription", "N/A"))),
                    sender_phone=doc.get("SendersPhone"),
                    city_recipient=str(doc.get("CityRecipientDescription", "N/A")),
                    address_recipient=str(doc.get("RecipientAddressDescription", "N/A")),
                    cost=float(cost_val),
                    description=str(doc.get("Description", "Посилка")),
                    estimated_delivery_date=doc.get("EstimatedDeliveryDate"),
                    date_created=doc.get("DateTime"),
                    is_light_return=check_is_light_return(doc),
                )
            )
        return items

    async def get_incoming_waybills(
        self,
        user_phone: Optional[str] = None,
        user_name: Optional[str] = None,
        user_cp_ref: Optional[str] = None,
        days_back: int = 30,
        limit: int = 20,
    ) -> List[WaybillItemInfo]:
        """Fetch list of active incoming shipments traveling to user (not yet received) for the past N days."""
        eff_phone = user_phone or getattr(self.settings, "sender_phone", None)
        eff_cp_ref = user_cp_ref or getattr(self.settings, "sender_counterparty_ref", None)

        raw_incoming = (
            await self._fetch_raw_incoming_waybills_with_cache(days_back=days_back, user_phone=eff_phone)
            if not (self.api_key and self.api_key.startswith("test_"))
            else []
        )
        raw_outgoing = await self._fetch_raw_waybills_with_cache(days_back=days_back, user_phone=eff_phone)

        seen_numbers = set()
        items = []

        # Process incoming documents from getIncomingDocumentsByPhone first (captures branch-created 5900... too)
        for doc in raw_incoming:
            num = str(doc.get("IntDocNumber", doc.get("Number", ""))).strip()
            if not num or num in seen_numbers:
                continue
            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            state_name = str(doc.get("StateName", doc.get("Status", "Unspecified")))
            if state_id in ("9", "10", "11", "106") or any(
                kw in state_name.lower() for kw in ["отримано", "забрано", "видано"]
            ):
                continue
            seen_numbers.add(num)
            cost_val = doc.get("CostOnSite") or doc.get("Cost") or "0"
            items.append(
                WaybillItemInfo(
                    int_doc_number=num,
                    state_name=state_name,
                    state_id=state_id,
                    recipient_name=str(doc.get("RecipientContactPerson", doc.get("RecipientDescription", "N/A"))),
                    recipient_phone=doc.get("RecipientsPhone"),
                    sender_name=str(doc.get("SenderContactPerson", doc.get("SenderDescription", "N/A"))),
                    sender_phone=doc.get("SendersPhone"),
                    city_recipient=str(doc.get("CityRecipientDescription", "N/A")),
                    address_recipient=str(doc.get("RecipientAddressDescription", "N/A")),
                    cost=float(cost_val),
                    description=str(doc.get("Description", "Посилка")),
                    estimated_delivery_date=doc.get("EstimatedDeliveryDate"),
                    date_created=doc.get("DateTime"),
                    is_light_return=check_is_light_return(doc),
                )
            )

        # Also process any incoming from getDocumentList (Internet documents where user is recipient)
        for doc in raw_outgoing:
            num = str(doc.get("IntDocNumber", doc.get("Number", ""))).strip()
            if not num or num in seen_numbers:
                continue
            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            state_name = str(doc.get("StateName", doc.get("Status", "Unspecified")))
            if state_id in ("9", "10", "11", "106") or any(
                kw in state_name.lower() for kw in ["отримано", "забрано", "видано"]
            ):
                continue
            doc_sender_cp = str(doc.get("Sender", ""))
            doc_sender_phone = doc.get("SendersPhone")
            doc_recip_cp = str(doc.get("Recipient", ""))
            doc_recip_phone = doc.get("RecipientsPhone")

            is_sender = False
            if eff_cp_ref and doc_sender_cp and eff_cp_ref == doc_sender_cp:
                is_sender = True
            elif eff_phone and doc_sender_phone and _clean_phone(eff_phone) == _clean_phone(doc_sender_phone):
                is_sender = True

            is_recipient = False
            if eff_cp_ref and doc_recip_cp and eff_cp_ref == doc_recip_cp:
                is_recipient = True
            elif eff_phone and doc_recip_phone and _clean_phone(eff_phone) == _clean_phone(doc_recip_phone):
                is_recipient = True
            elif not is_sender and not eff_phone and not eff_cp_ref:
                is_recipient = True

            if is_sender or not is_recipient:
                continue

            seen_numbers.add(num)
            cost_val = doc.get("CostOnSite") or doc.get("Cost") or "0"
            items.append(
                WaybillItemInfo(
                    int_doc_number=num,
                    state_name=state_name,
                    state_id=state_id,
                    recipient_name=str(doc.get("RecipientContactPerson", doc.get("RecipientDescription", "N/A"))),
                    recipient_phone=doc.get("RecipientsPhone"),
                    sender_name=str(doc.get("SenderContactPerson", doc.get("SenderDescription", "N/A"))),
                    sender_phone=doc.get("SendersPhone"),
                    city_recipient=str(doc.get("CityRecipientDescription", "N/A")),
                    address_recipient=str(doc.get("RecipientAddressDescription", "N/A")),
                    cost=float(cost_val),
                    description=str(doc.get("Description", "Посилка")),
                    estimated_delivery_date=doc.get("EstimatedDeliveryDate"),
                    date_created=doc.get("DateTime"),
                    is_light_return=check_is_light_return(doc),
                )
            )
        return items

    async def get_uncollected_incoming(
        self, user_phone: Optional[str] = None, days_back: int = 30
    ) -> List[WaybillItemInfo]:
        """Incoming shipments that already arrived at a branch/postomat and still wait to be picked up.

        Unlike get_incoming_waybills (which also lists in-transit ones), this keeps only
        "arrived" states and fills cod_amount from the COD sum.
        ponytail: uses getIncomingDocumentsByPhone only; add the getDocumentList recipient
        fallback if a recipient-side waybill ever goes missing.
        """
        eff_phone = user_phone or getattr(self.settings, "sender_phone", None)
        if self.api_key and self.api_key.startswith("test_"):
            return []
        raw = await self._fetch_raw_incoming_waybills_with_cache(days_back=days_back, user_phone=eff_phone)
        items: List[WaybillItemInfo] = []
        seen = set()
        for doc in raw:
            num = str(doc.get("IntDocNumber", doc.get("Number", ""))).strip()
            if not num or num in seen:
                continue
            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            state_name = str(doc.get("StateName", doc.get("Status", "")))
            if not is_arrived_for_pickup(state_id, state_name):
                continue
            seen.add(num)
            cod = max(
                _extract_float_amount(doc.get("AfterpaymentOnGoodsCost")),
                _extract_float_amount(doc.get("RedeliverySum")),
            )
            items.append(
                WaybillItemInfo(
                    int_doc_number=num,
                    state_name=state_name,
                    state_id=state_id,
                    recipient_name=str(doc.get("RecipientContactPerson", "N/A")),
                    recipient_phone=doc.get("RecipientsPhone"),
                    sender_name=str(doc.get("SenderContactPerson", "N/A")),
                    sender_phone=doc.get("SendersPhone"),
                    city_recipient=str(doc.get("CityRecipientDescription", "N/A")),
                    address_recipient=str(doc.get("RecipientAddressDescription", "N/A")),
                    cost=_extract_float_amount(doc.get("Cost")),
                    cod_amount=cod,
                    # NeedPayment = the recipient still owes the delivery; Payed / PaymentNotAvailable = nothing.
                    delivery_due=(
                        _extract_float_amount(doc.get("DocumentCost"))
                        if doc.get("ExpressWaybillPaymentStatus") == "NeedPayment"
                        else 0.0
                    ),
                    storage_fee=_extract_float_amount(doc.get("StoragePrice")),
                    cod_payment_type="card" if doc.get("CardMaskedNumber") else "cash",
                    description=str(doc.get("Description", "Посилка")),
                    estimated_delivery_date=doc.get("EstimatedDeliveryDate"),
                    date_created=doc.get("DateTime"),
                )
            )
        return items

    async def get_documents_status(
        self, document_numbers: List[str], phone: str = ""
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch tracking status for a list of TTN document numbers.
        
        Returns a dict mapping document_number -> {
            'status_code': str,
            'status_name': str,
            'is_shipped': bool,
            'is_deleted': bool,
            'is_draft': bool,
            'is_light_return': bool,
        }
        """
        if not document_numbers:
            return {}

        docs_payload = [
            {"DocumentNumber": doc_num, "Phone": phone}
            for doc_num in document_numbers
        ]

        try:
            res = await self._post(
                model_name="TrackingDocument",
                called_method="getStatusDocuments",
                method_properties={"Documents": docs_payload},
            )
        except Exception as e:
            logger.error(f"Error fetching document statuses from Nova Poshta: {e}")
            return {}

        results = {}
        deleted_codes = {"2", "3"}
        for item in res.get("data", []):
            doc_num = str(item.get("Number", item.get("DocumentNumber", "")))
            status_code = str(item.get("StatusCode", ""))
            status_name = str(item.get("Status", item.get("StateName", "")))

            is_shipped = False
            is_deleted = False
            is_draft = False

            if status_code in deleted_codes:
                is_deleted = True
            elif status_code == "1":
                is_draft = True
            else:
                try:
                    code_int = int(status_code)
                    if code_int in (2, 3):
                        is_deleted = True
                    elif code_int == 1:
                        is_draft = True
                    elif code_int >= 4 or code_int in (101, 102, 103, 104, 105, 106, 108):
                        is_shipped = True
                except ValueError:
                    pass

            lower_name = status_name.lower()
            if any(w in lower_name for w in ["видалено", "скасовано", "не знайдено", "не знайдена", "не існує", "помилка"]):
                is_deleted = True
                is_draft = False
                is_shipped = False
            elif any(w in lower_name for w in ["прямує", "прибув", "отримано", "відправлено", "у відділенні", "доставлено", "видано", "відмова", "повернення", "зміна адреси"]):
                is_shipped = True
                is_draft = False
            elif any(w in lower_name for w in ["очікує посилку", "очікує надходження", "створено", "чернетка", "ще не надав до відправки"]) and not is_deleted:
                is_draft = True
                is_shipped = False

            if not is_deleted and not is_shipped and (status_code == "1" or is_draft):
                is_draft = True
            else:
                is_draft = False

            results[doc_num] = {
                "status_code": status_code,
                "status_name": status_name,
                "is_shipped": is_shipped,
                "is_deleted": is_deleted,
                "is_draft": is_draft,
                "is_light_return": check_is_light_return(item),
            }

        return results

    async def track_document(
        self, document_number: str, phone: Optional[str] = ""
    ) -> Optional[TrackingDocumentDetails]:
        """Track an express waybill by document number via Nova Poshta TrackingDocument/getStatusDocuments API."""
        clean_num = "".join(filter(str.isdigit, str(document_number)))
        if not clean_num:
            return None

        clean_p = _clean_phone(phone) if phone else ""
        payload = [{"DocumentNumber": clean_num, "Phone": clean_p}]

        try:
            res = await self._post(
                model_name="TrackingDocument",
                called_method="getStatusDocuments",
                method_properties={"Documents": payload},
            )
        except Exception as e:
            logger.error(f"Error tracking document {clean_num} from Nova Poshta: {e}")
            return None

        data = res.get("data", [])
        if not data:
            return None

        item = data[0]
        return TrackingDocumentDetails.from_api_dict(item)

    async def get_internet_document_list(
        self, days_back: int = 30
    ) -> List[WaybillItemInfo]:
        """Fetch active un-shipped waybill drafts directly from Nova Poshta API (InternetDocument/getDocumentList)."""
        dt_from = (datetime.datetime.now() - datetime.timedelta(days=days_back)).strftime("%d.%m.%Y")
        dt_to = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%d.%m.%Y")

        try:
            res = await self._post(
                model_name="InternetDocument",
                called_method="getDocumentList",
                method_properties={
                    "DateTimeFrom": dt_from,
                    "DateTimeTo": dt_to,
                    "GetFullList": "1",
                },
            )
        except Exception as e:
            logger.error(f"Error fetching document list from Nova Poshta: {e}")
            return []

        data = res.get("data", [])
        if not data:
            return []

        items = []
        for doc in data:
            doc_num = str(doc.get("IntDocNumber", doc.get("Number", "")))
            if not doc_num:
                continue

            # Skip deleted or marked for deletion documents
            deletion_mark = doc.get("DeletionMark")
            if deletion_mark in (True, 1, "1", "true", "True"):
                continue

            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            if state_id in ("2", "3"):
                continue

            state_name_lower = str(doc.get("StateName", doc.get("StateDescription", ""))).lower()
            if any(w in state_name_lower for w in ["видалено", "скасовано", "не знайдено"]):
                continue

            delivery_cost = float(doc.get("CostOnSite", 0) or 0)
            declared_val = float(doc.get("Cost", doc.get("DeclaredCost", 0)) or 0)
            payer_type = str(doc.get("PayerType", "Recipient"))

            # Extract COD (Накладений платіж) details from BackwardDeliveryData or direct fields
            cod_val = 0.0
            cod_type = "cash"

            bw_data = doc.get("BackwardDeliveryData") or []
            if isinstance(bw_data, list):
                for bw in bw_data:
                    if isinstance(bw, dict):
                        c_type = bw.get("CargoType", "")
                        if c_type in ("Money", "Цінні папери", "Грошовий переказ", "TrMax", "Afterpayment"):
                            try:
                                cod_val = float(bw.get("RedeliveryString", 0) or 0)
                            except (ValueError, TypeError):
                                pass
                            if bw.get("RedeliveryPaymentCard") or bw.get("PaymentMethod") == "Card":
                                cod_type = "card"

            if not cod_val:
                for k in ["AfterpaymentOnGoodsCost", "RedeliveryString", "BackwardDeliveryMoney", "BackwardDeliveryCost", "RedeliverySum"]:
                    val = doc.get(k)
                    if val:
                        try:
                            cod_val = float(val)
                            if cod_val > 0:
                                break
                        except (ValueError, TypeError):
                            pass

            if doc.get("RedeliveryPaymentCard") or doc.get("PaymentCard") or doc.get("BackwardDeliveryPaymentType") == "Card":
                cod_type = "card"

            # Auto-enforce rule: declared_value must be at least cod_amount and at least 500
            declared_val = max(declared_val, cod_val, 500.0)

            rec_name = (
                doc.get("RecipientContactPerson")
                or doc.get("RecipientDescription")
                or "Отримувач"
            )

            items.append(
                WaybillItemInfo(
                    int_doc_number=doc_num,
                    ref=str(doc.get("Ref", doc_num)),
                    state_name=str(doc.get("StateName", doc.get("StateDescription", "Чернетка (Невідправлена)"))),
                    recipient_name=str(rec_name),
                    recipient_phone=str(doc.get("RecipientsPhone", "")),
                    sender_name=str(doc.get("SenderDescription", "")),
                    sender_phone=str(doc.get("SendersPhone", "")),
                    city_recipient=str(doc.get("CityRecipientDescription", "")),
                    address_recipient=str(doc.get("RecipientAddressDescription", "")),
                    cost=delivery_cost,
                    declared_value=declared_val,
                    cod_amount=cod_val,
                    cod_payment_type=cod_type,
                    payer_type=payer_type,
                    description=str(doc.get("Description", "Посилка")),
                    estimated_delivery_date=doc.get("EstimatedDeliveryDate"),
                    date_created=doc.get("DateTime"),
                    is_light_return=check_is_light_return(doc),
                    scan_sheet_number=str(doc.get("ScanSheetNumber") or doc.get("ScanSheet") or "").strip() or None,
                )
            )
        return items

    async def delete_waybill(self, document_ref: str) -> bool:
        """Delete an Express Waybill / Draft by document Ref GUID."""
        doc_refs = [document_ref] if isinstance(document_ref, str) else list(document_ref)
        res = await self._post(
            model_name="InternetDocument",
            called_method="delete",
            method_properties={"DocumentRefs": doc_refs},
        )
        return bool(res.get("success", False))

    async def update_waybill(
        self,
        document_ref: str,
        recipient_cp_ref: str,
        recipient_contact_ref: str,
        recipient_phone: str,
        recipient_city_ref: str,
        recipient_warehouse_ref: str,
        payer_type: str = "Recipient",
        description: str = "Посилка",
        seats_amount: int = 1,
        weight: float = 1.0,
        declared_value: float = 500.0,
        service_type: Optional[str] = None,
    ) -> WaybillCreateResult:
        """Update an existing Nova Poshta Express Waybill (ТТН)."""
        today_str = datetime.date.today().strftime("%d.%m.%Y")

        phone_clean = "".join(filter(str.isdigit, recipient_phone))
        if len(phone_clean) == 10 and phone_clean.startswith("0"):
            phone_clean = f"38{phone_clean}"

        options_seat = [
            {
                "volumetricVolume": "0.004",
                "volumetricWidth": "20",
                "volumetricLength": "20",
                "volumetricHeight": "10",
                "weight": str(weight),
            }
            for _ in range(seats_amount)
        ]

        eff_service_type = service_type or self.settings.default_service_type or "WarehouseWarehouse"

        method_props = {
            "Ref": document_ref,
            "Sender": self.settings.sender_counterparty_ref,
            "ContactSender": self.settings.sender_contact_ref,
            "SendersPhone": self.settings.sender_phone,
            "CitySender": self.settings.sender_city_ref,
            "SenderAddress": self.settings.sender_address_ref,
            "Recipient": recipient_cp_ref,
            "ContactRecipient": recipient_contact_ref,
            "RecipientsPhone": phone_clean,
            "CityRecipient": recipient_city_ref,
            "RecipientAddress": recipient_warehouse_ref,
            "PayerType": payer_type,
            "PaymentMethod": self.settings.default_payment_method,
            "ServiceType": eff_service_type,
            "SeatsAmount": str(seats_amount),
            "Weight": str(weight),
            "Cost": str(declared_value),
            "CargoType": self.settings.default_cargo_type,
            "Description": description,
            "DateTime": today_str,
            "OptionsSeat": options_seat,
        }

        res = await self._post(
            model_name="InternetDocument",
            called_method="update",
            method_properties=method_props,
        )
        data = res.get("data", [])
        if not data:
            raise RuntimeError("InternetDocument/update returned empty data array")

        doc_info = data[0]
        return WaybillCreateResult(
            int_doc_number=doc_info.get("IntDocNumber", ""),
            ref=doc_info.get("Ref", document_ref),
            cost=float(doc_info.get("CostOnSite", doc_info.get("Cost", 0))),
            estimated_delivery_date=doc_info.get("EstimatedDeliveryDate"),
        )

    async def create_scan_sheet(
        self, document_refs: List[str], scan_sheet_ref: Optional[str] = None
    ) -> ScanSheetInfo:
        """Create a Nova Poshta ScanSheet (Register) from waybill Refs / numbers, or add them to an existing one by its Ref."""
        method_props: Dict[str, Any] = {"DocumentRefs": document_refs}
        if scan_sheet_ref:
            method_props["Ref"] = scan_sheet_ref
        res = await self._post(
            model_name="ScanSheet",
            called_method="insertDocuments",
            method_properties=method_props,
        )
        data = res.get("data", [])
        if not data:
            res_errors = res.get("errors", [])
            err_msg = "; ".join([str(e) for e in res_errors]) if res_errors else "ScanSheet/insertDocuments returned empty data array"
            raise RuntimeError(f"Помилка створення реєстру: {err_msg}")

        info = data[0]
        ref_val = str(info.get("Ref", "") or "").strip() or (scan_sheet_ref or "")
        num_val = str(info.get("Number", "") or "").strip()
        data_block = info.get("Data") if isinstance(info.get("Data"), dict) else {}

        # 1. Parse successful documents from Data.Success or info.Success
        raw_success = data_block.get("Success", []) or info.get("Success", [])
        success_docs: List[str] = []
        if isinstance(raw_success, list):
            for item in raw_success:
                if isinstance(item, dict):
                    doc_id = str(item.get("Number") or item.get("Ref") or "").strip()
                    if doc_id:
                        success_docs.append(doc_id)
                elif item:
                    success_docs.append(str(item).strip())

        # 2. Parse errors and warnings from Data.Errors, Data.Warnings, info.Errors, info.Warnings
        raw_errors = data_block.get("Errors", []) or info.get("Errors", [])
        raw_warnings = data_block.get("Warnings", []) or info.get("Warnings", [])

        error_items: List[Dict[str, Any]] = []
        if isinstance(raw_errors, list):
            for e in raw_errors:
                if isinstance(e, dict):
                    error_items.append({
                        "ref": str(e.get("Ref", "")),
                        "number": str(e.get("Number", "")),
                        "error": str(e.get("Error", "Помилка додавання")),
                        "scansheet_number": str(e.get("ScanSheetNumber", "")),
                    })
                elif e:
                    error_items.append({"ref": "", "number": "", "error": str(e), "scansheet_number": ""})
        elif isinstance(raw_errors, str) and raw_errors:
            error_items.append({"ref": "", "number": "", "error": raw_errors, "scansheet_number": ""})

        if isinstance(raw_warnings, list):
            for w in raw_warnings:
                if isinstance(w, dict):
                    error_items.append({
                        "ref": str(w.get("Ref", "")),
                        "number": str(w.get("Number", "")),
                        "error": str(w.get("Warning", "Зауваження при додаванні")),
                        "scansheet_number": str(w.get("ScanSheetNumber", "")),
                    })
                elif w:
                    error_items.append({"ref": "", "number": "", "error": str(w), "scansheet_number": ""})

        raw_cnt = info.get("CountOfDocuments")
        if not success_docs and raw_cnt:
            try:
                cnt = int(raw_cnt)
            except (ValueError, TypeError):
                cnt = len(document_refs)
            success_docs = [str(r) for r in document_refs]
        else:
            cnt = len(success_docs)

        # 3. If no register was returned or NO documents were successfully added, raise an explicit error
        # An add to an existing register may come back without a Number: the caller already knows it
        if not ref_val or (not num_val and not scan_sheet_ref) or (cnt == 0 and len(document_refs) > 0):
            err_parts = []
            for item in error_items:
                prefix = f"ТТН {item['number']}: " if item['number'] else ""
                suffix = f" (вже у реєстрі {item['scansheet_number']})" if item['scansheet_number'] else ""
                err_parts.append(f"{prefix}{item['error']}{suffix}")

            top_errors = res.get("errors", [])
            if top_errors:
                err_parts.extend([str(e) for e in top_errors])

            combined_err = "; ".join([p for p in err_parts if p]) or "Нова Пошта не повернула номер реєстру (можливо, накладні вже додано до іншого реєстру)."
            logger.error(f"Failed to create scan sheet: {combined_err}")
            raise RuntimeError(f"Помилка створення реєстру: {combined_err}")

        return ScanSheetInfo(
            Ref=ref_val,
            Number=num_val,
            DateTime=str(info.get("DateTime", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))),
            CountOfDocuments=cnt,
            success_documents=success_docs,
            error_documents=error_items,
        )

    async def get_scan_sheet_documents(self, scansheet_ref: str) -> List[Dict[str, Any]]:
        """Fetch documents in a specific ScanSheet register from Nova Poshta API."""
        if not scansheet_ref:
            return []
        try:
            res = await self._post(
                model_name="ScanSheet",
                called_method="getScanSheetDocuments",
                method_properties={"Ref": scansheet_ref},
            )
            data = res.get("data", [])
            return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning(f"Failed to fetch ScanSheet documents for {scansheet_ref}: {e}")
            return []

    async def remove_documents_from_scan_sheet(
        self, document_refs: List[str], scan_sheet_ref: Optional[str] = None
    ) -> bool:
        """Remove specific waybill documents from a Nova Poshta ScanSheet (Register)."""
        if not document_refs:
            return True
        method_props: Dict[str, Any] = {"DocumentRefs": document_refs}
        if scan_sheet_ref:
            method_props["Ref"] = scan_sheet_ref
        res = await self._post(
            model_name="ScanSheet",
            called_method="removeDocuments",
            method_properties=method_props,
        )
        return bool(res.get("success", False))

    async def get_scan_sheets(self, days_back: int = 2) -> List[ScanSheetInfo]:
        """Fetch list of user's active registers (ScanSheets). Defaults to past 2 days."""
        today = datetime.date.today()
        from_date = (today - datetime.timedelta(days=days_back)).strftime("%d.%m.%Y")
        to_date = today.strftime("%d.%m.%Y")

        res = await self._post(
            model_name="ScanSheet",
            called_method="getScanSheetList",
            method_properties={
                "DateTimeFrom": from_date,
                "DateTimeTo": to_date,
            },
        )
        data = res.get("data", [])
        sheets = []
        for item in data:
            raw_cnt = (
                item.get("CountOfDocuments")
                or item.get("CountPoint")
                or item.get("Count")
                or item.get("CountOfTTN")
                or item.get("CountDocuments")
                or 0
            )
            try:
                cnt = int(raw_cnt)
            except (ValueError, TypeError):
                cnt = 0

            printed_val = str(item.get("Printed", item.get("IsPrinted", "0"))).strip()
            is_printed = printed_val in ("1", "true", "True")

            sheets.append(
                ScanSheetInfo(
                    Ref=str(item.get("Ref", "")),
                    Number=str(item.get("Number", "")),
                    DateTime=str(item.get("DateTime", "")),
                    CountOfDocuments=cnt,
                    is_printed=is_printed,
                )
            )
        return sheets

    async def delete_scan_sheet(self, scan_sheet_ref: str) -> bool:
        """Delete / unbind a ScanSheet register by Ref GUID or Number."""
        res = await self._post(
            model_name="ScanSheet",
            called_method="deleteScanSheet",
            method_properties={"ScanSheetRefs": [scan_sheet_ref]},
        )
        return res.get("success", False)

    async def get_monthly_cod_stats(
        self,
        year: Optional[int] = None,
        month: Optional[int] = None,
        user_phone: Optional[str] = None,
        user_cp_ref: Optional[str] = None,
    ) -> CODMonthlyStats:

        """Fetch and calculate monthly statistics for shipments with Cash On Delivery (накладений платіж)."""
        now = datetime.date.today()
        target_year = year or now.year
        target_month = month or now.month

        last_day = calendar.monthrange(target_year, target_month)[1]
        from_date = f"01.{target_month:02d}.{target_year}"
        to_date = f"{last_day:02d}.{target_month:02d}.{target_year}"
        month_label = f"{UKRAINIAN_MONTHS.get(target_month, str(target_month))} {target_year}"

        eff_phone = user_phone or getattr(self.settings, "sender_phone", None)
        eff_cp_ref = user_cp_ref or getattr(self.settings, "sender_counterparty_ref", None)

        data = []
        try:
            res = await self._post(
                model_name="InternetDocument",
                called_method="getDocumentList",
                method_properties={
                    "DateTimeFrom": from_date,
                    "DateTimeTo": to_date,
                    "Page": "1",
                    "Limit": "100",
                    "GetFullList": "1",
                },
            )
            data = res.get("data", [])
        except Exception as e:
            logger.error(f"Error fetching monthly document list from Nova Poshta: {e}")

        # Merge with getOutgoingDocumentsByPhone to include branch-created (5900...) waybills with COD
        merged_cod_map: Dict[str, Dict[str, Any]] = {
            str(d.get("IntDocNumber", "")): d for d in data if d.get("IntDocNumber")
        }
        try:
            p_props: Dict[str, Any] = {
                "DateTimeFrom": from_date,
                "DateTimeTo": to_date,
            }
            if eff_phone:
                p_props["Phone"] = _clean_phone(eff_phone)
            res_phone = await self._post(
                model_name="InternetDocument",
                called_method="getOutgoingDocumentsByPhone",
                method_properties=p_props,
            )
            p_data = res_phone.get("data", [])
            phone_docs = p_data[0].get("result", []) if p_data and isinstance(p_data[0], dict) else []
            for pdoc in phone_docs:
                p_num = str(pdoc.get("Number", "")).strip()
                if not p_num:
                    continue
                # Skip phone documents belonging to other months
                doc_ym = _extract_doc_year_month(pdoc)
                if doc_ym is not None and doc_ym != (target_year, target_month):
                    continue
                norm = _normalize_phone_doc(pdoc, source="outgoing_by_phone")
                if p_num not in merged_cod_map:
                    merged_cod_map[p_num] = norm
                else:
                    for k in [
                        "StateId", "StatusCode", "StateName", "Status",
                        "AfterpaymentOnGoodsCost", "RedeliverySum",
                        "CardMaskedNumber", "RedeliveryPaymentCard",
                    ]:
                        if norm.get(k) and not merged_cod_map[p_num].get(k):
                            merged_cod_map[p_num][k] = norm[k]
        except Exception as e:
            logger.warning(f"Error fetching monthly getOutgoingDocumentsByPhone: {e}")

        data = list(merged_cod_map.values())
        if not data:
            return CODMonthlyStats(
                year=target_year,
                month=target_month,
                month_name=month_label,
                from_date=from_date,
                to_date=to_date,
            )

        items: List[CODItemInfo] = []
        total_sum = 0.0
        received_count = 0
        received_sum = 0.0
        in_transit_count = 0
        in_transit_sum = 0.0
        refused_count = 0
        refused_sum = 0.0
        drafts_count = 0
        drafts_sum = 0.0

        for doc in data:
            # Skip deleted documents
            deletion_mark = doc.get("DeletionMark")
            if deletion_mark in (True, 1, "1", "true", "True"):
                continue

            state_id = str(doc.get("StateId", doc.get("StatusCode", "")))
            if state_id in ("2", "3"):
                continue

            state_name = str(doc.get("StateName", doc.get("StateDescription", doc.get("Status", "Створено"))))
            state_name_lower = state_name.lower()
            if any(w in state_name_lower for w in ["видалено", "скасовано", "не знайдено", "не існує"]):
                continue

            # Strict calendar month and year validation
            ym = _extract_doc_year_month(doc)
            if ym is not None:
                if ym != (target_year, target_month):
                    continue
            elif doc.get("_source") == "outgoing_by_phone":
                continue

            # Filter by sender if info is available
            doc_sender_cp = str(doc.get("Sender", ""))
            doc_sender_phone = doc.get("SendersPhone")

            is_sender = False
            if eff_cp_ref and doc_sender_cp and eff_cp_ref == doc_sender_cp:
                is_sender = True
            elif eff_phone and doc_sender_phone and _clean_phone(eff_phone) == _clean_phone(doc_sender_phone):
                is_sender = True
            elif doc.get("_source") == "outgoing_by_phone":
                is_sender = True
            elif not eff_phone and not eff_cp_ref:
                is_sender = True

            if not is_sender:
                continue

            # Extract COD (Накладений платіж / Контроль оплати) details strictly
            cod_val = 0.0
            cod_type = "cash"

            bw_data = doc.get("BackwardDeliveryData") or []
            if isinstance(bw_data, list):
                for bw in bw_data:
                    if isinstance(bw, dict):
                        c_type = str(bw.get("CargoType", ""))
                        # Strictly match Money / Afterpayment cargo types
                        if c_type in ("Money", "Цінні папери", "Грошовий переказ", "TrMax", "Afterpayment", "MoneyTransfer"):
                            # The money amount is in RedeliveryString or Amount
                            for field in ["RedeliveryString", "Amount", "RedeliverySum"]:
                                raw_val = bw.get(field)
                                if raw_val is not None and str(raw_val).strip():
                                    amt = _extract_float_amount(raw_val)
                                    if amt > 0:
                                        cod_val = amt
                                        break
                            if bw.get("RedeliveryPaymentCard") or bw.get("PaymentMethod") == "Card" or bw.get("PaymentType") == "Card":
                                cod_type = "card"

            # Top-level fallback strictly for goods afterpayment / money redelivery
            if not cod_val:
                for k in ["AfterpaymentOnGoodsCost", "RedeliveryString", "BackwardDeliveryMoney", "RedeliverySum"]:
                    raw_val = doc.get(k)
                    if raw_val is not None and str(raw_val).strip():
                        amt = _extract_float_amount(raw_val)
                        if amt > 0:
                            cod_val = amt
                            break

            if (
                doc.get("RedeliveryPaymentCard")
                or doc.get("PaymentCard")
                or doc.get("CardMaskedNumber")
                or doc.get("BackwardDeliveryPaymentType") == "Card"
            ):
                cod_type = "card"

            # Skip shipments without genuine COD
            if cod_val <= 0:
                continue



            doc_num = str(doc.get("IntDocNumber", doc.get("Number", "")))
            date_created = str(
                doc.get("DateTime")
                or doc.get("CreateTime")
                or doc.get("DateCreated")
                or doc.get("Date")
                or ""
            )
            rec_name = str(
                doc.get("RecipientContactPerson")
                or doc.get("RecipientDescription")
                or "Отримувач"
            )
            rec_phone = str(doc.get("RecipientsPhone", ""))
            city_recip = str(doc.get("CityRecipientDescription", doc.get("CityRecipient", "N/A")))
            descr = str(doc.get("Description", "Посилка"))
            ref_guid = str(doc.get("Ref", doc_num))

            # Categorize status
            is_rec = False
            is_tr = False
            is_ref = False
            is_dr = False

            if state_id in ("9", "10", "11", "106") or any(
                w in state_name_lower for w in ["отримано", "забрано", "видано", "виплачено"]
            ):
                is_rec = True
                received_count += 1
                received_sum += cod_val
            elif state_id in ("102", "103", "108") or any(
                w in state_name_lower for w in ["відмова", "повернення", "повернуто"]
            ):
                is_ref = True
                refused_count += 1
                refused_sum += cod_val
            elif state_id in ("1", "") or any(
                w in state_name_lower for w in ["чернетка", "створено", "ще не надав", "очікує надходження", "очікує посилку"]
            ):
                is_dr = True
                drafts_count += 1
                drafts_sum += cod_val
            else:
                # In transit or in branch
                is_tr = True
                in_transit_count += 1
                in_transit_sum += cod_val

            total_sum += cod_val

            items.append(
                CODItemInfo(
                    int_doc_number=doc_num,
                    ref=ref_guid,
                    date_created=date_created,
                    cod_amount=cod_val,
                    cod_payment_type=cod_type,
                    state_id=state_id,
                    state_name=state_name,
                    recipient_name=rec_name,
                    recipient_phone=rec_phone,
                    city_recipient=city_recip,
                    description=descr,
                    is_received=is_rec,
                    is_in_transit=is_tr,
                    is_refused=is_ref,
                    is_draft=is_dr,
                )
            )

        return CODMonthlyStats(
            year=target_year,
            month=target_month,
            month_name=month_label,
            from_date=from_date,
            to_date=to_date,
            total_count=len(items),
            total_sum=total_sum,
            received_count=received_count,
            received_sum=received_sum,
            in_transit_count=in_transit_count,
            in_transit_sum=in_transit_sum,
            refused_count=refused_count,
            refused_sum=refused_sum,
            drafts_count=drafts_count,
            drafts_sum=drafts_sum,
            items=items,
        )

