#pragma once
#include <stdbool.h>
#include <stdint.h>

#define PEER_INFO_MAX   256
#define PEER_REQ_MAX    192
#define PEER_REQ_TTL_US INT64_C(10000000)

#define PEER_STALE_US   INT64_C(5000000)

void peer_init(void);

bool peer_store(const char *json, uint32_t seq, char *error, int n);

void peer_render(char *out, int n);

bool peer_request_post(const char *body, uint32_t seq, char *error, int n);

bool peer_request_cancel(void);

bool peer_pending_request(char *out, int n, uint32_t *seq);

void peer_adopted(uint32_t seq);
