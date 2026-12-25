---- MODULE DunningCycle ----
EXTENDS Integers, FiniteSets

\* Formal 3-invoice (inZ, inA, inB) model of Cycle::failed, Cycle::status_only, and
\* Cycle::paid in crates/core/src/billing/dunning.rs with receipt deduplication and
\* post-retention receipt pruning from workers/api/src/billing/dunning/mod.rs.
\*
\* Three bounded modes explore:
\* - settled_z: Z paid at 2 (floor), delayed/same-second Z failures at 1 and 2,
\*   post-pruning Z payment replay at 2, status_only at 5, unpaid A at 4, B at 6/7.
\* - unpaid_three: Z fails at 1, A fails at 4 (unpaid), B fails at 6, delayed Z paid at 5.
\* - status_only_order: status_only at 8, older A paid at 7, newer B failed at 6, B paid at 7.

VARIABLES
    mode,
    hasRow,
    state,
    invoice,
    invoiceCreatedAt,
    floorAt,
    firstFailedAt,
    lastFailedAt,
    lastEventAt,
    attempts,
    recoveredAt,
    receipts,
    zSettled,
    openDeadline,
    aRecorded,
    bFailed,
    bPaid,
    statusOpened

vars == <<
    mode, hasRow, state, invoice, invoiceCreatedAt, floorAt,
    firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt,
    receipts, zSettled, openDeadline, aRecorded, bFailed, bPaid, statusOpened
>>

Min(a, b) == IF a <= b THEN a ELSE b
Max(a, b) == IF a >= b THEN a ELSE b

