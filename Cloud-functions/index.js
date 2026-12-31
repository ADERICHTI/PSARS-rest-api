const { onDocumentUpdated } = require("firebase-functions/v2/firestore");
const { onCall, HttpsError } = require("firebase-functions/v2/https");
const { onSchedule } = require("firebase-functions/v2/scheduler");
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

const TERMII_API_KEY = defineSecret("TERMII_API_KEY");
// The SMS sender name. Must be a sender ID approved on the Termii workspace -
// anything else is rejected with SENDER_ID_NOT_APPROVED. Set in
// Cloud-functions/.env; change it there and redeploy once a PSARS sender ID
// is approved.
const TERMII_SENDER_ID = defineString("TERMII_SENDER_ID", { default: "Termii" });
const TERMII_URL = "https://v4.api.termii.com/api/sms/send";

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
// Someone newly added is told so (push if linked, otherwise SMS); an edit isn't announced.
//
// Request: { deviceId, contactId?, name, phoneNumber, email, permissions? }
// Response: { contactId, linked }
exports.linkContactByEmail = onCall({ region: REGION, secrets: [TERMII_API_KEY] }, async (request) => {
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
  // The same person as before? Then keep an open emergency and a request to be removed.
  const olds = await Promise.all([targetRef, ...(contactId ? [contacts.doc(contactId)] : [])].map((r) => r.get()));
  const old = olds.find((d) => d.exists && d.get("email") === email);
  const kept = {};
  for (const key of ["alert", "removal_requested_at"]) if (old?.get(key)) kept[key] = old.get(key);
  const payload = {
    ...kept,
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

  if (!old) {
    const owner = payload.owner_name;
    const pushed = await pushTo(fcmToken, {
      title: "You're an emergency contact",
      body: `${owner} added you on PSARS. You'll be alerted if they need help. Tap to see more, or to ask to be removed.`,
      data: { type: "contact_added", device_id: deviceId },
    });
    if (!pushed) {
      await sendSms(TERMII_API_KEY.value(), phoneNumber,
        `PSARS: ${owner} added you as an emergency contact. You'll get a message if they need help. If you don't want this, ask them to remove you.`);
    }
  }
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

function panicState(data) {
  // device_panic is the state main.py holds (a panic ends only on a
  // deliberate cancel or a resolve from the app); latest_location.panic is
  // the fallback for documents written before it existed.
  const device = data?.device_panic ? !!data.device_panic.active : !!data?.latest_location?.panic;
  const app = !!data?.app_panic?.active;
  // deffee_panic: written by main.py when Deffee (the routine-learning engine) finds no answer to
  // "Are you okay?", a call for help, or the duress PIN. It goes out like any panic.
  const deffee = !!data?.deffee_panic?.active;
  return { device, app, deffee, any: device || app || deffee };
}

// A silent Deffee alert (duress PIN): someone may be holding the owner's phone, so nothing about it
// may reach that phone. Its history is in silent_alerts, which the rules let only contacts read.
function isSilent(data) {
  const s = panicState(data);
  return s.deffee && !!data.deffee_panic.silent && !s.device && !s.app;
}

async function activeAlertRef(deviceRef, alertId) {
  const silent = deviceRef.collection("silent_alerts").doc(alertId);
  return (await silent.get()).exists ? silent : deviceRef.collection("alerts").doc(alertId);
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

// sms: null sends push only (for updates that don't justify an SMS each).
// exceptUid: a contact not to notify (e.g. the one who just acted).
async function notifyContacts(deviceId, { title, body, sms, data, exceptUid = null }) {
  const contacts = await db.collection("devices").doc(deviceId).collection("emergency_contacts").get();
  const apiKey = TERMII_API_KEY.value();
  let push = 0;
  let smsSent = 0;
  let skipped = 0;

  await Promise.all(
    contacts.docs.map(async (doc) => {
      const c = doc.data();
      if (exceptUid && doc.id === exceptUid) return;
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
      if (sms && c.phone_number && (await sendSms(apiKey, c.phone_number, sms))) smsSent += 1;
    }),
  );
  logger.info("Contacts notified", { deviceId, contacts: contacts.size, push, sms: smsSent, skipped });
  return { contacts: contacts.size, push, sms: smsSent, skipped };
}

async function pushTo(token, { title, body, data }) {
  if (!token) return false;
  try {
    await getMessaging().send({
      token,
      notification: { title, body },
      data,
      android: { priority: "high", notification: { channelId: "panic_alerts", sound: "default" } },
      apns: { payload: { aps: { sound: "default" } } },
    });
    return true;
  } catch (e) {
    logger.warn("Push failed", { code: e.code });
    return false;
  }
}

function mapUrl(coords) {
  return coords ? `https://maps.google.com/?q=${coords.lat},${coords.lng}` : null;
}

// "9:42 pm", in Nigerian time, for messages.
function clockTime(ts) {
  const d = ts?.toDate ? ts.toDate() : ts instanceof Date ? ts : null;
  return d ? d.toLocaleTimeString("en-NG", { timeZone: "Africa/Lagos", hour: "numeric", minute: "2-digit" }) : "unknown time";
}

function safeMessage(after, name) {
  const r = after.last_resolution;
  if (r?.by === "contact") {
    return {
      body: `${r.name || "An emergency contact"} has marked ${name} safe.`,
      sms: `PSARS: ${r.name || "An emergency contact"} has marked ${name} safe. The emergency alert is over.`,
    };
  }
  return {
    body: `${name} has marked themselves safe.`,
    sms: `PSARS: ${name} has marked themselves safe. The emergency alert is over.`,
  };
}

exports.dispatchPanicAlerts = onDocumentUpdated(
  { document: "devices/{deviceId}", region: REGION, secrets: [TERMII_API_KEY] },
  async (event) => {
    const before = event.data.before.data();
    const after = event.data.after.data();
    const was = panicState(before);
    const now = panicState(after);
    const deviceId = event.params.deviceId;
    const deviceRef = db.collection("devices").doc(deviceId);
    const name = after.owner_name || "A PSARS user";
    const coords = panicCoords(after);
    const mapLink = mapUrl(coords);

    // Forgotten Safe PIN: the contacts are told, so a thief can't quietly take over (deffee_link.reset_pins).
    if (after.pin_reset_at && after.pin_reset_at !== before.pin_reset_at) {
      const from = after.deffee_settings?.reset?.from;
      const when = from ? ` New PINs can be set after ${clockTime(new Date(from * 1000))} tomorrow.` : "";
      const text = `${name} asked to reset their PSARS Safe PIN.${when} If you're not sure it was them, call them.`;
      await notifyContacts(deviceId, { title: "PSARS: Safe PIN reset", body: text, sms: `PSARS: ${text}`, data: { type: "pin_reset" } });
    }

    if (was.any === now.any) {
      // Already alerting, and now the duress PIN was used. The owner's history shows it as over;
      // the real record moves to silent_alerts, and contacts are told.
      if (isSilent(after) && was.any && !isSilent(before)) {
        const { reasons, message } = after.deffee_panic;
        if (after.active_alert_id) {
          const open = deviceRef.collection("alerts").doc(after.active_alert_id);
          const record = (await open.get()).data() || {};
          const batch = db.batch();
          batch.set(deviceRef.collection("silent_alerts").doc(open.id), { ...record, reasons, message });
          batch.set(open, { status: "resolved", resolved_at: FieldValue.serverTimestamp(), resolved_by: { by: "owner", name: null } }, { merge: true });
          batch.update(deviceRef, { alert_acks: FieldValue.delete() });
          await batch.commit();
        }
        await notifyContacts(deviceId, {
          title: "PSARS EMERGENCY ALERT",
          body: `${name} may be in danger. ${message}`.slice(0, 400),
          sms: `EMERGENCY: ${name} may be in danger. ${message}`.slice(0, 400) + (mapLink ? ` Live location: ${mapLink}` : ""),
          data: { type: "panic", lat: String(coords?.lat ?? ""), lng: String(coords?.lng ?? "") },
        });
        return;
      }
      // Same panic state. The one other change worth telling contacts about:
      // a panicking device that had gone silent is sending again.
      if (now.any && before.signal_lost && !after.signal_lost) {
        await deviceRef.collection("emergency_contacts").get().then((snap) => {
          const batch = db.batch();
          snap.docs.forEach((doc) => {
            if (doc.get("alert.active")) batch.update(doc.ref, { "alert.signal_lost_at": FieldValue.delete() });
          });
          return batch.commit();
        });
        await notifyContacts(deviceId, {
          title: "PSARS: signal is back",
          body: `${name}'s device is sending its location again. Tap to see it.`,
          sms: `PSARS: ${name}'s device is sending its location again.${mapLink ? ` Live location: ${mapLink}` : ""}`,
          data: { type: "signal_restored" },
        });
      }
      return;
    }

    if (now.any) {
      const source = now.app && !was.app ? "app" : now.deffee && !was.deffee ? "deffee" : "device";
      await markContacts(deviceId, true, source);
      // A Deffee alert carries the message Gemini wrote (or a plain one): what changed, and when.
      const what = source === "deffee" ? (after.deffee_panic.message || "").slice(0, 400) : "";
      const notified = await notifyContacts(deviceId, {
        title: "PSARS EMERGENCY ALERT",
        body: what ? `${name} may need help. ${what}` : `${name} needs help. Tap to see their live location.`,
        sms: what
          ? `EMERGENCY: ${name} may need help. ${what}${mapLink ? ` Live location: ${mapLink}` : ""}`
          : `EMERGENCY: ${name} triggered a PSARS panic alert.${mapLink ? ` Live location: ${mapLink}` : ""}`,
        data: { type: "panic", lat: String(coords?.lat ?? ""), lng: String(coords?.lng ?? "") },
      });
      const alert = await deviceRef.collection(isSilent(after) ? "silent_alerts" : "alerts").add({
        type: "panic",
        status: "active",
        source,
        latitude: coords?.lat ?? null,
        longitude: coords?.lng ?? null,
        started_at: FieldValue.serverTimestamp(),
        notified,
        // Why Deffee raised it, so people can see the reason later.
        ...(source === "deffee" ? { reasons: after.deffee_panic.reasons || [], message: after.deffee_panic.message || null } : {}),
      });
      // No panic transition in this write, so it doesn't re-trigger alerts.
      await deviceRef.set(
        { active_alert_id: alert.id, alert_acks: FieldValue.delete(), signal_lost: FieldValue.delete() },
        { merge: true },
      );
      return;
    }

    const message = safeMessage(after, name);
    await markContacts(deviceId, false);
    await notifyContacts(deviceId, { title: "PSARS: marked safe", ...message, data: { type: "safe" } });
    if (after.active_alert_id) {
      await (await activeAlertRef(deviceRef, after.active_alert_id)).set(
          {
            status: "resolved",
            resolved_at: FieldValue.serverTimestamp(),
            resolved_by: after.last_resolution ? { by: after.last_resolution.by, name: after.last_resolution.name || null } : null,
          },
          { merge: true },
        );
    }
    await deviceRef.set(
      { active_alert_id: FieldValue.delete(), alert_acks: FieldValue.delete(), signal_lost: FieldValue.delete() },
      { merge: true },
    );
  },
);

// Who is calling, relative to this device: "owner", "contact" (a linked
// emergency contact - their record is keyed by their uid) or null.
async function roleOn(deviceSnap, uid) {
  if (deviceSnap.get("owner_user_id") === uid) return { role: "owner", contact: null };
  const contact = await deviceSnap.ref.collection("emergency_contacts").doc(uid).get();
  return contact.exists ? { role: "contact", contact } : { role: null, contact: null };
}

async function displayName(uid, fallback) {
  const user = await db.collection("users").doc(uid).get();
  return (user.exists && user.get("full_name")) || fallback || "An emergency contact";
}

// A linked contact says "I'm responding". The device's next ping reply says
// alert: "acknowledged", the owner and the other contacts get a push, and the
// alert record keeps who responded.
//
// Request: { deviceId }   Response: { acknowledged }
exports.acknowledgePanic = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  const deviceId = request.data?.deviceId;
  if (!deviceId || typeof deviceId !== "string") throw new HttpsError("invalid-argument", "deviceId is required.");

  const deviceRef = db.collection("devices").doc(deviceId);
  const device = await deviceRef.get();
  if (!device.exists) throw new HttpsError("not-found", "Device not found.", { reason: "not-found" });
  const { role, contact } = await roleOn(device, uid);
  if (role !== "contact" || contact.get("permissions.receiveAlerts") === false) {
    throw new HttpsError("permission-denied", "Only this person's emergency contacts can respond.", { reason: "not-a-contact" });
  }
  if (!panicState(device.data()).any) {
    throw new HttpsError("failed-precondition", "There's no active emergency.", { reason: "no-active-alert" });
  }
  const silent = isSilent(device.data());
  if (silent ? contact.get("alert.acknowledged_at") : device.get(`alert_acks.${uid}`)) return { acknowledged: true };

  const name = await displayName(uid, contact.get("name"));
  const batch = db.batch();
  // The owner's app reads alert_acks, so a silent alert leaves it alone.
  if (!silent) batch.update(deviceRef, { [`alert_acks.${uid}`]: { name, at: FieldValue.serverTimestamp() } });
  batch.update(contact.ref, { "alert.acknowledged_at": FieldValue.serverTimestamp() });
  const alertId = device.get("active_alert_id");
  if (alertId) {
    batch.set(
      await activeAlertRef(deviceRef, alertId),
      { acknowledged_by: { [uid]: { name, at: FieldValue.serverTimestamp() } } },
      { merge: true },
    );
  }
  await batch.commit();

  const owner = device.get("owner_name") || "the person";
  if (!silent) {
    const ownerUser = await db.collection("users").doc(device.get("owner_user_id")).get();
    await pushTo(ownerUser.exists ? ownerUser.get("fcm_token") : null, {
      title: "Help is on the way",
      body: `${name} is responding to your emergency alert.`,
      data: { type: "acknowledged", device_id: deviceId },
    });
  }
  await notifyContacts(deviceId, {
    title: "PSARS: someone is responding",
    body: `${name} is responding to ${owner}'s emergency.`,
    sms: null,
    data: { type: "acknowledged" },
    exceptUid: uid,
  });
  return { acknowledged: true };
});

// Ends an emergency from the app: the owner ("I'm safe") or a linked contact
// who has found them. Works whether the panic came from the device or the
// app. If the device is still reporting panic=true (stuck, damaged, or the
// wearer can't reach it), stand_down holds it: main.py ignores that press
// and tells the unit to stand down, until it lets go or is pressed again.
// dispatchPanicAlerts then sends the "marked safe" message, naming the
// contact who resolved it.
//
// Request: { deviceId }   Response: { resolved }
exports.resolvePanic = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  const deviceId = request.data?.deviceId;
  if (!deviceId || typeof deviceId !== "string") throw new HttpsError("invalid-argument", "deviceId is required.");

  const deviceRef = db.collection("devices").doc(deviceId);
  const resolved = await db.runTransaction(async (tx) => {
    const device = await tx.get(deviceRef);
    if (!device.exists) throw new HttpsError("not-found", "Device not found.", { reason: "not-found" });
    const { role, contact } = await roleOn(device, uid);
    if (!role) throw new HttpsError("permission-denied", "Only the owner or their emergency contacts can do this.", { reason: "not-a-contact" });
    const state = panicState(device.data());
    if (!state.any) return false;
    // With PINs set, the owner ends it through the API (/api/v1/panic/cancel), which asks for one.
    if (role === "owner" && device.get("deffee_settings.pins")) {
      throw new HttpsError("failed-precondition", "Enter your PIN.", { reason: "pin-needed" });
    }

    const name = role === "owner" ? device.get("owner_name") || null : await displayName(uid, contact.get("name"));
    // A silent Deffee alert (duress PIN) may be the owner's phone in someone else's hands: the
    // owner "resolving" it is answered as if it worked, but only a contact can end it.
    const deffee = device.get("deffee_panic");
    const endDeffee = state.deffee && !(deffee.silent && role === "owner");
    if (!state.device && !state.app && !endDeffee) return true;
    // They were forced to "remove" the unit (releaseDevice only pretended): give it back.
    const releaseRef = deviceRef.collection("deffee").doc("release");
    const ownerRef = db.collection("users").doc(device.get("owner_user_id"));
    if (endDeffee && deffee.silent) {
      const [release, owner] = await Promise.all([tx.get(releaseRef), tx.get(ownerRef)]);
      if (release.get("forced")) {
        if (!owner.get("device_id")) tx.set(ownerRef, { device_id: deviceId }, { merge: true });
        tx.delete(releaseRef);
      }
    }
    const updates = {
      last_resolution: { by: role, uid, name, at: FieldValue.serverTimestamp() },
    };
    if (endDeffee) updates.deffee_panic = { ...deffee, active: false, ended_at: FieldValue.serverTimestamp() };
    if (state.app) updates.app_panic = { active: false, resolved_at: FieldValue.serverTimestamp() };
    if (state.device) {
      updates.device_panic = { ...(device.get("device_panic") || {}), active: false, ended_at: FieldValue.serverTimestamp() };
      updates.stand_down = { press_id: device.get("device_panic.press_id") ?? null, at: FieldValue.serverTimestamp(), by_name: name };
      if (!device.get("device_panic")) {
        // Written before device_panic existed: the hardware state is in
        // latest_location.panic.
        updates["latest_location.panic"] = false;
      }
    }
    tx.update(deviceRef, updates);
    return true;
  });
  return { resolved };
});

