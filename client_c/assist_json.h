#ifndef ASSIST_JSON_H
#define ASSIST_JSON_H

/*
 * A JSON reader fed as the bytes arrive (portable C, host-tested; smol_assist
 * client_c): the response is never held whole. A network task gives the body
 * in pieces of whatever size its reads return; a reader that wants a whole
 * document, or a stream it can pull from, needs the whole body in RAM or a
 * second task.
 *
 * What it reports, through one callback:
 *   - each scalar (string, number, true, false, null) with the path to it:
 *     the keys and array indices from the top, as text (strings unescaped);
 *   - each object's end, with the path to the object, so a consumer can
 *     take a record whole once it closes;
 *   - each array's end, with the path to the array: the only sign of an
 *     empty one, and so of the difference between that and a missing one.
 *
 * Limits, for what smol_assist sends with room to spare: nesting
 * ASSIST_JSON_DEPTH deep, keys ASSIST_JSON_KEY_BYTES - 1 long, scalars
 * ASSIST_JSON_TEXT_BYTES - 1 long. Past them the reader carries on, so that
 * a member the service adds later cannot stop every client in the field:
 *   - a longer key reads as empty (its level's cut set), so it matches
 *     nothing the consumer looks for, and what is under it is not used;
 *   - a container deeper than ASSIST_JSON_DEPTH is skipped whole, nothing
 *     in it reported, its brackets and strings still followed (up to
 *     ASSIST_JSON_SKIP_DEPTH more levels: deeper is TOO_DEEP);
 *   - a longer scalar is reported cut short, with truncated set, and the
 *     consumer ignores it (an error message, say; a frame never comes near).
 * \uXXXX outside ASCII becomes '?': nothing a client uses is outside ASCII.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C"
{
#endif

#define ASSIST_JSON_DEPTH      8
#define ASSIST_JSON_KEY_BYTES  24
#define ASSIST_JSON_TEXT_BYTES 160 // base64 of a 96-byte frame is 128
#define ASSIST_JSON_SKIP_DEPTH 32  // levels skipped past ASSIST_JSON_DEPTH (a bit each)

    typedef enum
    {
        ASSIST_JSON_STRING,
        ASSIST_JSON_NUMBER,
        ASSIST_JSON_TRUE,
        ASSIST_JSON_FALSE,
        ASSIST_JSON_NULL,
        ASSIST_JSON_OBJECT_END, // the object at the path closed
        ASSIST_JSON_ARRAY_END,  // the array at the path closed
    } AssistJsonEvent;

    typedef struct
    {
        bool is_array;
        uint16_t index;                  // in an array: the element's
        char key[ASSIST_JSON_KEY_BYTES]; // in an object: the member's
        bool cut;                        // the member's key was too long: key is ""
    } AssistJsonLevel;

    typedef struct
    {
        uint8_t depth; // levels in use
        AssistJsonLevel level[ASSIST_JSON_DEPTH];
    } AssistJsonPath;

    typedef void (*AssistJsonCallback)(void *context, const AssistJsonPath *path,
                                       AssistJsonEvent event, const char *text, size_t length,
                                       bool truncated);

    typedef enum
    {
        ASSIST_JSON_OK,
        ASSIST_JSON_SYNTAX,
        ASSIST_JSON_TOO_DEEP,   // past ASSIST_JSON_DEPTH + ASSIST_JSON_SKIP_DEPTH
        ASSIST_JSON_UNFINISHED, // assist_json_finish before the document closed
    } AssistJsonResult;

    typedef struct
    {
        AssistJsonCallback callback;
        void *context;
        AssistJsonResult result; // the first error; nothing more is read after one
        AssistJsonPath path;
        uint8_t state;
        bool expect_key[ASSIST_JSON_DEPTH]; // per level: an object's next token is a key
        bool done;                          // the top value closed
        bool in_key;                        // the string being read is a key
        bool escape;
        uint8_t unicode_left; // hex digits still to read in \uXXXX
        uint16_t unicode;
        char text[ASSIST_JSON_TEXT_BYTES];
        size_t text_length;
        bool truncated;
        char literal[6]; // true, false, null
        uint8_t literal_length;
        uint8_t skip_depth;   // levels open inside a skipped container (0: none)
        uint32_t skip_arrays; // their kinds, innermost in bit 0: 1 an array
        bool skip_string;     // inside a string while skipping
        bool skip_escape;
    } AssistJson;

    void assist_json_start(AssistJson *json, AssistJsonCallback callback, void *context);
    // The next bytes. False once there is an error (json->result says which).
    bool assist_json_feed(AssistJson *json, const char *data, size_t length);
    // The body ended: OK only if one whole value was read.
    AssistJsonResult assist_json_finish(AssistJson *json);
    const char *assist_json_result_name(AssistJsonResult result);

    // The path is exactly these keys and indices: a key as text, an index as
    // "#" (any) or "#n". For the consumer's tests of where a value sits.
    bool assist_json_path_is(const AssistJsonPath *path, const char *const *parts, uint8_t count);

#ifdef __cplusplus
}
#endif

#endif // ASSIST_JSON_H
