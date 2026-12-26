#include "assist_json.h"

#include <string.h>

// What the next byte may be.
enum
{
    STATE_VALUE,   // a value; in an object, a key (or its end); in an array, its end
    STATE_COLON,   // after a key
    STATE_AFTER,   // after a value: ',' or the container's end
    STATE_STRING,  // inside a string (a key or a value)
    STATE_NUMBER,  // inside a number
    STATE_LITERAL, // inside true, false or null
};

static bool fail(AssistJson *json, AssistJsonResult result)
{
    if (json->result == ASSIST_JSON_OK)
    {
        json->result = result;
    }
    return false;
}


void assist_json_start(AssistJson *json, AssistJsonCallback callback, void *context)
{
    memset(json, 0, sizeof(*json));
    json->callback = callback;
    json->context = context;
    json->state = STATE_VALUE;
}


static bool is_space(char c)
{
    return c == ' ' || c == '\t' || c == '\r' || c == '\n';
}


static AssistJsonLevel *top(AssistJson *json)
{
    return json->path.depth != 0 ? &json->path.level[json->path.depth - 1] : NULL;
}


// A value has ended: what may follow it.
static void value_done(AssistJson *json)
{
    if (json->path.depth == 0)
    {
        json->done = true;
    }
    json->state = STATE_AFTER;
}


static void report(AssistJson *json, AssistJsonEvent event)
{
    json->text[json->text_length] = '\0';
    if (json->callback != NULL)
    {
        json->callback(json->context, &json->path, event, json->text, json->text_length,
                       json->truncated);
    }
}


static bool open_container(AssistJson *json, bool is_array)
{
    AssistJsonLevel *level;

    if (json->path.depth == ASSIST_JSON_DEPTH)
    {
        // Deeper than any level kept: skipped whole (skip_byte).
        json->skip_depth = 1;
        json->skip_arrays = is_array ? 1U : 0U;
        json->skip_string = false;
        json->skip_escape = false;
        return true;
    }
    level = &json->path.level[json->path.depth];
    memset(level, 0, sizeof(*level));
    level->is_array = is_array;
    json->expect_key[json->path.depth] = !is_array;
    json->path.depth++;
    json->state = STATE_VALUE;
    return true;
}


// The container on top closes: an object is reported, with the path to it.
static bool close_container(AssistJson *json, bool is_array)
{
    AssistJsonLevel *level = top(json);

    if (level == NULL || level->is_array != is_array)
    {
        return fail(json, ASSIST_JSON_SYNTAX);
    }
    json->path.depth--;
    if (!is_array)
    {
        json->text_length = 0;
        json->truncated = false;
        report(json, ASSIST_JSON_OBJECT_END);
    }
    value_done(json);
    return true;
}


static void add_text(AssistJson *json, char c)
{
    if (json->text_length < sizeof(json->text) - 1U)
    {
        json->text[json->text_length++] = c;
    }
    else
    {
        json->truncated = true;
    }
}


static bool start_value(AssistJson *json, char c)
{
    json->text_length = 0;
    json->truncated = false;
    if (c == '"')
    {
        json->in_key = false;
        json->state = STATE_STRING;
        return true;
    }
    if (c == '{' || c == '[')
    {
        return open_container(json, c == '[');
    }
    if (c == '-' || (c >= '0' && c <= '9'))
    {
        add_text(json, c);
        json->state = STATE_NUMBER;
        return true;
    }
    if (c == 't' || c == 'f' || c == 'n')
    {
        json->literal[0] = c;
        json->literal_length = 1;
        json->state = STATE_LITERAL;
        return true;
    }
    return fail(json, ASSIST_JSON_SYNTAX);
}


