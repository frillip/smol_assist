#include "assist_plan.h"

#include <string.h>

void assist_held_set(AssistHeld *held, uint8_t system, uint8_t sv)
{
    if (system < ASSIST_SYSTEMS && sv >= 1U && sv <= 64U)
    {
        held->sv[system] |= (uint64_t)1U << (sv - 1U);
    }
}


bool assist_held_has(const AssistHeld *held, uint8_t system, uint8_t sv)
{
    return system < ASSIST_SYSTEMS && sv >= 1U && sv <= 64U &&
           (held->sv[system] >> (sv - 1U) & 1U) != 0U;
}


bool assist_item_usable(const AssistItem *item, uint32_t utc_now)
{
    return item->valid_from <= utc_now && (uint64_t)utc_now + ASSIST_MARGIN_S <= item->valid_until;
}


static unsigned popcount64(uint64_t word)
{
    unsigned count = 0;

    for (; word != 0U; word &= word - 1U)
    {
        count++;
    }
    return count;
}


uint16_t assist_plan(const AssistStore *store, const AssistHeld *held, uint32_t utc_now,
                     uint16_t *order, uint16_t max, AssistPlanCounts *counts)
{
    uint16_t taken = 0;
    uint16_t ephemerides = 0; // in the plan, not merely eligible
    uint8_t system;
    uint8_t kind;
    uint16_t index;

    memset(counts, 0, sizeof(*counts));
    if (held != NULL)
    {
        for (system = 0; system < ASSIST_SYSTEMS; system++)
        {
            counts->held[system] = (uint16_t)popcount64(held->sv[system]);
        }
    }
    for (index = 0; index < store->count; index++)
    {
        const AssistItem *item = store->items[index];

        if (!assist_item_usable(item, utc_now))
        {
            counts->expired++;
        }
        else if (item->kind == ASSIST_KIND_EPHEMERIS && item->system < ASSIST_SYSTEMS)
        {
            counts->have[item->system]++;
        }
    }
    // In injection order: a pass over the store per system and kind, then
    // that run sorted by svId (insertion: a run is at most ~40).
    for (system = 0; system < ASSIST_SYSTEMS; system++)
    {
        for (kind = 0; kind < ASSIST_KINDS; kind++)
        {
            uint16_t run = taken;
            uint16_t at;

            for (index = 0; index < store->count; index++)
            {
                const AssistItem *item = store->items[index];

                if (item->system != system || item->kind != kind ||
                    !assist_item_usable(item, utc_now))
                {
                    continue;
                }
                if (kind == ASSIST_KIND_EPHEMERIS)
                {
                    if (held != NULL && assist_held_has(held, system, item->sv))
                    {
                        continue;
                    }
                    counts->send[system]++;
                }
                else
                {
                    counts->parameters++;
                }
                if (taken < max)
                {
                    order[taken++] = index;
                    if (kind == ASSIST_KIND_EPHEMERIS)
                    {
                        ephemerides++;
                    }
                }
            }
            for (at = (uint16_t)(run + 1U); at < taken; at++)
            {
                uint16_t moving = order[at];
                uint16_t to = at;

                while (to > run && store->items[order[to - 1U]]->sv > store->items[moving]->sv)
                {
                    order[to] = order[to - 1U];
                    to--;
                }
                order[to] = moving;
            }
        }
    }
    return ephemerides != 0U ? taken : 0U;
}
