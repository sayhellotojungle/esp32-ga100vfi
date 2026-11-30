#include "oracle.h"

const char *oracle_name(oracle_t v)
{
    switch (v) {
    case ORACLE_GOLDILOCKS: return "goldilocks";
    case ORACLE_HIT:        return "hit";
    case ORACLE_UNDER:      return "under";
    case ORACLE_OVER:       return "over";
    default:                return "lost";
    }
}