static bool string_byte(AssistJson *json, char c)
{
    if (json->unicode_left != 0U)
    {
        int digit = (c >= '0' && c <= '9')   ? c - '0'
                    : (c >= 'a' && c <= 'f') ? c - 'a' + 10
                    : (c >= 'A' && c <= 'F') ? c - 'A' + 10
                                             : -1;

        if (digit < 0)
        {
            return fail(json, ASSIST_JSON_SYNTAX);
        }
        json->unicode = (uint16_t)(json->unicode << 4 | (uint16_t)digit);
        if (--json->unicode_left == 0U)
        {
            add_text(json, json->unicode < 0x80U ? (char)json->unicode : '?');
        }
        return true;
    }
    if (json->escape)
    {
        static const char from[] = "\"\\/bfnrt";
        static const char to[] = "\"\\/\b\f\n\r\t";
        const char *found = strchr(from, c);

        json->escape = false;
        if (c == 'u')
        {
            json->unicode = 0;
            json->unicode_left = 4;
            return true;
        }
        if (found == NULL || c == '\0')
        {
            return fail(json, ASSIST_JSON_SYNTAX);
        }
        add_text(json, to[found - from]);
        return true;
    }
    if (c == '\\')
    {
        json->escape = true;
        return true;
    }
    if ((unsigned char)c < 0x20U)
    {
        return fail(json, ASSIST_JSON_SYNTAX); // a control character, raw
    }
    if (c != '"')
    {
        add_text(json, c);
        return true;
    }
    // The string's end.
    if (json->in_key)
    {
        AssistJsonLevel *level = top(json);

        level->cut = json->truncated || json->text_length >= sizeof(level->key);
        if (level->cut)
        {
            level->key[0] = '\0'; // a member added later, say: matches nothing
        }
        else
        {
            memcpy(level->key, json->text, json->text_length);
            level->key[json->text_length] = '\0';
        }
        json->state = STATE_COLON;
        return true;
    }
    report(json, ASSIST_JSON_STRING);
    value_done(json);
    return true;
}


static bool number_ends(AssistJson *json)
{
    static const char allowed[] = "0123456789+-.eE";
    size_t index;

    // Loosely checked: digits, sign, point and exponent. The consumer
    // parses what it uses, and range-checks it.
    for (index = 0; index < json->text_length; index++)
    {
        if (strchr(allowed, json->text[index]) == NULL)
        {
            return fail(json, ASSIST_JSON_SYNTAX);
        }
    }
    report(json, ASSIST_JSON_NUMBER);
    value_done(json);
    return true;
}


static bool literal_byte(AssistJson *json, char c)
{
    static const char *const words[] = {"true", "false", "null"};
    static const AssistJsonEvent events[] = {ASSIST_JSON_TRUE, ASSIST_JSON_FALSE, ASSIST_JSON_NULL};
    unsigned index;

    json->literal[json->literal_length++] = c;
    for (index = 0; index < 3U; index++)
    {
        size_t length = strlen(words[index]);

        if (json->literal_length <= length &&
            memcmp(words[index], json->literal, json->literal_length) == 0)
        {
            if (json->literal_length == length)
            {
                json->text_length = 0;
                json->truncated = false;
                report(json, events[index]);
                value_done(json);
            }
            return true;
        }
    }
    return fail(json, ASSIST_JSON_SYNTAX);
}


// After a value: ',' moves to the next member or element.
static bool after_byte(AssistJson *json, char c)
{
    AssistJsonLevel *level = top(json);

    if (is_space(c))
    {
        return true;
    }
    if (level == NULL)
    {
        return fail(json, ASSIST_JSON_SYNTAX); // something after the document
    }
    if (c == ',')
    {
        if (level->is_array)
        {
            level->index++;
        }
        else
        {
            json->expect_key[json->path.depth - 1] = true;
        }
        json->state = STATE_VALUE;
        return true;
    }
    if (c == '}' || c == ']')
    {
        return close_container(json, c == ']');
    }
    return fail(json, ASSIST_JSON_SYNTAX);
}


static bool value_byte(AssistJson *json, char c, bool first_in_container)
{
    AssistJsonLevel *level = top(json);

    if (is_space(c))
    {
        return true;
    }
    if (json->done)
    {
        return fail(json, ASSIST_JSON_SYNTAX);
    }
    if (level != NULL && !level->is_array && json->expect_key[json->path.depth - 1])
    {
        if (c == '}' && first_in_container)
        {
            return close_container(json, false);
        }
        if (c != '"')
        {
            return fail(json, ASSIST_JSON_SYNTAX);
        }
        json->expect_key[json->path.depth - 1] = false;
        json->text_length = 0;
        json->truncated = false;
        json->in_key = true;
        json->state = STATE_STRING;
        return true;
    }
    if (c == ']' && level != NULL && level->is_array && first_in_container)
    {
        return close_container(json, true);
    }
    return start_value(json, c);
}


