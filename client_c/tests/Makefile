# client_c on the host, with the address and undefined-behaviour sanitisers.
# Run: make (the service's tests also run it, and the contract test).
CC ?= gcc
SAN := -fsanitize=address,undefined -fno-omit-frame-pointer
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Wpedantic $(SAN)
SRC := ..
CORE := $(SRC)/assist_json.c $(SRC)/assist_store.c $(SRC)/assist_plan.c
HEADERS := $(SRC)/assist_json.h $(SRC)/assist_store.h $(SRC)/assist_plan.h

test: test_core
	./test_core

test_core: test_core.c $(CORE) $(HEADERS)
	$(CC) $(CFLAGS) -o $@ test_core.c $(CORE)

clean:
	rm -f test_core contract_reader

.PHONY: test clean
