#ifndef ASSIST_PLAN_H
#define ASSIST_PLAN_H

/*
 * What to send the receiver from the store (portable C, host-tested;
 * smol_assist client_c): the difference between what the store holds and
 * what the receiver holds, in the API's injection order.
 *
 *   - Only items valid now by our UTC and for ASSIST_MARGIN_S more (the
 *     API's obligation: 10 min).
 *   - Every parameter set (UTC, time offsets, iono: NAV-ORB does not report
 *     them), and each ephemeris whose satellite the receiver does not hold
 *     (AssistHeld, from NAV-ORB or whatever the client knows). Without it
 *     (NULL), every ephemeris.
 *   - No ephemeris to send: nothing at all. Parameters alone are not worth
 *     a session: a receiver holding every ephemeris in view has them.
 *   - Order: GPS, Galileo, BeiDou, QZSS, GLONASS; within each, UTC, time
 *     offset, iono, then ephemerides by svId.
 */

#include <stdbool.h>
#include <stdint.h>

#include "assist_store.h"

#ifdef __cplusplus
extern "C"
{
#endif

#define ASSIST_MARGIN_S 600U // an item must stay valid this long

    // The ephemerides the receiver holds: per system, bit n-1 for svId n
    // (GLONASS: slot n), up to svId 64.
    typedef struct
    {
        uint64_t sv[ASSIST_SYSTEMS];
    } AssistHeld;

    void assist_held_set(AssistHeld *held, uint8_t system, uint8_t sv);
    bool assist_held_has(const AssistHeld *held, uint8_t system, uint8_t sv);

    typedef struct
    {
        uint16_t held[ASSIST_SYSTEMS]; // satellites the receiver holds
        uint16_t have[ASSIST_SYSTEMS]; // ephemerides in the store, usable now
        uint16_t send[ASSIST_SYSTEMS]; // ... of those, to send
        uint16_t parameters;           // parameter sets to send
        uint16_t expired;              // items in the store no longer usable
    } AssistPlanCounts;

    // Valid now and for ASSIST_MARGIN_S more.
    bool assist_item_usable(const AssistItem *item, uint32_t utc_now);
    // The items to send, as indices into store->items, at most max. Returns how
    // many: 0 if none of those would be an ephemeris (a plan cut short by max to
    // parameters only is no plan). counts describe everything eligible, whatever
    // max cut off.
    uint16_t assist_plan(const AssistStore *store, const AssistHeld *held, uint32_t utc_now,
                         uint16_t *order, uint16_t max, AssistPlanCounts *counts);

#ifdef __cplusplus
}
#endif

#endif // ASSIST_PLAN_H
