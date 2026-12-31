/*
 * SmolAssist.h as a sketch has it: C++, with nothing included before it, and
 * the library's C functions linked from it.
 */
#include <SmolAssist.h>

#include <cstdio>

int main()
{
    static AssistStore store;

    assist_store_start(&store, ASSIST_STORE_CAPACITY, ASSIST_FAMILY_M9);
    if (assist_store_finish(&store, 0) == ASSIST_PARSE_OK)
    {
        printf("SmolAssist.h: an empty response was taken for a good one\n");
        return 1;
    }
    assist_store_free(&store);
    printf("SmolAssist.h %s: compiles and links as C++\n", SMOL_ASSIST_VERSION);
    return 0;
}
