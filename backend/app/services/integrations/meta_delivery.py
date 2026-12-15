"""Delivery evidence shared by Messenger and Instagram sends and comment replies."""


def unknown():
    return {"status": "error", "delivery": "unknown", "message": "meta_delivery_unknown"}


def normalize(result):
    if not isinstance(result, dict):
        return unknown()
    if result.get("delivery") == "unknown":
        return unknown()
    if result.get("delivery") == "rejected" or result.get("message") == "global_emergency_stop_active":
        return {**result, "status": "error", "delivery": "rejected"}
    if result.get("status") in ("error", "uncertain") or result.get("error"):
        return unknown()
    receipt = result.get("message_id") or result.get("id")
    if not isinstance(receipt, str) or not receipt.strip():
        return unknown()
    return {**result, "id": receipt.strip(), "delivery": "accepted", "status": "success"}


async def read_delivery(response, platform):
    code = response.status
    if 400 <= code < 500 and code != 408:
        return {"status": "error", "delivery": "rejected", "http_status": code,
                "message": f"API error: {code}"}
    if not 200 <= code < 300:
        return unknown()
    data = await response.json()
    if not isinstance(data, dict) or data.get("error"):
        return unknown()
    return normalize({"platform": platform, "id": data.get("message_id") or data.get("id")})
