"""Minimal RazorpayX Payouts API client (contacts, fund accounts, payouts)."""
import hashlib
import hmac
from typing import Any, Dict, Optional

import requests

API_BASE = "https://api.razorpay.com/v1"


class RazorpayXError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class RazorpayXClient:
    def __init__(self, key_id: str, key_secret: str, account_number: str, timeout: int = 20):
        self.auth = (key_id, key_secret)
        self.account_number = account_number
        self.timeout = timeout

    def _request(self, method: str, path: str, json: Optional[dict] = None,
                 params: Optional[dict] = None, headers: Optional[dict] = None) -> Dict[str, Any]:
        try:
            resp = requests.request(
                method, f"{API_BASE}{path}", auth=self.auth, json=json, params=params,
                headers=headers or {}, timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RazorpayXError(f"Could not reach RazorpayX: {exc.__class__.__name__}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400:
            err = (body or {}).get("error") or {}
            raise RazorpayXError(err.get("description") or f"RazorpayX returned HTTP {resp.status_code}", resp.status_code)
        return body

    def verify_credentials(self) -> None:
        self._request("GET", "/payouts", params={"account_number": self.account_number, "count": 1})

    def create_contact(self, name: str, reference_id: str) -> str:
        body = self._request("POST", "/contacts", json={
            "name": name[:50] or "Cafe", "type": "vendor", "reference_id": reference_id[:40],
        })
        return body["id"]

    def create_fund_account(self, contact_id: str, bank: Dict[str, Any]) -> str:
        if bank.get("account_number") and bank.get("ifsc_code"):
            payload = {
                "contact_id": contact_id,
                "account_type": "bank_account",
                "bank_account": {
                    "name": (bank.get("account_holder_name") or "Cafe")[:120],
                    "ifsc": bank["ifsc_code"].strip().upper(),
                    "account_number": str(bank["account_number"]).strip(),
                },
            }
        elif bank.get("upi_id"):
            payload = {"contact_id": contact_id, "account_type": "vpa", "vpa": {"address": bank["upi_id"].strip()}}
        else:
            raise RazorpayXError("Cafe has no bank account or UPI ID")
        return self._request("POST", "/fund_accounts", json=payload)["id"]

    def create_payout(self, fund_account_id: str, amount_paise: int, mode: str,
                      reference_id: str, narration: str, idempotency_key: str) -> Dict[str, Any]:
        return self._request("POST", "/payouts", json={
            "account_number": self.account_number,
            "fund_account_id": fund_account_id,
            "amount": int(amount_paise),
            "currency": "INR",
            "mode": mode,
            "purpose": "payout",
            "queue_if_low_balance": True,
            "reference_id": reference_id[:40],
            "narration": narration[:30],
        }, headers={"X-Payout-Idempotency": idempotency_key})

    def fetch_payout(self, payout_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/payouts/{payout_id}")


def verify_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
