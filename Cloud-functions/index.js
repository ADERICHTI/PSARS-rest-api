const { onDocumentUpdated } = require("firebase-functions/v2/firestore");
const { onCall, HttpsError } = require("firebase-functions/v2/https");
const { defineSecret, defineString } = require("firebase-functions/params");
const { logger } = require("firebase-functions");
const { getMessaging } = require("firebase-admin/messaging");
const { initializeApp } = require("firebase-admin/app");
const { getAuth } = require("firebase-admin/auth");
const { getFirestore, FieldValue } = require("firebase-admin/firestore");
const crypto = require("crypto");

initializeApp();
const db = getFirestore();

// Same region as Firestore (europe-west1). Firestore triggers must live in
// the database's region, and the app's callable client is pinned to it.
const REGION = "europe-west1";

// Contact linking is keyed on *verified email*, not phone number. A phone
// number typed at sign-up can't be verified cheaply, and linking on it let
// anyone who signed up with someone else's number become their linked
// contact and watch that device's live location. Phone numbers are still
// stored on every contact - they're the SMS destination - but they never
// grant access to anything.

function normalizeEmail(email) {
  return String(email || "").trim().toLowerCase();
}

function normalizePhone(phone) {
  // Digits only, country code first, no "+": what Termii expects.
  return String(phone || "").replace(/\D/g, "");
}

// Whenever a user's own fcm_token changes, push the new value out to every
// emergency_contacts record (across all devices) that references this user,
// so the denormalized copy never goes stale.
exports.syncFcmTokenToContacts = onDocumentUpdated({ document: "users/{userId}", region: REGION }, async (event) => {
  const before = event.data.before.data();
  const after = event.data.after.data();

  if (before.fcm_token === after.fcm_token) return;

  const userId = event.params.userId;
  const newToken = after.fcm_token || null;

  const contactsSnap = await db
    .collectionGroup("emergency_contacts")
    .where("user_id", "==", userId)
    .get();

  if (contactsSnap.empty) return;

  const batch = db.batch();
  contactsSnap.forEach((doc) => batch.update(doc.ref, { fcm_token: newToken }));
  await batch.commit();
});

// Adds (or edits, when contactId is passed) an emergency contact on the
// caller's own device. The client can't do the linking itself: finding
// another account by email needs the Admin SDK, since users/{uid} is
// owner-only under firestore.rules.
//
// If the email belongs to an account whose email is verified, the record is
// stored at emergency_contacts/{thatUid} with user_id + fcm_token filled in -
// the uid-keyed path is what firestore.rules' isLinkedContact() checks to
// give them live read access to the device. Otherwise it's stored SMS-only
// under an auto ID, and backfillContactsOnVerify links it later.
//
// Request: { deviceId, contactId?, name, phoneNumber, email, permissions? }
// Response: { contactId, linked }
exports.linkContactByEmail = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");

  const { deviceId, contactId } = request.data || {};
  const name = String(request.data?.name || "").trim();
  const phoneNumber = normalizePhone(request.data?.phoneNumber);
  const email = normalizeEmail(request.data?.email);
  const permissions = request.data?.permissions || null;

  if (!deviceId || typeof deviceId !== "string") throw new HttpsError("invalid-argument", "deviceId is required.");
  if (!name) throw new HttpsError("invalid-argument", "Contact name is required.");
  if (phoneNumber.length < 8 || phoneNumber.length > 15) throw new HttpsError("invalid-argument", "Phone number must include the country code.");
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) throw new HttpsError("invalid-argument", "A valid email is required.");

  const deviceRef = db.collection("devices").doc(deviceId);
  const deviceSnap = await deviceRef.get();
  if (!deviceSnap.exists || deviceSnap.get("owner_user_id") !== uid) {
    throw new HttpsError("permission-denied", "You can only manage contacts on your own device.");
  }

  // Link only to a verified email - an unverified one proves nothing about
  // who owns it. Not finding an account is the normal SMS-only case.
  let linkedUid = null;
  let fcmToken = null;
  try {
    const account = await getAuth().getUserByEmail(email);
    if (account.emailVerified && account.uid !== uid) {
      linkedUid = account.uid;
      const userSnap = await db.collection("users").doc(linkedUid).get();
      fcmToken = userSnap.exists ? userSnap.get("fcm_token") || null : null;
    }
  } catch (e) {
    if (e.code !== "auth/user-not-found") throw e;
  }

  const contacts = deviceRef.collection("emergency_contacts");
  const targetRef = linkedUid ? contacts.doc(linkedUid) : contactId ? contacts.doc(contactId) : contacts.doc();
  const payload = {
    name,
    phone_number: phoneNumber,
    email,
    user_id: linkedUid,
    fcm_token: fcmToken,
    // Lets a linked contact see *whose* device this is even when the owner
    // has turned "View live location" off for them (the device doc itself is
    // then unreadable to them - see isLinkedContact in firestore.rules).
    owner_name: deviceSnap.get("owner_name") || "PSARS User",
    ...(permissions ? { permissions } : {}),
  };

  const batch = db.batch();
  batch.set(targetRef, payload);
  // An edit that now resolves to a different document ID (newly linked, or
  // the email changed) moves the record instead of leaving a duplicate.
  if (contactId && contactId !== targetRef.id) batch.delete(contacts.doc(contactId));
  await batch.commit();

  return { contactId: targetRef.id, linked: !!linkedUid };
});

