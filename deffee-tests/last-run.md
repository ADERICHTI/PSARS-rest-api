# Deffee: last test run

2026-12-28 00:05, 45 of 45 passed, Gemini not called. Made-up people, not real data.


## Stays quiet

| | Test | Result |
|---|---|---|
| PASS | office: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 1 notices |
| PASS | home: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 0 notices |
| PASS | student: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 0 notices |
| PASS | nurse: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 0 notices |
| PASS | bus: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 0 notices |
| PASS | rider: 4 ordinary weeks, at most 1 needless check-in | 0 check-ins, 1 notices |
| PASS | Saturday trip somewhere new: a notice at most | [(1, ['unusual_speed', 'unfamiliar_route'])] |
| PASS | Two hours late leaving work: a notice at most | [(1, ['unusual_speed'])] |
| PASS | First two weeks: only learns, asks nothing (the panic button covers) | 0 messages |
| PASS | Unit on 2 hours a day for 30 days: still learning | 0 days counted |
| PASS | Back after 40 days unused: learns again first, asks nothing | 27 days -> 13, 0 messages |
| PASS | Harmless taxi trips used for the live Gemini check | 6 of 6 opened a check-in |

## Catches trouble

| | Test | Result |
|---|---|---|
| PASS | ...and after 7 more full days it is back on guard | 17 days |
| PASS | Office worker taken at 9:40 pm on foot: check-in | level 2 after 2 min: unusual_speed, sudden_pickup |
| PASS | Home worker taken at 2 pm on foot: check-in | level 2 after 2 min: unusual_speed, sudden_pickup |
| PASS | Student taken at 11 pm: check-in | level 2 after 2 min: unusual_speed, sudden_pickup, quiet_hour |
| PASS | Nurse taken at 2 am on a night off: check-in | level 2 after 2 min: unusual_speed, sudden_pickup, quiet_hour |
| PASS | Rider taken at 11:30 pm: check-in | level 2 after 2 min: unusual_speed, sudden_pickup, quiet_hour |
| PASS | Rider taken at 2 pm on foot: check-in | level 2 after 4 min: unfamiliar_route, sudden_pickup, far_from_usual |
| PASS | Bus commuter taken at 1 pm on foot: check-in | level 2 after 2 min: unusual_speed, sudden_pickup |
| PASS | Wrong bus from the usual stop at the usual time: check-in | level 2 after 3 min: unfamiliar_route, usual_stop_wrong_way, far_from_usual |
| PASS | Unit goes silent, good battery: check-in | level 2 after 20 min |
| PASS | Unit goes silent, flat battery: notice only | level 1 after 10 min |

## Safety rules

| | Test | Result |
|---|---|---|
| PASS | Gemini says all fine: the check-in stays | level 2 |
| PASS | Gemini asks for an alert: ignored, only the person decides | level 2 |
| PASS | Gemini is down: level kept, plain message used | fallback |
| PASS | Gemini answers nonsense: level kept | fallback |
| PASS | Gemini is sent no coordinates | 295 characters |
| PASS | New person: waits 3 minutes, buzzing every 30 s, then alerts | alert after 180 s, 5 buzzes |
| PASS | Answers in about 20 s every time: wait shrinks to 1 minute | alert after 60 s |
| PASS | Only 2 answers seen: wait shrinks only a little | alert after 160 s |
| PASS | Usually slow to answer: keeps the full 3 minutes | alert after 180 s |
| PASS | Missed one, then said fine: back to 3 minutes | alert after 180 s |
| PASS | Held 5 days without answering: still not learned as normal | episode level 2 |
| PASS | Fifty "I'm fine" answers can't switch it off | sensitivity 3.0 to 4.0 |
| PASS | Duress PIN: contacts alerted, nothing shown on the phone | level 3, silent True |
| PASS | Duress PIN: nothing learned from it | sensitivity 3.0, answer times None |
| PASS | Duress PIN: a forced "I'm fine" afterwards changes nothing | level 3 |
| PASS | Duress PIN: only a contact or responder ends it | resolved |
| PASS | Duress PIN with no check-in open: still alerts | level 3 |

## Cost and speed

| | Test | Result |
|---|---|---|
| PASS | Checking one ping: under 1 ms, 99 times in 100 | typical 0.045 ms, 99% under 0.233 ms |
| PASS | Learned profile stays under 100 KB | largest 39 KB |
| PASS | Short-term memory stays under 10 KB | largest 1.8 KB |
| PASS | Profile saved about once an hour, not every ping | 168 saves for 20160 pings |
| PASS | Gemini: under $0.01 per person per month | 4.0 calls a month at $0.00035 = $0.00140 (token count is a guess until --live) |
