#include "assist_store.h"

#include <stddef.h>
#include <stdlib.h>
#include <string.h>

static const char *const system_keys[ASSIST_SYSTEMS] = {"gps", "gal", "bds", "qzss", "glo"};
// WIRE: the MGA message IDs (u-blox M9 interface description).
static const uint8_t system_mga_id[ASSIST_SYSTEMS] = {0x00, 0x02, 0x03, 0x05, 0x06};
static const char *const kind_keys[ASSIST_KINDS] = {"utc", "time_offset", "iono", "ephemeris"};
// WIRE: the first payload byte, the message type, for each kind.
static const uint8_t kind_type[ASSIST_KINDS] = {0x05, 0x03, 0x06, 0x01};

#define UBX_SYNC_1      0xB5U
#define UBX_SYNC_2      0x62U
#define UBX_CLASS_MGA   0x13U
#define UBX_OVERHEAD    8U  // sync 2, class, id, length 2, checksum 2

// WIRE: what each family takes (M9 SPG 4.04, F10 SPG 6.00 and ZED-F9T
// interface descriptions: MGA-BDS-EPH svId 1-37 on M9 and F10, no limit
// stated for the F9; no MGA-GLO messages on the F10).
static const AssistFamilyRules family_rules[] = {
    [ASSIST_FAMILY_UNKNOWN] = {37U, true},
    [ASSIST_FAMILY_M9] = {37U, true},
    [ASSIST_FAMILY_F10] = {37U, false},
    [ASSIST_FAMILY_F9] = {63U, true},
};

const AssistFamilyRules *assist_family_rules(uint8_t family)
{
    return family < sizeof(family_rules) / sizeof(family_rules[0]) ? &family_rules[family]
                                                                   : &family_rules[ASSIST_FAMILY_UNKNOWN];
}


const char *assist_family_name(uint8_t family)
{
    switch (family)
    {
        case ASSIST_FAMILY_M9: return "M9";
        case ASSIST_FAMILY_F10: return "F10";
        case ASSIST_FAMILY_F9: return "F9";
        default: return "unknown";
    }
}


bool assist_base64_decode(const char *text, size_t length, uint8_t *out, size_t size,
                          size_t *out_length)
{
    uint32_t bits = 0;
    unsigned have = 0;
    size_t written = 0;
    size_t padding = 0;
    size_t index;

    for (index = 0; index < length; index++)
    {
        char c = text[index];
        int value;

        if (c == '=')
        {
            padding++;
            continue;
        }
        if (padding != 0U)
        {
            return false; // data after padding
        }
        value = (c >= 'A' && c <= 'Z')   ? c - 'A'
                : (c >= 'a' && c <= 'z') ? c - 'a' + 26
                : (c >= '0' && c <= '9') ? c - '0' + 52
                : c == '+'               ? 62
                : c == '/'               ? 63
                                         : -1;
        if (value < 0)
        {
            return false;
        }
        bits = bits << 6 | (uint32_t)value;
        have += 6;
        if (have >= 8)
        {
            have -= 8;
            if (written == size)
            {
                return false;
            }
            out[written++] = (uint8_t)(bits >> have);
        }
    }
    if (padding > 2U || (length % 4U) != 0U)
    {
        return false;
    }
    *out_length = written;
    return true;
}


bool assist_frame_check(const uint8_t *frame, size_t length, uint8_t *mga_id, uint8_t *type)
{
    uint8_t a = 0;
    uint8_t b = 0;
    size_t declared;
    size_t index;

    if (length < UBX_OVERHEAD + 1U || length > ASSIST_FRAME_MAX)
    {
        return false;
    }
    declared = (size_t)frame[4] | (size_t)frame[5] << 8; // WIRE: UBX is little-endian
    if (frame[0] != UBX_SYNC_1 || frame[1] != UBX_SYNC_2 || frame[2] != UBX_CLASS_MGA ||
        declared + UBX_OVERHEAD != length)
    {
        return false;
    }
    for (index = 2; index < length - 2U; index++)
    {
        a = (uint8_t)(a + frame[index]);
        b = (uint8_t)(b + a);
    }
    if (a != frame[length - 2U] || b != frame[length - 1U])
    {
        return false;
    }
    *mga_id = frame[3];
    *type = frame[6];
    return true;
}


static void on_json(void *context, const AssistJsonPath *path, AssistJsonEvent event,
                    const char *text, size_t length, bool truncated);

void assist_store_free(AssistStore *store)
{
    uint16_t index;

    for (index = 0; index < store->count; index++)
    {
        free(store->items[index]);
        store->items[index] = NULL;
    }
    store->count = 0;
}


void assist_store_start(AssistStore *store, uint16_t capacity, uint8_t family)
{
    assist_store_free(store);
    memset(store, 0, sizeof(*store));
    store->capacity = capacity < ASSIST_STORE_CAPACITY ? capacity : ASSIST_STORE_CAPACITY;
    store->family = family;
    assist_json_start(&store->json, on_json, store);
}


bool assist_store_feed(AssistStore *store, const char *data, size_t length)
{
    return assist_json_feed(&store->json, data, length);
}