// A unit must have pinged the telemetry endpoint within this window to be
// claimed - proof that the device is switched on and actually with the
// person pairing it, not just a code copied off a card. null disables it.
const REQUIRE_RECENT_PING_MINUTES = 15;

function sha256(value) {
  return crypto.createHash("sha256").update(value).digest();
}

// Pairs the caller with a provisioned unit. The app sends the packaging
// card's code, "device_id:pairing_code" (from the QR code, or typed). This is
// the only way to become a device's owner - firestore.rules forbid clients
// from creating devices or setting owner_user_id themselves.
//
// Errors carry details.reason so the app can say exactly what's wrong:
//   invalid-code-format, device-not-provisioned, invalid-pairing-code,
//   device-already-claimed, device-offline, already-own-device
//
// Request: { code, nickname? }   Response: { deviceId }
exports.claimDevice = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  if (!request.auth.token.email_verified) {
    throw new HttpsError("failed-precondition", "Verify your email first.", { reason: "email-not-verified" });
  }

  const raw = String(request.data?.code || "").trim().toLowerCase();
  const sep = raw.indexOf(":");
  const deviceId = sep > 0 ? raw.slice(0, sep) : "";
  const pairingCode = sep > 0 ? raw.slice(sep + 1) : "";
  if (!/^[a-z0-9-]{6,40}$/.test(deviceId) || !/^[a-z0-9-]{6,40}$/.test(pairingCode)) {
    throw new HttpsError("invalid-argument", "That isn't a PSARS device code.", { reason: "invalid-code-format" });
  }
  const nickname = String(request.data?.nickname || "").trim().slice(0, 40) || "My Necklace";

  const deviceRef = db.collection("devices").doc(deviceId);
  const secretRef = deviceRef.collection("secrets").doc("auth");
  const userRef = db.collection("users").doc(uid);

  await db.runTransaction(async (tx) => {
    const [device, secret, user] = await Promise.all([tx.get(deviceRef), tx.get(secretRef), tx.get(userRef)]);

    if (!secret.exists || !secret.get("pairing_code_hash")) {
      throw new HttpsError("not-found", "No device with that code.", { reason: "device-not-provisioned" });
    }
    const expected = Buffer.from(secret.get("pairing_code_hash"), "hex");
    const provided = sha256(pairingCode);
    if (expected.length !== provided.length || !crypto.timingSafeEqual(expected, provided)) {
      throw new HttpsError("permission-denied", "Wrong pairing code.", { reason: "invalid-pairing-code" });
    }

    const owner = device.exists ? device.get("owner_user_id") : null;
    if (owner && owner !== uid) {
      throw new HttpsError("already-exists", "Already paired to another account.", { reason: "device-already-claimed" });
    }

    // One device per account (users.device_id). A stale pointer - to a unit
    // this account doesn't actually own any more - doesn't count.
    const current = user.exists ? user.get("device_id") : null;
    if (current && current !== deviceId) {
      const currentDevice = await tx.get(db.collection("devices").doc(current));
      if (currentDevice.exists && currentDevice.get("owner_user_id") === uid) {
        throw new HttpsError("failed-precondition", "This account already has a device.", { reason: "already-own-device" });
      }
    }

    if (REQUIRE_RECENT_PING_MINUTES != null && owner !== uid) {
      const lastSeen = device.exists ? device.get("last_seen") : null;
      const fresh = lastSeen && Date.now() - lastSeen.toMillis() < REQUIRE_RECENT_PING_MINUTES * 60 * 1000;
      if (!fresh) {
        throw new HttpsError("failed-precondition", "Device hasn't connected recently.", { reason: "device-offline" });
      }
    }

    tx.set(
      deviceRef,
      {
        owner_user_id: uid,
        owner_name: (user.exists && user.get("full_name")) || "PSARS User",
        nickname,
        claimed_at: FieldValue.serverTimestamp(),
      },
      { merge: true },
    );
    tx.set(userRef, { device_id: deviceId }, { merge: true });
  });

  return { deviceId };
});

