/*
 * client_c on the host: the streaming JSON reader, the store (against two
 * real /assist responses, their location moved) and the plan. The contract
 * test (service/tests/test_client_c.py) feeds it responses rendered by the
 * service itself.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../assist_json.h"
#include "../assist_plan.h"
#include "../assist_store.h"

static int checks;
static int failures;

#define CHECK(condition)                                        \
    do                                                          \
    {                                                           \
        checks++;                                               \
        if (!(condition))                                       \
        {                                                       \
            failures++;                                         \
            printf("FAIL line %d: %s\n", __LINE__, #condition); \
        }                                                       \
    } while (0)

// ---- JSON ---------------------------------------------------------------------

typedef struct
{
    char log[4096];
    size_t used;
} Log;

static void path_text(const AssistJsonPath *path, char *out, size_t size)
{
    size_t used = 0;

    out[0] = '\0';
    for (uint8_t index = 0; index < path->depth; index++)
    {
        const AssistJsonLevel *level = &path->level[index];

        used += (size_t)(level->is_array ? snprintf(out + used, size - used, "[%u]", level->index)
                                         : snprintf(out + used, size - used, ".%s", level->key));
    }
}


static void log_event(void *context, const AssistJsonPath *path, AssistJsonEvent event,
                      const char *text, size_t length, bool truncated)
{
    static const char *const names[] = {"S", "N", "T", "F", "Z", "END", "AEND"};
    Log *log = (Log *)context;
    char where[200];

    path_text(path, where, sizeof(where));
    log->used +=
        (size_t)snprintf(log->log + log->used, sizeof(log->log) - log->used, "%s %s %.*s%s|",
                         names[event], where, (int)length, text, truncated ? "~" : "");
}


static AssistJsonResult parse_all(const char *text, Log *log, size_t piece)
{
    AssistJson json;
    size_t at = 0;
    size_t length = strlen(text);

    memset(log, 0, sizeof(*log));
    assist_json_start(&json, log_event, log);
    while (at < length)
    {
        size_t take = piece == 0 || length - at < piece ? length - at : piece;

        if (!assist_json_feed(&json, text + at, take))
        {
            return json.result;
        }
        at += take;
    }
    return assist_json_finish(&json);
}


static void test_json(void)
{
    static const char doc[] =
        " {\"a\": 1, \"b\": [true, false, null, \"x\\\"y\\u0041\\u00e9\"], \"c\": {\"d\": -2.5e3},"
        " \"e\": [], \"f\": {}, \"g\": [{\"h\": 7}, {\"h\": 8}]} ";
    static const char want[] =
        "N .a 1|T .b[0] |F .b[1] |Z .b[2] |S .b[3] x\"yA?|AEND .b |N .c.d -2.5e3|END .c |"
        "AEND .e |END .f |N .g[0].h 7|END .g[0] |N .g[1].h 8|END .g[1] |AEND .g |END  |";
    Log whole;
    Log bytes;

    printf("JSON\n");
    CHECK(parse_all(doc, &whole, 0) == ASSIST_JSON_OK);
    CHECK(strcmp(whole.log, want) == 0);
    if (strcmp(whole.log, want) != 0)
    {
        printf("  got  %s\n  want %s\n", whole.log, want);
    }
    // Fed a byte at a time: the same events.
    CHECK(parse_all(doc, &bytes, 1) == ASSIST_JSON_OK && strcmp(bytes.log, want) == 0);
    CHECK(parse_all("[1, 2", &whole, 0) == ASSIST_JSON_UNFINISHED);
    CHECK(parse_all("{\"a\" 1}", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("{\"a\": 1,}", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("[1,]", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("{\"a\": 1} x", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("{\"a\": tru}", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("{\"a\": \"\\q\"}", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("{\"a\": \"line\nbreak\"}", &whole, 0) == ASSIST_JSON_SYNTAX);
    CHECK(parse_all("[[[[[[[[1]]]]]]]]", &whole, 0) == ASSIST_JSON_OK); // 8 deep: the limit
    // Past the limits the reader carries on: a member the service adds later
    // must not stop every clock. Deeper than 8: skipped whole, nothing in it
    // reported, its strings' brackets not counted.
    CHECK(parse_all("[[[[[[[[[1]]]]]]]]]", &whole, 0) == ASSIST_JSON_OK &&
          strncmp(whole.log, "AEND [0][0][0][0][0][0][0] |AEND ", 33) == 0); // the 8 kept, only
    CHECK(parse_all("{\"a\": [[[[[[[{\"x\": \"]}\\\"[\", \"y\": [1, {}]}]]]]]]], \"b\": 2}", &whole,
                    1) == ASSIST_JSON_OK &&
          strcmp(whole.log, "AEND .a[0][0][0][0][0][0] |AEND .a[0][0][0][0][0] |AEND .a[0][0][0][0] |"
                            "AEND .a[0][0][0] |AEND .a[0][0] |AEND .a[0] |AEND .a |N .b 2|END  |") == 0);
    // Empty, or holding only empties, is not missing.
    CHECK(parse_all("{\"a\": [], \"b\": [[]], \"c\": [{}]}", &whole, 1) == ASSIST_JSON_OK &&
          strcmp(whole.log, "AEND .a |AEND .b[0] |AEND .b |END .c[0] |AEND .c |END  |") == 0);
    CHECK(parse_all("[[[[[[[[[1}]]]]]]]]", &whole, 0) == ASSIST_JSON_SYNTAX);
    {
        char deep[100];

        // 8 kept and 32 skipped; one more is too deep.
        memset(deep, 0, sizeof(deep));
        memset(deep, '[', 40);
        memset(deep + 40, ']', 40);
        CHECK(parse_all(deep, &whole, 0) == ASSIST_JSON_OK);
        memset(deep, 0, sizeof(deep));
        memset(deep, '[', 41);
        memset(deep + 41, ']', 41);
        CHECK(parse_all(deep, &whole, 0) == ASSIST_JSON_TOO_DEEP);
        CHECK(parse_all("[[[[[[[[[1]]]]]]]]", &whole, 0) == ASSIST_JSON_UNFINISHED);
    }
    // A key too long: read as empty, so it matches nothing; what follows reads.
    CHECK(parse_all("{\"a_key_that_is_far_too_long\": {\"x\": 1}, \"b\": 2}", &whole, 1) ==
              ASSIST_JSON_OK &&
          strcmp(whole.log, "N ..x 1|END . |N .b 2|END  |") == 0);
    CHECK(parse_all("{\"a_key_that_is_far_too_long\": 1,}", &whole, 0) == ASSIST_JSON_SYNTAX);
    {
        char longer[400];

        // A scalar longer than the buffer: reported cut short, not an error.
        memset(longer, 0, sizeof(longer));
        strcpy(longer, "{\"m\": \"");
        memset(longer + 7, 'z', 200);
        strcat(longer, "\"}");
        CHECK(parse_all(longer, &whole, 7) == ASSIST_JSON_OK && strstr(whole.log, "z~|") != NULL);
    }
    {
        AssistJsonPath path;
        static const char *const eph[] = {"gnss", "gps", "ephemeris", "#", "sv"};
        static const char *const eph3[] = {"gnss", "gps", "ephemeris", "#3", "sv"};

        memset(&path, 0, sizeof(path));
        path.depth = 5;
        strcpy(path.level[0].key, "gnss");
        strcpy(path.level[1].key, "gps");
        strcpy(path.level[2].key, "ephemeris");
        path.level[3].is_array = true;
        path.level[3].index = 3;
        strcpy(path.level[4].key, "sv");
        CHECK(assist_json_path_is(&path, eph, 5) && assist_json_path_is(&path, eph3, 5));
        path.level[3].index = 4;
        CHECK(assist_json_path_is(&path, eph, 5) && !assist_json_path_is(&path, eph3, 5));
        CHECK(!assist_json_path_is(&path, eph, 4));
    }
}


// ---- The store ----------------------------------------------------------------

static char *read_file(const char *name, size_t *length)
{
    FILE *file = fopen(name, "rb");
    char *data;

    if (file == NULL)
    {
        printf("cannot open %s\n", name);
        exit(1);
    }
    fseek(file, 0, SEEK_END);
    *length = (size_t)ftell(file);
    fseek(file, 0, SEEK_SET);
    data = malloc(*length + 1);
    if (fread(data, 1, *length, file) != *length)
    {
        exit(1);
    }
    data[*length] = '\0';
    fclose(file);
    return data;
}


static AssistParseResult load(AssistStore *store, const char *data, size_t length, size_t piece,
                              uint8_t family, uint32_t utc_now, uint16_t capacity)
{
    size_t at = 0;

    assist_store_start(store, capacity, family);
    while (at < length)
    {
        size_t take = length - at < piece ? length - at : piece;

        if (!assist_store_feed(store, data + at, take))
        {
            break;
        }
        at += take;
    }
    return assist_store_finish(store, utc_now);
}


static int count_kind(const AssistStore *store, uint8_t system, uint8_t kind)
{
    int count = 0;

    for (uint16_t index = 0; index < store->count; index++)
        count += store->items[index]->system == system && store->items[index]->kind == kind;
    return count;
}


#define PRETTY_GENERATED 1797954079UL

static void test_store(void)
{
    static AssistStore store;
    size_t length;
    char *pretty = read_file("fixtures/assist_pretty.json", &length);
    size_t compact_length;
    char *compact = read_file("fixtures/assist_compact.json", &compact_length);
    uint8_t mga_id;
    uint8_t type;

    printf("the store\n");
    // The 2026-12-22 response, M9: 58 ephemerides less BeiDou 38, 6
    // parameter sets. In pieces of 1, 7 and 1460 bytes: the same.
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED + 30, 160) ==
          ASSIST_PARSE_OK);
    CHECK(store.count == 63 && store.not_taken == 1 && store.bad == 0 && store.full == 0);
    CHECK(store.generated == PRETTY_GENERATED && store.expires == 1797957679UL &&
          store.version == 1);
    CHECK(store.have_location && store.lat_e7 == 512000000 && store.lon_e7 == -18000000 &&
          store.radius_m == 6562);
    CHECK(count_kind(&store, ASSIST_SYSTEM_GPS, ASSIST_KIND_EPHEMERIS) == 14 &&
          count_kind(&store, ASSIST_SYSTEM_GALILEO, ASSIST_KIND_EPHEMERIS) == 15 &&
          count_kind(&store, ASSIST_SYSTEM_BEIDOU, ASSIST_KIND_EPHEMERIS) == 15 &&
          count_kind(&store, ASSIST_SYSTEM_QZSS, ASSIST_KIND_EPHEMERIS) == 1 &&
          count_kind(&store, ASSIST_SYSTEM_GLONASS, ASSIST_KIND_EPHEMERIS) == 12);
    CHECK(count_kind(&store, ASSIST_SYSTEM_GPS, ASSIST_KIND_UTC) == 1 &&
          count_kind(&store, ASSIST_SYSTEM_GPS, ASSIST_KIND_IONO) == 1 &&
          count_kind(&store, ASSIST_SYSTEM_GALILEO, ASSIST_KIND_TIME_OFFSET) == 1 &&
          count_kind(&store, ASSIST_SYSTEM_GLONASS, ASSIST_KIND_TIME_OFFSET) == 1 &&
          count_kind(&store, ASSIST_SYSTEM_BEIDOU, ASSIST_KIND_IONO) == 1);
    for (uint16_t index = 0; index < store.count; index++)
    {
        const AssistItem *item = store.items[index];

        CHECK(assist_frame_check(item->frame, item->length, &mga_id, &type));
    }
    CHECK(load(&store, pretty, length, 1, ASSIST_FAMILY_M9, PRETTY_GENERATED, 160) ==
              ASSIST_PARSE_OK &&
          store.count == 63);
    CHECK(load(&store, pretty, length, 7, ASSIST_FAMILY_M9, PRETTY_GENERATED, 160) ==
              ASSIST_PARSE_OK &&
          store.count == 63);
    // F10: no GLONASS at all.
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_F10, PRETTY_GENERATED, 160) ==
              ASSIST_PARSE_OK &&
          store.count == 50 && store.not_taken == 14 &&
          count_kind(&store, ASSIST_SYSTEM_GLONASS, ASSIST_KIND_EPHEMERIS) == 0);
    // The compact one (2026-12-21) reads too.
    CHECK(load(&store, compact, compact_length, 512, ASSIST_FAMILY_M9, 1797879427UL, 160) ==
              ASSIST_PARSE_OK &&
          store.count > 50 && store.bad == 0);
    {
        // Members a later service might add: a long key, nesting past 8, a
        // system not known, a field in a record. Nothing changes.
        static const char top[] =
            "\"a_future_member_with_a_long_name\": {\"x\": [[[[[[[[1]]]]]]]]}, ";
        static const char system[] =
            "\"a_new_system_with_a_long_name\": {\"ephemeris\": [{\"sv\": 1, \"ubx\": \"AAAA\"}]}, "
            "\"irn\": {\"ephemeris\": [{\"sv\": 1, \"ubx\": \"AAAA\"}]}, ";
        static const char field[] = "\"a_future_field_with_a_long_name\": {\"d\": [[[[1]]]]}, ";
        char *future = malloc(length + sizeof(top) + sizeof(system) + sizeof(field));
        const char *gnss = strstr(pretty, "\"gnss\"");
        const char *in_gnss = gnss != NULL ? strchr(gnss, '{') + 1 : NULL;
        const char *sv = in_gnss != NULL ? strstr(in_gnss, "\"sv\"") : NULL;
        const char *open = strchr(pretty, '{') + 1;
        size_t used = 0;

        CHECK(future != NULL && in_gnss != NULL && sv != NULL);
        if (future != NULL && in_gnss != NULL && sv != NULL)
        {
            memcpy(future, pretty, (size_t)(open - pretty));
            used = (size_t)(open - pretty);
            memcpy(future + used, top, sizeof(top) - 1U);
            used += sizeof(top) - 1U;
            memcpy(future + used, open, (size_t)(in_gnss - open));
            used += (size_t)(in_gnss - open);
            memcpy(future + used, system, sizeof(system) - 1U);
            used += sizeof(system) - 1U;
            memcpy(future + used, in_gnss, (size_t)(sv - in_gnss));
            used += (size_t)(sv - in_gnss);
            memcpy(future + used, field, sizeof(field) - 1U);
            used += sizeof(field) - 1U;
            memcpy(future + used, sv, length - (size_t)(sv - pretty));
            used += length - (size_t)(sv - pretty);
            CHECK(load(&store, future, used, 1, ASSIST_FAMILY_M9, PRETTY_GENERATED, 160) ==
                      ASSIST_PARSE_OK &&
                  store.count == 63 && store.bad == 0 && store.not_taken == 1);
        }
        free(future);
    }
    // TRUST: generated more than 10 min from our UTC, either way.
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED + 601, 160) ==
          ASSIST_PARSE_STALE);
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED - 601, 160) ==
          ASSIST_PARSE_STALE);
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED + 600, 160) ==
          ASSIST_PARSE_OK);
    // Full: the rest counted.
    CHECK(load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED, 40) ==
              ASSIST_PARSE_OK &&
          store.count == 40 && store.full == 23);
    // Cut short: not used.
    CHECK(load(&store, pretty, length / 2, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED, 160) ==
          ASSIST_PARSE_JSON);
    {
        // TRUST: a damaged frame (one base64 character changed) is dropped,
        // the rest kept.
        char *copy = malloc(length + 1);
        char *ubx;

        memcpy(copy, pretty, length + 1);
        ubx = strstr(copy, "\"ubx\": \"");
        ubx[8 + 20] = ubx[8 + 20] == 'A' ? 'B' : 'A';
        CHECK(load(&store, copy, length, 1460, ASSIST_FAMILY_M9, PRETTY_GENERATED, 160) ==
                  ASSIST_PARSE_OK &&
              store.count == 62 && store.bad == 1);
        free(copy);
    }
    {
        static const char error[] =
            "{\"error\": {\"code\": \"rate_limited\", \"message\": \"slow down\"}}";
        static const char v2[] =
            "{\"version\": 2, \"generated\": 100, \"expires\": 200, \"gnss\": {}}";
        static const char none[] = "{\"version\": 1, \"gnss\": {}}";

        CHECK(load(&store, error, strlen(error), 9, ASSIST_FAMILY_M9, 100, 160) ==
                  ASSIST_PARSE_ERROR &&
              strcmp(store.error_code, "rate_limited") == 0);
        CHECK(load(&store, v2, strlen(v2), 9, ASSIST_FAMILY_M9, 100, 160) ==
              ASSIST_PARSE_VERSION);
        CHECK(load(&store, none, strlen(none), 9, ASSIST_FAMILY_M9, 100, 160) ==
              ASSIST_PARSE_MISSING);
    }
    {
        // A record whose frame is another system's, or another satellite's,
        // or whose window is backwards: bad. One with "ubx": null: ignored.
        char doc[2048];
        const char *gps_eph = NULL;
        char *found = strstr(pretty, "\"gps\": {");

        found = strstr(found, "\"ubx\": \"");
        gps_eph = found + 8;
        snprintf(doc, sizeof(doc),
                 "{\"version\": 1, \"generated\": 100, \"expires\": 200, \"gnss\": {"
                 "\"gal\": {\"ephemeris\": [{\"sv\": 4, \"valid_from\": 1, \"valid_until\": 9, "
                 "\"ubx\": \"%.*s\"}]},"
                 "\"gps\": {\"ephemeris\": [{\"sv\": 5, \"valid_from\": 1, \"valid_until\": 9, "
                 "\"ubx\": \"%.*s\"}, {\"sv\": 4, \"valid_from\": 9, \"valid_until\": 1, "
                 "\"ubx\": \"%.*s\"}, {\"sv\": 4, \"valid_from\": 1, \"valid_until\": 9, "
                 "\"ubx\": null}, {\"sv\": 4, \"valid_from\": 1, \"valid_until\": 9, "
                 "\"ubx\": \"%.*s\"}]}}}",
                 (int)(strchr(gps_eph, '"') - gps_eph), gps_eph,
                 (int)(strchr(gps_eph, '"') - gps_eph), gps_eph,
                 (int)(strchr(gps_eph, '"') - gps_eph), gps_eph,
                 (int)(strchr(gps_eph, '"') - gps_eph), gps_eph);
        CHECK(load(&store, doc, strlen(doc), 33, ASSIST_FAMILY_M9, 100, 160) == ASSIST_PARSE_OK);
        CHECK(store.count == 1 && store.bad == 3 && store.items[0]->sv == 4);
    }
    {
        // A parameter frame under the wrong kind (GPS iono's frame as its
        // UTC): bad, by its type byte.
        char doc[1024];
        const char *iono = strstr(strstr(pretty, "\"gps\": {"), "\"iono\": {");
        const char *ubx = strstr(iono, "\"ubx\": \"") + 8;
        int n = (int)(strchr(ubx, '"') - ubx);

        snprintf(doc, sizeof(doc),
                 "{\"version\": 1, \"generated\": 100, \"expires\": 200, \"gnss\": {\"gps\": {"
                 "\"utc\": {\"valid_from\": 1, \"valid_until\": 9, \"ubx\": \"%.*s\"}, "
                 "\"iono\": {\"valid_from\": 1, \"valid_until\": 9, \"ubx\": \"%.*s\"}}}}",
                 n, ubx, n, ubx);
        CHECK(load(&store, doc, strlen(doc), 50, ASSIST_FAMILY_M9, 100, 160) == ASSIST_PARSE_OK);
        CHECK(store.count == 1 && store.bad == 1 && store.items[0]->kind == ASSIST_KIND_IONO);
    }
    {
        // base64 itself.
        uint8_t out[8];
        size_t got = 0;

        CHECK(assist_base64_decode("tWI=", 4, out, sizeof(out), &got) && got == 2 &&
              out[0] == 0xB5 && out[1] == 0x62);
        CHECK(!assist_base64_decode("tWI", 3, out, sizeof(out), &got));
        CHECK(!assist_base64_decode("t*I=", 4, out, sizeof(out), &got));
        CHECK(!assist_base64_decode("tW=I", 4, out, sizeof(out), &got));
        CHECK(!assist_base64_decode("AAAAAAAAAAAA", 12, out, sizeof(out), &got)); // 9 bytes
    }
    free(pretty);
    free(compact);
}


// ---- The plan -----------------------------------------------------------------

static void test_plan(void)
{
    static AssistStore store;
    AssistHeld held;
    AssistPlanCounts counts;
    uint16_t order[ASSIST_STORE_CAPACITY];
    uint16_t count;
    size_t length;
    char *pretty = read_file("fixtures/assist_pretty.json", &length);
    uint32_t now = PRETTY_GENERATED + 30;

    printf("the plan\n");
    load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, now, 160);
    // Nothing held: all 63, in injection order.
    count = assist_plan(&store, NULL, now, order, ASSIST_STORE_CAPACITY, &counts);
    CHECK(count == 63 && counts.parameters == 6 && counts.send[ASSIST_SYSTEM_GPS] == 14 &&
          counts.expired == 0);
    {
        bool ordered = true;

        for (uint16_t at = 1; at < count; at++)
        {
            const AssistItem *a = store.items[order[at - 1]];
            const AssistItem *b = store.items[order[at]];
            unsigned ka = (unsigned)a->system * 1000U + (unsigned)a->kind * 256U + a->sv;
            unsigned kb = (unsigned)b->system * 1000U + (unsigned)b->kind * 256U + b->sv;

            ordered &= ka < kb;
        }
        CHECK(ordered);
        CHECK(store.items[order[0]]->kind == ASSIST_KIND_UTC &&
              store.items[order[0]]->system == ASSIST_SYSTEM_GPS);
        CHECK(store.items[order[count - 1]]->system == ASSIST_SYSTEM_GLONASS &&
              store.items[order[count - 1]]->sv == 26);
    }
    // Held: GPS 4 and 5, Galileo 33, BeiDou 35, GLONASS 1, QZSS 3. Those
    // six are not sent.
    memset(&held, 0, sizeof(held));
    assist_held_set(&held, ASSIST_SYSTEM_GPS, 4);
    assist_held_set(&held, ASSIST_SYSTEM_GPS, 5);
    assist_held_set(&held, ASSIST_SYSTEM_GALILEO, 33);
    assist_held_set(&held, ASSIST_SYSTEM_BEIDOU, 35);
    assist_held_set(&held, ASSIST_SYSTEM_GLONASS, 1);
    assist_held_set(&held, ASSIST_SYSTEM_QZSS, 3);
    assist_held_set(&held, ASSIST_SYSTEM_GPS, 0);  // ignored
    assist_held_set(&held, ASSIST_SYSTEM_GPS, 65); // ignored
    CHECK(assist_held_has(&held, ASSIST_SYSTEM_GALILEO, 33) &&
          !assist_held_has(&held, ASSIST_SYSTEM_GALILEO, 1) &&
          assist_held_has(&held, ASSIST_SYSTEM_BEIDOU, 35) &&
          !assist_held_has(&held, ASSIST_SYSTEM_GPS, 33) &&
          !assist_held_has(&held, ASSIST_SYSTEM_GPS, 0) &&
          !assist_held_has(&held, ASSIST_SYSTEMS, 1) && held.sv[ASSIST_SYSTEM_GPS] == 0x18U);
    count = assist_plan(&store, &held, now, order, ASSIST_STORE_CAPACITY, &counts);
    CHECK(count == 57 && counts.held[ASSIST_SYSTEM_GPS] == 2 &&
          counts.send[ASSIST_SYSTEM_GPS] == 12 && counts.send[ASSIST_SYSTEM_QZSS] == 0 &&
          counts.have[ASSIST_SYSTEM_QZSS] == 1 && counts.send[ASSIST_SYSTEM_GALILEO] == 14 &&
          counts.send[ASSIST_SYSTEM_BEIDOU] == 14 && counts.send[ASSIST_SYSTEM_GLONASS] == 11);
    // Everything held: nothing, parameters included.
    memset(&held, 0xFF, sizeof(held));
    count = assist_plan(&store, &held, now, order, ASSIST_STORE_CAPACITY, &counts);
    CHECK(count == 0 && counts.parameters == 6);
    // Later, the earliest windows close: those inside 10 min left out.
    count = assist_plan(&store, NULL, 1797956100UL - ASSIST_MARGIN_S + 1U, order,
                        ASSIST_STORE_CAPACITY, &counts);
    CHECK(count < 63 && counts.expired > 0 && count + counts.expired == 63);
    // Not yet valid: left out too.
    {
        uint32_t saved = store.items[0]->valid_from;

        store.items[0]->valid_from = now + 1;
        count = assist_plan(&store, NULL, now, order, ASSIST_STORE_CAPACITY, &counts);
        CHECK(count == 62);
        store.items[0]->valid_from = saved;
    }
    // max honoured.
    count = assist_plan(&store, NULL, now, order, 10, &counts);
    CHECK(count == 10);
    free(pretty);
}


// ---- The plan cut short ----------------------------------------------------------

static void test_plan_capacity(void)
{
    static AssistStore store;
    static uint16_t order[ASSIST_STORE_CAPACITY];
    AssistPlanCounts counts;
    uint16_t full;
    uint16_t first = 0;
    size_t length;
    char *pretty = read_file("fixtures/assist_pretty.json", &length);
    uint32_t now = PRETTY_GENERATED + 30;
    bool every = true;

    printf("the plan cut short\n");
    load(&store, pretty, length, 1460, ASSIST_FAMILY_M9, now, 160);
    full = assist_plan(&store, NULL, now, order, ASSIST_STORE_CAPACITY, &counts);
    while (first < full && store.items[order[first]]->kind != ASSIST_KIND_EPHEMERIS)
    {
        first++;
    }
    CHECK(full == 63 && first > 0 && first < full); // parameter sets come first
    // The case the review found: room for the parameter sets ahead of the first
    // ephemeris and no more gave a plan of parameters only. Now none.
    CHECK(assist_plan(&store, NULL, now, order, first, &counts) == 0 &&
          counts.parameters == 6 && counts.send[ASSIST_SYSTEM_GPS] == 14);
    // Every capacity from none to the whole store: never more than max, never
    // parameters alone, the whole plan once max allows it.
    for (uint16_t max = 0; max <= ASSIST_STORE_CAPACITY; max++)
    {
        uint16_t n = assist_plan(&store, NULL, now, order, max, &counts);
        bool ephemeris = false;

        for (uint16_t i = 0; i < n; i++)
        {
            ephemeris = ephemeris || store.items[order[i]]->kind == ASSIST_KIND_EPHEMERIS;
        }
        every = every && n <= max && (n == 0 || ephemeris) && (max < full || n == full) &&
                (max <= first || n > 0);
    }
    CHECK(every);
    assist_store_free(&store);
    free(pretty);
}


// ---- Families -----------------------------------------------------------------

static void test_families(void)
{
    printf("families\n");
    CHECK(assist_family_rules(ASSIST_FAMILY_M9)->beidou_max_sv == 37 &&
          assist_family_rules(ASSIST_FAMILY_M9)->glonass);
    CHECK(assist_family_rules(ASSIST_FAMILY_F10)->beidou_max_sv == 37 &&
          !assist_family_rules(ASSIST_FAMILY_F10)->glonass);
    CHECK(assist_family_rules(ASSIST_FAMILY_F9)->beidou_max_sv == 63 &&
          assist_family_rules(ASSIST_FAMILY_F9)->glonass);
    CHECK(assist_family_rules(ASSIST_FAMILY_UNKNOWN) == assist_family_rules(200)); // as an M9
    CHECK(strcmp(assist_family_name(ASSIST_FAMILY_F9), "F9") == 0 &&
          strcmp(assist_family_name(7), "unknown") == 0);
}


int main(void)
{
    test_json();
    test_store();
    test_plan();
    test_plan_capacity();
    test_families();
    printf("%d checks, %d failures\n", checks, failures);
    return failures != 0;
}