// Inside a container too deep to keep: only its strings and brackets are
// followed, so that its end is found. Nothing in it is reported.
static bool skip_byte(AssistJson *json, char c)
{
    if (json->skip_string)
    {
        if (json->skip_escape)
        {
            json->skip_escape = false;
        }
        else if (c == '\\')
        {
            json->skip_escape = true;
        }
        else if (c == '"')
        {
            json->skip_string = false;
        }
        return true;
    }
    if (c == '"')
    {
        json->skip_string = true;
    }
    else if (c == '{' || c == '[')
    {
        if (json->skip_depth == ASSIST_JSON_SKIP_DEPTH)
        {
            return fail(json, ASSIST_JSON_TOO_DEEP);
        }
        json->skip_arrays = json->skip_arrays << 1 | (c == '[' ? 1U : 0U);
        json->skip_depth++;
    }
    else if (c == '}' || c == ']')
    {
        if ((json->skip_arrays & 1U) != (c == ']' ? 1U : 0U))
        {
            return fail(json, ASSIST_JSON_SYNTAX);
        }
        json->skip_arrays >>= 1;
        if (--json->skip_depth == 0U)
        {
            value_done(json); // the skipped container was a value at the deepest kept level
        }
    }
    return true;
}


static bool feed_byte(AssistJson *json, char c)
{
    AssistJsonLevel *level;

    if (json->skip_depth != 0U)
    {
        return skip_byte(json, c);
    }
    switch (json->state)
    {
        case STATE_STRING: return string_byte(json, c);
        case STATE_NUMBER:
            if ((c >= '0' && c <= '9') || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-')
            {
                add_text(json, c);
                return true;
            }
            if (!number_ends(json))
            {
                return false;
            }
            return after_byte(json, c);
        case STATE_LITERAL: return literal_byte(json, c);
        case STATE_COLON:
            if (is_space(c))
            {
                return true;
            }
            if (c != ':')
            {
                return fail(json, ASSIST_JSON_SYNTAX);
            }
            json->state = STATE_VALUE;
            return true;
        case STATE_AFTER: return after_byte(json, c);
        default:
            // First in its container: nothing read in it yet. An object's
            // first key, or an array's first element (index 0, no ',' seen).
            level = top(json);
            return value_byte(json, c,
                              level != NULL &&
                                  (level->is_array ? level->index == 0U
                                                   : json->expect_key[json->path.depth - 1] &&
                                                         level->key[0] == '\0' && !level->cut));
    }
}


bool assist_json_feed(AssistJson *json, const char *data, size_t length)
{
    size_t index;

    for (index = 0; index < length && json->result == ASSIST_JSON_OK; index++)
    {
        (void)feed_byte(json, data[index]);
    }
    return json->result == ASSIST_JSON_OK;
}


AssistJsonResult assist_json_finish(AssistJson *json)
{
    if (json->result != ASSIST_JSON_OK)
    {
        return json->result;
    }
    if (json->state == STATE_NUMBER && json->path.depth == 0)
    {
        (void)number_ends(json); // a bare number at the top ends with the body
    }
    if (!json->done)
    {
        (void)fail(json, ASSIST_JSON_UNFINISHED);
    }
    return json->result;
}


const char *assist_json_result_name(AssistJsonResult result)
{
    switch (result)
    {
        case ASSIST_JSON_OK: return "OK";
        case ASSIST_JSON_SYNTAX: return "SYNTAX";
        case ASSIST_JSON_TOO_DEEP: return "TOO_DEEP";
        case ASSIST_JSON_UNFINISHED: return "UNFINISHED";
        default: return "?";
    }
}


bool assist_json_path_is(const AssistJsonPath *path, const char *const *parts, uint8_t count)
{
    uint8_t index;

    if (path->depth != count)
    {
        return false;
    }
    for (index = 0; index < count; index++)
    {
        const AssistJsonLevel *level = &path->level[index];
        const char *part = parts[index];

        if (part[0] == '#')
        {
            if (!level->is_array)
            {
                return false;
            }
            if (part[1] != '\0')
            {
                unsigned long want = 0;
                const char *digit;

                for (digit = part + 1; *digit != '\0'; digit++)
                {
                    want = want * 10UL + (unsigned long)(*digit - '0');
                }
                if (want != level->index)
                {
                    return false;
                }
            }
        }
        else if (level->is_array || strcmp(level->key, part) != 0)
        {
            return false;
        }
    }
    return true;
}