// Called by the app once the caller's email is verified (and on each
// sign-in after that - it's idempotent). Upgrades every SMS-only contact
// record anywhere that was added with this email: fills in user_id +
// fcm_token and re-keys it to this uid, so firestore.rules'
// isLinkedContact() starts granting live access. Replaces the old
// phone-number-based backfillContactOnSignup Firestore trigger, which ran
// at account creation - before anything about the account was verified.
//
// Response: { linked }  (number of records upgraded)
exports.backfillContactsOnVerify = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  // The token must be refreshed after verifying (getIdToken(true)) for this
  // claim to be true.
  if (!request.auth.token.email_verified) {
    throw new HttpsError("failed-precondition", "Verify your email first.");
  }
  const email = normalizeEmail(request.auth.token.email);
  if (!email) return { linked: 0 };

  const contactsSnap = await db.collectionGroup("emergency_contacts").where("email", "==", email).get();
  const candidates = contactsSnap.docs.filter((doc) => !(doc.id === uid && doc.get("user_id") === uid));

  // Never link someone as a contact on their own device.
  const pending = [];
  for (const doc of candidates) {
    const device = await doc.ref.parent.parent.get();
    if (device.get("owner_user_id") !== uid) pending.push(doc);
  }
  if (pending.length === 0) return { linked: 0 };

  const userSnap = await db.collection("users").doc(uid).get();
  const fcmToken = userSnap.exists ? userSnap.get("fcm_token") || null : null;

  const batch = db.batch();
  pending.forEach((doc) => {
    const updated = { ...doc.data(), user_id: uid, fcm_token: fcmToken };
    if (doc.id === uid) {
      batch.update(doc.ref, updated);
    } else {
      batch.set(doc.ref.parent.doc(uid), updated);
      batch.delete(doc.ref);
    }
  });
  await batch.commit();
  return { linked: pending.length };
});

// ---------------------------------------------------------------------------
// Panic alerts - the ONE place alerts are sent from.
//
// Fires on every devices/{id} update and acts only on a panic *transition*:
//   started   - neither the hardware (latest_location.panic, written by
//               main.py on each ping) nor the app (app_panic.active) was in
//               panic, and now one is
//   resolved  - one was, and now neither is
// So a panic produces exactly one alert and one "safe" message, however many
// heartbeats arrive while it lasts. Each contact is sent a push (if linked
// and has an fcm_token) and an SMS (to phone_number), unless the owner
// switched "Receive alerts" off for them. Every panic is also recorded in
// devices/{id}/alerts (backend-written; owner and linked contacts can read).
// ---------------------------------------------------------------------------

const TERMII_API_KEY = defineSecret("TERMII_API_KEY");
// The SMS sender name. Must be a sender ID approved on the Termii workspace -
// anything else is rejected with SENDER_ID_NOT_APPROVED. Set in
// Cloud-functions/.env; change it there and redeploy once a PSARS sender ID
// is approved.
const TERMII_SENDER_ID = defineString("TERMII_SENDER_ID", { default: "Termii" });
const TERMII_URL = "https://v4.api.termii.com/api/sms/send";

function panicState(data) {
  const device = !!data?.latest_location?.panic;
  const app = !!data?.app_panic?.active;
  return { device, app, any: device || app };
}

function panicCoords(data) {
  const loc = data?.latest_location;
  if (loc && typeof loc.latitude === "number") return { lat: loc.latitude, lng: loc.longitude };
  const app = data?.app_panic;
  if (app && typeof app.latitude === "number") return { lat: app.latitude, lng: app.longitude };
  return null;
}

async function sendSms(apiKey, to, text) {
  if (!apiKey) return false;
  try {
    const res = await fetch(TERMII_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey, to, from: TERMII_SENDER_ID.value(), sms: text, type: "plain", channel: "generic" }),
    });
    const body = await res.text();
    if (!res.ok) logger.warn("Termii rejected SMS", { to, status: res.status, body });
    return res.ok;
  } catch (e) {
    logger.warn("Termii request failed", { to, error: String(e) });
    return false;
  }
}

// Emergency state on each contact's own record (emergency_contacts/{id}.alert).
// A linked contact can always read their own record, so this is how their app
// learns an emergency is on - whether or not they may see the location (that
// is "View live location", enforced separately by firestore.rules). Only
// contacts with "Receive alerts" on are marked; ending clears everyone.
async function markContacts(deviceId, active, source) {
  const contacts = await db.collection("devices").doc(deviceId).collection("emergency_contacts").get();
  const batch = db.batch();
  contacts.docs.forEach((doc) => {
    if (active && doc.get("permissions.receiveAlerts") === false) return;
    batch.update(doc.ref, {
      alert: active
        ? { active: true, source, started_at: FieldValue.serverTimestamp() }
        : { active: false, ended_at: FieldValue.serverTimestamp() },
    });
  });
  await batch.commit();
}