static int find_key(const char *const *keys, unsigned count, const char *key)
{
    unsigned index;

    for (index = 0; index < count; index++)
    {
        if (strcmp(keys[index], key) == 0)
        {
            return (int)index;
        }
    }
    return -1;
}


// A whole number, 0 to 2^32 - 1; false for anything else.
static bool parse_u32(const char *text, uint32_t *value)
{
    uint64_t total = 0;

    if (*text == '\0')
    {
        return false;
    }
    for (; *text != '\0'; text++)
    {
        if (*text < '0' || *text > '9')
        {
            return false;
        }
        total = total * 10U + (uint64_t)(*text - '0');
        if (total > UINT32_MAX)
        {
            return false;
        }
    }
    *value = (uint32_t)total;
    return true;
}


static bool parse_degrees_e7(const char *text, double limit, int32_t *value)
{
    char *end;
    double degrees = strtod(text, &end);

    if (end == text || *end != '\0' || degrees < -limit || degrees > limit)
    {
        return false;
    }
    *value = (int32_t)(degrees * 1e7 + (degrees < 0 ? -0.5 : 0.5));
    return true;
}


static bool family_takes(const AssistStore *store, const AssistItem *item)
{
    const AssistFamilyRules *rules = assist_family_rules(store->family);

    if (item->system == ASSIST_SYSTEM_BEIDOU && item->kind == ASSIST_KIND_EPHEMERIS &&
        item->sv > rules->beidou_max_sv)
    {
        return false;
    }
    if (item->system == ASSIST_SYSTEM_GLONASS && !rules->glonass)
    {
        return false;
    }
    return true;
}


// The record that just closed: kept, or counted.
static void commit(AssistStore *store, uint8_t system, uint8_t kind)
{
    AssistItem *item = &store->pending;
    uint8_t mga_id;
    uint8_t type;
    uint16_t index;

    item->system = system;
    item->kind = kind;
    if (!store->pending_ubx && !store->pending_bad)
    {
        // No frame at all: the API leaves such records out, so a record
        // without one is not ours to judge. Ignored.
        return;
    }
    // TRUST: the frame as the PIC will check it, and its window.
    if (store->pending_bad || !store->pending_from || !store->pending_until ||
        item->valid_until <= item->valid_from ||
        !assist_frame_check(item->frame, item->length, &mga_id, &type) ||
        mga_id != system_mga_id[system] || type != kind_type[kind] ||
        (kind == ASSIST_KIND_EPHEMERIS && (item->sv == 0U || item->frame[6 + 2] != item->sv)) ||
        (kind != ASSIST_KIND_EPHEMERIS && item->sv != 0U))
    {
        store->bad++;
        return;
    }
    if (!family_takes(store, item))
    {
        store->not_taken++;
        return;
    }
    for (index = 0; index < store->count; index++)
    {
        const AssistItem *held = store->items[index];

        if (held->system == system && held->kind == kind && held->sv == item->sv)
        {
            store->duplicates++;
            return;
        }
    }
    if (store->count == store->capacity)
    {
        store->full++;
        return;
    }
    {
        // Only as long as its frame: 20 to 108 bytes, never one big block.
        size_t size = offsetof(AssistItem, frame) + item->length;
        AssistItem *kept = (AssistItem *)malloc(size);

        if (kept == NULL)
        {
            store->no_memory++;
            return;
        }
        memcpy(kept, item, size);
        store->items[store->count++] = kept;
    }
}


static void forget_pending(AssistStore *store)
{
    memset(&store->pending, 0, sizeof(store->pending));
    store->pending_ubx = false;
    store->pending_bad = false;
    store->pending_from = false;
    store->pending_until = false;
}


// A field of the record being read.
static void record_field(AssistStore *store, const char *key, AssistJsonEvent event,
                         const char *text, size_t length, bool truncated, bool ephemeris)
{
    AssistItem *item = &store->pending;
    uint32_t value;

    if (strcmp(key, "ubx") == 0)
    {
        size_t decoded = 0;

        if (event == ASSIST_JSON_NULL)
        {
            return; // content=fields,ubx: no frame for this one
        }
        if (event != ASSIST_JSON_STRING || truncated ||
            !assist_base64_decode(text, length, item->frame, sizeof(item->frame), &decoded))
        {
            store->pending_bad = true;
            return;
        }
        item->length = (uint8_t)decoded;
        store->pending_ubx = true;
        return;
    }
    if (event != ASSIST_JSON_NUMBER || !parse_u32(text, &value))
    {
        return;
    }
    if (strcmp(key, "valid_from") == 0)
    {
        item->valid_from = value;
        store->pending_from = true;
    }
    else if (strcmp(key, "valid_until") == 0)
    {
        item->valid_until = value;
        store->pending_until = true;
    }
    else if (ephemeris && strcmp(key, "sv") == 0)
    {
        item->sv = value <= 255U ? (uint8_t)value : 0U;
    }
}


