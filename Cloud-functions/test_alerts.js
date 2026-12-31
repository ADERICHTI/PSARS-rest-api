// Deffee alerts through the real Cloud Functions and firestore.rules, on the local emulator.
// From PSARS-rest-api:
//   firebase emulators:exec --only firestore --project demo-psars "node Cloud-functions/test_alerts.js"
if (!process.env.FIRESTORE_EMULATOR_HOST) throw new Error("Run this through the Firestore emulator.");
process.env.GCLOUD_PROJECT = "demo-psars";
process.env.TERMII_API_KEY = "test";
const realFetch = global.fetch;
const sms = [];
global.fetch = async (url, o) => (String(url).includes("termii") ? (sms.push(JSON.parse(o.body)), new Response("{}")) : realFetch(url, o));
const fns = require("./index.js");
const { getFirestore } = require("firebase-admin/firestore");
const pushes = [];
require("firebase-admin/messaging").getMessaging().send = async (m) => pushes.push(m);
const db = getFirestore();

let failed = 0;
const check = (name, ok, got = "") => { if (!ok) failed++; console.log(ok ? "PASS" : "FAIL", name, ok ? "" : JSON.stringify(got)); };
const ownerPushes = () => pushes.filter((m) => m.token === "tok-owner").length;

async function unit(id, extra = {}) {
  const ref = db.collection("devices").doc(id);
  await ref.set({ owner_user_id: "owner", owner_name: "Ada", latest_location: { latitude: 7.4, longitude: 3.9 }, ...extra });
  await ref.collection("emergency_contacts").doc("contact").set({ user_id: "contact", name: "Bola", phone_number: "2340000000", fcm_token: "tok-contact", permissions: { receiveAlerts: true } });
  await db.collection("users").doc("owner").set({ fcm_token: "tok-owner", device_id: id });
  await db.collection("users").doc("contact").set({ full_name: "Bola" });
  return ref;
}
// Write to the device, then run the trigger on that change, as Firestore would.
async function write(ref, data) {
  const before = await ref.get();
  await ref.update(data);
  await fns.dispatchPanicAlerts.run({ params: { deviceId: ref.id }, data: { before, after: await ref.get() } });
}
const call = (fn, uid, deviceId) => fns[fn].run({ auth: { uid, token: {} }, data: { deviceId } });
const docs = async (ref, sub) => (await ref.collection(sub).get()).docs.map((d) => d.data());
const alertOf = (silent, message) => ({ deffee_panic: { active: true, silent, reasons: ["sudden_pickup"], message }, check_in: { active: false } });

// Read as a signed-in user, through the real rules.
async function readAs(uid, path) {
  const b = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const jwt = `${b({ alg: "none", typ: "JWT" })}.${b({ sub: uid, user_id: uid, aud: "demo-psars", iss: "https://securetoken.google.com/demo-psars", iat: 1, exp: 9999999999 })}.`;
  const r = await realFetch(`http://${process.env.FIRESTORE_EMULATOR_HOST}/v1/projects/demo-psars/databases/(default)/documents/${path}`, { headers: { Authorization: `Bearer ${jwt}` } });
  return r.status;
}