TrackOpen ==
    /\ openDeadline' =
        IF ~(hasRow' /\ state' = "open") THEN 0
        ELSE IF ~(hasRow /\ state = "open") THEN firstFailedAt'
        ELSE Min(openDeadline, firstFailedAt')
    /\ aRecorded' =
        IF ~(hasRow' /\ state' = "open") THEN FALSE
        ELSE aRecorded \/ (invoice' = "inA" /\ firstFailedAt' <= 4)

ApplyFailed(evId, inv, invCreated, created, att) ==
    IF evId \in receipts THEN
        UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                    firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt, receipts>>
    ELSE
        /\ receipts' = receipts \cup {evId}
        /\ IF created = 0 \/ inv = "unknown" THEN
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
           ELSE IF ~hasRow THEN
               /\ hasRow' = TRUE
               /\ state' = "open"
               /\ invoice' = inv
               /\ invoiceCreatedAt' = invCreated
               /\ floorAt' = 0
               /\ firstFailedAt' = created
               /\ lastFailedAt' = created
               /\ lastEventAt' = created
               /\ attempts' = att
               /\ recoveredAt' = 0
           ELSE IF state = "recovered" THEN
               IF created <= lastEventAt THEN
                   UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                               firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
               ELSE
                   /\ hasRow' = TRUE
                   /\ state' = "open"
                   /\ invoice' = inv
                   /\ invoiceCreatedAt' = invCreated
                   /\ floorAt' = lastEventAt
                   /\ firstFailedAt' = created
                   /\ lastFailedAt' = created
                   /\ lastEventAt' = created
                   /\ attempts' = att
                   /\ recoveredAt' = 0
           ELSE IF invoice = "unknown" THEN
               IF created <= floorAt THEN
                   UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                               firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
               ELSE
                   /\ hasRow' = TRUE
                   /\ state' = state
                   /\ invoice' = inv
                   /\ invoiceCreatedAt' = invCreated
                   /\ floorAt' = floorAt
                   /\ firstFailedAt' = Min(created, firstFailedAt)
                   /\ lastFailedAt' = Max(created, lastFailedAt)
                   /\ lastEventAt' = Max(created, lastEventAt)
                   /\ attempts' = Max(att, attempts)
                   /\ recoveredAt' = recoveredAt
           ELSE IF created < lastEventAt THEN
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
           ELSE
               LET newest == (inv = invoice) \/ (invCreated >= invoiceCreatedAt) IN
               /\ hasRow' = TRUE
               /\ state' = state
               /\ invoice' = IF newest THEN inv ELSE invoice
               /\ invoiceCreatedAt' = IF newest THEN invCreated ELSE invoiceCreatedAt
               /\ floorAt' = floorAt
               /\ firstFailedAt' = firstFailedAt
               /\ lastFailedAt' = Max(created, lastFailedAt)
               /\ lastEventAt' = created
               /\ attempts' = IF newest THEN Max(att, attempts) ELSE attempts
               /\ recoveredAt' = recoveredAt

ApplyStatusOnly(now, notBefore) ==
    LET fl == Max(IF hasRow THEN lastEventAt ELSE 0, notBefore)
        opened == Max(Max(now, fl), 1)
    IN
    IF hasRow /\ state = "open" THEN
        UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                    firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
    ELSE
        /\ hasRow' = TRUE
        /\ state' = "open"
        /\ invoice' = "unknown"
        /\ invoiceCreatedAt' = 0
        /\ floorAt' = fl
        /\ firstFailedAt' = opened
        /\ lastFailedAt' = opened
        /\ lastEventAt' = opened
        /\ attempts' = 1
        /\ recoveredAt' = 0

ApplyPaid(evId, inv, created) ==
    IF evId \in receipts THEN
        UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                    firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt, receipts>>
    ELSE
        /\ receipts' = receipts \cup {evId}
        /\ IF created = 0 THEN
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
           ELSE IF ~hasRow THEN
               /\ hasRow' = TRUE
               /\ state' = "recovered"
               /\ invoice' = inv
               /\ invoiceCreatedAt' = created
               /\ floorAt' = 0
               /\ firstFailedAt' = created
               /\ lastFailedAt' = created
               /\ lastEventAt' = created
               /\ attempts' = 0
               /\ recoveredAt' = created
           ELSE IF state = "recovered" THEN
               IF created > lastEventAt THEN
                   /\ hasRow' = TRUE
                   /\ state' = state
                   /\ invoice' = invoice
                   /\ invoiceCreatedAt' = invoiceCreatedAt
                   /\ floorAt' = floorAt
                   /\ firstFailedAt' = firstFailedAt
                   /\ lastFailedAt' = lastFailedAt
                   /\ lastEventAt' = created
                   /\ attempts' = attempts
                   /\ recoveredAt' = recoveredAt
               ELSE
                   UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                               firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
           ELSE IF invoice = "unknown" THEN
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>
           ELSE IF invoice = inv
                   /\ created >= firstFailedAt
                   /\ created >= invoiceCreatedAt
                   /\ created > floorAt THEN
               /\ hasRow' = TRUE
               /\ state' = "recovered"
               /\ invoice' = invoice
               /\ invoiceCreatedAt' = invoiceCreatedAt
               /\ floorAt' = floorAt
               /\ firstFailedAt' = firstFailedAt
               /\ lastFailedAt' = lastFailedAt
               /\ lastEventAt' = Max(created, lastEventAt)
               /\ attempts' = attempts
               /\ recoveredAt' = created
           ELSE
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>

Init ==
    \/ /\ mode = "settled_z"
       /\ hasRow = TRUE
       /\ state = "recovered"
       /\ invoice = "inZ"
       /\ invoiceCreatedAt = 2
       /\ floorAt = 0
       /\ firstFailedAt = 2
       /\ lastFailedAt = 2
       /\ lastEventAt = 2
       /\ attempts = 0
       /\ recoveredAt = 2
       /\ receipts = {"pZ"}
       /\ zSettled = TRUE
       /\ openDeadline = 0
       /\ aRecorded = FALSE
       /\ bFailed = FALSE
       /\ bPaid = FALSE
       /\ statusOpened = FALSE
    \/ /\ mode \in {"unpaid_three", "status_only_order"}
       /\ hasRow = FALSE
       /\ state = "none"
       /\ invoice = "none"
       /\ invoiceCreatedAt = 0
       /\ floorAt = 0
       /\ firstFailedAt = 0
       /\ lastFailedAt = 0
       /\ lastEventAt = 0
       /\ attempts = 0
       /\ recoveredAt = 0
       /\ receipts = {}
       /\ zSettled = FALSE
       /\ openDeadline = 0
       /\ aRecorded = FALSE
       /\ bFailed = FALSE
       /\ bPaid = FALSE
       /\ statusOpened = FALSE

\* Mode 1: Z settled at 2; delayed/same-second Z failures, post-pruning Z replay, status_only, A, B
SettledFailZEarly ==
    /\ mode = "settled_z"
    /\ ApplyFailed("fZ_1", "inZ", 1, 1, 1)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

SettledFailZSameSec ==
    /\ mode = "settled_z"
    /\ ApplyFailed("fZ_2", "inZ", 1, 2, 2)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

SettledStatusOnly ==
    /\ mode = "settled_z"
    /\ ~statusOpened
    /\ ApplyStatusOnly(5, 0)
    /\ TrackOpen
    /\ statusOpened' = TRUE
    /\ UNCHANGED <<mode, receipts, zSettled, bFailed, bPaid>>

SettledFailA ==
    /\ mode = "settled_z"
    /\ ApplyFailed("fA", "inA", 4, 4, 1)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

SettledFailB ==
    /\ mode = "settled_z"
    /\ ApplyFailed("fB", "inB", 6, 7, 1)
    /\ TrackOpen
    /\ bFailed' = TRUE
    /\ UNCHANGED <<mode, zSettled, bPaid, statusOpened>>

SettledReplayZAfterPrune ==
    /\ mode = "settled_z"
    /\ ApplyPaid("pZ_pruned_replay", "inZ", 2)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

SettledPayB ==
    /\ mode = "settled_z"
    /\ ApplyPaid("pB", "inB", 7)
    /\ TrackOpen
    /\ bPaid' = TRUE
    /\ UNCHANGED <<mode, zSettled, bFailed, statusOpened>>

\* Mode 2: Z, A, B all failed; Z paid at 5 (before B=6) delivered in any order, A stays unpaid
UnpaidFailZ ==
    /\ mode = "unpaid_three"
    /\ ApplyFailed("fZ", "inZ", 1, 1, 1)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

UnpaidFailA ==
    /\ mode = "unpaid_three"
    /\ ApplyFailed("fA", "inA", 4, 4, 1)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

UnpaidFailB ==
    /\ mode = "unpaid_three"
    /\ ApplyFailed("fB", "inB", 6, 6, 1)
    /\ TrackOpen
    /\ bFailed' = TRUE
    /\ UNCHANGED <<mode, zSettled, bPaid, statusOpened>>

UnpaidPayZ ==
    /\ mode = "unpaid_three"
    /\ ApplyPaid("pZ_late", "inZ", 5)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

\* Mode 3: StatusOnly at 8, older A paid at 7, newer B failed at 6 (any order), B paid at 7 (below status clock 8)
OrderStatusOnly ==
    /\ mode = "status_only_order"
    /\ ~statusOpened
    /\ ApplyStatusOnly(8, 0)
    /\ TrackOpen
    /\ statusOpened' = TRUE
    /\ UNCHANGED <<mode, receipts, zSettled, bFailed, bPaid>>

OrderPayAOlder ==
    /\ mode = "status_only_order"
    /\ statusOpened
    /\ ApplyPaid("pA", "inA", 7)
    /\ TrackOpen
    /\ UNCHANGED <<mode, zSettled, bFailed, bPaid, statusOpened>>

OrderFailBNewer ==
    /\ mode = "status_only_order"
    /\ statusOpened
    /\ ApplyFailed("fB", "inB", 6, 6, 1)
    /\ TrackOpen
    /\ bFailed' = TRUE
    /\ UNCHANGED <<mode, zSettled, bPaid, statusOpened>>

OrderPayBNewer ==
    /\ mode = "status_only_order"
    /\ bFailed
    /\ ApplyPaid("pB", "inB", 7)
    /\ TrackOpen
    /\ bPaid' = TRUE
    /\ UNCHANGED <<mode, zSettled, bFailed, statusOpened>>

Done ==
    /\ \/ (mode = "settled_z" /\ bFailed /\ bPaid /\ statusOpened /\ {"fZ_1", "fZ_2", "fA", "pZ_pruned_replay"} \subseteq receipts)
       \/ (mode = "unpaid_three" /\ bFailed /\ {"fZ", "fA", "pZ_late"} \subseteq receipts)
       \/ (mode = "status_only_order" /\ bPaid /\ "pA" \in receipts)
    /\ UNCHANGED vars

Next ==
    \/ SettledFailZEarly \/ SettledFailZSameSec \/ SettledStatusOnly \/ SettledFailA \/ SettledFailB \/ SettledReplayZAfterPrune \/ SettledPayB
    \/ UnpaidFailZ \/ UnpaidFailA \/ UnpaidFailB \/ UnpaidPayZ
    \/ OrderStatusOnly \/ OrderPayAOlder \/ OrderFailBNewer \/ OrderPayBNewer
    \/ Done

SqliteChecksHold ==
    hasRow =>
        /\ state \in {"open", "recovered"}
        /\ firstFailedAt > 0
        /\ lastFailedAt >= firstFailedAt
        /\ lastEventAt > 0
        /\ attempts >= 0 /\ attempts <= 100
        /\ (state = "recovered") <=> (recoveredAt > 0)

NoSettledZReopens ==
    zSettled => ~(hasRow /\ state = "open" /\ invoice = "inZ")

FloorProtected ==
    (hasRow /\ state = "open" /\ invoice # "unknown" /\ floorAt > 0) =>
        firstFailedAt > floorAt

OpenDeadlineNeverAdvances ==
    (hasRow /\ state = "open") => firstFailedAt <= openDeadline

NeverMoveGracePastRecordedA ==
    (aRecorded /\ hasRow /\ state = "open") => firstFailedAt <= 4

StatusOnlyAdoptsNewerB ==
    (mode = "status_only_order" /\ bFailed /\ ~bPaid) =>
        (hasRow /\ state = "open" /\ invoice = "inB" /\ firstFailedAt = 6)

StatusOnlyRecoversOnPayB ==
    (mode = "status_only_order" /\ bPaid) =>
        (hasRow /\ state = "recovered")

====
