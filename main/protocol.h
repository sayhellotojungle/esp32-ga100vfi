#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "campaign.h"
#include "oracle.h"
#define GA_COMMAND_MAX 256
typedef struct { char line[GA_COMMAND_MAX]; size_t used; bool dropping; } ga_uart_parser_t;

int ga_uart_feed(ga_uart_parser_t *p, unsigned char ch, char out[GA_COMMAND_MAX]);

bool ga_command_normalize(const char *src, size_t len, char out[GA_COMMAND_MAX]);
bool ga_parse_int(const char *text, int *out);
bool ga_parse_delays(const char *text, int *out, int *count, int capacity);

bool ga_campaign_options(const char *args, campaign_cfg_t *cfg, char *error, size_t error_size);

bool ga_verdict_line(const char *args, uint32_t *session, uint32_t *attempt,
                     oracle_t *verdict, char *error, size_t error_size);

bool ga_host_frame(const char *args, uint32_t *seq, uint32_t *adopted,
                    const char **json, char *error, size_t error_size);