// A device in panic should ping every 10-15 s. If it goes quiet (destroyed,
// switched off, out of coverage) the panic stays on - going silent is never
// "safe" - and contacts are told the signal was lost, with where and when
// it was last seen. dispatchPanicAlerts tells them when it's back.
const SIGNAL_LOST_AFTER_MS = 90 * 1000;

exports.watchSilentPanics = onSchedule(
  { schedule: "every 2 minutes", region: REGION, secrets: [TERMII_API_KEY], timeZone: "Africa/Lagos" },
  async () => {
    const snap = await db.collection("devices").where("device_panic.active", "==", true).get();
    const cutoff = Date.now() - SIGNAL_LOST_AFTER_MS;
    for (const device of snap.docs) {
      const lastSeen = device.get("last_seen");
      if (device.get("signal_lost") || !lastSeen || lastSeen.toMillis() > cutoff) continue;

      const name = device.get("owner_name") || "A PSARS user";
      const coords = panicCoords(device.data());
      const mapLink = mapUrl(coords);
      const when = clockTime(lastSeen);
      await device.ref.set({ signal_lost: { at: FieldValue.serverTimestamp(), last_seen: lastSeen } }, { merge: true });

      const contacts = await device.ref.collection("emergency_contacts").get();
      const batch = db.batch();
      contacts.docs.forEach((doc) => {
        if (doc.get("alert.active")) batch.update(doc.ref, { "alert.signal_lost_at": lastSeen });
      });
      await batch.commit();

      await notifyContacts(device.id, {
        title: "PSARS: signal lost",
        body: `${name}'s device stopped sending at ${when}. The alert is still active. Tap for the last known location.`,
        sms: `PSARS: signal lost from ${name}'s device at ${when}. The emergency is still active.${mapLink ? ` Last known location: ${mapLink}` : ""}`,
        data: { type: "signal_lost" },
      });
      logger.warn("Signal lost during panic", { deviceId: device.id, lastSeen: lastSeen.toDate().toISOString() });
    }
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

  // With PINs set, the API checks the PIN first (/api/v1/device/release) and leaves this note.
  if (device.get("deffee_settings.pins")) {
    const allowed = await deviceRef.collection("deffee").doc("release").get();
    if (!allowed.exists || allowed.get("until") < Date.now() / 1000) {
      throw new HttpsError("failed-precondition", "Enter your PIN.", { reason: "pin-needed" });
    }
    // Danger PIN: it looks removed, but the unit, its contacts and the silent alert all stay.
    // resolvePanic gives it back once a contact ends the alert.
    if (allowed.get("forced")) {
      await userRef.set({ device_id: null }, { merge: true });
      return { released: true };
    }
  }

  // Removing the unit deletes the contacts, so it would silence an emergency. The message is the
  // same for a silent one and gives nothing away.
  if (panicState(device.data()).any || device.get("check_in.active")) {
    throw new HttpsError("failed-precondition", "This unit can't be removed right now. Try again later.", { reason: "busy" });
  }

  for (const sub of ["emergency_contacts", "alerts", "silent_alerts", "locations", "deffee"]) {
    await db.recursiveDelete(deviceRef.collection(sub));
  }
  await deviceRef.set(
    {
      owner_user_id: null,
      owner_name: FieldValue.delete(),
      nickname: FieldValue.delete(),
      app_panic: FieldValue.delete(),
      device_panic: FieldValue.delete(),
      deffee_panic: FieldValue.delete(),
      check_in: FieldValue.delete(),
      deffee_notice: FieldValue.delete(),
      deffee_settings: FieldValue.delete(),
      pin_reset_at: FieldValue.delete(),
      stand_down: FieldValue.delete(),
      alert_acks: FieldValue.delete(),
      signal_lost: FieldValue.delete(),
      last_resolution: FieldValue.delete(),
      active_alert_id: FieldValue.delete(),
      claimed_at: FieldValue.delete(),
      released_at: FieldValue.serverTimestamp(),
    },
    { merge: true },
  );
  await userRef.set({ device_id: null }, { merge: true });
  return { released: true };
});

