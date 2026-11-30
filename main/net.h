

#pragma once
#include <stdbool.h>

void net_init(void);
bool net_sta_up(void);

void net_wifi_cmd(const char *args);
int ga_status_json(char *out, int capacity);
