# PSARS: to be done

## Unit <-> backend (agreed with the owner 2026-12-22, not started)
Pattern: the unit never listens. The ping reply says something is waiting; the unit fetches it over HTTPS with its own key.
- [ ] Contact transfer: reply carries "contacts changed"; unit fetches the list (never in every reply).
- [ ] Consent at pairing; tell each contact they were added, and let them ask to be removed.
- [ ] Firmware fixes (OTA): firmware version in each ping, "update available" in the reply, secure download.
      Signed files (key kept off the server), rollback, never in a panic / low battery / weak signal, staged rollout.
- [ ] Settings and commands in the reply: ping interval, health report, erase contacts (lost unit).
- [ ] Decide: unit texts every time, so does the backend still text for a unit panic?

## Ask the hardware team
- [ ] Does firmware send `cancel` + `press_id` and obey `stand_down`? (backend live 2026-12-21)
- [ ] TLS library and version; is the server certificate verified?
- [ ] Flash encryption, secure boot, where the key lives, erasing a lost unit.
- [ ] Signed OTA with rollback; flash big enough for two versions? Must be in before any unit is sold.
- [ ] Cause of the ~8 min ping gap during the 2026-12-18 panic test.

## App (p-sars)
- [ ] First Android build (EAS `preview`, owner's `iardays` Expo account), then `p-sars/TEST_LIST.md` on real phones. Includes the acknowledge / resolve buttons.
- [x] "Are you okay?" screen (`p-sars/src/app/are-you-okay.tsx`, 2026-12-31; preview `psars-app-demo`, port 8087). Needs the API redeployed (check_in.pin, late "fine"), then a try on a real phone.
- [x] PIN setup (`p-sars/src/app/pin-setup.tsx`) and a PIN on "I'm Safe" (2026-12-31). Deploy the API and `resolvePanic` + `releaseDevice` together, before any app build.
- [x] Forgotten Safe PIN (`pin-reset.tsx`): sign in again, contacts told, 24 h wait (2026-12-31).
- [x] Removing the unit needs the Safe PIN (`pin-check.tsx`).
- [x] Deffee switch + consent + "day N of 14" (`deffee.tsx`). Deffee is now off until the owner agrees. Deploy the API with `releaseDevice`, `resolvePanic`, `dispatchPanicAlerts`.
- [ ] Privacy policy: name Google (Vertex AI) as the company that processes the alert facts. The app itself only says "Deffee".
- [ ] Offer Deffee and the PINs at the end of pairing (with the consent step), so people find them.
- [x] Alert history (`alert-detail.tsx`, 2026-12-31): reasons, Deffee's message, how it ended; contacts also get `silent_alerts`. Try with a real paired unit.

## Tests
- `python test_deffee_link.py`, `python test_panic_logic.py`
- `firebase emulators:exec --only firestore --project demo-psars "node Cloud-functions/test_alerts.js"` (real functions + rules)
