

#ifndef BOARD_H
#define BOARD_H

#include "sdkconfig.h"

#if defined(CONFIG_GA_I2C_BAUD_HZ)
#define GA_BAUD_HZ CONFIG_GA_I2C_BAUD_HZ
#else
#define GA_BAUD_HZ 1000000
#endif

#ifndef GA_PEX_MAX_HOLD_MS
#define GA_PEX_MAX_HOLD_MS 3000
#endif

#define GA_AP_SSID "GA100VFI"
#define GA_AP_PASS "ga100glitch"

#define GA_FW_VERSION "0.5.11"
#define GA_BUILD_STAMP __DATE__ " " __TIME__
#define GA_BUILD GA_FW_VERSION " (" GA_BUILD_STAMP ")"

#define PIN_I2C_SDA  6
#define PIN_I2C_SCL  7

#define PIN_PEX_RST  10

#if PIN_I2C_SDA == 0 || PIN_I2C_SDA == 3 || PIN_I2C_SDA == 45 || PIN_I2C_SDA == 46
#error "PIN_I2C_SDA is an S3 strapping pin (0/3/45/46)"
#endif
#if PIN_I2C_SCL == 0 || PIN_I2C_SCL == 3 || PIN_I2C_SCL == 45 || PIN_I2C_SCL == 46
#error "PIN_I2C_SCL is an S3 strapping pin (0/3/45/46)"
#endif
#if PIN_PEX_RST == 0 || PIN_PEX_RST == 3 || PIN_PEX_RST == 45 || PIN_PEX_RST == 46
#error "PIN_PEX_RST is an S3 strapping pin (0/3/45/46); its boot pull-up hits the 1V8 net"
#endif

#if PIN_I2C_SDA == 19 || PIN_I2C_SDA == 20 || PIN_I2C_SCL == 19 || PIN_I2C_SCL == 20 || \
    PIN_PEX_RST == 19 || PIN_PEX_RST == 20
#error "GPIO19/20 are USB-Serial-JTAG D-/D+ on the S3"
#endif

#if (PIN_I2C_SDA >= 26 && PIN_I2C_SDA <= 32) || (PIN_I2C_SCL >= 26 && PIN_I2C_SCL <= 32) || \
    (PIN_PEX_RST >= 26 && PIN_PEX_RST <= 32)
#error "GPIO26-32 are the SPI0/1 flash pins on every ESP32-S3 module"
#endif

#if !defined(CONFIG_GA_ALLOW_OCTAL_PINS) && !defined(GA_ALLOW_OCTAL_PINS) && \
    ((PIN_I2C_SDA >= 33 && PIN_I2C_SDA <= 37) || (PIN_I2C_SCL >= 33 && PIN_I2C_SCL <= 37) || \
     (PIN_PEX_RST >= 33 && PIN_PEX_RST <= 37))
#error "GPIO33-37 collide with octal flash/PSRAM modules (enable GA_ALLOW_OCTAL_PINS if sure)"
#endif

#if PIN_I2C_SDA == PIN_I2C_SCL || PIN_I2C_SDA == PIN_PEX_RST || \
    PIN_I2C_SCL == PIN_PEX_RST
#error "board.h pins must be distinct"
#endif

#endif
