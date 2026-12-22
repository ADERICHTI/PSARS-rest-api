"""
Provisions PSARS units. Run once per physical device, at manufacture.

For each unit this generates three secrets:

  device_id      e.g. 6etg32-66r25b      public identifier, printed on the unit's
                                         packaging card and flashed into firmware
  pairing code   e.g. g8g87-eg7-2fyfr5   proves the person pairing actually has the
                                         sealed box - printed ONLY on the card inside
  api key        64 hex chars            the device's telemetry credential - flashed
                                         into the device's encrypted storage, never
                                         printed on anything

and writes:

  devices/{device_id}                    { provisioned_at, owner_user_id: None }
                                         the device exists from manufacture, unowned
  devices/{device_id}/secrets/auth       { api_key_hash, pairing_code_hash }
                                         SHA-256 only - the raw values are never
                                         stored. No firestore.rules match covers
                                         secrets/, so only the Admin SDK (main.py and
                                         the claimDevice Cloud Function) can read it.

The packaging card carries one QR code whose content is "device_id:pairing_code"
(e.g. 6etg32-66r25b:g8g87-eg7-2fyfr5), plus the same text for manual entry. The
app scans it and the claimDevice Cloud Function checks it before anyone becomes
the owner.

Usage:
    python provision_device.py                        # one unit
    python provision_device.py --count 20             # a batch
    python provision_device.py --save-test-device     # one unit + credentials saved
                                                      # to test_device.json for test.py
    python provision_device.py --reissue-pairing <device_id>
                                                      # new pairing code for a unit
                                                      # whose card was lost

Credentials: service-account-key.json in this folder, or set
GOOGLE_APPLICATION_CREDENTIALS to the key file's path.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys

import firebase_admin
from firebase_admin import credentials, firestore

# Lowercase letters and digits minus the ones people misread when typing from a
# printed card (0/o, 1/l/i). 31 symbols: ~4.95 bits each.
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

# 12 random symbols (~59 bits) for the ID - unguessable, so IDs can't be
# enumerated. 14 for the pairing code (~69 bits) - far beyond brute force
# through a rate-limited Cloud Function.
DEVICE_ID_GROUPS = (6, 6)          # 6etg32-66r25b
PAIRING_CODE_GROUPS = (5, 3, 6)    # g8g87-eg7-2fyfr5

TEST_DEVICE_FILE = "test_device.json"


def random_code(groups):
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(n)) for n in groups)


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def init_firestore():
    key_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "service-account-key.json")
    if not os.path.exists(key_path):
        sys.exit(
            f"No service account key at '{key_path}'. Put the psars-26 admin key there, "
            "or set GOOGLE_APPLICATION_CREDENTIALS to its path."
        )
    firebase_admin.initialize_app(credentials.Certificate(key_path))
    return firestore.client()


def print_label(device_id: str, pairing_code: str):
    payload = f"{device_id}:{pairing_code}"
    print(f"\n  Packaging card - QR content and manual-entry code:\n    {payload}\n")
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(payload)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except ImportError:
        print("  (pip install qrcode to also print a scannable QR code here)")


def provision(db) -> dict:
    # A collision at ~59 bits is effectively impossible, but a create() that
    # fails is cheaper than ever giving two units the same ID.
    for _ in range(5):
        device_id = random_code(DEVICE_ID_GROUPS)
        device_ref = db.collection("devices").document(device_id)
        try:
            device_ref.create({"provisioned_at": firestore.SERVER_TIMESTAMP, "owner_user_id": None})
            break
        except Exception as e:  # google.api_core.exceptions.AlreadyExists
            if "already exists" not in str(e).lower():
                raise
    else:
        sys.exit("Could not allocate a unique device ID - try again.")

    pairing_code = random_code(PAIRING_CODE_GROUPS)
    api_key = secrets.token_hex(32)
    device_ref.collection("secrets").document("auth").set(
        {"api_key_hash": sha256(api_key), "pairing_code_hash": sha256(pairing_code)}
    )
    return {"device_id": device_id, "pairing_code": pairing_code, "api_key": api_key}


def reissue_pairing(db, device_id: str) -> str:
    auth_ref = db.collection("devices").document(device_id).collection("secrets").document("auth")
    if not auth_ref.get().exists:
        sys.exit(f"'{device_id}' isn't a provisioned device.")
    pairing_code = random_code(PAIRING_CODE_GROUPS)
    auth_ref.update({"pairing_code_hash": sha256(pairing_code)})
    return pairing_code


def set_locked(db, device_id: str, locked: bool):
    """A locked unit gets 403 on every ping - for a stolen unit or a leaked key."""
    auth_ref = db.collection("devices").document(device_id).collection("secrets").document("auth")
    if not auth_ref.get().exists:
        sys.exit(f"'{device_id}' isn't a provisioned device.")
    update = {"locked": locked}
    if not locked:
        update.update({"failed_auth_count": 0, "failed_auth_window_start": None})
    auth_ref.update(update)


def main():
    parser = argparse.ArgumentParser(description="Provision PSARS units.")
    parser.add_argument("--count", type=int, default=1, help="how many units to provision")
    parser.add_argument(
        "--save-test-device",
        action="store_true",
        help=f"provision one unit and save its credentials to {TEST_DEVICE_FILE} for test.py",
    )
    parser.add_argument("--reissue-pairing", metavar="DEVICE_ID", help="replace a unit's pairing code")
    parser.add_argument("--lock", metavar="DEVICE_ID", help="refuse every ping from this unit (stolen / key leaked)")
    parser.add_argument("--unlock", metavar="DEVICE_ID", help="accept this unit's pings again")
    args = parser.parse_args()

    db = init_firestore()

    if args.lock or args.unlock:
        set_locked(db, args.lock or args.unlock, bool(args.lock))
        print(f"'{args.lock or args.unlock}' is now {'locked' if args.lock else 'unlocked'}.")
        return

    if args.reissue_pairing:
        code = reissue_pairing(db, args.reissue_pairing)
        print(f"New pairing code for '{args.reissue_pairing}'. The old one no longer works.")
        print_label(args.reissue_pairing, code)
        return

    count = 1 if args.save_test_device else args.count
    for i in range(count):
        unit = provision(db)
        print(f"\n=== Unit {i + 1}/{count}: {unit['device_id']} ===")
        print_label(unit["device_id"], unit["pairing_code"])
        if args.save_test_device:
            with open(TEST_DEVICE_FILE, "w") as f:
                json.dump(unit, f, indent=2)
            print(f"  Credentials saved to {TEST_DEVICE_FILE} (gitignored) for test.py.")
        else:
            print("  Device API key - flash into this unit's encrypted storage. Shown only once:")
            print(f"    {unit['api_key']}")


if __name__ == "__main__":
    main()