async function notifyContacts(deviceId, { title, body, sms, data }) {
  const contacts = await db.collection("devices").doc(deviceId).collection("emergency_contacts").get();
  const apiKey = TERMII_API_KEY.value();
  let push = 0;
  let smsSent = 0;
  let skipped = 0;

  await Promise.all(
    contacts.docs.map(async (doc) => {
      const c = doc.data();
      if (c.permissions?.receiveAlerts === false) {
        skipped += 1;
        return;
      }
      if (c.fcm_token) {
        try {
          await getMessaging().send({
            token: c.fcm_token,
            notification: { title, body },
            data: { ...data, device_id: deviceId },
            android: { priority: "high", notification: { channelId: "panic_alerts", sound: "default" } },
            apns: { payload: { aps: { sound: "default" } } },
          });
          push += 1;
        } catch (e) {
          logger.warn("Push failed", { contact: doc.id, code: e.code });
        }
      }
      if (c.phone_number && (await sendSms(apiKey, c.phone_number, sms))) smsSent += 1;
    }),
  );
  logger.info("Contacts notified", { deviceId, contacts: contacts.size, push, sms: smsSent, skipped });
  return { contacts: contacts.size, push, sms: smsSent, skipped };
}

exports.dispatchPanicAlerts = onDocumentUpdated(
  { document: "devices/{deviceId}", region: REGION, secrets: [TERMII_API_KEY] },
  async (event) => {
    const before = event.data.before.data();
    const after = event.data.after.data();
    const was = panicState(before);
    const now = panicState(after);
    if (was.any === now.any) return;

    const deviceId = event.params.deviceId;
    const deviceRef = db.collection("devices").doc(deviceId);
    const name = after.owner_name || "A PSARS user";
    const coords = panicCoords(after);
    const mapLink = coords ? `https://maps.google.com/?q=${coords.lat},${coords.lng}` : null;

    if (now.any) {
      const source = now.app && !was.app ? "app" : "device";
      await markContacts(deviceId, true, source);
      const notified = await notifyContacts(deviceId, {
        title: "PSARS EMERGENCY ALERT",
        body: `${name} needs help. Tap to see their live location.`,
        sms: `EMERGENCY: ${name} triggered a PSARS panic alert.${mapLink ? ` Live location: ${mapLink}` : ""}`,
        data: { type: "panic", lat: String(coords?.lat ?? ""), lng: String(coords?.lng ?? "") },
      });
      const alert = await deviceRef.collection("alerts").add({
        type: "panic",
        status: "active",
        source,
        latitude: coords?.lat ?? null,
        longitude: coords?.lng ?? null,
        started_at: FieldValue.serverTimestamp(),
        notified,
      });
      // No panic transition in this write, so it doesn't re-trigger alerts.
      await deviceRef.set({ active_alert_id: alert.id }, { merge: true });
      return;
    }

    await markContacts(deviceId, false);
    await notifyContacts(deviceId, {
      title: "PSARS: marked safe",
      body: `${name} has marked themselves safe.`,
      sms: `PSARS: ${name} has marked themselves safe. The emergency alert is over.`,
      data: { type: "safe" },
    });
    if (after.active_alert_id) {
      await deviceRef
        .collection("alerts")
        .doc(after.active_alert_id)
        .set({ status: "resolved", resolved_at: FieldValue.serverTimestamp() }, { merge: true });
    }
    await deviceRef.set({ active_alert_id: FieldValue.delete() }, { merge: true });
  },
);

// Removes the caller's device from their account - for resale, or before
// pairing a replacement. Everything tied to the previous owner goes with it:
// contacts, alert history and location history, so a new owner never sees any
// of it. The unit stays provisioned; whoever holds the packaging card can
// pair it again (provision_device.py --reissue-pairing issues a new code if
// the card is lost, or changes hands without the device).
exports.releaseDevice = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  const userRef = db.collection("users").doc(uid);
  const deviceId = (await userRef.get()).get("device_id");
  if (!deviceId) throw new HttpsError("failed-precondition", "No device on this account.", { reason: "no-device" });

  const deviceRef = db.collection("devices").doc(deviceId);
  const device = await deviceRef.get();
  if (device.get("owner_user_id") !== uid) {
    await userRef.set({ device_id: null }, { merge: true }); // stale pointer
    return { released: false };
  }

  for (const sub of ["emergency_contacts", "alerts", "locations"]) {
    await db.recursiveDelete(deviceRef.collection(sub));
  }
  await deviceRef.set(
    {
      owner_user_id: null,
      owner_name: FieldValue.delete(),
      nickname: FieldValue.delete(),
      app_panic: FieldValue.delete(),
      active_alert_id: FieldValue.delete(),
      claimed_at: FieldValue.delete(),
      released_at: FieldValue.serverTimestamp(),
    },
    { merge: true },
  );
  await userRef.set({ device_id: null }, { merge: true });
  return { released: true };
});
