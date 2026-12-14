# Race radio telemetry map

Read driverQuestion first. Use the smallest relevant part of the supplied JSON.
For a plan recommendation, say the plan letter and the one reason supplied by recommendationBasis. For the next pit stop, use nextStopCall.
No file lookup is needed. Missing or null means unavailable. Times ending in Ms
are milliseconds; divide by 1000 for spoken seconds.

| Question | Where to look |
| --- | --- |
| My position, tyres, age, last lap, gap to leader | player; playerCode identifies my car in field. age is laps. |
| Ahead, behind, other drivers | field, ordered by position. Each row follows fieldColumns. intervalMs is the gap to the preceding position; gapMs is to the leader. |
| Pace and catching a car | Lead with the gain or loss in seconds per lap against the car asked about. In lapPace.chase / defend, a positive deltaMs means the follower is gaining on the leader. Require sampleLaps above zero to describe a trend. laps estimates when the gap reaches one second. A recentLaps row is lap, time in ms, validity. |
| Weather, flags, remaining distance | Give current conditions and the first forecast change in minutes. outlook contains time offsets and probabilities. Soften an approximate forecast. For flags give the active flag or neutralisation. Only identify a sector when the snapshot identifies it. |
| Tyre condition and wear | For a general report use tyreConditionCall in order: fitted tyre age, highest-wear corner and percent, then the supported driving or strategy advice. A suggestion to move the stop is advice; the driver can request revised plans as a follow-up. Give wearByWheelPercent for a named corner or percentage request. Thermal degradation, graining, grip and punctures need separate evidence. |
| Damage and sets | For a general damage check give the worst affected bodywork part or say the bodywork readings are clear. damagePercent.frontLeft and frontRight are front wing damage. Null means unavailable. availableTyres and fittedLife describe sets. |
| Plan A/B/C or my chosen plan | selectedPlanId identifies the driver's chosen A/B/C and selectedPlan holds its confirmed schedule. A null ID with no stops is no named selection. alternatives and recommendation are proposals. preRace is the grid projection when present. |
| Next stop or pit now | confirmedPlanCall uses the fitted compound, current pit visit and completed stints. Use its remaining stops and pit timing. An already served stop in the original selectedPlan is history. |
| Why box? Why this recommendation? | pitCallBasis is the confirmed schedule at this instant. recommendationBasis compares the currently recommended race plan with its closest eligible alternative on the first deciding criterion. A tyre age, wear reading or lap time in the same snapshot cannot establish why an earlier decision was made. |
| Where would I rejoin? | Lead with expected position. Add the nearest car only if the prediction covers the same pit lap and service. predictedPitExits rows follow pitExitColumns. pitLap is the proposed stop lap, before and after are predicted neighbours. boxNowPosition is the Rust estimate for pitting now. serviceForecast compares tyres only and tyres plus front wing, in that order. Each row is predicted position, total loss in ms, sample count. |
| Rivals, weekend history, incidents | rivals, practiceEvidence, earlierSessions, events. |
| Follow-up or strategy update | recentRadioExchanges and this GP conversation give context. Use canRevise and the handoff rules for changes. |
