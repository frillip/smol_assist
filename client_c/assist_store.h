#ifndef ASSIST_STORE_H
#define ASSIST_STORE_H

/*
 * smol_assist's /assist response (content=ubx), read as it arrives into a
 * store of MGA frames (portable C, host-tested; smol_assist client_c). Each
 * record is checked as a receiver would check it, and kept only if the
 * receiver family can take it:
 *
 *   - its base64 decodes to one whole UBX frame: sync, class 0x13, the
 *     system's MGA ID, the declared length, the checksum, at most
 *     ASSIST_FRAME_MAX bytes;
 *   - an ephemeris is type 1 and names the record's satellite; a parameter
 *     set is its kind's type (UTC 5, iono 6, time offset 3);
 *   - its window: valid_until after valid_from;
 *   - the family (assist_family_rules): BeiDou above svId 37 dropped for
 *     an M9 or F10 (they take 1 to 37), GLONASS dropped for an F10 (no
 *     MGA-GLO); an F9 takes both. An unknown family is treated as an M9.
 *
 * The response as a whole: version 1, generated and expires present, and
 * generated within ASSIST_STALE_S of the clock's UTC (the API's obligation:
 * a cached or replayed response is not used). An error object
 * ({"error": {"code": ...}}) keeps its code.
 *
 * Each kept record is its own small allocation (its header and frame,
 * 20 to 108 bytes), taken as the record closes: the store never needs one
 * large block. On an ESP32 the body arrives while TLS holds its buffers,
 * and one 17 KB block was not to be had then (a Smol Clock, 2026-12-22). A
 * record that cannot be allocated is counted (no_memory) and the rest kept.
 * assist_store_free() gives them all back. Nothing in the store is to be
 * read while it is being fed: only after assist_store_finish().
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "assist_json.h"

#ifdef __cplusplus
extern "C"
{
#endif

#define ASSIST_CLIENT_C_VERSION "1.2.0-dev"

#define ASSIST_FRAME_MAX      96U  // MGA-BDS-EPH, the longest (a Smol Clock's SML limit too)
#define ASSIST_STALE_S        600U // generated this far from our UTC: not used
#define ASSIST_STORE_CAPACITY 160U // M9, no position: ~125 at most (estimated)

    // In the API's injection order.
    typedef enum
    {
        ASSIST_SYSTEM_GPS,
        ASSIST_SYSTEM_GALILEO,
        ASSIST_SYSTEM_BEIDOU,
        ASSIST_SYSTEM_QZSS,
        ASSIST_SYSTEM_GLONASS,
        ASSIST_SYSTEMS,
    } AssistSystem;

    // Within a system, in injection order.
    typedef enum
    {
        ASSIST_KIND_UTC,
        ASSIST_KIND_TIME_OFFSET,
        ASSIST_KIND_IONO,
        ASSIST_KIND_EPHEMERIS,
        ASSIST_KINDS,
    } AssistKind;

    // Receiver families, from MON-VER (the values a Smol Clock's SML uses).
#define ASSIST_FAMILY_UNKNOWN 0U // treated as an M9
#define ASSIST_FAMILY_M9      1U // NEO-M9N, SPG 4.xx
#define ASSIST_FAMILY_F10     2U // NEO-F10N/T, SPG 6.xx
#define ASSIST_FAMILY_F9      3U // ZED-F9T and others of the F9 platform

    // What a family takes.
    typedef struct
    {
        uint8_t beidou_max_sv; // MGA-BDS-EPH for svId 1 to this
        bool glonass;          // MGA-GLO messages at all
    } AssistFamilyRules;

    const AssistFamilyRules *assist_family_rules(uint8_t family);
    const char *assist_family_name(uint8_t family); // "M9", "F10", "F9", "unknown"

    typedef struct
    {
        uint32_t valid_from;
        uint32_t valid_until;
        uint8_t system;                  // AssistSystem
        uint8_t kind;                    // AssistKind
        uint8_t sv;                      // ephemerides; 0 for parameters
        uint8_t length;                  // of frame
        uint8_t frame[ASSIST_FRAME_MAX]; // a kept item is allocated to length only
    } AssistItem;

    typedef enum
    {
        ASSIST_PARSE_OK,
        ASSIST_PARSE_JSON,    // not JSON, or cut short (json.result)
        ASSIST_PARSE_ERROR,   // the server's error object (error_code)
        ASSIST_PARSE_VERSION, // not version 1
        ASSIST_PARSE_MISSING, // no generated or expires
        ASSIST_PARSE_STALE,   // generated too far from our UTC
    } AssistParseResult;

    typedef struct
    {
        AssistItem *items[ASSIST_STORE_CAPACITY]; // each malloc'd, count of them
        uint16_t capacity;                        // at most ASSIST_STORE_CAPACITY
        uint16_t count;
        uint8_t family; // ASSIST_FAMILY_*
        uint32_t version;
        uint32_t generated;
        uint32_t expires;
        uint32_t refresh_after;
        bool have_location;
        int32_t lat_e7;
        int32_t lon_e7;
        uint32_t radius_m;
        char error_code[32];
        // Records not kept, by why.
        uint16_t bad;        // frame or window failed its checks
        uint16_t not_taken;  // the family cannot take it
        uint16_t full;       // no room left
        uint16_t duplicates; // a second record for one satellite or set
        uint16_t no_memory;  // its allocation failed
        // Reading.
        AssistJson json;
        AssistItem pending;
        bool pending_ubx;  // a frame decoded into pending
        bool pending_bad;  // ... or its base64 or frame failed
        bool pending_from; // valid_from read
        bool pending_until;
    } AssistStore;

    // The store must start zeroed once (static); a start frees what it held.
    void assist_store_start(AssistStore *store, uint16_t capacity, uint8_t family);
    void assist_store_free(AssistStore *store);
    // Body bytes as they come (a net task sink). False on a JSON error.
    bool assist_store_feed(AssistStore *store, const char *data, size_t length);
    AssistParseResult assist_store_finish(AssistStore *store, uint32_t utc_now);
    const char *assist_parse_result_name(AssistParseResult result);

    // One UBX frame checked: true with its MGA ID and payload type. For the
    // store, and the tests.
    bool assist_frame_check(const uint8_t *frame, size_t length, uint8_t *mga_id, uint8_t *type);
    // base64 to bytes: false if malformed or longer than size.
    bool assist_base64_decode(const char *text, size_t length, uint8_t *out, size_t size,
                              size_t *out_length);

    const char *assist_system_name(uint8_t system); // "GPS", "Galileo", ...
    const char *assist_kind_name(uint8_t kind);     // "UTC", "time offset", "iono", "ephemeris"

#ifdef __cplusplus
}
#endif

#endif // ASSIST_STORE_H
