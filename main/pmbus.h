#ifndef PMBUS_H
#define PMBUS_H

#include <stdbool.h>
#include <stdint.h>

#define PMBUS_ADDR   0x25
#define I2C_TO_MS    20

uint32_t pmbus_baud_hz(void);
uint32_t pmbus_requested_baud_hz(void);
uint32_t pmbus_write_us(void);

bool pmbus_up(void);
void pmbus_down(void);
bool pmbus_set_baud(unsigned long hz);

bool pmbus_w(uint8_t reg, const uint8_t *d, int n);
bool pmbus_w16(uint8_t reg, uint16_t v);
bool pmbus_r(uint8_t reg, uint8_t *d, int n);

bool pmbus_raw_write(uint8_t addr, const uint8_t *buf, int n);
bool pmbus_raw_read(uint8_t addr, uint8_t *buf, int n);

void pex_init(void);
void pex_hold(bool low);

int64_t pex_held_us(void);

void pmbus_scl_hold(bool low);

void pmbus_seq_begin(void);
void pmbus_seq_end(void);
bool pmbus_seq_reopen(void);

void pmbus_cmd(char *opline);

#endif