// A linked contact asks the owner to take them off the list, or takes that back. They stay on it,
// and keep being alerted, until the owner removes them.
// Request: { deviceId, cancel? }
exports.requestContactRemoval = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  const { deviceId, cancel } = request.data || {};
  if (!deviceId || typeof deviceId !== "string") throw new HttpsError("invalid-argument", "deviceId is required.");
  const deviceRef = db.collection("devices").doc(deviceId);
  const ref = deviceRef.collection("emergency_contacts").doc(uid);
  const contact = await ref.get();
  if (!contact.exists) throw new HttpsError("permission-denied", "You aren't a contact on this device.");
  const asked = !!contact.get("removal_requested_at");
  if (cancel) {
    if (asked) await ref.update({ removal_requested_at: FieldValue.delete() });
    return { requested: false };
  }
  if (!asked) {
    await ref.update({ removal_requested_at: FieldValue.serverTimestamp() });
    const owner = (await deviceRef.get()).get("owner_user_id");
    const token = owner ? (await db.collection("users").doc(owner).get()).get("fcm_token") : null;
    await pushTo(token, {
      title: "A contact asked to be removed",
      body: `${contact.get("name")} doesn't want to be your emergency contact any more. Add someone else, then remove them.`,
      data: { type: "contact_removal" },
    });
  }
  return { requested: true };
});

