"""SMS provider adapter. Production uses Alibaba Cloud's official SDK."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import httpx


class SmsProviderError(RuntimeError):
    pass


@dataclass(frozen=True)
class AliyunSmsSettings:
    access_key_id: str
    access_key_secret: str
    sign_name: str
    template_code: str


class DevelopmentSmsProvider:
    async def send_code(self, phone: str, code: str, purpose: str) -> str:
        return f"development:{purpose}:{phone[-4:]}"


class AliyunSmsProvider:
    def __init__(self, settings: AliyunSmsSettings):
        self.settings = settings

    def _send_sync(self, phone: str, code: str, purpose: str) -> str:
        from alibabacloud_dysmsapi20170525.client import Client
        from alibabacloud_dysmsapi20170525 import models as sms_models
        from alibabacloud_tea_openapi import models as open_api_models
        from alibabacloud_tea_util import models as util_models

        config = open_api_models.Config(
            access_key_id=self.settings.access_key_id,
            access_key_secret=self.settings.access_key_secret,
        )
        config.endpoint = "dysmsapi.aliyuncs.com"
        client = Client(config)
        request = sms_models.SendSmsRequest(
            phone_numbers=phone,
            sign_name=self.settings.sign_name,
            template_code=self.settings.template_code,
            template_param=json.dumps({"code": code}, ensure_ascii=False),
            out_id=f"ostory-{purpose}",
        )
        response = client.send_sms_with_options(
            request,
            util_models.RuntimeOptions(connect_timeout=5000, read_timeout=5000, autoretry=False),
        )
        body = response.body
        if getattr(body, "code", None) != "OK":
            raise SmsProviderError(
                f"Aliyun SMS rejected request: {getattr(body, 'code', 'UNKNOWN')}"
            )
        return str(getattr(body, "biz_id", None) or getattr(body, "request_id", ""))

    async def send_code(self, phone: str, code: str, purpose: str) -> str:
        return await asyncio.to_thread(self._send_sync, phone, code, purpose)


@dataclass(frozen=True)
class FptSmsSettings:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    brand_name: str
    otp_template: str
    base_url: str

    @classmethod
    def from_config_file(cls) -> FptSmsSettings | None:
        config_file = os.getenv("OSTORY_SMS_VN_FPT_CONFIG_FILE", "").strip()
        if not config_file:
            return None
        try:
            config = json.loads(Path(config_file).read_text(encoding="utf-8"))
            values = [config[name].strip() for name in ("client_id", "client_secret", "brand_name", "otp_template")]
            base_url = config.get("base_url", "https://int.sms.fpt.net").rstrip("/")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        if not all(values) or values[3].count("{code}") != 1:
            return None
        if base_url not in {"https://app.sms.fpt.net", "https://int.sms.fpt.net"}:
            return None
        return cls(*values, base_url)


class FptSmsProvider:
    def __init__(self, settings: FptSmsSettings):
        self.settings = settings

    async def send_code(self, phone: str, code: str, purpose: str) -> str:
        settings = self.settings
        session = uuid4().hex
        request_id = uuid4().hex
        message = settings.otp_template.replace("{code}", code)
        try:
            async with httpx.AsyncClient(base_url=settings.base_url, timeout=8) as client:
                response = await client.post("/oauth2/token", json={
                    "grant_type": "client_credentials",
                    "scope": "send_brandname_otp",
                    "session_id": session,
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                })
                response.raise_for_status()
                authorization = response.json()
                token = authorization.get("access_token") if isinstance(authorization, dict) else None
                if not isinstance(token, str) or not token:
                    raise SmsProviderError("FPT did not authorize the SMS request")
                response = await client.post("/api/push-brandname-otp", json={
                    "access_token": token,
                    "session_id": session,
                    "RequestId": request_id,
                    "BrandName": settings.brand_name,
                    "Phone": phone[1:],
                    "Message": base64.b64encode(message.encode("utf-8")).decode("ascii"),
                })
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SmsProviderError("FPT SMS request failed") from exc
        if not isinstance(result, dict) or result.get("error") not in (None, "0", 0) or not result.get("MessageId"):
            raise SmsProviderError("FPT did not accept the SMS request")
        return str(result["MessageId"])


def sms_phone_regions() -> list[str]:
    return ["CN", "VN"] if FptSmsSettings.from_config_file() else ["CN"]


def build_sms_provider(phone: str = "") -> DevelopmentSmsProvider | AliyunSmsProvider | FptSmsProvider:
    if phone.startswith("+84"):
        settings = FptSmsSettings.from_config_file()
        if settings is None:
            raise SmsProviderError("Vietnam SMS configuration is incomplete")
        return FptSmsProvider(settings)
    runtime = (os.getenv("OSTORY_RUNTIME_ENV") or "development").strip().lower()
    provider = (os.getenv("OSTORY_SMS_PROVIDER") or "development").strip().lower()
    if runtime != "production" and provider == "development":
        return DevelopmentSmsProvider()
    if provider != "aliyun":
        raise SmsProviderError("production SMS provider must be aliyun")

    settings = AliyunSmsSettings(
        access_key_id=(os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID") or "").strip(),
        access_key_secret=(os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET") or "").strip(),
        sign_name=(os.getenv("OSTORY_SMS_SIGN_NAME") or "").strip(),
        template_code=(os.getenv("OSTORY_SMS_TEMPLATE_CODE") or "").strip(),
    )
    if not all((settings.access_key_id, settings.access_key_secret, settings.sign_name, settings.template_code)):
        raise SmsProviderError("Aliyun SMS configuration is incomplete")
    return AliyunSmsProvider(settings)
