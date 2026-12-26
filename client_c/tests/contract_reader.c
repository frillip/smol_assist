/*
 * The contract test's reader: one /assist response, as a client reads it.
 *
 *   contract_reader FILE FAMILY UTC_NOW SEED
 *
 * Feeds FILE to the store in pieces of 1 to 97 bytes (from SEED: different
 * cuts each run), finishes it, plans with nothing held, and prints what it
 * read as one JSON object on stdout:
 *
 *   {"result": ..., "error_code": ..., "version": ..., "generated": ...,
 *    "expires": ..., "refresh_after": ..., "location": [lat_e7, lon_e7,
 *    radius_m] or null, "not_kept": {"bad": ..., ...},
 *    "items": [[system, kind, sv, valid_from, valid_until, "hex"], ...],
 *    "plan": [index, ...]}
 *
 * Built against client_c by service/tests/test_client_c.py, or against
 * another copy of the same files (SMOL_ASSIST_C_DIR): only the store and
 * plan calls common to every copy are used, and plan's held is NULL.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "assist_plan.h"
#include "assist_store.h"

static char *read_file(const char *name, size_t *length)
{
    FILE *file = fopen(name, "rb");
    char *data;
    long size;

    if (file == NULL || fseek(file, 0, SEEK_END) != 0 || (size = ftell(file)) < 0 ||
        fseek(file, 0, SEEK_SET) != 0)
    {
        return NULL;
    }
    data = malloc((size_t)size + 1U);
    if (data == NULL || fread(data, 1, (size_t)size, file) != (size_t)size)
    {
        return NULL;
    }
    fclose(file);
    *length = (size_t)size;
    return data;
}


static void print_string(const char *text)
{
    putchar('"');
    for (; *text != '\0'; text++)
    {
        if (*text == '"' || *text == '\\')
        {
            putchar('\\');
        }
        if ((unsigned char)*text >= 0x20U)
        {
            putchar(*text);
        }
    }
    putchar('"');
}


int main(int argc, char **argv)
{
    static AssistStore store;
    AssistPlanCounts counts;
    uint16_t order[ASSIST_STORE_CAPACITY];
    uint16_t planned;
    AssistParseResult result;
    unsigned long family;
    unsigned long utc_now;
    unsigned long seed;
    size_t length = 0;
    size_t at = 0;
    char *data;

    if (argc != 5)
    {
        fprintf(stderr, "usage: contract_reader FILE FAMILY UTC_NOW SEED\n");
        return 2;
    }
    data = read_file(argv[1], &length);
    family = strtoul(argv[2], NULL, 10);
    utc_now = strtoul(argv[3], NULL, 10);
    seed = strtoul(argv[4], NULL, 10);
    if (data == NULL)
    {
        fprintf(stderr, "contract_reader: cannot read %s\n", argv[1]);
        return 2;
    }
    assist_store_start(&store, ASSIST_STORE_CAPACITY, (uint8_t)family);
    while (at < length)
    {
        size_t take;

        seed = seed * 1103515245UL + 12345UL;
        take = 1U + (size_t)(seed >> 16) % 97U;
        if (take > length - at)
        {
            take = length - at;
        }
        if (!assist_store_feed(&store, data + at, take))
        {
            break;
        }
        at += take;
    }
    result = assist_store_finish(&store, (uint32_t)utc_now);
    planned = assist_plan(&store, NULL, (uint32_t)utc_now, order, ASSIST_STORE_CAPACITY, &counts);

    printf("{\"result\": ");
    print_string(assist_parse_result_name(result));
    printf(", \"error_code\": ");
    print_string(store.error_code);
    printf(", \"version\": %lu, \"generated\": %lu, \"expires\": %lu, \"refresh_after\": %lu",
           (unsigned long)store.version, (unsigned long)store.generated,
           (unsigned long)store.expires, (unsigned long)store.refresh_after);
    if (store.have_location)
    {
        printf(", \"location\": [%ld, %ld, %lu]", (long)store.lat_e7, (long)store.lon_e7,
               (unsigned long)store.radius_m);
    }
    else
    {
        printf(", \"location\": null");
    }
    printf(", \"not_kept\": {\"bad\": %u, \"not_taken\": %u, \"full\": %u, \"duplicates\": %u, "
           "\"no_memory\": %u}",
           store.bad, store.not_taken, store.full, store.duplicates, store.no_memory);
    printf(", \"items\": [");
    for (uint16_t index = 0; index < store.count; index++)
    {
        const AssistItem *item = store.items[index];

        printf("%s[%u, %u, %u, %lu, %lu, \"", index != 0U ? ", " : "", item->system, item->kind,
               item->sv, (unsigned long)item->valid_from, (unsigned long)item->valid_until);
        for (uint8_t byte = 0; byte < item->length; byte++)
        {
            printf("%02x", item->frame[byte]);
        }
        printf("\"]");
    }
    printf("], \"plan\": [");
    for (uint16_t index = 0; index < planned; index++)
    {
        printf("%s%u", index != 0U ? ", " : "", order[index]);
    }
    printf("]}\n");
    assist_store_free(&store);
    free(data);
    return 0;
}
