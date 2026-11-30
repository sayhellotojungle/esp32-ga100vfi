

#pragma once

typedef enum {
    ORACLE_GOLDILOCKS = 0,
    ORACLE_HIT,
    ORACLE_UNDER,
    ORACLE_OVER,
    ORACLE_LOST,
} oracle_t;

const char *oracle_name(oracle_t v);
