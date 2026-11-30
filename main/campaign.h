

#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "glitch_plan.h"
#include "oracle.h"

typedef struct {
    int vd, td, vr, tr;
    int pulses, pw, gap;
    int delays[6];
    int ndelays;
    int batch;
    int min_v, max_v, step;
    int max_attempts;
    int restore_wait_ms;

    int swin;
    int revert;

    int keep;

} campaign_cfg_t;

typedef bool (*campaign_execute_fn)(const glitch_args_t *args,
                                   int *writes_failed, uint32_t *sequence);

typedef bool (*campaign_restore_fn)(void);

void campaign_init(campaign_execute_fn execute, campaign_restore_fn restore);
void campaign_poll(void);
bool campaign_is_running(void);

void campaign_args_for(const campaign_cfg_t *cfg, int vd, int delay,
                       glitch_args_t *args);

bool campaign_cfg_validate(const campaign_cfg_t *cfg, char *error, size_t n);
bool campaign_start(const campaign_cfg_t *cfg);
void campaign_stop(void);

bool campaign_submit_verdict(uint32_t session, uint32_t attempt, oracle_t verdict);
void campaign_status_json(char *out, int n);
extern const campaign_cfg_t campaign_defaults;