static void on_json(void *context, const AssistJsonPath *path, AssistJsonEvent event,
                    const char *text, size_t length, bool truncated)
{
    AssistStore *store = (AssistStore *)context;
    const AssistJsonLevel *l = path->level;
    uint32_t value;
    int system;
    int kind;

    if (path->depth == 1 && event == ASSIST_JSON_NUMBER && parse_u32(text, &value))
    {
        if (strcmp(l[0].key, "generated") == 0)
        {
            store->generated = value;
        }
        else if (strcmp(l[0].key, "expires") == 0)
        {
            store->expires = value;
        }
        else if (strcmp(l[0].key, "refresh_after") == 0)
        {
            store->refresh_after = value;
        }
        else if (strcmp(l[0].key, "version") == 0)
        {
            store->version = value;
        }
        return;
    }
    if (path->depth == 2 && !l[0].is_array && !l[1].is_array)
    {
        if (strcmp(l[0].key, "error") == 0 && strcmp(l[1].key, "code") == 0 &&
            event == ASSIST_JSON_STRING)
        {
            size_t keep =
                length < sizeof(store->error_code) - 1U ? length : sizeof(store->error_code) - 1U;
            memcpy(store->error_code, text, keep);
            store->error_code[keep] = '\0';
        }
        else if (strcmp(l[0].key, "location") == 0 && event == ASSIST_JSON_NUMBER)
        {
            if (strcmp(l[1].key, "lat") == 0 && parse_degrees_e7(text, 90.0, &store->lat_e7))
            {
                store->have_location = true;
            }
            else if (strcmp(l[1].key, "lon") == 0)
            {
                (void)parse_degrees_e7(text, 180.0, &store->lon_e7);
            }
            else if (strcmp(l[1].key, "radius_m") == 0 && parse_u32(text, &value))
            {
                store->radius_m = value;
            }
        }
        return;
    }
    if (path->depth < 3 || strcmp(l[0].key, "gnss") != 0 || l[0].is_array || l[1].is_array ||
        l[2].is_array)
    {
        return;
    }
    system = find_key(system_keys, ASSIST_SYSTEMS, l[1].key);
    kind = find_key(kind_keys, ASSIST_KINDS, l[2].key);
    if (system < 0 || kind < 0)
    {
        return; // navic, sbas, almanacs: nothing for us
    }
    if (kind == ASSIST_KIND_EPHEMERIS)
    {
        // ["gnss", system, "ephemeris", n, field], closing at depth 4.
        if (path->depth == 4 && l[3].is_array && event == ASSIST_JSON_OBJECT_END)
        {
            commit(store, (uint8_t)system, (uint8_t)kind);
            forget_pending(store);
        }
        else if (path->depth == 5 && l[3].is_array && !l[4].is_array)
        {
            record_field(store, l[4].key, event, text, length, truncated, true);
        }
        return;
    }
    // ["gnss", system, kind, field], closing at depth 3.
    if (path->depth == 3 && event == ASSIST_JSON_OBJECT_END)
    {
        commit(store, (uint8_t)system, (uint8_t)kind);
        forget_pending(store);
    }
    else if (path->depth == 4 && !l[3].is_array)
    {
        record_field(store, l[3].key, event, text, length, truncated, false);
    }
}


AssistParseResult assist_store_finish(AssistStore *store, uint32_t utc_now)
{
    if (assist_json_finish(&store->json) != ASSIST_JSON_OK)
    {
        return ASSIST_PARSE_JSON;
    }
    if (store->error_code[0] != '\0')
    {
        return ASSIST_PARSE_ERROR;
    }
    if (store->version != 1U)
    {
        return ASSIST_PARSE_VERSION;
    }
    if (store->generated == 0U || store->expires == 0U)
    {
        return ASSIST_PARSE_MISSING;
    }
    // TRUST: a response from the past (a cache, a replay) or the future.
    if (store->generated + ASSIST_STALE_S < utc_now || utc_now + ASSIST_STALE_S < store->generated)
    {
        return ASSIST_PARSE_STALE;
    }
    return ASSIST_PARSE_OK;
}


const char *assist_parse_result_name(AssistParseResult result)
{
    switch (result)
    {
        case ASSIST_PARSE_OK: return "OK";
        case ASSIST_PARSE_JSON: return "not JSON, or cut short";
        case ASSIST_PARSE_ERROR: return "the server's error";
        case ASSIST_PARSE_VERSION: return "not version 1";
        case ASSIST_PARSE_MISSING: return "no generated or expires";
        case ASSIST_PARSE_STALE: return "generated more than 10 min from our UTC";
        default: return "?";
    }
}


const char *assist_system_name(uint8_t system)
{
    static const char *const names[ASSIST_SYSTEMS] = {"GPS", "Galileo", "BeiDou", "QZSS",
                                                      "GLONASS"};

    return system < ASSIST_SYSTEMS ? names[system] : "?";
}


const char *assist_kind_name(uint8_t kind)
{
    static const char *const names[ASSIST_KINDS] = {"UTC", "time offset", "iono", "ephemeris"};

    return kind < ASSIST_KINDS ? names[kind] : "?";
}
