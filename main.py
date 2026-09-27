import hashlib
import hmac
import os
import firebase_admin
from dotenv import load_dotenv
from firebase_admin import credentials, firestore
from fastapi import FastAPI, Header, HTTPException, status
from pydantic import BaseModel
from typing import Optional

load_dotenv()

# 1. Initialize Firebase Admin SDK.
# Locally, use the service account key file. In Cloud Run, no key file is
# shipped in the image at all - the service runs as an attached IAM service
# account, and firebase_admin.initialize_app() with no args picks that up
# automatically via Application Default Credentials.
if os.path.exists("service-account-key.json"):
    cred = credentials.Certificate("service-account-key.json")
    firebase_admin.initialize_app(cred)
else:
    firebase_admin.initialize_app()

db = firestore.client()
app = FastAPI(title="PSARS Backend API")

# 2. Define Request Schema (Matches what ESP32 POSTs)
class TelemetryData(BaseModel):
    device_id: str
    latitude: float
    longitude: float
    panic: bool = False
    battery: Optional[float] = None

# Per-device auth: each device's key is provisioned once (see
# provision_device.py) as a SHA-256 hash stored at
# devices/{device_id}/secrets/auth - a path with no firestore.rules match,
# so it's unreachable from any client, only from this backend via the admin
# SDK. The raw key itself is never stored anywhere - only its hash.
def verify_device_key(device_id: str, authorization: Optional[str]):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or malformed Authorization header")

    provided_key = authorization.removeprefix("Bearer ").strip()

    secret_doc = (
        db.collection("devices").document(device_id).collection("secrets").document("auth").get()
    )
    if not secret_doc.exists:
        raise HTTPException(status_code=401, detail="Unknown or unprovisioned device")

    stored_hash = secret_doc.to_dict().get("api_key_hash", "")
    provided_hash = hashlib.sha256(provided_key.encode()).hexdigest()

    if not hmac.compare_digest(provided_hash, stored_hash):
        raise HTTPException(status_code=401, detail="Invalid device key")

# 3. HTTP Route for Hardware Telemetry
@app.post("/api/v1/telemetry", status_code=status.HTTP_200_OK)
async def receive_telemetry(data: TelemetryData, authorization: Optional[str] = Header(None)):
    # Runs before the try block below on purpose: HTTPException is a subclass
    # of Exception, so raising it inside that block would get caught by its
    # bare `except Exception` and rewritten into a misleading 500.
    verify_device_key(data.device_id, authorization)

    try:
        payload = data.model_dump()
        payload["timestamp"] = firestore.SERVER_TIMESTAMP

        # Step A: Save log to Firestore for app map stream
        db.collection("devices").document(data.device_id).collection("locations").add(payload)
        
        # Update latest status on device document
        db.collection("devices").document(data.device_id).set(
            {"latest_location": payload, "last_seen": firestore.SERVER_TIMESTAMP}, 
            merge=True
        )

        # Alerts are NOT sent from here any more. The dispatchPanicAlerts
        # Cloud Function (Cloud-functions/index.js) reacts to the
        # latest_location write above: it alerts contacts once when a panic
        # starts and once when it ends - not on every heartbeat while it lasts
        # (this endpoint used to SMS every contact on every panic ping) - and
        # handles in-app panics the same way.

        return {"status": "success", "panic_triggered": data.panic}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))