(async () => {
  // An ordinary Deffee alert
  let ref = await unit("open");
  await write(ref, alertOf(false, "At 23:10 they sped up."));
  let [a] = await docs(ref, "alerts");
  check("alert history keeps the reasons and message", a?.source === "deffee" && a.reasons[0] === "sudden_pickup" && a.message.includes("23:10"), a);
  check("contact gets a push and an SMS with the message", pushes.length === 1 && sms.length === 1 && sms[0].sms.includes("23:10"), { pushes, sms });
  await call("acknowledgePanic", "contact", "open");
  check("owner is told help is coming", ownerPushes() === 1, pushes);
  let blocked = await fns.releaseDevice.run({ auth: { uid: "owner" }, data: {} }).catch((e) => e.code);
  check("unit can't be removed during an alert", blocked === "failed-precondition", blocked);

  // Then the duress PIN is used while that alert is open
  sms.length = 0;
  await write(ref, alertOf(true, "Danger PIN used."));
  [a] = await docs(ref, "alerts");
  check("duress in an open alert: owner's history shows it as over", a.status === "resolved", a);
  check("duress in an open alert: contacts get the new message", sms.length === 1 && sms[0].sms.includes("Danger PIN"), sms);
  check("duress in an open alert: real record moved", (await docs(ref, "silent_alerts"))[0]?.status === "active");

  // A silent alert from the start
  pushes.length = sms.length = 0;
  ref = await unit("silent");
  await write(ref, alertOf(true, "Danger PIN used."));
  check("silent: contacts alerted", pushes.length === 1 && sms.length === 1, { pushes, sms });
  check("silent: not in the owner's history", (await docs(ref, "alerts")).length === 0 && (await docs(ref, "silent_alerts")).length === 1);
  await call("acknowledgePanic", "contact", "silent");
  check("silent: a contact responding sends the owner's phone nothing", ownerPushes() === 0 && !(await ref.get()).get("alert_acks"), pushes);
  const r = await call("resolvePanic", "owner", "silent");
  check("silent: owner 'resolves', it looks done but stays on", r.resolved === true && (await ref.get()).get("deffee_panic.active") === true, r);
  blocked = await fns.releaseDevice.run({ auth: { uid: "owner" }, data: {} }).catch((e) => e.code);
  check("silent: unit can't be removed", blocked === "failed-precondition", blocked);
  check("rules: owner can't read silent alerts", (await readAs("owner", "devices/silent/silent_alerts")) === 403);
  check("rules: contact can", (await readAs("contact", "devices/silent/silent_alerts")) === 200);
  check("rules: owner still reads normal alerts", (await readAs("owner", "devices/silent/alerts")) === 200);
  check("rules: nobody reads what Deffee learned", (await readAs("owner", "devices/silent/deffee")) === 403 && (await readAs("contact", "devices/silent/deffee")) === 403);
  const before = await ref.get();
  await call("resolvePanic", "contact", "silent");
  await fns.dispatchPanicAlerts.run({ params: { deviceId: "silent" }, data: { before, after: await ref.get() } });
  check("silent: a contact ends it", (await docs(ref, "silent_alerts"))[0].status === "resolved" && (await docs(ref, "alerts")).length === 0);

  // The panic button still works as before
  pushes.length = 0;
  ref = await unit("button");
  await write(ref, { device_panic: { active: true, press_id: 1 } });
  [a] = await docs(ref, "alerts");
  check("panic button alert unchanged", a?.source === "device" && !("reasons" in a) && pushes.length === 1, a);
  await write(ref, { device_panic: { active: false, press_id: 1 } });
  check("panic button: ending it closes the record", (await docs(ref, "alerts"))[0].status === "resolved");
  await fns.releaseDevice.run({ auth: { uid: "owner" }, data: {} });
  check("unit can be removed once it's over", (await ref.get()).get("owner_user_id") === null);

  // With PINs set, "I'm safe" goes through the API, which asks for one
  pushes.length = sms.length = 0;
  ref = await unit("pins", { deffee_settings: { pins: true, learning: true } });
  await write(ref, { app_panic: { active: true } });
  const refused = await call("resolvePanic", "owner", "pins").catch((e) => e.details?.reason);
  check("PINs set: the owner can't end a panic without one", refused === "pin-needed" && (await ref.get()).get("app_panic.active"), refused);
  sms.length = 0;
  await write(ref, { app_panic: { active: false }, ...alertOf(true, "Danger PIN used.") });
  check("danger PIN on a panic: contacts are warned, not told it's safe", sms.length === 1 && sms[0].sms.includes("Danger PIN"), sms);
  check("danger PIN on a panic: the owner's history shows it as over", (await docs(ref, "alerts"))[0].status === "resolved");
  await call("resolvePanic", "contact", "pins");
  check("PINs set: a contact can still end it", (await ref.get()).get("deffee_panic.active") === false);

  // Forgotten Safe PIN: contacts are told once
  sms.length = 0;
  const reset = { from: Date.now() / 1000 + 86400, until: Date.now() / 1000 + 4 * 86400 };
  await write(ref, { pin_reset_at: 1000, "deffee_settings.reset": reset });
  await write(ref, { nickname: "x" });
  check("PIN reset: contacts are told once", sms.length === 1 && sms[0].sms.includes("reset their PSARS Safe PIN") && sms[0].sms.includes("tomorrow"), sms);

  // Removing a unit that has PINs
  const release = () => fns.releaseDevice.run({ auth: { uid: "owner" }, data: {} }).catch((e) => e.details?.reason);
  const allow = (forced, s = 300) => ref.collection("deffee").doc("release").set({ forced, until: Date.now() / 1000 + s });
  const pointer = async () => (await db.collection("users").doc("owner").get()).get("device_id");
  check("PINs set: no removal without the PIN", (await release()) === "pin-needed");
  await allow(false, -1);
  check("PINs set: an old go-ahead has expired", (await release()) === "pin-needed");
  await write(ref, alertOf(true, "Danger PIN used."));
  await allow(true);
  const faked = await release();
  check("danger PIN: looks removed", faked.released === true && (await pointer()) === null, faked);
  check("danger PIN: the unit, contacts and alert stay", (await ref.get()).get("owner_user_id") === "owner" && (await docs(ref, "emergency_contacts")).length === 1 && (await ref.get()).get("deffee_panic.active"));
  await call("resolvePanic", "contact", "pins");
  check("danger PIN: the owner gets the unit back", (await pointer()) === "pins");
  await allow(false);
  const gone = await release();
  check("safe PIN: really removed", gone.released === true && (await ref.get()).get("owner_user_id") === null && (await docs(ref, "deffee")).length === 0, gone);

  // Contacts are told they were added, and can ask to be removed
  const auth = require("firebase-admin/auth").getAuth();
  auth.getUserByEmail = async (email) => {
    if (email === "bola@x.com") return { uid: "contact", emailVerified: true };
    throw Object.assign(new Error("none"), { code: "auth/user-not-found" });
  };
  const deleted = [];
  auth.deleteUser = async (u) => deleted.push(u);
  ref = await unit("people");
  await ref.collection("emergency_contacts").doc("contact").delete();
  await db.collection("users").doc("contact").set({ full_name: "Bola", fcm_token: "tok-contact" });
  const add = (data) => fns.linkContactByEmail.run({ auth: { uid: "owner", token: {} }, data: { deviceId: "people", name: "Bola", phoneNumber: "2348010000000", email: "bola@x.com", ...data } });
  pushes.length = sms.length = 0;
  await add({});
  check("added: a linked contact gets a push, no SMS", pushes.length === 1 && pushes[0].data.type === "contact_added" && sms.length === 0, { pushes, sms });
  await add({ name: "Tayo", email: "tayo@x.com" });
  check("added: someone without the app gets an SMS", pushes.length === 1 && sms.length === 1 && sms[0].sms.includes("Ada added you"), sms);
  const ask = (uid, cancel) => fns.requestContactRemoval.run({ auth: { uid, token: {} }, data: { deviceId: "people", cancel } }).catch((e) => e.code);
  const mine = async () => (await ref.collection("emergency_contacts").doc("contact").get()).data();
  await ask("contact"); await ask("contact");
  check("removal request: saved, owner told once", !!(await mine()).removal_requested_at && ownerPushes() === 1, pushes);
  await ref.collection("emergency_contacts").doc("contact").update({ alert: { active: true } });
  await add({ contactId: "contact", name: "Bola B" });
  check("editing a contact: no new notice, keeps the alert and the request", (await mine()).name === "Bola B" && (await mine()).alert.active && !!(await mine()).removal_requested_at && pushes.length === 2, await mine());
  await ask("contact", true);
  check("removal request: can be taken back", !(await mine()).removal_requested_at);
  check("removal request: only a contact can ask", (await ask("stranger")) === "permission-denied");

  // Deleting an account
  const now = Date.now() / 1000;
  const del = (uid, auth_time = now) => fns.deleteAccount.run({ auth: { uid, token: { auth_time } }, data: {} }).catch((e) => e.details?.reason);
  check("delete: needs a fresh sign-in", (await del("contact", now - 600)) === "requires-recent-login");
  check("delete: the device goes first", (await del("owner")) === "has-device");
  await db.collection("users").doc("owner").update({ device_id: null }); // "removed" with the Danger PIN
  check("delete after a forced removal: looks done, deletes nothing", (await del("owner")).deleted === true && deleted.length === 0 && (await db.collection("users").doc("owner").get()).exists);
  pushes.length = 0;
  await del("contact");
  const left = await docs(ref, "emergency_contacts");
  check("delete: account and profile gone", deleted[0] === "contact" && !(await db.collection("users").doc("contact").get()).exists, deleted);
  check("delete: the owner keeps an SMS-only contact and is told", left.length === 2 && left.every((c) => c.user_id === null && c.fcm_token === null) && ownerPushes() >= 1, left);

  console.log(failed ? `${failed} FAILED` : "ALL PASSED");
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
