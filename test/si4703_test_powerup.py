# =====================================================================
#  si4703_poweron_test.py - Si4703 power-up test (uses si4703.py)
#
#  Interface: 2-wire (I2C), address 0x10
#  Bus mode:  Busmode Select Method 1
#             on RST rising edge: GPIO3 = 0, SDIO = 0, SEN = 1 -> 2-wire
#  Clock:     internal oscillator, external 32.768 kHz crystal (XOSCEN = 1)
#
#  References:
#    Si4702/03-C19 datasheet Rev. 1.1
#      4.9  Reset, Powerup, and Powerdown; Table 4, Fig. 1; Table 9
#      4.11 Initialization Sequence; registers 01h, 07h
#    AN230 Programming Guide Rev. 0.9
#      2.1  Power, Initialization Sequence, and Busmode Selection
#      3.2.2 XOSCEN
#
#  Wiring: 3.3V -> 3V3(OUT), GND -> GND, SDIO -> GP4, SCLK -> GP5,
#          RST -> GP6, SEN -> 3.3V
#
#  Checks:
#    1. CHIPID after powerup = 0x1253
#    2. TEST1[13:0] changed 0x0100 -> 0x3C04
#  Both pass -> device powered up.
# =====================================================================

from si4703 import Si4703

SDA_PIN = 4
SCL_PIN = 5
RST_PIN = 6
I2C_ID  = 0


def main():
    # no interrupt pin needed; debug off -> only test output
    radio = Si4703(sda=SDA_PIN, scl=SCL_PIN, rst=RST_PIN, int_pin=None,
                   i2c_id=I2C_ID, debug=False)

    radio.hw_reset()                         # RST pulse, bus mode select, I2C
    if not radio.is_connected():
        print('No device at 0x10')
        return None

    radio._read_regs()                       # state before powerup
    print('Before powerup:')
    Si4703.show('CHIPID', radio.regs[Si4703.CHIPID])
    Si4703.show('TEST1', radio.regs[Si4703.TEST1])

    radio.power_up()                         # XOSCEN, 500 ms, ENABLE, 110 ms, read

    print('After powerup:')
    Si4703.show('CHIPID', radio.regs[Si4703.CHIPID])
    Si4703.show('TEST1', radio.regs[Si4703.TEST1])

    chipid = radio.regs[Si4703.CHIPID]
    dev = (chipid >> 6) & 0b1111                                   # DEV = bits 9:6
    test1_low = radio.regs[Si4703.TEST1] & 0b0011_1111_1111_1111   # bits 13:0

    ok1 = chipid == 0x1253
    ok2 = test1_low == 0x3C04
    print('[{}] CHIPID = 0x1253 (DEV = {:04b})'.format('OK' if ok1 else 'FAIL', dev))
    print('[{}] TEST1[13:0] = 0x3C04 (read 0x{:04X})'.format('OK' if ok2 else 'FAIL', test1_low))
    print('POWERUP OK' if ok1 and ok2 else 'POWERUP FAILED')
    return radio


radio = main()
