---- MODULE DunningCycle ----
EXTENDS Integers, FiniteSets

\* Formal model of Cycle::failed, Cycle::status_only, and Cycle::paid in
\* crates/core/src/billing/dunning.rs with receipt deduplication from
\* workers/api/src/billing/dunning/mod.rs and record_event.sql.
\*
\* Bounded two-cycle renewal timeline:
\* - Cycle 1 invoice in1: created at 1, fails at 1 and 2, paid at 2.
\* - Cycle 2 invoice in2: created at 4, fails at 4, past_due reconciled at 5, paid at 4.
\* Webhooks may arrive delayed, reordered, or duplicated.

VARIABLES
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
    p1Seen,
    p2Seen,
    f2Seen,
    c2PastDue

vars == <<
    hasRow, state, invoice, invoiceCreatedAt, floorAt,
    firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt,
    receipts, p1Seen, p2Seen, f2Seen, c2PastDue
>>

Min(a, b) == IF a <= b THEN a ELSE b
Max(a, b) == IF a >= b THEN a ELSE b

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
               IF created < firstFailedAt /\ created > floorAt THEN
                   /\ hasRow' = TRUE
                   /\ state' = state
                   /\ invoice' = invoice
                   /\ invoiceCreatedAt' = invoiceCreatedAt
                   /\ floorAt' = created
                   /\ firstFailedAt' = firstFailedAt
                   /\ lastFailedAt' = lastFailedAt
                   /\ lastEventAt' = lastEventAt
                   /\ attempts' = attempts
                   /\ recoveredAt' = recoveredAt
               ELSE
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
           ELSE IF invoice # inv
                   /\ created < invoiceCreatedAt
                   /\ invoiceCreatedAt <= lastFailedAt
                   /\ (created > floorAt \/ firstFailedAt < invoiceCreatedAt) THEN
               /\ hasRow' = TRUE
               /\ state' = state
               /\ invoice' = invoice
               /\ invoiceCreatedAt' = invoiceCreatedAt
               /\ floorAt' = Max(floorAt, created)
               /\ firstFailedAt' = Max(firstFailedAt, invoiceCreatedAt)
               /\ lastFailedAt' = lastFailedAt
               /\ lastEventAt' = lastEventAt
               /\ attempts' = attempts
               /\ recoveredAt' = recoveredAt
           ELSE
               UNCHANGED <<hasRow, state, invoice, invoiceCreatedAt, floorAt,
                           firstFailedAt, lastFailedAt, lastEventAt, attempts, recoveredAt>>

Init ==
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
    /\ p1Seen = FALSE
    /\ p2Seen = FALSE
    /\ f2Seen = FALSE
    /\ c2PastDue = FALSE

FailIn1Early ==
    /\ ApplyFailed("evt_f1_1", "in1", 1, 1, 1)
    /\ UNCHANGED <<p1Seen, p2Seen, f2Seen, c2PastDue>>

FailIn1AtPaidSec ==
    /\ ApplyFailed("evt_f1_2", "in1", 1, 2, 2)
    /\ UNCHANGED <<p1Seen, p2Seen, f2Seen, c2PastDue>>

PayIn1 ==
    /\ ApplyPaid("evt_p1", "in1", 2)
    /\ p1Seen' = TRUE
    /\ UNCHANGED <<p2Seen, f2Seen, c2PastDue>>

StatusOnlyC2 ==
    /\ ~c2PastDue
    /\ ApplyStatusOnly(5, 0)
    /\ c2PastDue' = TRUE
    /\ UNCHANGED <<receipts, p1Seen, p2Seen, f2Seen>>

FailIn2 ==
    /\ ApplyFailed("evt_f2", "in2", 4, 4, 1)
    /\ f2Seen' = TRUE
    /\ UNCHANGED <<p1Seen, p2Seen, c2PastDue>>

PayIn2 ==
    /\ ApplyPaid("evt_p2", "in2", 4)
    /\ p2Seen' = TRUE
    /\ UNCHANGED <<p1Seen, f2Seen, c2PastDue>>

ReplayWebhook ==
    /\ receipts # {}
    /\ \E ev \in receipts :
        /\ CASE ev = "evt_f1_1" -> ApplyFailed("evt_f1_1", "in1", 1, 1, 1)
             [] ev = "evt_f1_2" -> ApplyFailed("evt_f1_2", "in1", 1, 2, 2)
             [] ev = "evt_p1"   -> ApplyPaid("evt_p1", "in1", 2)
             [] ev = "evt_f2"   -> ApplyFailed("evt_f2", "in2", 4, 4, 1)
             [] ev = "evt_p2"   -> ApplyPaid("evt_p2", "in2", 4)
        /\ UNCHANGED <<p1Seen, p2Seen, f2Seen, c2PastDue>>

Done ==
    /\ p1Seen /\ p2Seen /\ f2Seen
    /\ UNCHANGED vars

Next ==
    \/ FailIn1Early
    \/ FailIn1AtPaidSec
    \/ PayIn1
    \/ StatusOnlyC2
    \/ FailIn2
    \/ PayIn2
    \/ ReplayWebhook
    \/ Done

SqliteChecksHold ==
    hasRow =>
        /\ state \in {"open", "recovered"}
        /\ firstFailedAt > 0
        /\ lastFailedAt >= firstFailedAt
        /\ lastEventAt > 0
        /\ attempts >= 0 /\ attempts <= 100
        /\ (state = "recovered") <=> (recoveredAt > 0)

NoPaidIn1Open ==
    p1Seen => ~(hasRow /\ state = "open" /\ invoice = "in1")

NoStaleIn1InCycle2 ==
    (c2PastDue /\ p1Seen /\ hasRow /\ state = "open") =>
        /\ invoice # "in1"
        /\ firstFailedAt >= 4

FloorProtected ==
    (hasRow /\ state = "open" /\ invoice # "unknown" /\ floorAt > 0) =>
        firstFailedAt > floorAt

====
