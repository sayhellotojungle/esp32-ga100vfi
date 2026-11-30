

#ifndef GLITCH_PLAN_H
#define GLITCH_PLAN_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define GLITCH_MAX_STEPS 96
#define GLITCH_MIN_MV 0
#define GLITCH_MAX_MV 1000
#define GLITCH_MAX_PULSES 16
#define GLITCH_MAX_TIME_US 1000000

#define GLITCH_MAX_HOLD_MS 1000
#define GLITCH_MAX_SAMPLE_US 20000
#define GLITCH_MAX_DURATION_US 15000000

enum {
    GA_VOUT    = 1,
    GA_MODE    = 2,
    GA_RST_LOW = 3,
    GA_RST_REL = 4,
    GA_SCL_LOW = 5,
    GA_SCL_REL = 6,
    GA_MODE_ON = 7,
    GA_VMIN    = 8,
    GA_VS      = 9,
    GA_CLR     = 10,
};

#define GA_ANCHOR 0x01

typedef struct { int32_t t_us; uint8_t act; int32_t arg; uint8_t flags; } gstep_t;

#define GLITCH_MV_PER_CODE_NUM 16
#define GLITCH_MV_PER_CODE_DEN 100

int glitch_mv_to_code(int mv);
int glitch_code_to_mv(int code);
int glitch_codes_apart(int mv_a, int mv_b);

typedef struct {
    int vd, td, vr, tr, tv;
    int fast, hold_ms, pulses, pw, gap, delay, revert;
    int swin;
} glitch_args_t;

void glitch_args_defaults(glitch_args_t *a);

bool glitch_args_parse(glitch_args_t *a, const char *rest);

bool glitch_args_validate(const glitch_args_t *a, char *error, size_t n);

uint32_t glitch_pmbus_w_us(uint32_t baud_hz);

void glitch_args_finalize(glitch_args_t *a, uint32_t pmbus_write_us);

int glitch_build(const glitch_args_t *a, gstep_t *st, int max_steps,
                 int32_t *out_post);

#endif