// Deletes the caller's account for good. The app signs them in again first. The device must be
// removed before this, because that is where the Safe PIN is asked for.
const FRESH_SIGN_IN_S = 5 * 60;

exports.deleteAccount = onCall({ region: REGION }, async (request) => {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError("unauthenticated", "Sign in first.");
  if (Date.now() / 1000 - (request.auth.token.auth_time || 0) > FRESH_SIGN_IN_S) {
    throw new HttpsError("failed-precondition", "Sign in again first.", { reason: "requires-recent-login" });
  }
  const userRef = db.collection("users").doc(uid);
  const [user, owned] = await Promise.all([
    userRef.get(),
    db.collection("devices").where("owner_user_id", "==", uid).limit(1).get(),
  ]);
  if (!owned.empty) {
    if (user.get("device_id")) {
      throw new HttpsError("failed-precondition", "Remove your device first.", { reason: "has-device" });
    }
    // "Removed" with the Danger PIN (releaseDevice): the alert is still on. It looks deleted, but
    // everything stays, and the owner finds it when they sign in again.
    return { deleted: true };
  }

  // People who chose this person as their contact keep the name and number they typed (SMS only),
  // and are told, so they aren't left counting on app alerts that no longer arrive.
  const linked = await db.collectionGroup("emergency_contacts").where("user_id", "==", uid).get();
  for (const doc of linked.docs) {
    const deviceRef = doc.ref.parent.parent;
    const batch = db.batch();
    batch.set(doc.ref.parent.doc(), { ...doc.data(), user_id: null, fcm_token: null });
    batch.delete(doc.ref);
    await batch.commit();
    const owner = (await deviceRef.get()).get("owner_user_id");
    const token = owner ? (await db.collection("users").doc(owner).get()).get("fcm_token") : null;
    await pushTo(token, {
      title: "A contact left PSARS",
      body: `${doc.get("name")} deleted their PSARS account, so they won't get app alerts from you. Check your contacts.`,
      data: { type: "contact_left" },
    });
  }
  await userRef.delete();
  await getAuth().deleteUser(uid);
  logger.info("Account deleted", { contactOf: linked.size });
  return { deleted: true };
});
